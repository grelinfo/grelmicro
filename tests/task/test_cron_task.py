"""Test Cron Task (durable design)."""

import asyncio
import functools
import threading
import time
from asyncio import sleep
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self
from zoneinfo import ZoneInfo

import pytest
from pytest_mock import MockFixture

from grelmicro import Grelmicro
from grelmicro.coordination import Coordination, CoordinationError
from grelmicro.coordination._protocol import LockBackend, LockPrimitive
from grelmicro.coordination.errors import LockNotOwnedError
from grelmicro.coordination.leaderelection import LeaderElection
from grelmicro.coordination.memory import (
    MemoryLeaderElectionAdapter,
    MemoryScheduleAdapter,
)
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.errors import (
    OutOfContextError,
    SettingsValidationError,
    _is_shared_lease,
    _shared_lease_error,
)
from grelmicro.resilience import Bulkhead
from grelmicro.task import FireInfo, FireOutcome
from grelmicro.task._cron import CronTask
from grelmicro.task._fire import FireRecorder, _in_joined_thread
from grelmicro.task.errors import CronError
from tests._future import DERIVED_NAME
from tests.task import samples
from tests.task._helpers import cancel_group, start_task
from tests.task.samples import (
    WouldBlockLock,
    always_fail,
    count_execution,
    notify,
    test1,
)


class OkLock(LockPrimitive):
    """Lock that enters and exits cleanly, recording its use."""

    def __init__(self) -> None:
        """Track how many times the lock body ran."""
        self.entered = 0

    async def __aenter__(self) -> Self:
        """Enter the synchronization primitive."""
        self.entered += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Exit the synchronization primitive."""


class LockLostLock(LockPrimitive):
    """Lock that raises `LockNotOwnedError` on enter."""

    async def __aenter__(self) -> Self:
        """Enter the synchronization primitive."""
        raise LockNotOwnedError(name="cron")

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Exit the synchronization primitive."""


async def sleep_forever() -> None:
    """Block forever on an unset event."""
    await asyncio.Event().wait()


pytestmark = [pytest.mark.timeout(10), pytest.mark.filterwarnings(DERIVED_NAME)]

# A cron expression that fires every minute, used so the task body runs
# quickly when its first sleep is patched to return immediately.
EVERY_MINUTE = "* * * * *"
SLEEP = 0.01

# True elapsed seconds across the America/New_York fall-back (25 hours),
# as opposed to the 24-hour wall-clock difference.
EXPECTED_DST_ELAPSED_SECONDS = 90000.0


def test_cron_task_init() -> None:
    """Test Cron Task Initialization."""
    # Act
    task = CronTask(expr=EVERY_MINUTE, function=test1)
    # Assert
    assert task.name == "tests.task.samples:test1"


@pytest.mark.parametrize("locked", [False, True])
def test_cron_task_joins_the_thread_of_a_cancelled_sync_body(
    *, locked: bool
) -> None:
    """A cron task with a `sync` lock waits for a cancelled body's thread."""
    task = CronTask(
        expr=EVERY_MINUTE,
        function=test1,
        sync=asyncio.Lock() if locked else None,  # ty: ignore[invalid-argument-type]
    )
    function = task._fire._function
    assert isinstance(function, functools.partial)
    assert (function.func is _in_joined_thread) is locked


def test_cron_task_init_with_name() -> None:
    """Test Cron Task Initialization with Name."""
    # Act
    task = CronTask(expr="0 2 * * *", function=test1, name="nightly")
    # Assert
    assert task.name == "nightly"


def test_cron_task_init_with_timezone() -> None:
    """Test Cron Task accepts a timezone."""
    # Act
    task = CronTask(
        expr="0 2 * * *",
        function=test1,
        timezone="Europe/Zurich",
        name="zurich",
    )
    # Assert
    assert task.name == "zurich"


def test_cron_task_init_invalid_expression() -> None:
    """Test Cron Task Initialization with invalid expression."""
    # Act / Assert
    with pytest.raises(CronError):
        CronTask(expr="not a cron", function=test1)


def test_cron_task_init_invalid_timezone() -> None:
    """Test Cron Task Initialization with invalid timezone."""
    # Act / Assert
    with pytest.raises(Exception):  # noqa: B017, PT011
        CronTask(expr=EVERY_MINUTE, function=test1, timezone="Mars/Phobos")


FROZEN_NOW = datetime(2026, 1, 5, 10, 0, 30, tzinfo=UTC)
"""A fixed tick instant, 30 seconds past the 10:00 fire."""

FROZEN_DUE = datetime(2026, 1, 5, 10, 0, tzinfo=UTC).timestamp()
"""The every-minute fire due at `FROZEN_NOW`."""


def _freeze_now(mocker: MockFixture) -> None:
    """Pin the cron wall clock to `FROZEN_NOW`, seen in the asked timezone."""
    mocker.patch("grelmicro.task._cron._now", side_effect=FROZEN_NOW.astimezone)


def _run_fast(mocker: MockFixture) -> None:
    """Patch the loop sleep so every iteration runs almost immediately.

    Keeps a tiny real sleep so the loop yields to the event loop and never
    starves the awaiting test coroutine. Also pins the cron wall clock to a
    fixed instant so the spinning loop never straddles a real minute boundary,
    which would otherwise add a second, legitimate fire and flake the count.
    """

    async def fast_sleep(seconds: float, stop: object) -> bool:
        del seconds, stop
        await asyncio.sleep(SLEEP)
        return False

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop",
        side_effect=fast_sleep,
    )
    frozen = datetime.now(UTC).replace(second=30, microsecond=0)
    mocker.patch(
        "grelmicro.task._cron._now",
        side_effect=frozen.astimezone,
    )


