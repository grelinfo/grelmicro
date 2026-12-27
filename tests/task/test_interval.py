"""Test Interval Task."""

import asyncio
import threading
import time
import types
import warnings
from asyncio import sleep
from collections.abc import Callable, Coroutine
from contextlib import suppress
from datetime import datetime, timedelta
from types import TracebackType
from typing import Any, Self

import pytest
from pytest_mock import MockFixture

from grelmicro._config import reconfigure_all
from grelmicro.clock import VirtualClock
from grelmicro.coordination._protocol import LockPrimitive
from grelmicro.coordination.errors import (
    LockExtendError,
    LockNotOwnedError,
    LockReleaseError,
)
from grelmicro.coordination.leaderelection import LeaderElection
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import (
    MemoryLeaderElectionAdapter,
    MemoryLockAdapter,
)
from grelmicro.coordination.tasklock import TaskLock, TaskLockConfig
from grelmicro.errors import (
    SettingsValidationError,
    WouldBlockError,
    _shared_lease_error,
    _shared_lease_warning,
)
from grelmicro.metrics import _emit as _emit_module
from grelmicro.task import FireInfo, FireOutcome
from grelmicro.task._interval import IntervalTask
from tests._logs import records_of
from tests.task import samples
from tests.task._helpers import cancel_group, start_task
from tests.task.samples import (
    BadLock,
    WouldBlockLock,
    always_fail,
    notify,
    test1,
)


async def sleep_forever() -> None:
    """Block forever on an unset event."""
    await asyncio.Event().wait()


pytestmark = [pytest.mark.timeout(10)]

SLEEP = 0.01
EXTENSIONS_AT_THE_NEW_PACE = 3
RELOAD_INTERVAL = 60
RELOAD_TUNED = 120
RETRIES_BEFORE_DEADLINE = 2
"""A third of the lease to the first try, then a tenth per retry up to two thirds."""


def test_interval_task_init() -> None:
    """Test Interval Task Initialization."""
    # Act
    task = IntervalTask(interval=1, function=test1)
    # Assert
    assert task.name == "tests.task.samples:test1"


def test_interval_task_init_with_name() -> None:
    """Test Interval Task Initialization with Name."""
    # Act
    task = IntervalTask(interval=1, function=test1, name="test1")
    # Assert
    assert task.name == "test1"


def test_interval_task_whole_seconds_reads_back_as_timedelta() -> None:
    """Whole seconds are held as a `timedelta`."""
    # Act
    task = IntervalTask(interval=5, function=test1)
    # Assert
    assert task._interval == timedelta(seconds=5)


def test_interval_task_timedelta_kept_exactly() -> None:
    """A `timedelta` is held as given."""
    # Arrange
    interval = timedelta(minutes=2)
    # Act
    task = IntervalTask(interval=interval, function=test1)
    # Assert
    assert task._interval == interval


def test_interval_task_zero_interval_refused() -> None:
    """An interval of zero is refused under its own name."""
    # Act / Assert
    with pytest.raises(ValueError, match="interval must be greater than zero"):
        IntervalTask(interval=0, function=test1)


def test_interval_task_lock_default_name_restamped() -> None:
    """A default-named lock is re-stamped to the task name."""
    lease_duration = 300
    backend = MemoryLockAdapter()
    task = IntervalTask(
        interval=60,
        function=test1,
        name="cleanup",
        gate=TaskLock(
            backend=backend,
            lease_duration=timedelta(seconds=lease_duration),
            min_hold_duration=60,
        ),
    )
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "cleanup"
    assert task_lock.config.lease_duration == timedelta(seconds=lease_duration)


def test_interval_task_lock_explicit_name_honored() -> None:
    """An explicit-named lock keeps its own name."""
    backend = MemoryLockAdapter()
    task = IntervalTask(
        interval=60,
        function=test1,
        name="cleanup",
        gate=TaskLock(
            "shared", backend=backend, lease_duration=300, min_hold_duration=60
        ),
    )
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "shared"


def test_interval_task_lock_min_hold_less_than_seconds_raises() -> None:
    """A lock min_hold_duration below seconds raises ValueError."""
    backend = MemoryLockAdapter()
    with pytest.raises(
        ValueError,
        match="min_hold_duration must be greater than or equal to interval",
    ):
        IntervalTask(
            interval=60,
            function=test1,
            gate=TaskLock(backend=backend, lease_duration=10),
        )


def test_interval_task_leader_auto_locks() -> None:
    """Leader without an explicit lock auto-configures an interval-aware lock."""
    seconds = 60
    leader = LeaderElection("svc", backend=MemoryLeaderElectionAdapter())
    task = IntervalTask(
        interval=seconds,
        function=test1,
        name="cleanup",
        gate=leader,
    )
    task_locks = [p for p in task._sync_primitives if isinstance(p, TaskLock)]
    assert len(task_locks) == 1
    assert task_locks[0].name == "cleanup"
    assert task_locks[0].config.lease_duration == timedelta(seconds=seconds * 2)
    assert task_locks[0].config.min_hold_duration == timedelta(seconds=seconds)


def test_interval_task_local_no_sync() -> None:
    """No gate leaves the task local."""
    task = IntervalTask(interval=60, function=test1)
    assert task._sync_primitives == []


def test_interval_task_claim_builds_interval_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim holds for the interval, leases two, and ignores the environment."""
    seconds = 60
    monkeypatch.setenv("GREL_ENV_LOAD", "1")
    monkeypatch.setenv("GREL_TASKLOCK_LEASE_DURATION", "999")
    monkeypatch.setenv("GREL_TASKLOCK_CLEANUP_MIN_HOLD_DURATION", "1")
    task = IntervalTask(
        interval=seconds, function=test1, name="cleanup", gate="claim"
    )
    (task_lock,) = task._sync_primitives
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "cleanup"
    assert task_lock.config.min_hold_duration == timedelta(seconds=seconds)
    assert task_lock.config.lease_duration == timedelta(seconds=seconds * 2)


def test_interval_task_lock_gate_is_the_callers_handle() -> None:
    """The task enters the lock the caller holds, so its handle stays live."""
    lock = TaskLock(
        backend=MemoryLockAdapter(), lease_duration=120, min_hold_duration=60
    )
    task = IntervalTask(interval=60, function=test1, name="cleanup", gate=lock)
    assert task._sync_primitives == [lock]
    assert lock.name == "cleanup"


def test_interval_task_lock_gate_named_default_keeps_its_name() -> None:
    """A gate lock named `"default"` keeps that name instead of the task's."""
    # Arrange
    lock = TaskLock(
        "default",
        backend=MemoryLockAdapter(),
        lease_duration=120,
        min_hold_duration=60,
    )

    # Act
    IntervalTask(interval=60, function=test1, name="cleanup", gate=lock)

    # Assert
    assert lock.name == "default"


