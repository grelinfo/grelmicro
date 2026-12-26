"""Test Tasks."""

import asyncio
from asyncio import Event
from datetime import timedelta

import pytest

from grelmicro.errors import OutOfContextError
from grelmicro.task import TaskRouter, Tasks
from grelmicro.task._interval import IntervalTask
from grelmicro.task._tasks import TasksConfig
from grelmicro.task.errors import (
    TaskRouterError,
    TaskStartOperationError,
)
from tests.task.samples import EventTask, test1

pytestmark = [pytest.mark.timeout(10)]

# Module-level interval task functions (the interval decorator rejects
# nested functions). `_drain_events` records whether the running
# iteration was interrupted by a cancellation.
_drain_events: list[str] = []


async def _drain_work() -> None:
    """Append a marker, yielding once to model in-flight work."""
    import asyncio  # noqa: PLC0415

    try:
        _drain_events.append("run")
        await asyncio.sleep(0)
    except asyncio.CancelledError:  # pragma: no cover - drain should avoid this
        _drain_events.append("cancelled")
        raise


async def _noop_work() -> None:
    """Do nothing; used to exercise the interruptible interval sleep."""


def test_tasks_init() -> None:
    """Test Tasks Initialization."""
    # Act
    task = EventTask()
    app = Tasks()
    app_with_tasks = Tasks(tasks=[task])
    # Assert
    assert app.tasks == []
    assert app_with_tasks.tasks == [task]


async def test_tasks_context() -> None:
    """Test Tasks Context."""
    # Arrange
    event = Event()
    task = EventTask(event=event)
    app = Tasks(tasks=[task])

    # Act
    event_before = event.is_set()
    async with app:
        event_in_context = event.is_set()

    # Assert
    assert event_before is False
    assert event_in_context is True


@pytest.mark.parametrize("auto_start", [True, False])
async def test_tasks_auto_start_disabled(*, auto_start: bool) -> None:
    """Test Tasks Auto Start Disabled."""
    # Arrange
    event = Event()
    task = EventTask(event=event)
    app = Tasks(auto_start=auto_start, tasks=[task])

    # Act
    event_before = event.is_set()
    async with app:
        event_in_context = event.is_set()

    # Assert
    assert event_before is False
    assert event_in_context is auto_start


async def test_tasks_already_started_error() -> None:
    """Starting twice reports the start mistake, not an add mistake."""
    # Arrange
    app = Tasks()

    # Act / Assert
    async with app:
        with pytest.raises(TaskStartOperationError, match="twice"):
            await app.start()


async def test_tasks_start_surfaces_early_task_failure() -> None:
    """A task that raises before setting ``ready`` surfaces the error from start()."""

    class FailingTask:
        @property
        def name(self) -> str:
            return "boom"

        async def __call__(
            self,
            *,
            ready: asyncio.Future[None] | None = None,
            stop: asyncio.Event | None = None,
        ) -> None:
            del ready, stop
            msg = "early failure"
            raise RuntimeError(msg)

    app = Tasks(auto_start=False, tasks=[FailingTask()])

    with pytest.raises(BaseExceptionGroup) as exc_info:
        async with app:
            await app.start()

    assert any(
        isinstance(e, RuntimeError) and str(e) == "early failure"
        for e in exc_info.value.exceptions
    )


async def test_tasks_start_surfaces_early_clean_exit() -> None:
    """A task that returns without setting ``ready`` raises instead of deadlocking."""

    class SilentTask:
        @property
        def name(self) -> str:
            return "silent"

        async def __call__(
            self,
            *,
            ready: asyncio.Future[None] | None = None,
            stop: asyncio.Event | None = None,
        ) -> None:
            del ready, stop

    app = Tasks(auto_start=False, tasks=[SilentTask()])

    with pytest.raises(BaseExceptionGroup) as exc_info:
        async with app:
            await app.start()

    assert any(
        isinstance(e, RuntimeError) and "before signaling readiness" in str(e)
        for e in exc_info.value.exceptions
    )


async def test_tasks_cancels_running_tasks_on_exit() -> None:
    """Long-running tasks are cancelled on context exit."""
    import asyncio  # noqa: PLC0415

    cancelled = asyncio.Event()

    class LongRunningTask:
        """A task that ignores the stop signal, so it must be force-cancelled."""

        @property
        def name(self) -> str:
            return "long"

        async def __call__(
            self,
            *,
            ready: asyncio.Future[None] | None = None,
            stop: asyncio.Event | None = None,
        ) -> None:
            del stop
            if ready is not None:
                ready.set_result(None)
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise

    # The task never observes the stop signal, so it is force-cancelled
    # once the short drain window elapses.
    async with Tasks(tasks=[LongRunningTask()], shutdown_timeout=0.05):
        pass

    assert cancelled.is_set()


async def test_tasks_out_of_context_errors() -> None:
    """Test Tasks Out of Context Errors."""
    # Arrange
    app = Tasks()

    # Act / Assert
    with pytest.raises(OutOfContextError):
        await app.start()

    with pytest.raises(OutOfContextError):
        await app.__aexit__(None, None, None)


async def test_tasks_shutdown_timeout_negative_rejected() -> None:
    """A negative shutdown_timeout is rejected at construction."""
    with pytest.raises(ValueError, match="shutdown_timeout"):
        Tasks(shutdown_timeout=-1)