async def test_cron_delay_uses_true_elapsed_across_dst(
    mocker: MockFixture,
) -> None:
    """The loop sleeps the true elapsed seconds across a DST fall-back.

    On 2024-11-03 America/New_York repeats 01:00-02:00, so wall-clock
    subtraction of two same-zone aware datetimes underreports by an hour
    (86400 instead of 90000). The delay must use the real elapsed time so the
    body does not fire an hour early.
    """
    from zoneinfo import ZoneInfo  # noqa: PLC0415

    ny = ZoneInfo("America/New_York")
    # First 01:30 of the repeated hour (EDT, before the fall-back).
    pre_dst = datetime(2024, 11, 3, 1, 30, fold=0, tzinfo=ny)
    expected_delay = (
        datetime(2024, 11, 4, 1, 30, tzinfo=ny).timestamp()
        - pre_dst.timestamp()
    )

    captured: list[float] = []

    async def capture_sleep(seconds: float, stop: object) -> bool:
        del stop
        captured.append(seconds)
        return True  # break the loop after the first scheduled sleep

    def frozen_now(tz: object) -> datetime:
        return pre_dst.astimezone(tz)  # ty: ignore[invalid-argument-type]

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=capture_sleep
    )
    mocker.patch("grelmicro.task._cron._now", side_effect=frozen_now)

    task = CronTask(
        expr="30 1 * * *", function=test1, timezone="America/New_York"
    )

    # Act
    await task()

    # Assert: true elapsed across the fall-back is 25 hours, not 24.
    assert captured == [expected_delay]
    assert expected_delay == EXPECTED_DST_ELAPSED_SECONDS


_lagged_runs: list[datetime] = []
"""The wall-clock instants `_record_lagged_run` ran at."""


async def _record_lagged_run() -> None:
    """Record the cron wall clock, as the task sees it, when the body runs."""
    from grelmicro.task import _cron  # noqa: PLC0415

    _lagged_runs.append(_cron._now(UTC))


async def test_cron_waits_for_the_fire_when_the_wall_clock_lags(
    mocker: MockFixture,
) -> None:
    """A wake before the fire, the wall clock stepped back, runs the body once.

    Without a gate every tick runs the body, so a tick before the fire ran
    the fire before it a second time.
    """
    # Arrange
    wall = [datetime(2026, 1, 5, 10, 0, 59, 500000, tzinfo=UTC)]
    lag = [timedelta(milliseconds=300)]
    end = datetime(2026, 1, 5, 10, 1, 30, tzinfo=UTC)

    async def lagging_sleep(seconds: float, stop: object) -> bool:
        del stop
        await asyncio.sleep(0)
        wall[0] += timedelta(seconds=seconds) - lag[0]
        lag[0] = timedelta(0)
        return wall[0] >= end

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=lagging_sleep
    )

    def lagging_now(tz: object) -> datetime:
        return wall[0].astimezone(tz)  # ty: ignore[invalid-argument-type]

    mocker.patch("grelmicro.task._cron._now", side_effect=lagging_now)
    _lagged_runs.clear()
    task = CronTask(expr=EVERY_MINUTE, function=_record_lagged_run)

    # Act
    await task()

    # Assert: once, 300 ms early by the lagging clock, for the 10:01 fire.
    assert _lagged_runs == [datetime(2026, 1, 5, 10, 0, 59, 700000, tzinfo=UTC)]
    assert task.last_fire is not None


async def test_gated_cron_records_no_skip_when_the_wall_clock_lags(
    mocker: MockFixture,
) -> None:
    """A gated wake before the fire, the wall clock stepped back, runs it once.

    Read from that clock, the tick was for the fire before, which the task
    had claimed already, so it recorded a `skipped` fire that never was.
    """
    # Arrange
    wall = [datetime(2026, 1, 5, 10, 0, 59, 500000, tzinfo=UTC)]
    lag = [timedelta(milliseconds=300)]
    end = datetime(2026, 1, 5, 10, 1, 30, tzinfo=UTC)

    async def lagging_sleep(seconds: float, stop: object) -> bool:
        del stop
        await asyncio.sleep(0)
        wall[0] += timedelta(seconds=seconds) - lag[0]
        lag[0] = timedelta(0)
        return wall[0] >= end

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=lagging_sleep
    )

    def lagging_now(tz: object) -> datetime:
        return wall[0].astimezone(tz)  # ty: ignore[invalid-argument-type]

    mocker.patch("grelmicro.task._cron._now", side_effect=lagging_now)
    _lagged_runs.clear()
    task = CronTask(
        expr=EVERY_MINUTE,
        function=_record_lagged_run,
        gate="claim",
        backend=MemoryScheduleAdapter(),
    )
    unrun = mocker.spy(FireRecorder, "unrun")

    # Act
    await task()

    # Assert: once, at the 10:01 fire, and no fire recorded as skipped.
    assert _lagged_runs == [datetime(2026, 1, 5, 10, 1, tzinfo=UTC)]
    assert unrun.call_count == 0


async def test_cron_task_start(mocker: MockFixture) -> None:
    """Test Cron Task runs the body locally without a backend."""
    # Arrange
    task = CronTask(expr=EVERY_MINUTE, function=notify)
    _run_fast(mocker)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        cancel_group(tg)


async def test_cron_task_execution_error(
    caplog: pytest.LogCaptureFixture, mocker: MockFixture
) -> None:
    """Test Cron Task Execution Error is caught and logged."""
    # Arrange
    task = CronTask(expr=EVERY_MINUTE, function=always_fail)
    _run_fast(mocker)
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