def test_interval_task_lock_gate_invalid_task_name_raises_settings_validation_error() -> (
    None
):
    """An unnamed gate lock refuses a task name that is not a lock name."""
    # Arrange
    lock = TaskLock(
        backend=MemoryLockAdapter(), lease_duration=120, min_hold_duration=60
    )

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="Invalid lock name"):
        IntervalTask(interval=60, function=test1, name="bad name", gate=lock)
    assert lock.name is None


def test_interval_task_claim_invalid_task_name_raises_settings_validation_error() -> (
    None
):
    """A claim refuses a task name that is not a lock name."""
    # Act / Assert
    with pytest.raises(SettingsValidationError, match="Invalid lock name"):
        IntervalTask(interval=60, function=test1, name="bad name", gate="claim")


def _main_module_function() -> types.FunctionType:
    """Return `test1` as if it were defined in a script run directly."""
    function = types.FunctionType(test1.__code__, test1.__globals__, "test1")
    function.__module__ = "__main__"
    function.__qualname__ = "test1"
    return function


def test_interval_task_claim_in_main_module_takes_a_valid_lock_name() -> None:
    """A claim for a task defined in `__main__` gets a valid lock name."""
    # Act
    task = IntervalTask(
        interval=60, function=_main_module_function(), gate="claim"
    )

    # Assert
    (claim,) = task._sync_primitives
    assert isinstance(claim, TaskLock)
    assert task.name == "__main__:test1"
    assert claim.name == "task-__main__:test1"


def test_interval_task_lock_gate_in_main_module_takes_a_valid_lock_name() -> (
    None
):
    """An unnamed gate lock for a `__main__` task keeps the task env names."""
    # Arrange
    lock = TaskLock(
        backend=MemoryLockAdapter(), lease_duration=120, min_hold_duration=60
    )

    # Act
    IntervalTask(interval=60, function=_main_module_function(), gate=lock)

    # Assert
    assert lock.name == "task-__main__:test1"
    assert lock._env_prefix == "GREL_TASKLOCK_MAIN_TEST1_"


@pytest.mark.parametrize("gate", ["claim", "unnamed lock", "leader"])
def test_interval_task_gate_reserved_task_name_raises_settings_validation_error(
    gate: str,
) -> None:
    """A task name a gate locks under may not start with `task-`."""
    # Arrange
    resolved = {
        "unnamed lock": TaskLock(lease_duration=120, min_hold_duration=60),
        "leader": LeaderElection("svc", backend=MemoryLeaderElectionAdapter()),
    }.get(gate, gate)

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="'task-' is reserved"):
        IntervalTask(
            interval=60,
            function=test1,
            name="task-__main__:test1",
            gate=resolved,  # ty: ignore[invalid-argument-type]
        )


@pytest.mark.parametrize("gate", [None, "named lock"])
def test_interval_task_reserved_task_name_without_task_lock_name_is_accepted(
    gate: str | None,
) -> None:
    """A task name starting with `task-` is accepted when no lock uses it."""
    # Arrange
    resolved = (
        TaskLock("cleanup", lease_duration=120, min_hold_duration=60)
        if gate == "named lock"
        else None
    )

    # Act
    task = IntervalTask(
        interval=60, function=test1, name="task-report", gate=resolved
    )

    # Assert
    assert task.name == "task-report"


def test_interval_task_lock_gate_refuses_a_second_task() -> None:
    """One `TaskLock` gates one task."""
    lock = TaskLock(
        backend=MemoryLockAdapter(), lease_duration=120, min_hold_duration=60
    )
    IntervalTask(interval=60, function=test1, name="first", gate=lock)
    with pytest.raises(ValueError, match="already gates task 'first'"):
        IntervalTask(interval=60, function=test1, name="second", gate=lock)


def test_interval_task_gate_rejects_unknown_value() -> None:
    """A gate outside None, "claim", `TaskLock` and `LeaderElection` is refused."""
    with pytest.raises(TypeError, match="gate must be"):
        IntervalTask(
            interval=60,
            function=test1,
            gate="leader",  # ty: ignore[invalid-argument-type]
        )


def test_interval_task_gate_rejects_unknown_object_before_naming_a_lock() -> (
    None
):
    """An unknown gate object is refused before the task derives a lock name."""
    with pytest.raises(TypeError, match="gate must be"):
        IntervalTask(
            interval=60,
            function=test1,
            name="task-reserved",
            gate=object(),  # ty: ignore[invalid-argument-type]
        )


@pytest.mark.parametrize("as_guard", [False, True])
def test_interval_task_sync_rejects_leader_election(*, as_guard: bool) -> None:
    """A leader election passed as `sync` is refused in favour of `gate`."""
    election = LeaderElection("svc", backend=MemoryLeaderElectionAdapter())
    sync = election.guard() if as_guard else election
    with pytest.raises(TypeError, match="as gate="):
        IntervalTask(interval=60, function=test1, sync=sync)


@pytest.mark.parametrize(
    ("gate", "label"),
    [
        (None, "none"),
        ("claim", "claim"),
        ("lock", "TaskLock('named')"),
        ("unnamed lock", "TaskLock('tests.task.samples:test1')"),
        ("leader", "LeaderElection('svc')"),
    ],
)
async def test_interval_task_logs_gate_at_start(
    mocker: MockFixture,
    caplog: pytest.LogCaptureFixture,
    gate: str | None,
    label: str,
) -> None:
    """The start log names the resolved gate."""
    caplog.set_level("INFO")
    resolved = {
        "lock": TaskLock("named", lease_duration=60, min_hold_duration=60),
        "unnamed lock": TaskLock(lease_duration=60, min_hold_duration=60),
        "leader": LeaderElection("svc", backend=MemoryLeaderElectionAdapter()),
    }.get(gate or "", gate)
    task = IntervalTask(
        interval=60,
        function=test1,
        gate=resolved,  # ty: ignore[invalid-argument-type]
    )
    mocker.patch.object(task, "_run_with_sync")

    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        cancel_group(tg)

    assert any(f"gate: {label})" in r.message for r in caplog.records)