async def test_tasks_drains_cooperative_task_without_cancel() -> None:
    """An interval task finishes its iteration on stop and is not cancelled."""
    import asyncio  # noqa: PLC0415

    _drain_events.clear()
    tasks = Tasks(auto_start=False, shutdown_timeout=5)
    tasks.every(interval=timedelta(milliseconds=10))(_drain_work)

    async with tasks:
        await tasks.start()
        await asyncio.sleep(0.05)  # let it run a few iterations

    # Exited well under shutdown_timeout, and the running iteration was
    # never interrupted by a cancellation.
    assert "run" in _drain_events
    assert "cancelled" not in _drain_events


async def test_tasks_interval_wakes_promptly_on_stop() -> None:
    """A task sleeping on a long interval breaks immediately on shutdown."""
    import asyncio  # noqa: PLC0415

    tasks = Tasks(auto_start=False, shutdown_timeout=5)
    tasks.every(interval=3600)(_noop_work)  # would otherwise sleep an hour

    async with asyncio.timeout(
        2
    ):  # fails loudly if the sleep is not interruptible
        async with tasks:
            await tasks.start()
            await asyncio.sleep(0.02)


class _FailsAt:
    """A task that raises at start, or once it is asked to stop."""

    def __init__(self, when: str) -> None:
        self.when = when

    @property
    def name(self) -> str:
        return f"fails-at-{self.when}"

    async def __call__(
        self,
        *,
        ready: asyncio.Future[None] | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        if self.when == "start":
            msg = "failed at start"
            raise RuntimeError(msg)
        assert ready is not None
        assert stop is not None
        ready.set_result(None)
        await stop.wait()
        msg = "failed at stop"
        raise RuntimeError(msg)


class _WaitsForStop:
    """A task that runs until it is asked to stop, and says when it ends."""

    def __init__(self) -> None:
        self.ended = asyncio.Event()

    @property
    def name(self) -> str:
        return "waits-for-stop"

    async def __call__(
        self,
        *,
        ready: asyncio.Future[None] | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        assert ready is not None
        assert stop is not None
        ready.set_result(None)
        try:
            await stop.wait()
        finally:
            self.ended.set()


@pytest.mark.parametrize("when", ["start", "stop"])
async def test_tasks_raise_the_error_of_a_task_that_fails(when: str) -> None:
    """A task failing at start or at stop raises its own error, not a cancel."""
    # Arrange
    tasks = Tasks(tasks=[_FailsAt(when)])

    # Act / Assert
    with pytest.RaisesGroup(
        pytest.RaisesExc(RuntimeError, match=f"failed at {when}")
    ):
        async with tasks:
            pass


async def test_tasks_failing_at_start_end_the_tasks_already_running() -> None:
    """A failed start leaves no task of the group running."""
    # Arrange
    running = _WaitsForStop()
    tasks = Tasks(tasks=[running, _FailsAt("start")])

    # Act
    with pytest.RaisesGroup(RuntimeError):
        async with tasks:
            pass

    # Assert
    assert running.ended.is_set()


class _IgnoresStop:
    """A task that keeps running after it is asked to stop."""

    def __init__(self) -> None:
        self.cancelled = asyncio.Event()

    @property
    def name(self) -> str:
        return "ignores-stop"

    async def __call__(
        self,
        *,
        ready: asyncio.Future[None] | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        del stop
        assert ready is not None
        ready.set_result(None)
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()


async def test_tasks_cancelled_while_draining_cancel_their_tasks() -> None:
    """Cancelling the exit raises the cancel, and ends what still runs."""
    # Arrange
    running = _IgnoresStop()
    tasks = Tasks(tasks=[running])

    async def _run() -> None:
        async with tasks:
            pass

    exiting = asyncio.create_task(_run())
    for _ in range(5):
        await asyncio.sleep(0)

    # Act
    exiting.cancel()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await exiting
    assert running.cancelled.is_set()


async def test_tasks_raise_the_block_error_with_the_task_error() -> None:
    """An error from the block and one from a task are raised together."""
    # Arrange
    tasks = Tasks(tasks=[_FailsAt("stop")])

    # Act / Assert
    with pytest.RaisesGroup(
        pytest.RaisesExc(ValueError, match="block"),
        pytest.RaisesExc(RuntimeError, match="failed at stop"),
    ):
        async with tasks:
            msg = "block"
            raise ValueError(msg)


def test_tasks_routers_argument_includes_each_router() -> None:
    """`Tasks(routers=[...])` is `include_router` for each router."""
    # Arrange
    router = TaskRouter()
    router.add_task(IntervalTask(name="tick", function=test1, interval=1))

    # Act
    tasks = Tasks(routers=[router], env_load=False)

    # Assert
    assert [task.name for task in tasks.tasks] == [router.tasks[0].name]


def test_tasks_from_config_routers_argument_includes_each_router() -> None:
    """`Tasks.from_config(..., routers=[...])` includes them too."""
    # Arrange
    router = TaskRouter()
    router.add_task(IntervalTask(name="tick", function=test1, interval=1))

    # Act
    tasks = Tasks.from_config(TasksConfig(), routers=[router])

    # Assert
    assert tasks.tasks == router.tasks


def test_tasks_refuses_to_include_itself() -> None:
    """`tasks.include_router(tasks)` is refused before the app starts."""
    # Arrange
    tasks = Tasks(env_load=False)

    # Act / Assert
    with pytest.raises(TaskRouterError):
        tasks.include_router(tasks)