async def test_cron_stop(
    caplog: pytest.LogCaptureFixture, mocker: MockFixture
) -> None:
    """Test Cron Task stop logs cleanly."""
    # Arrange
    caplog.set_level("INFO")

    class CustomBaseException(BaseException):
        pass

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop",
        side_effect=CustomBaseException,
    )
    task = CronTask(expr=EVERY_MINUTE, function=test1)

    async def cron_during_runtime_error() -> None:
        async with asyncio.TaskGroup() as tg:
            await start_task(tg, task)
            await sleep_forever()

    # Act
    with pytest.raises(BaseExceptionGroup):
        await cron_during_runtime_error()

    # Assert
    assert any(
        "Task stopped:" in record.message
        for record in caplog.records
        if record.levelname == "INFO"
    )


# --- Durable schedule backend ---


@pytest.fixture
async def schedule() -> MemoryScheduleAdapter:
    """Return an opened in-memory schedule backend."""
    backend = MemoryScheduleAdapter()
    await backend.__aenter__()
    return backend


def _previous_fire_epoch() -> float:
    """Return the epoch of the most recent whole-minute fire at or before now."""
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    return now.timestamp()


async def test_cron_task_runs_once_with_backend(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A normal fire runs exactly once with a schedule backend.

    The backend is pre-seeded with a baseline below the current fire so the
    current fire counts as a new fire to claim (not a first-sight baseline).
    """
    # Arrange
    name = "runs-once"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    _run_fast(mocker)
    # Act: loop fast over many ticks against a single due fire.
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 5)
        cancel_group(tg)
    # Assert: the due fire ran exactly once and the backend advanced.
    assert samples.execution_count == 1
    assert await schedule.last_fired(name) is not None


async def test_cron_task_second_worker_does_not_double_run(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """Two workers sharing a backend run the same fire only once."""
    # Arrange
    name = "no-double-run"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    worker_a = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    worker_b = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    _run_fast(mocker)
    # Act: both workers loop fast against the same shared fire.
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, worker_a)
        await start_task(tg, worker_b)
        await sleep(SLEEP * 5)
        cancel_group(tg)
    # Assert: only one worker claimed and ran the single due fire.
    assert samples.execution_count == 1


async def test_cron_task_replays_missed_fire(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A fire missed while down replays once on restart."""
    # Arrange: last_fired sits two minutes in the past, so the current fire
    # was missed and is due for replay.
    name = "missed-replay"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    _run_fast(mocker)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 5)
        cancel_group(tg)
    # Assert: the missed fire ran exactly once (coalesced, no backlog).
    assert samples.execution_count == 1


async def test_cron_task_misfire_grace_skips_when_too_late(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A missed fire past the grace budget is skipped, not replayed."""
    # Arrange: the due fire is ~minutes old, well past a 1-second grace.
    name = "grace-skip"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
        misfire_grace=1,
    )
    _run_fast(mocker)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 5)
        cancel_group(tg)
    # Assert: never ran, but the baseline advanced so it is not retried.
    assert samples.execution_count == 0
    assert await schedule.last_fired(name) == pytest.approx(
        _previous_fire_epoch(), abs=60
    )


async def test_cron_task_first_sight_establishes_baseline(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A brand-new schedule seeds the baseline without running."""
    # Arrange: no prior last_fired for this name.
    name = "first-sight"
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    _run_fast(mocker)
    # Act
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 5)
        cancel_group(tg)
    # Assert: the first tick only set the baseline, the body never ran.
    assert samples.execution_count == 0
    assert await schedule.last_fired(name) is not None


# --- Introspection ---


def test_cron_task_next_fire_time_none_before_start() -> None:
    """next_fire_time is None before the loop starts."""
    task = CronTask(expr=EVERY_MINUTE, function=test1)
    assert task.next_fire_time is None


def test_cron_task_last_fire_none_before_start() -> None:
    """last_fire is None before the first fire."""
    task = CronTask(expr=EVERY_MINUTE, function=test1)
    assert task.last_fire is None


async def test_cron_task_next_fire_time_set_after_loop_starts(
    mocker: MockFixture,
) -> None:
    """next_fire_time is populated once the loop begins sleeping."""
    task = CronTask(expr=EVERY_MINUTE, function=notify)
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        assert task.next_fire_time is not None
        assert isinstance(task.next_fire_time, datetime)
        cancel_group(tg)


async def test_cron_task_last_fire_success(mocker: MockFixture) -> None:
    """last_fire.outcome is 'success' after a successful run."""
    task = CronTask(expr=EVERY_MINUTE, function=notify)
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        assert task.last_fire is not None
        assert isinstance(task.last_fire, FireInfo)
        assert task.last_fire.outcome is FireOutcome.SUCCESS
        assert isinstance(task.last_fire.outcome, FireOutcome)
        assert task.last_fire.outcome == "success"
        assert task.last_fire.duration >= 0
        cancel_group(tg)


async def test_cron_task_last_fire_error(mocker: MockFixture) -> None:
    """last_fire.outcome is 'error' after a failed run."""
    task = CronTask(expr=EVERY_MINUTE, function=always_fail)
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 3)
        assert task.last_fire is not None
        assert task.last_fire.outcome is FireOutcome.ERROR
        assert task.last_fire.outcome == "error"
        cancel_group(tg)