async def test_interval_task_start() -> None:
    """Test Interval Task Start."""
    # Arrange
    task = IntervalTask(interval=1, function=notify)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        cancel_group(tg)


async def test_interval_task_last_fire_outcome() -> None:
    """last_fire.outcome is the FireOutcome.SUCCESS member after a run."""
    task = IntervalTask(interval=1, function=notify)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        assert task.last_fire is not None
        assert isinstance(task.last_fire, FireInfo)
        assert task.last_fire.outcome is FireOutcome.SUCCESS
        assert isinstance(task.last_fire.outcome, FireOutcome)
        assert task.last_fire.outcome == "success"
        cancel_group(tg)


async def test_interval_task_execution_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Interval Task Execution Error."""
    # Arrange
    task = IntervalTask(interval=1, function=always_fail)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        cancel_group(tg)

    # Assert
    assert any(
        "Task execution error:" in record.message
        for record in caplog.records
        if record.levelname == "ERROR"
    )


async def test_interval_task_would_block(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Interval Task WouldBlock logs at DEBUG, not ERROR."""
    # Arrange
    caplog.set_level("DEBUG")
    task = IntervalTask(interval=1, function=notify, sync=WouldBlockLock())

    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        cancel_group(tg)

    # Assert
    assert any(
        "Task skipped:" in record.message
        for record in caplog.records
        if record.levelname == "DEBUG"
    )
    assert not any(
        "Task synchronization error:" in record.message
        for record in caplog.records
        if record.levelname == "ERROR"
    )


async def test_interval_task_synchronization_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test Interval Task Synchronization Error."""
    # Arrange
    task = IntervalTask(interval=1, function=notify, sync=BadLock())

    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        cancel_group(tg)

    # Assert
    assert any(
        "Task synchronization error:" in record.message
        for record in caplog.records
        if record.levelname == "ERROR"
    )


async def test_interval_stop(
    caplog: pytest.LogCaptureFixture, mocker: MockFixture
) -> None:
    """Test Interval Task stop."""
    # Arrange
    caplog.set_level("INFO")

    class CustomBaseException(BaseException):
        pass

    mocker.patch(
        "grelmicro.task._interval.asyncio.sleep",
        side_effect=CustomBaseException,
    )
    task = IntervalTask(interval=1, function=test1)

    async def leader_election_during_runtime_error() -> None:
        async with asyncio.TaskGroup() as tg:
            await start_task(tg, task)
            await sleep_forever()

    # Act
    with pytest.raises(BaseExceptionGroup):
        await leader_election_during_runtime_error()

    # Assert
    assert any(
        "Task stopped:" in record.message
        for record in caplog.records
        if record.levelname == "INFO"
    )


# --- Introspection ---


def test_interval_task_next_fire_time_none_before_start() -> None:
    """next_fire_time is None before the loop starts."""
    task = IntervalTask(interval=1, function=test1)
    assert task.next_fire_time is None


def test_interval_task_last_fire_none_before_start() -> None:
    """last_fire is None before the first fire."""
    task = IntervalTask(interval=1, function=test1)
    assert task.last_fire is None


async def test_interval_task_next_fire_time_after_loop_starts() -> None:
    """next_fire_time is a timezone-aware datetime after the loop starts running."""
    task = IntervalTask(interval=1, function=notify)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        # Give the loop one tick so _last_loop_start is recorded.
        await sleep(SLEEP)
        cancel_group(tg)
    nft = task.next_fire_time
    assert nft is not None
    assert isinstance(nft, datetime)
    assert nft.tzinfo is not None


async def test_interval_task_last_fire_success() -> None:
    """last_fire.outcome is 'success' after a successful run."""
    task = IntervalTask(interval=1, function=notify)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        assert task.last_fire is not None
        assert isinstance(task.last_fire, FireInfo)
        assert task.last_fire.outcome == "success"
        assert task.last_fire.duration >= 0
        cancel_group(tg)


async def test_interval_task_last_fire_error() -> None:
    """last_fire.outcome is 'error' after a failed run."""
    task = IntervalTask(interval=1, function=always_fail)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        assert task.last_fire is not None
        assert task.last_fire.outcome == "error"
        cancel_group(tg)


async def test_interval_task_last_fire_skipped() -> None:
    """last_fire.outcome is 'skipped' when WouldBlockError is raised."""
    task = IntervalTask(interval=1, function=notify, sync=WouldBlockLock())
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        assert task.last_fire is not None
        assert task.last_fire.outcome == "skipped"
        assert task.last_fire.duration == 0.0
        cancel_group(tg)


async def test_interval_task_lock_gate_refuses_a_shorter_reconfigured_hold() -> (
    None
):
    """A gate lock reconfigured to hold less than the interval is refused."""
    interval = 60
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    IntervalTask(interval=interval, function=test1, name="cleanup", gate=lock)
    shorter = lock.config.model_copy(
        update={"min_hold_duration": timedelta(seconds=1)}
    )

    with pytest.raises(SettingsValidationError, match="min_hold_duration"):
        await lock.reconfigure(shorter)

    assert lock.config.min_hold_duration == timedelta(seconds=interval)


async def test_interval_task_lock_gate_takes_a_longer_reconfigured_hold() -> (
    None
):
    """A gate lock reconfigured to hold longer than the interval is taken."""
    interval = 60
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 5),
        min_hold_duration=timedelta(seconds=interval),
    )
    IntervalTask(interval=interval, function=test1, name="cleanup", gate=lock)
    longer = lock.config.model_copy(
        update={"min_hold_duration": timedelta(seconds=interval * 2)}
    )

    await lock.reconfigure(longer)

    assert lock.config.min_hold_duration == timedelta(seconds=interval * 2)


@pytest.mark.parametrize("gate", ["claim", "leader"])
async def test_interval_task_built_claim_lock_refuses_a_shorter_hold(
    gate: str,
) -> None:
    """The lock a claim or leader gate builds keeps holding for the interval."""
    interval = 60
    resolved = (
        LeaderElection("svc", backend=MemoryLeaderElectionAdapter())
        if gate == "leader"
        else gate
    )
    task = IntervalTask(
        interval=interval,
        function=test1,
        gate=resolved,  # ty: ignore[invalid-argument-type]
    )
    (lock,) = [p for p in task._sync_primitives if isinstance(p, TaskLock)]
    shorter = lock.config.model_copy(
        update={"min_hold_duration": timedelta(seconds=1)}
    )

    with pytest.raises(SettingsValidationError, match="min_hold_duration"):
        await lock.reconfigure(shorter)

    assert lock.config.min_hold_duration == timedelta(seconds=interval)


VIRTUAL_STEP = 0.001
"""How far the virtual clock moves per event loop turn, in seconds."""

_virtual_clock = VirtualClock()
"""The clock the virtual bodies and `_SlowLock` sleep on, replaced per test."""

_virtual_body_seconds = 1.5
"""How long `_virtual_long_body` sleeps, replaced per test."""


async def _virtual_long_body() -> None:
    """Sleep `_virtual_body_seconds` on `_virtual_clock`, then set e2e_event_1."""
    await _virtual_clock.sleep(_virtual_body_seconds)
    samples.e2e_event_1.set()


def _run_on_virtual_time(
    mocker: MockFixture, *, body_seconds: float = 1.5
) -> VirtualClock:
    """Run the task loop, claim extension, task lock and memory backend on a virtual clock.

    Lease expiry, extension waits, retry deadlines and the interval sleep
    then depend on the clock the test advances, never on how fast the
    machine runs. `_virtual_long_body` sleeps `body_seconds` on it.
    """
    clock = VirtualClock()

    async def sleep_or_stop(seconds: float, stop: asyncio.Event | None) -> bool:
        if stop is None:
            await clock.sleep(seconds)
            return False
        if stop.is_set():
            return True
        waits = {
            asyncio.ensure_future(stop.wait()),
            asyncio.ensure_future(clock.sleep(seconds)),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return stop.is_set()

    mocker.patch("grelmicro.task._interval.sleep_or_stop", sleep_or_stop)
    mocker.patch(
        "grelmicro.task._interval.time",
        types.SimpleNamespace(monotonic=clock.monotonic, time=time.time),
    )
    mocker.patch("grelmicro.coordination.tasklock.monotonic", clock.monotonic)
    mocker.patch("grelmicro.coordination.memory.monotonic", clock.monotonic)
    mocker.patch(f"{__name__}._virtual_clock", clock)
    mocker.patch(f"{__name__}._virtual_body_seconds", body_seconds)
    return clock


async def _advance(clock: VirtualClock, seconds: float) -> None:
    """Move `clock` forward by `seconds`, one `VIRTUAL_STEP` per loop turn."""
    end = clock.monotonic() + seconds
    while clock.monotonic() < end:
        await clock.advance(VIRTUAL_STEP)


async def _run_virtually[T](
    clock: VirtualClock, work: Coroutine[Any, Any, T]
) -> T:
    """Await `work` while moving `clock` forward one step per loop turn."""
    run = asyncio.create_task(work)
    while not run.done():
        await clock.advance(VIRTUAL_STEP)
    return await run


async def test_interval_task_extension_stops_when_the_body_ends(
    mocker: MockFixture,
) -> None:
    """The claim is extended while the body runs, and never after it ends."""
    interval = 0.25
    clock = _run_on_virtual_time(mocker, body_seconds=interval * 4)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    extend = mocker.spy(lock, "_extend_held")

    await _run_virtually(clock, task._run_with_sync(task._sync_primitives))
    extensions = extend.call_count
    await _advance(clock, interval * 2)

    assert extensions >= 1
    assert extend.call_count == extensions


async def test_interval_task_lost_claim_warns_once_and_keeps_the_body(
    mocker: MockFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A claim the backend no longer holds warns once, and the body finishes."""
    caplog.set_level("WARNING")
    interval = 0.25
    clock = _run_on_virtual_time(mocker, body_seconds=interval * 4)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    extend = mocker.patch.object(
        lock, "_extend_held", side_effect=LockNotOwnedError(name="lost")
    )

    with pytest.raises(LockNotOwnedError):
        await _run_virtually(clock, task._run_with_sync(task._sync_primitives))

    assert samples.e2e_event_1.is_set()
    assert extend.call_count == 1
    lost = [r for r in caplog.records if "lost its claim" in r.message]
    assert len(lost) == 1