async def test_cron_task_last_fire_skipped(mocker: MockFixture) -> None:
    """last_fire.outcome is 'skipped' when WouldBlockError is raised."""
    task = CronTask(expr=EVERY_MINUTE, function=notify, sync=WouldBlockLock())
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 3)
        assert task.last_fire is not None
        assert task.last_fire.outcome is FireOutcome.SKIPPED
        assert task.last_fire.outcome == "skipped"
        assert task.last_fire.duration == 0.0
        cancel_group(tg)


def test_fire_outcome_is_str_enum() -> None:
    """FireOutcome members are str-compatible with their literal values."""
    assert isinstance(FireOutcome.SUCCESS, str)
    assert FireOutcome.SUCCESS == "success"
    assert FireOutcome.ERROR == "error"
    assert FireOutcome.SKIPPED == "skipped"


# --- Synchronization and tick error handling ---


async def test_cron_task_runs_body_under_sync_lock(mocker: MockFixture) -> None:
    """A passing `sync` lock wraps the body and the body still runs."""
    lock = OkLock()
    task = CronTask(expr=EVERY_MINUTE, function=notify, sync=lock)
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        async with samples.condition:
            await samples.condition.wait()
        cancel_group(tg)
    assert lock.entered >= 1


_BLOCKING_STARTED = threading.Event()
_BLOCKING_RELEASE = threading.Event()


def _blocking_body() -> None:
    """Block the worker thread until the test releases it."""
    _BLOCKING_STARTED.set()
    _BLOCKING_RELEASE.wait(5)


async def test_cron_task_keeps_sync_lock_until_cancelled_thread_ends(
    mocker: MockFixture,
) -> None:
    """A cancelled sync body keeps its `sync` lock until its thread returns."""
    lock = asyncio.Lock()
    _BLOCKING_STARTED.clear()
    _BLOCKING_RELEASE.clear()
    task = CronTask(expr=EVERY_MINUTE, function=_blocking_body, sync=lock)  # ty: ignore[invalid-argument-type]
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task)
        await asyncio.to_thread(_BLOCKING_STARTED.wait, 5)
        handle.cancel()
        await asyncio.sleep(0.05)
        assert lock.locked()
        _BLOCKING_RELEASE.set()
    assert handle.cancelled()
    assert not lock.locked()


async def test_cron_task_lock_lost_is_logged(
    caplog: pytest.LogCaptureFixture, mocker: MockFixture
) -> None:
    """A lock lost before the body starts is caught and warned."""
    caplog.set_level("WARNING")
    task = CronTask(expr=EVERY_MINUTE, function=notify, sync=LockLostLock())
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 3)
        cancel_group(tg)
    assert any(
        "before the body started" in record.message
        for record in caplog.records
        if record.levelname == "WARNING"
    )


async def test_cron_task_tick_error_is_logged(
    schedule: MemoryScheduleAdapter,
    caplog: pytest.LogCaptureFixture,
    mocker: MockFixture,
) -> None:
    """A non-cron error raised inside a tick is caught and logged."""
    name = "tick-error"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate="claim",
    )
    mocker.patch.object(
        schedule, "claim", side_effect=RuntimeError("backend down")
    )
    _run_fast(mocker)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP * 3)
        cancel_group(tg)
    assert any(
        "Task synchronization error:" in record.message
        for record in caplog.records
        if record.levelname == "ERROR"
    )


async def test_cron_task_stop_event_breaks_loop(mocker: MockFixture) -> None:
    """`sleep_or_stop` returning True breaks the loop without another tick."""

    async def stop_now(seconds: float, stop: object) -> bool:
        del seconds, stop
        return True

    mocker.patch("grelmicro.task._cron.sleep_or_stop", side_effect=stop_now)
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)
    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        cancel_group(tg)

    assert samples.execution_count == 0


async def test_tick_guarded_propagates_cancellation(
    mocker: MockFixture,
) -> None:
    """A `CancelledError` raised inside a tick propagates out of the guard."""
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)
    mocker.patch.object(task, "_tick", side_effect=asyncio.CancelledError)

    with pytest.raises(asyncio.CancelledError):
        await task._tick_guarded(catchup=False)


async def test_tick_guarded_reraises_shadowed_cancellation(
    mocker: MockFixture,
) -> None:
    """A pending cancellation shadowed by a regular error is re-raised."""
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)

    async def cancel_then_fail(*, catchup: bool) -> None:
        # Request cancellation mid-tick, then raise a regular error that the
        # guard swallows. The pending cancellation must surface afterwards.
        del catchup
        current = asyncio.current_task()
        assert current is not None
        current.cancel()
        msg = "shadows the cancellation"
        raise RuntimeError(msg)

    mocker.patch.object(task, "_tick", side_effect=cancel_then_fail)

    runner = asyncio.create_task(task._tick_guarded(catchup=False))
    with pytest.raises(asyncio.CancelledError):
        await runner


async def test_cron_task_resolves_backend_from_active_app() -> None:
    """Without an explicit backend, the task resolves it from the app."""
    schedule = MemoryScheduleAdapter()
    micro = Grelmicro(uses=[Coordination(schedule=schedule)])
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)

    async with micro:
        assert task.backend is schedule


async def test_cron_task_backend_follows_a_bulkhead_scope() -> None:
    """A `Bulkhead` scope overrides the backend, as it does for a lock."""
    schedule = MemoryScheduleAdapter()
    dedicated = MemoryScheduleAdapter()
    micro = Grelmicro(uses=[Coordination(schedule=schedule)])
    bulkhead = Bulkhead("reports", uses=[Coordination(schedule=dedicated)])
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)

    async with micro:
        async with bulkhead:
            assert task.backend is dedicated
        assert task.backend is schedule