async def _virtual_body_ignoring_cancel() -> None:
    """Sleep on `_virtual_clock` through a cancel, then set e2e_event_1."""
    with suppress(asyncio.CancelledError):
        await _virtual_clock.sleep(1)
    samples.e2e_event_1.set()


async def _virtual_body_cancelled_again() -> None:
    """Sleep on `_virtual_clock`, and add a cancel from outside to the one it gets."""
    try:
        await _virtual_clock.sleep(1)
    except asyncio.CancelledError:
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        raise


def _refused_after_the_claim(
    mocker: MockFixture,
    refusal: Callable[[str], Exception],
    *,
    answer_after: float = 0,
) -> tuple[TaskLock, list[int]]:
    """Return a claim whose every renewal is refused with `refusal`.

    The refusal comes `answer_after` seconds of `_virtual_clock` after the
    renewal is sent.
    """
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls: list[int] = []

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        calls.append(1)
        if len(calls) == 1:
            return await real_acquire(**kwargs)
        await _virtual_clock.sleep(answer_after)
        msg = "shared"
        raise refusal(msg)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    lock = TaskLock(
        backend=backend,
        lease_duration=timedelta(seconds=0.5),
        min_hold_duration=timedelta(seconds=0.25),
    )
    return lock, calls


@pytest.mark.parametrize(
    "refusal", [_shared_lease_warning, _shared_lease_error]
)
async def test_interval_task_claim_held_under_another_name_ends_the_body(
    mocker: MockFixture, refusal: Callable[[str], Exception]
) -> None:
    """A claim renewal refused for a shared Lease cancels the body at once."""
    clock = _run_on_virtual_time(mocker, body_seconds=1)
    lock, calls = _refused_after_the_claim(mocker, refusal)
    task = IntervalTask(
        interval=timedelta(seconds=0.25),
        function=_virtual_long_body,
        gate=lock,
    )

    async def run() -> int:
        with pytest.raises(LockNotOwnedError):
            await task._run_with_sync(task._sync_primitives)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    cancelling = await _run_virtually(clock, run())

    assert not samples.e2e_event_1.is_set()
    assert cancelling == 0
    assert len(calls) > 1