async def test_cron_task_backend_out_of_context_without_app() -> None:
    """With no app and no explicit backend, `OutOfContextError` is raised."""
    task = CronTask(expr=EVERY_MINUTE, function=count_execution, gate="claim")
    with pytest.raises(
        OutOfContextError, match=r"CronTask\(.*\) resolved no backend"
    ):
        _ = task.backend


async def test_cron_task_backend_out_of_context_without_coordination() -> None:
    """An app without a `Coordination` component raises `OutOfContextError`."""
    micro = Grelmicro()
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)

    async with micro:
        with pytest.raises(
            OutOfContextError, match=r"CronTask\(.*\) resolved no backend"
        ):
            _ = task.backend


# --- Gate ---


def _election() -> LeaderElection:
    """Return a leader election that is never started."""
    return LeaderElection("svc", backend=MemoryLeaderElectionAdapter())


def test_cron_task_gate_rejects_unknown_value() -> None:
    """A gate that is not None, "claim" or a `LeaderElection` is refused."""
    with pytest.raises(TypeError, match="gate must be"):
        CronTask(
            expr=EVERY_MINUTE,
            function=test1,
            gate="leader",  # ty: ignore[invalid-argument-type]
        )


def test_cron_task_gate_rejects_a_task_lock(backend: LockBackend) -> None:
    """A `TaskLock` gates an interval task, never a cron task."""
    with pytest.raises(TypeError, match="gate must be"):
        CronTask(
            expr=EVERY_MINUTE,
            function=test1,
            gate=TaskLock(backend=backend, lease_duration=60),  # ty: ignore[invalid-argument-type]
        )


def test_cron_task_backend_without_gate_rejected(
    schedule: MemoryScheduleAdapter,
) -> None:
    """A backend passed to an ungated task is refused, it would never be read."""
    with pytest.raises(ValueError, match="gate='claim'"):
        CronTask(expr=EVERY_MINUTE, function=test1, backend=schedule)


@pytest.mark.parametrize("as_guard", [False, True])
def test_cron_task_sync_rejects_leader_election(*, as_guard: bool) -> None:
    """A leader election passed as `sync` is refused in favour of `gate`."""
    election = _election()
    sync = election.guard() if as_guard else election
    with pytest.raises(TypeError, match="as gate="):
        CronTask(expr=EVERY_MINUTE, function=test1, sync=sync)


async def test_cron_task_ungated_ignores_registered_schedule() -> None:
    """Without a gate every worker runs the fire, even with a backend in scope."""
    schedule = MemoryScheduleAdapter()
    name = "ungated"
    workers = [
        CronTask(expr=EVERY_MINUTE, function=count_execution, name=name)
        for _ in range(2)
    ]
    async with Grelmicro(uses=[Coordination(schedule=schedule)]):
        for worker in workers:
            await worker._tick(catchup=False)
        assert await schedule.last_fired(name) is None
    assert samples.execution_count == len(workers)


async def test_cron_task_leader_gate_follower_skips_without_claiming(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A follower skips the fire and never touches the schedule backend."""
    election = _election()
    mocker.patch.object(election, "is_leader", return_value=False)
    claim = mocker.spy(schedule, "claim")
    _freeze_now(mocker)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        backend=schedule,
        gate=election,
    )

    await task._tick(catchup=True)
    assert task.last_fire is None
    await task._tick(catchup=False)

    assert samples.execution_count == 0
    claim.assert_not_called()
    assert task.last_fire is not None
    assert task.last_fire.outcome == FireOutcome.SKIPPED
    assert task.last_fire.started_at == FROZEN_NOW


async def test_cron_task_leader_gate_claims_each_fire(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """Two workers that both believe they lead still run a fire once."""
    name = "handover"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    election = _election()
    mocker.patch.object(election, "is_leader", return_value=True)
    workers = [
        CronTask(
            expr=EVERY_MINUTE,
            function=count_execution,
            name=name,
            backend=schedule,
            gate=election,
        )
        for _ in range(2)
    ]
    _run_fast(mocker)

    async with asyncio.TaskGroup() as tg:
        for worker in workers:
            await start_task(tg, worker)
        await sleep(SLEEP * 5)
        cancel_group(tg)

    assert samples.execution_count == 1


@pytest.mark.parametrize(
    ("gate", "label"),
    [(None, "none"), ("claim", "claim"), ("leader", "LeaderElection('svc')")],
)
async def test_cron_task_logs_gate_at_start(
    mocker: MockFixture,
    caplog: pytest.LogCaptureFixture,
    gate: str | None,
    label: str,
) -> None:
    """The start log names the resolved gate."""
    caplog.set_level("INFO")
    resolved = _election() if gate == "leader" else gate
    task = CronTask(
        expr=EVERY_MINUTE,
        function=test1,
        backend=MemoryScheduleAdapter() if resolved is not None else None,
        gate=resolved,  # ty: ignore[invalid-argument-type]
    )
    mocker.patch.object(task, "_tick_guarded")
    _run_fast(mocker)

    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        cancel_group(tg)

    assert any(f"gate: {label})" in r.message for r in caplog.records)


async def test_cron_task_leader_gate_replays_missed_fire_on_gaining_leadership(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A worker that becomes leader replays the fire missed while none led."""
    name = "gained"
    _freeze_now(mocker)
    await schedule.claim(name, FROZEN_DUE - 120)
    election = _election()
    elected = asyncio.Event()
    mocker.patch.object(election, "is_leader", side_effect=elected.is_set)
    mocker.patch.object(
        election, "_wait_for_leader", side_effect=lambda _since: elected.wait()
    )
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate=election,
    )

    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        ran_as_follower = samples.execution_count
        elected.set()
        await sleep(SLEEP * 5)
        cancel_group(tg)

    assert ran_as_follower == 0
    assert samples.execution_count == 1
    assert await schedule.last_fired(name) == FROZEN_DUE