async def test_interval_task_body_that_ended_is_never_cancelled(
    mocker: MockFixture,
) -> None:
    """A refusal that comes after the body ended cancels nothing."""
    clock = _run_on_virtual_time(mocker, body_seconds=0.2)
    lock, calls = _refused_after_the_claim(
        mocker, _shared_lease_error, answer_after=0.1
    )
    task = IntervalTask(
        interval=timedelta(seconds=0.25),
        function=_virtual_long_body,
        gate=lock,
    )

    async def run() -> int:
        # Leaving the claim may find it lost too, which is not under test.
        with suppress(LockNotOwnedError):
            await task._run_with_sync(task._sync_primitives)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    cancelling = await _run_virtually(clock, run())

    assert samples.e2e_event_1.is_set()
    assert cancelling == 0
    assert len(calls) > 1


async def test_interval_task_body_that_ignores_the_cancel_ends_clean(
    mocker: MockFixture,
) -> None:
    """A body that swallows the cancel of a refused claim leaves none pending."""
    clock = _run_on_virtual_time(mocker, body_seconds=1)
    lock, _calls = _refused_after_the_claim(mocker, _shared_lease_error)

    task = IntervalTask(
        interval=timedelta(seconds=0.25),
        function=_virtual_body_ignoring_cancel,
        gate=lock,
    )

    async def run() -> int:
        with pytest.raises(LockNotOwnedError):
            await task._run_with_sync(task._sync_primitives)
        current = asyncio.current_task()
        assert current is not None
        return current.cancelling()

    cancelling = await _run_virtually(clock, run())

    assert samples.e2e_event_1.is_set()
    assert cancelling == 0


async def test_interval_task_outside_cancel_wins_over_a_refused_claim(
    mocker: MockFixture,
) -> None:
    """A cancel from outside, with a refused claim, is raised as it is."""
    clock = _run_on_virtual_time(mocker, body_seconds=1)
    lock, _calls = _refused_after_the_claim(mocker, _shared_lease_error)

    task = IntervalTask(
        interval=timedelta(seconds=0.25),
        function=_virtual_body_cancelled_again,
        gate=lock,
    )

    async def run() -> int:
        with pytest.raises(asyncio.CancelledError):
            await task._run_with_sync(task._sync_primitives)
        current = asyncio.current_task()
        assert current is not None
        return current.uncancel()

    remaining = await _run_virtually(clock, run())

    assert remaining == 0


async def test_interval_task_extension_retries_until_the_deadline(
    mocker: MockFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreachable backend is retried, then given up at the deadline."""
    caplog.set_level("WARNING")
    interval = 0.25
    clock = _run_on_virtual_time(mocker, body_seconds=interval * 6)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    extend = mocker.patch.object(
        lock, "_extend_held", side_effect=LockExtendError(name="down")
    )

    with pytest.raises(LockNotOwnedError):
        await _run_virtually(clock, task._run_with_sync(task._sync_primitives))

    assert extend.call_count >= RETRIES_BEFORE_DEADLINE
    lost = [r for r in caplog.records if "could not extend" in r.message]
    assert len(lost) == 1


async def test_interval_task_logs_a_claim_lost_before_release(
    mocker: MockFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A claim lost while the body ran is logged, and the loop goes on."""
    caplog.set_level("WARNING")
    interval = 0.25
    clock = _run_on_virtual_time(mocker, body_seconds=interval * 4)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    mocker.patch.object(
        lock, "_extend_held", side_effect=LockNotOwnedError(name="lost")
    )

    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        while not samples.e2e_event_1.is_set():
            await clock.advance(VIRTUAL_STEP)
        await _advance(clock, interval)
        cancel_group(tg)

    assert any("no longer held" in r.message for r in caplog.records)


async def test_interval_task_cancel_survives_a_claim_lost_on_release(
    mocker: MockFixture,
) -> None:
    """Cancelling mid-body still stops the task when the release then fails."""
    interval = 0.25
    clock = _run_on_virtual_time(mocker)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=samples.worker_1_hold,
        gate=lock,
    )
    mocker.patch.object(
        lock, "_extend_held", side_effect=LockNotOwnedError(name="lost")
    )

    async with asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task)
        await samples.e2e_event_1.wait()
        await _advance(clock, interval * 3)
        cancel_group(tg)

    assert handle.cancelled()


async def test_interval_task_unnamed_gate_reloads_under_its_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unnamed gate lock takes external config under its task name.

    `min_hold_duration` is left to the environment at construction, so no
    key sets a field the call writes: a key that did is ignored from
    0.47.0. The kind-wide key then reaches every gate, and the key named
    after a task reaches only the gate under that task.
    """
    monkeypatch.setenv("GREL_ENV_LOAD", "1")
    monkeypatch.setenv(
        "GREL_TASKLOCK_MIN_HOLD_DURATION", str(RELOAD_INTERVAL)
    )
    first, second = (
        TaskLock(
            lease_duration=timedelta(seconds=RELOAD_INTERVAL * 10),
        )
        for _ in range(2)
    )
    IntervalTask(
        interval=RELOAD_INTERVAL, function=test1, name="first", gate=first
    )
    IntervalTask(
        interval=RELOAD_INTERVAL, function=test1, name="second", gate=second
    )

    await reconfigure_all(
        {
            "GREL_TASKLOCK_FIRST_MIN_HOLD_DURATION": str(RELOAD_TUNED),
            "GREL_TASKLOCK_MIN_HOLD_DURATION": str(RELOAD_INTERVAL * 5),
        }
    )

    assert first.config.min_hold_duration == timedelta(seconds=RELOAD_TUNED)
    assert second.config.min_hold_duration == timedelta(seconds=RELOAD_INTERVAL)


async def test_interval_task_gate_built_from_config_stays_static() -> None:
    """An unnamed gate lock built from a config ignores external reload."""
    lock = TaskLock.from_config(
        None,
        TaskLockConfig(
            worker="worker",
            lease_duration=timedelta(seconds=RELOAD_INTERVAL * 10),
            min_hold_duration=timedelta(seconds=RELOAD_INTERVAL),
        ),
        backend=MemoryLockAdapter(),
    )
    IntervalTask(
        interval=RELOAD_INTERVAL, function=test1, name="static", gate=lock
    )

    await reconfigure_all(
        {"GREL_TASKLOCK_STATIC_MIN_HOLD_DURATION": str(RELOAD_TUNED)}
    )

    assert lock.config.min_hold_duration == timedelta(seconds=RELOAD_INTERVAL)


class _SlowLock(LockPrimitive):
    """Resource lock that takes a while to enter, as a contended one does."""

    def __init__(self, delay: float) -> None:
        """Wait `delay` seconds of `_virtual_clock` on every entry."""
        self._delay = delay

    async def __aenter__(self) -> Self:
        """Enter after the delay."""
        await _virtual_clock.sleep(self._delay)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Exit at once."""