async def test_cron_task_leader_gate_follower_ticks_when_the_fire_comes(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A follower still ticks at the fire instant, and reports the skip."""
    election = _election()
    mocker.patch.object(election, "is_leader", return_value=False)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        backend=schedule,
        gate=election,
    )

    async def fire_comes(*_: object) -> bool:
        await sleep(SLEEP)
        return False

    mocker.patch.object(task, "_wait_for_leadership", side_effect=fire_comes)

    async with asyncio.TaskGroup() as tg:
        await start_task(tg, task)
        await sleep(SLEEP)
        cancel_group(tg)

    assert samples.execution_count == 0
    assert task.last_fire is not None
    assert task.last_fire.outcome == FireOutcome.SKIPPED


async def test_cron_task_leader_gate_follower_stops_while_waiting(
    schedule: MemoryScheduleAdapter,
) -> None:
    """A follower waiting for leadership stops as soon as asked."""
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        backend=schedule,
        gate=_election(),
    )
    stop = asyncio.Event()

    async with asyncio.TaskGroup() as tg:
        handle = await start_task(tg, task, stop=stop)
        stop.set()

    assert handle.done()
    assert samples.execution_count == 0


@pytest.mark.parametrize(
    ("elected", "stopped", "expected"),
    [(True, False, True), (False, False, False), (False, True, False)],
)
async def test_cron_task_wait_for_leadership(
    mocker: MockFixture, *, elected: bool, stopped: bool, expected: bool
) -> None:
    """Waiting for leadership ends on leadership, on stop, or on the delay."""
    election = _election()
    mocker.patch.object(election, "is_leader", return_value=elected)
    stop = asyncio.Event()
    if stopped:
        stop.set()

    result = await CronTask._wait_for_leadership(election, SLEEP, stop)

    assert result is expected


async def test_cron_task_wait_for_leadership_outlasts_a_lost_win(
    mocker: MockFixture,
) -> None:
    """Leadership won then lost before the check keeps waiting for the fire."""
    election = _election()
    mocker.patch.object(election, "is_leader", return_value=False)
    calls = 0

    async def won_then_lost(_since: int) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            await asyncio.Event().wait()

    mocker.patch.object(election, "_wait_for_leader", side_effect=won_then_lost)
    delay = SLEEP * 5
    started = time.monotonic()

    result = await CronTask._wait_for_leadership(election, delay, None)

    assert result is False
    assert time.monotonic() - started >= delay * 0.9


async def test_cron_task_leader_won_after_the_fire_replays_it(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """Leadership won just after a fire replays it before sleeping on."""
    name = "late-win"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    election = _election()
    elected = asyncio.Event()
    mocker.patch.object(election, "is_leader", side_effect=elected.is_set)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate=election,
    )

    async def fire_comes(*_: object) -> bool:
        await sleep(SLEEP)
        return False

    tick = task._tick_guarded

    async def win_after_the_fire(*, catchup: bool) -> None:
        await tick(catchup=catchup)
        if not catchup:
            elected.set()

    mocker.patch.object(task, "_wait_for_leadership", side_effect=fire_comes)
    mocker.patch.object(task, "_tick_guarded", side_effect=win_after_the_fire)
    mocker.patch("grelmicro.task._cron.sleep_or_stop", return_value=True)

    await task()

    assert samples.execution_count == 1


async def test_cron_task_leader_that_flaps_at_the_fire_replays_it(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A leader that loses leadership at a fire and wins it back replays it."""
    name = "flap"
    await schedule.claim(name, _previous_fire_epoch() - 120)
    election = _election()
    elected = asyncio.Event()
    elected.set()
    mocker.patch.object(election, "is_leader", side_effect=elected.is_set)
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name=name,
        backend=schedule,
        gate=election,
    )
    tick = task._tick_guarded
    ticks = 0

    async def lose_at_the_fire(*_: object) -> bool:
        if elected.is_set() and ticks == 1:
            elected.clear()
            return False
        return True

    async def win_back_after_it(*, catchup: bool) -> None:
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            return
        await tick(catchup=catchup)
        if not catchup:
            elected.set()

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=lose_at_the_fire
    )
    mocker.patch.object(task, "_tick_guarded", side_effect=win_back_after_it)

    await task()

    assert samples.execution_count == 1


# --- One tick at a fixed instant ---


def _claim_task(schedule: MemoryScheduleAdapter, **kwargs: object) -> CronTask:
    """Return an every-minute task claiming its fires on `schedule`."""
    return CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name="tick",
        backend=schedule,
        gate="claim",
        **kwargs,  # ty: ignore[invalid-argument-type]
    )