async def test_interval_task_extends_the_claim_while_waiting_for_sync(
    mocker: MockFixture,
) -> None:
    """The claim is extended from the moment it is held, sync wait included."""
    interval = 0.25
    clock = _run_on_virtual_time(mocker)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 2),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=test1,
        gate=lock,
        sync=_SlowLock(interval * 4),
    )

    await _run_virtually(clock, task._run_with_sync(task._sync_primitives))

    assert task.last_fire is not None
    assert task.last_fire.outcome == FireOutcome.SUCCESS


async def test_interval_task_extension_follows_a_reconfigured_lease(
    mocker: MockFixture,
) -> None:
    """A lease shortened while the body runs is extended at its new pace."""
    interval = 0.25
    clock = _run_on_virtual_time(mocker, body_seconds=interval * 10)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=interval * 20),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    extensions = mocker.spy(lock, "_extend_held")
    shorter = lock.config.model_copy(
        update={"lease_duration": timedelta(seconds=interval * 3)}
    )

    async def shorten() -> None:
        await clock.sleep(interval)
        await lock.reconfigure(shorter)

    async with asyncio.TaskGroup() as tg:
        tg.create_task(shorten())
        await _run_virtually(clock, task._run_with_sync(task._sync_primitives))

    assert extensions.call_count >= EXTENSIONS_AT_THE_NEW_PACE