async def test_cron_task_handled_fire_is_reported_only_when_scheduled(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A fire already claimed is a silent catch-up, and a skip when scheduled."""
    # Arrange
    _freeze_now(mocker)
    await schedule.claim("tick", FROZEN_DUE)
    claim = mocker.spy(schedule, "claim")
    task = _claim_task(schedule)

    # Act
    await task._tick(catchup=True)
    after_catchup = task.last_fire
    await task._tick(catchup=False)

    # Assert
    assert after_catchup is None
    claim.assert_not_called()
    assert task.last_fire == FireInfo(
        started_at=FROZEN_NOW, outcome=FireOutcome.SKIPPED, duration=0.0
    )


async def test_cron_task_won_claim_advances_the_baseline(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A won claim runs the body once and stores the fire it ran."""
    # Arrange
    _freeze_now(mocker)
    await schedule.claim("tick", FROZEN_DUE - 120)
    task = _claim_task(schedule)

    # Act
    await task._tick(catchup=False)

    # Assert
    assert samples.execution_count == 1
    assert await schedule.last_fired("tick") == FROZEN_DUE


@pytest.mark.parametrize("misfire_grace", [None, 1])
async def test_cron_task_lost_claim_is_a_skip_at_the_tick(
    schedule: MemoryScheduleAdapter,
    mocker: MockFixture,
    misfire_grace: int | None,
) -> None:
    """A claim a peer won is a skip, whether the fire was on time or late."""
    # Arrange
    _freeze_now(mocker)
    await schedule.claim("tick", FROZEN_DUE - 120)
    mocker.patch.object(schedule, "claim", return_value=False)
    task = _claim_task(schedule, misfire_grace=misfire_grace)

    # Act
    await task._tick(catchup=False)

    # Assert
    assert samples.execution_count == 0
    assert task.last_fire == FireInfo(
        started_at=FROZEN_NOW, outcome=FireOutcome.SKIPPED, duration=0.0
    )


async def test_cron_task_claimed_fire_not_admitted_is_missed_at_the_tick(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A claimed fire the `sync` lock refuses is a miss stamped at the tick."""
    # Arrange
    later = FROZEN_NOW.replace(second=45)
    clock = iter([FROZEN_NOW, later])
    mocker.patch(
        "grelmicro.task._cron._now",
        side_effect=lambda tz: next(clock).astimezone(tz),
    )
    await schedule.claim("tick", FROZEN_DUE - 120)
    task = _claim_task(schedule, sync=WouldBlockLock())

    # Act
    await task._tick(catchup=False)

    # Assert
    assert task.last_fire is not None
    assert task.last_fire.outcome is FireOutcome.MISSED
    assert task.last_fire.started_at == FROZEN_NOW


async def test_cron_task_fires_in_its_own_timezone(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """The due fire and the run start are read in the task's timezone."""
    # Arrange
    _freeze_now(mocker)
    kiritimati = ZoneInfo("Pacific/Kiritimati")
    gated = CronTask(
        expr="0 9 * * *",
        function=count_execution,
        name="kiritimati",
        backend=schedule,
        gate="claim",
        timezone="Pacific/Kiritimati",
    )
    ungated = CronTask(
        expr=EVERY_MINUTE, function=count_execution, timezone="Europe/Zurich"
    )

    # Act
    await gated._tick(catchup=False)
    await ungated._tick(catchup=False)

    # Assert
    # 10:00:30 UTC is already 00:00:30 the next day in Kiritimati.
    nine = datetime(2026, 1, 5, 9, 0, tzinfo=kiritimati)
    assert await schedule.last_fired("kiritimati") == nine.timestamp()
    assert ungated.last_fire is not None
    assert ungated.last_fire.started_at.tzinfo == ZoneInfo("Europe/Zurich")
    assert ungated.last_fire.started_at == FROZEN_NOW


# --- The loop ---


async def test_cron_task_fire_less_than_a_second_away_still_runs(
    mocker: MockFixture,
) -> None:
    """A loop that wakes just before a fire sleeps to it and runs the body."""
    # Arrange
    mocker.patch(
        "grelmicro.task._cron._now",
        side_effect=FROZEN_NOW.replace(
            second=59, microsecond=500_000
        ).astimezone,
    )
    delays: list[float] = []

    async def wake_then_stop(seconds: float, stop: object) -> bool:
        del stop
        delays.append(seconds)
        return len(delays) > 1

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=wake_then_stop
    )
    task = CronTask(expr=EVERY_MINUTE, function=count_execution)

    # Act
    await task()

    # Assert
    assert delays[0] == pytest.approx(0.5)
    assert samples.execution_count == 1


@pytest.mark.parametrize("through_the_wait", [True, False])
async def test_cron_task_leader_regained_replays_quietly_and_keeps_going(
    schedule: MemoryScheduleAdapter,
    mocker: MockFixture,
    *,
    through_the_wait: bool,
) -> None:
    """A worker leading again replays as a catch-up, then waits for the next fire.

    Leadership comes back either while waiting for the fire, or between the
    startup tick and the loop.
    """
    # Arrange
    _freeze_now(mocker)
    await schedule.claim("tick", FROZEN_DUE)
    election = _election()
    elected = asyncio.Event()
    asked = 0

    def is_leader() -> bool:
        nonlocal asked
        asked += 1
        if not through_the_wait and asked > 1:
            elected.set()
        return elected.is_set()

    async def win_while_waiting(*_: object) -> bool:
        elected.set()
        return True

    mocker.patch.object(election, "is_leader", side_effect=is_leader)
    mocker.patch(
        "grelmicro.task._cron.CronTask._wait_for_leadership",
        side_effect=win_while_waiting,
    )
    sleep_or_stop = mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", return_value=True
    )
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        name="tick",
        backend=schedule,
        gate=election,
    )

    # Act
    await task()

    # Assert
    assert task.last_fire is None
    sleep_or_stop.assert_awaited_once()


async def test_cron_task_stopped_takes_a_default_timezone_again(
    mocker: MockFixture,
) -> None:
    """A stopped task accepts a new default timezone and fires in it."""
    # Arrange
    _freeze_now(mocker)
    mocker.patch("grelmicro.task._cron.sleep_or_stop", return_value=True)
    task = CronTask(expr=EVERY_MINUTE, function=test1)
    await task()

    # Act
    task._set_default_timezone("Europe/Zurich")
    await task()

    # Assert
    assert task.timezone == "Europe/Zurich"
    assert task.next_fire_time is not None
    assert task.next_fire_time.tzinfo == ZoneInfo("Europe/Zurich")