async def test_interval_task_extension_outlasts_a_short_backend_outage(
    mocker: MockFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Extending keeps retrying while the lease lasts, so a short outage passes."""
    caplog.set_level("WARNING")
    interval = 0.25
    lease = interval * 4
    clock = _run_on_virtual_time(mocker, body_seconds=lease * 1.5)
    lock = TaskLock(
        backend=MemoryLockAdapter(),
        lease_duration=timedelta(seconds=lease),
        min_hold_duration=timedelta(seconds=interval),
    )
    task = IntervalTask(
        interval=timedelta(seconds=interval),
        function=_virtual_long_body,
        gate=lock,
    )
    extend = lock._extend_held
    back_at = lease * 0.85

    async def down_then_back() -> None:
        if clock.monotonic() < back_at:
            raise LockExtendError(name="down")
        await extend()

    mocker.patch.object(lock, "_extend_held", side_effect=down_then_back)

    await _run_virtually(clock, task._run_with_sync(task._sync_primitives))

    assert not [
        r for r in records_of(caplog, "grelmicro") if r.levelname == "WARNING"
    ]


async def test_interval_task_default_gate_on_a_name_env_cannot_spell() -> None:
    """A task name no env var can spell still binds, and reload skips it."""
    lock = TaskLock(
        lease_duration=timedelta(seconds=RELOAD_INTERVAL * 2),
        min_hold_duration=timedelta(seconds=RELOAD_INTERVAL),
        env_load=False,
    )
    IntervalTask(
        interval=RELOAD_INTERVAL, function=test1, name="5m-sync", gate=lock
    )

    await reconfigure_all(
        {"GREL_TASKLOCK_MIN_HOLD_DURATION": str(RELOAD_TUNED)}
    )

    assert lock.name == "5m-sync"
    assert lock.config.min_hold_duration == timedelta(seconds=RELOAD_INTERVAL)


_BLOCKING_STARTED = threading.Event()
_BLOCKING_RELEASE = threading.Event()


def _blocking_body() -> None:
    """Block the worker thread until the test releases it."""
    _BLOCKING_STARTED.set()
    _BLOCKING_RELEASE.wait(5)


def _blocking_failing_body() -> None:
    """Block the worker thread until the test releases it, then raise."""
    _blocking_body()
    msg = "late failure"
    raise RuntimeError(msg)


async def test_interval_task_keeps_sync_lock_until_cancelled_thread_ends() -> (
    None
):
    """A cancelled sync body keeps its `sync` lock until its thread returns."""
    lock = asyncio.Lock()
    started = _BLOCKING_STARTED
    release = _BLOCKING_RELEASE
    started.clear()
    release.clear()
    task = IntervalTask(interval=60, function=_blocking_body, sync=lock)  # ty: ignore[invalid-argument-type]
    async with asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task)
        await asyncio.to_thread(started.wait, 5)
        handle.cancel()
        await asyncio.sleep(0.05)
        assert lock.locked()
        release.set()
    assert handle.cancelled()
    assert not lock.locked()


async def test_interval_task_keeps_sync_lock_across_repeated_cancels() -> None:
    """A sync body cancelled twice still holds its lock until its thread ends."""
    lock = asyncio.Lock()
    _BLOCKING_STARTED.clear()
    _BLOCKING_RELEASE.clear()
    task = IntervalTask(interval=60, function=_blocking_failing_body, sync=lock)  # ty: ignore[invalid-argument-type]
    async with asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task)
        await asyncio.to_thread(_BLOCKING_STARTED.wait, 5)
        handle.cancel()
        await asyncio.sleep(0.02)
        handle.cancel()
        await asyncio.sleep(0.02)
        assert lock.locked()
        _BLOCKING_RELEASE.set()
    assert handle.cancelled()
    assert not lock.locked()


async def test_interval_task_keeps_its_claim_until_cancelled_thread_ends() -> (
    None
):
    """A cancelled sync body keeps the claim until its thread returns."""
    _BLOCKING_STARTED.clear()
    _BLOCKING_RELEASE.clear()
    backend = MemoryLockAdapter()
    released = asyncio.Event()
    release = backend.release

    async def record_release(*, name: str, token: str) -> bool:
        released.set()
        return await release(name=name, token=token)

    backend.release = record_release  # type: ignore[method-assign]
    claim = TaskLock(
        "blocking",
        backend=backend,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=timedelta(seconds=60),
        env_load=False,
    )
    task = IntervalTask(
        interval=timedelta(milliseconds=1), function=_blocking_body, gate=claim
    )
    async with backend, asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task)
        await asyncio.to_thread(_BLOCKING_STARTED.wait, 5)
        handle.cancel()
        await asyncio.sleep(0.05)
        held = not released.is_set()
        _BLOCKING_RELEASE.set()
    assert handle.cancelled()
    assert held
    assert released.is_set()


_overlap_lock = threading.Lock()
_overlap = {"running": 0, "peak": 0, "active_seen": 0}
"""How many bodies run at once, the most seen, and the gauge a body last saw."""

_active = {"value": 0}
"""The `grelmicro.task.active` gauge, summed from its points."""

OVERLAP_BODY_SECONDS = 0.5
"""How long an overlap body runs, past the lease of its claim."""

FIRST_RENEWAL = 2
"""The backend call that first renews the first claim, after taking it."""


def _enter_body() -> None:
    with _overlap_lock:
        _overlap["running"] += 1
        _overlap["peak"] = max(_overlap["peak"], _overlap["running"])


def _leave_body() -> None:
    with _overlap_lock:
        _overlap["active_seen"] = _active["value"]
        _overlap["running"] -= 1


def _overlap_sync_body() -> None:
    """Run in a worker thread past the lease, counting overlaps."""
    _enter_body()
    time.sleep(OVERLAP_BODY_SECONDS)
    _leave_body()


async def _overlap_async_body() -> None:
    """Run past the lease, counting overlaps."""
    _enter_body()
    try:
        await asyncio.sleep(OVERLAP_BODY_SECONDS)
    finally:
        _leave_body()


@pytest.mark.parametrize(
    "refusal", [_shared_lease_warning, _shared_lease_error]
)
@pytest.mark.parametrize("with_sync", [False, True], ids=["gate", "gate-sync"])
@pytest.mark.parametrize(
    "function", [_overlap_sync_body, _overlap_async_body], ids=["sync", "async"]
)
async def test_refused_claim_never_overlaps_two_bodies(
    mocker: MockFixture,
    refusal: Callable[[str], Exception],
    function: Callable[[], Any],
    *,
    with_sync: bool,
) -> None:
    """A refused claim never lets the next fire start before the body returns.

    A body in a thread cannot be stopped, so the claim and the active
    gauge stay held until it returns.
    """
    _overlap.update(running=0, peak=0, active_seen=0)
    _active["value"] = 0
    real_add = _emit_module.add_up_down

    def add_up_down(name: str, amount: int, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if name == "grelmicro.task.active":
            _active["value"] += amount
        real_add(name, amount, *args, **kwargs)

    mocker.patch.object(_emit_module, "add_up_down", side_effect=add_up_down)
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls: list[int] = []

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        calls.append(1)
        if len(calls) == FIRST_RENEWAL:
            msg = "shared"
            raise refusal(msg)
        return await real_acquire(**kwargs)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    gate = TaskLock(
        "overlap",
        backend=backend,
        lease_duration=timedelta(seconds=0.3),
        min_hold_duration=timedelta(seconds=0.15),
    )
    sync = (
        Lock("overlap-sync", backend=MemoryLockAdapter()) if with_sync else None
    )
    task = IntervalTask(
        interval=timedelta(seconds=0.15),
        function=function,
        gate=gate,
        sync=sync,
    )
    stop = asyncio.Event()

    run = asyncio.create_task(task(stop=stop))
    await asyncio.sleep(OVERLAP_BODY_SECONDS * 2)
    stop.set()
    await asyncio.wait_for(run, OVERLAP_BODY_SECONDS * 4)

    assert _overlap["peak"] == 1
    assert _overlap["running"] == 0
    assert _overlap["active_seen"] == 1
    assert _active["value"] == 0


def _spy_runs(mocker: MockFixture) -> list[str]:
    """Return the outcome of each `grelmicro.task.runs` point, as emitted."""
    outcomes: list[str] = []
    real_incr = _emit_module.incr

    def incr(name: str, attributes: dict[str, Any], **kwargs: Any) -> None:  # noqa: ANN401
        if name == "grelmicro.task.runs":
            outcomes.append(attributes["grelmicro.outcome"])
        real_incr(name, attributes, **kwargs)

    mocker.patch.object(_emit_module, "incr", side_effect=incr)
    return outcomes


class _RefusingAfterLosingClaim(LockPrimitive):
    """A `sync` lock that refuses after a peer took the claim's lease."""

    def __init__(self, claim: TaskLock, backend: MemoryLockAdapter) -> None:
        self._claim = claim
        self._backend = backend

    async def __aenter__(self) -> Self:
        token = self._claim._held_token
        assert token is not None
        await self._backend.release(name=self._claim._key, token=token)
        await self._backend.acquire(
            name=self._claim._key, token="peer", duration=timedelta(seconds=60)
        )
        msg = "busy"
        raise WouldBlockError(msg)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def locked(self) -> bool:
        return True

    async def owned(self) -> bool:
        return False


class _NeverAdmits(LockPrimitive):
    """A `sync` lock that never admits the body."""

    async def __aenter__(self) -> Self:
        await asyncio.Event().wait()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def locked(self) -> bool:
        return True

    async def owned(self) -> bool:
        return False


async def _nothing() -> None:
    """Return at once."""


async def test_a_missed_fire_whose_claim_is_lost_counts_once(
    mocker: MockFixture,
) -> None:
    """A fire the sync lock refused stays one missed fire when the claim is lost."""
    # Arrange
    outcomes = _spy_runs(mocker)
    async with MemoryLockAdapter() as backend:
        claim = TaskLock(
            backend=backend,
            lease_duration=timedelta(seconds=10),
            min_hold_duration=timedelta(seconds=5),
        )
        task = IntervalTask(
            interval=1,
            function=_nothing,
            gate=claim,
            sync=_RefusingAfterLosingClaim(claim, backend),
        )

        # Act
        await task._fire.guard(task._run_with_sync(task._sync_primitives))

    # Assert
    assert outcomes == [FireOutcome.MISSED]
    assert task.last_fire is not None
    assert task.last_fire.outcome is FireOutcome.MISSED


async def test_a_claim_revoked_while_waiting_for_sync_counts_once(
    mocker: MockFixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A claim refused for a shared Lease before the body is one coordination error."""
    # Arrange
    outcomes = _spy_runs(mocker)
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls = 0

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_acquire(**kwargs)
        msg = "shared"
        raise _shared_lease_error(msg)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    async with backend:
        claim = TaskLock(
            backend=backend,
            lease_duration=timedelta(seconds=0.3),
            min_hold_duration=timedelta(seconds=0.15),
        )
        task = IntervalTask(
            interval=timedelta(seconds=0.15),
            function=_nothing,
            gate=claim,
            sync=_NeverAdmits(),
        )

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            await asyncio.wait_for(
                task._fire.guard(task._run_with_sync(task._sync_primitives)), 5
            )

    # Assert
    assert outcomes == [FireOutcome.COORDINATION_ERROR]
    assert "before the body started" in caplog.text


async def _slow_async_body() -> None:
    """Run longer than the claim survives a refused renewal."""
    await asyncio.sleep(2)


def _slow_sync_body() -> None:
    """Run in a thread longer than the claim survives a refused renewal."""
    time.sleep(0.6)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_slow_async_body, id="async"),
        pytest.param(_slow_sync_body, id="sync"),
    ],
)
async def test_a_claim_revoked_while_the_body_runs_counts_once(
    mocker: MockFixture,
    caplog: pytest.LogCaptureFixture,
    body: Callable[[], object],
) -> None:
    """A body cancelled by a revoked claim is one error fire, counted and shown."""
    # Arrange
    outcomes = _spy_runs(mocker)
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls = 0

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_acquire(**kwargs)
        msg = "shared"
        raise _shared_lease_error(msg)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    async with backend:
        claim = TaskLock(
            backend=backend,
            lease_duration=timedelta(seconds=0.3),
            min_hold_duration=timedelta(seconds=0.15),
        )
        task = IntervalTask(
            interval=timedelta(seconds=0.15), function=body, gate=claim
        )

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            await asyncio.wait_for(
                task._fire.guard(task._run_with_sync(task._sync_primitives)), 5
            )

    # Assert
    assert outcomes == [FireOutcome.ERROR]
    assert "to another name while the body ran" in caplog.text
    assert task.last_fire is not None
    assert task.last_fire.outcome is FireOutcome.ERROR


class _ReleaseRaises(LockPrimitive):
    """A `sync` lock whose release raises `error`."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        raise self._error

    async def locked(self) -> bool:
        return True

    async def owned(self) -> bool:
        return True


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(LockReleaseError(name="sync"), id="release"),
        pytest.param(LockNotOwnedError(name="sync"), id="not-owned"),
        pytest.param(RuntimeError("closing"), id="other"),
    ],
)
async def test_a_shutdown_during_the_body_counts_no_run(
    mocker: MockFixture, error: Exception
) -> None:
    """A body stopped by a shutdown counts no run, even when a release raises."""
    # Arrange
    outcomes = _spy_runs(mocker)
    task = IntervalTask(
        interval=timedelta(seconds=10),
        function=_slow_async_body,
        sync=_ReleaseRaises(error),
    )
    running = asyncio.create_task(task())
    await asyncio.sleep(0.2)

    # Act
    running.cancel()
    with suppress(asyncio.CancelledError):
        await running

    # Assert
    assert outcomes == []
    assert task.last_fire is not None
    assert task.last_fire.outcome is FireOutcome.ERROR


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(LockReleaseError(name="sync"), id="release"),
        pytest.param(LockNotOwnedError(name="sync"), id="not-owned"),
        pytest.param(RuntimeError("closing"), id="other"),
    ],
)
@pytest.mark.parametrize("shutdown", [False, True], ids=["alone", "shutdown"])
async def test_a_revoked_claim_counts_once_when_a_release_raises(
    mocker: MockFixture, error: Exception, *, shutdown: bool
) -> None:
    """A release that raises does not hide the revoke, and a shutdown still counts none."""
    # Arrange
    outcomes = _spy_runs(mocker)
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls = 0

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_acquire(**kwargs)
        if shutdown:
            fire.cancel()
        msg = "shared"
        raise _shared_lease_error(msg)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    async with backend:
        task = IntervalTask(
            interval=timedelta(seconds=0.15),
            function=_slow_async_body,
            gate=TaskLock(
                backend=backend,
                lease_duration=timedelta(seconds=0.3),
                min_hold_duration=timedelta(seconds=0.15),
            ),
            sync=_ReleaseRaises(error),
        )

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fire = asyncio.create_task(
                task._fire.guard(task._run_with_sync(task._sync_primitives))
            )
            await asyncio.wait({fire}, timeout=5)

    # Assert
    assert fire.cancelled() is shutdown
    assert outcomes == ([] if shutdown else [FireOutcome.ERROR])
    assert task.last_fire is not None
    assert task.last_fire.outcome is FireOutcome.ERROR


_extending: dict[str, Any] = {}
"""The claim `_self_extending_body` extends, and whether that body ended."""


async def _self_extending_body() -> None:
    """Extend the claim, catch the refusal and carry on."""
    with pytest.raises(LockNotOwnedError):
        await _extending["claim"].extend()
    await asyncio.sleep(3)
    _extending["ended"] = True


@pytest.mark.parametrize(
    "refusal", [_shared_lease_warning, _shared_lease_error]
)
async def test_a_body_that_extends_a_refused_claim_itself_is_still_cancelled(
    mocker: MockFixture, refusal: Callable[[str], Exception]
) -> None:
    """A body told first that its claim is refused is cancelled all the same."""
    # Arrange
    outcomes = _spy_runs(mocker)
    backend = MemoryLockAdapter()
    real_acquire = backend.acquire
    calls = 0

    async def acquire(**kwargs: Any) -> int | None:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            return await real_acquire(**kwargs)
        msg = "shared"
        raise refusal(msg)

    mocker.patch.object(backend, "acquire", side_effect=acquire)
    async with backend:
        claim = TaskLock(
            backend=backend,
            lease_duration=timedelta(seconds=0.3),
            min_hold_duration=timedelta(seconds=0.15),
        )
        task = IntervalTask(
            interval=timedelta(seconds=0.15),
            function=_self_extending_body,
            gate=claim,
        )
        mocker.patch.dict(_extending, claim=claim, ended=False)

        # Act
        await asyncio.wait_for(
            task._fire.guard(task._run_with_sync(task._sync_primitives)), 10
        )

    # Assert
    assert not _extending["ended"]
    assert outcomes == [FireOutcome.ERROR]