def _crashing_election(error: Exception) -> LeaderElection:
    """Return an election whose loop ends on `error` at its first attempt."""
    election = _election()

    async def crash_now(**_kwargs: object) -> None:
        raise error

    election._update_state = crash_now  # type: ignore[method-assign]
    return election


async def test_cron_task_wait_for_leadership_raises_a_shared_lease(
    mocker: MockFixture,
) -> None:
    """An election that ends on a shared Lease ends the wait once."""
    # Arrange
    refusal = _shared_lease_error("shared")
    election = _crashing_election(refusal)
    waits = mocker.spy(election, "_wait_for_leader")
    waiting = asyncio.create_task(
        CronTask._wait_for_leadership(election, SLEEP * 50, None)
    )
    await asyncio.sleep(SLEEP)

    # Act
    with pytest.raises(SettingsValidationError):
        await election()

    # Assert
    async with asyncio.timeout(1):
        with pytest.raises(CoordinationError) as raised:
            await waiting
    assert raised.value.__cause__ is refusal
    assert waits.call_count == 1


async def test_gated_cron_task_ends_once_on_a_shared_lease(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A cron gated on an election ended by a shared Lease fails once."""
    # Arrange
    election = _crashing_election(_shared_lease_error("shared"))
    waits = mocker.spy(election, "_wait_for_leader")
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        backend=schedule,
        gate=election,
    )
    running = asyncio.create_task(task())
    await asyncio.sleep(0.05)

    # Act
    with pytest.raises(SettingsValidationError):
        await election()

    # Assert
    async with asyncio.timeout(1):
        with pytest.raises(CoordinationError):
            await running
    assert waits.call_count == 1
    assert samples.execution_count == 0

    # A restarted cron task starts clean, so it waits on as a follower.
    mocker.patch.object(election, "is_leader", return_value=False)
    stop = asyncio.Event()
    restarted = asyncio.create_task(task(stop=stop))
    await asyncio.sleep(0.05)
    assert not restarted.done()
    stop.set()
    async with asyncio.timeout(1):
        await restarted


async def test_cron_task_keeps_waiting_through_an_ordinary_crash(
    mocker: MockFixture,
) -> None:
    """An ordinary crash keeps the cron waiting for leadership, as in 0.45."""
    # Arrange
    election = _crashing_election(RuntimeError("election crashed"))
    mocker.patch.object(election, "is_leader", return_value=False)
    waiting = asyncio.create_task(
        CronTask._wait_for_leadership(election, SLEEP * 20, None)
    )
    await asyncio.sleep(SLEEP)

    # Act
    with pytest.raises(RuntimeError):
        await election()

    # Assert
    async with asyncio.timeout(1):
        assert await waiting is False


async def test_cron_task_waits_on_after_an_earlier_crash(
    mocker: MockFixture,
) -> None:
    """A failure from an earlier run never ends a later wait."""
    # Arrange
    election = _crashing_election(_shared_lease_error("shared"))
    with pytest.raises(SettingsValidationError):
        await election()
    mocker.patch.object(election, "is_leader", return_value=False)

    # Act
    result = await CronTask._wait_for_leadership(election, SLEEP, None)

    # Assert
    assert result is False


async def test_gated_cron_task_sleeping_as_leader_ends_on_a_shared_lease(
    schedule: MemoryScheduleAdapter, mocker: MockFixture
) -> None:
    """A cron that sleeps as leader through a shared-Lease failure ends on it."""
    # Arrange
    backend = MemoryLeaderElectionAdapter()
    election = LeaderElection(
        "svc", backend=backend, retry_interval=0.05, backend_timeout=1
    )
    fire = asyncio.Event()
    sleeping = asyncio.Event()

    async def sleep_to_the_fire(seconds: float, stop: object) -> bool:
        del seconds, stop
        sleeping.set()
        await fire.wait()
        return False

    mocker.patch(
        "grelmicro.task._cron.sleep_or_stop", side_effect=sleep_to_the_fire
    )
    task = CronTask(
        expr=EVERY_MINUTE,
        function=count_execution,
        backend=schedule,
        gate=election,
    )
    electing = asyncio.create_task(election())
    async with asyncio.timeout(1):
        await election.wait_for_leader()
    running = asyncio.create_task(task())
    async with asyncio.timeout(1):
        await sleeping.wait()

    # Act
    mocker.patch.object(
        backend, "acquire_or_renew", side_effect=_shared_lease_error("shared")
    )
    with pytest.raises(SettingsValidationError):
        async with asyncio.timeout(1):
            await electing
    fire.set()

    # Assert
    async with asyncio.timeout(1):
        with pytest.raises(CoordinationError) as raised:
            await running
    assert _is_shared_lease(raised.value.__cause__)


async def test_cron_task_wait_hands_the_watched_run_to_the_election(
    mocker: MockFixture,
) -> None:
    """The wait checks the watched run itself, so no failure slips between."""
    # Arrange
    election = _crashing_election(_shared_lease_error("shared"))
    with pytest.raises(SettingsValidationError):
        await election()
    waits = mocker.spy(election, "_wait_for_leader")

    # Act
    with pytest.raises(CoordinationError):
        async with asyncio.timeout(1):
            await CronTask._wait_for_leadership(election, SLEEP * 20, None, 1)

    # Assert
    waits.assert_called_once_with(1)
