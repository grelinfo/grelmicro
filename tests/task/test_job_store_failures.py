"""Test how jobs ride out a store that fails or answers late."""

import asyncio
import json
import logging
import secrets
import threading
import time
from collections import Counter
from collections.abc import Coroutine
from datetime import timedelta
from typing import Any

import pytest

from grelmicro.clock import VirtualClock
from grelmicro.task import Job, JobInfo, JobStatus, Progress, Tasks
from grelmicro.task._job import _info
from grelmicro.task._job_loop import LEASE
from grelmicro.task._protocol import JOB_LOST, JOB_TIMED_OUT, Settled
from grelmicro.task.errors import JobRefusedError
from grelmicro.task.memory import MemoryJobAdapter
from tests.task._job_shared import share, shared

pytestmark = [pytest.mark.timeout(10)]

_PAST_THE_LEASE = 31
"""Seconds past the 30 second lease."""

_LEASE_SECONDS = int(LEASE.total_seconds())
"""Seconds of the lease."""

_FEW_BEATS = 3
"""Seconds for a few beats."""

_END_WRITES = 2
"""End writes of a job: one from its run, one more at stop."""


class _FlakyStore(MemoryJobAdapter):
    """A store whose calls fail, or wait, when a test says so."""

    def __init__(self) -> None:
        super().__init__()
        self.failing: set[str] = set()
        """Calls that fail until removed."""
        self.fail_next: Counter[str] = Counter()
        """Calls that fail that many more times."""
        self.gates: dict[str, asyncio.Event] = {}
        """Calls that wait for their event before they run."""
        self.answered: Counter[str] = Counter()
        """Calls the store answered."""

    async def _call(self, call: str, **kwargs: Any) -> Any:  # noqa: ANN401
        gate = self.gates.get(call)
        if gate is not None:
            await gate.wait()
        if call in self.failing or self.fail_next[call] > 0:
            self.fail_next[call] -= 1
            msg = "store down"
            raise ConnectionError(msg)
        answer = await getattr(super(), call)(**kwargs)
        self.answered[call] += 1
        return answer

    async def submit(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self._call("submit", **kwargs)

    async def claim(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self._call("claim", **kwargs)

    async def beat(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self._call("beat", **kwargs)

    async def settle(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self._call("settle", **kwargs)

    async def reap(self, **kwargs: Any) -> Any:  # noqa: ANN401
        return await self._call("reap", **kwargs)


async def _waits(progress: Progress, gate: str) -> int:
    """Report 3 items, then return 42 once the shared `gate` is set."""
    progress.advance(3)
    await shared(gate).wait()
    return 42


async def _records_cancel(_progress: Progress, gate: str, seen: str) -> None:
    """Wait for `gate`, and note in `seen` when the wait is cancelled."""
    try:
        await shared(gate).wait()
    except asyncio.CancelledError:
        shared(seen).append("cancelled")
        raise


async def _notes_stopping(progress: Progress, seen: str) -> None:
    """Note in `seen` whether the job was asked to stop."""
    shared(seen).append(progress.stopping)


async def _settled() -> None:
    """Let every ready task run."""
    for _ in range(10):
        await asyncio.sleep(0)


async def _advance(clock: VirtualClock, seconds: int) -> None:
    """Move time forward second by second, so each beat runs."""
    for _ in range(seconds):
        await clock.advance(1)
        await _settled()


def _job(tasks: Tasks, store: MemoryJobAdapter, **options: Any) -> Job[...]:  # noqa: ANN401
    """Return a job of `tasks` on `store`."""
    return tasks.job(name="import", backend=store, **options)(_waits)


async def _read(store: MemoryJobAdapter, job_id: str) -> JobInfo:
    """Return the job as the store has it."""
    record = await MemoryJobAdapter.get(
        store, name="import", job_id=job_id, owner=None
    )
    assert record is not None
    return _info(record)


async def test_job_beats_again_once_the_store_answers() -> None:
    """A beat that fails is tried again at the next beat."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(share(gate))
            store.failing.add("beat")

            # Act
            await _advance(clock, 3)
            store.failing.clear()
            store.answered.clear()
            await _advance(clock, _FEW_BEATS)
            beats = store.answered["beat"]
            gate.set()
            await _settled()

        # Assert
        assert beats == _FEW_BEATS
        info = await _read(store, submitted.id)
        assert (info.status, info.result) == (JobStatus.SUCCEEDED, 42)


async def test_job_store_out_past_the_lease_stops_the_body() -> None:
    """A replica that cannot beat for a whole lease stops its bodies."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_records_cancel)
    seen: list[str] = []

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(
                share(asyncio.Event()), share(seen)
            )
            store.failing.add("beat")

            # Act
            await _advance(clock, _PAST_THE_LEASE)

        # Assert
        assert seen == ["cancelled"]
        info = await _read(store, submitted.id)
        assert (info.status, info.error) == (JobStatus.FAILED, "Job lost")


async def test_job_sweep_error_leaves_the_loop_beating(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sweep that fails logs a warning, and the beats go on."""
    # Arrange
    caplog.set_level(logging.WARNING, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    store.failing.add("reap")

    async with clock, tasks:
        await job.without_owner().submit(share(gate))

        # Act
        await _advance(clock, 10)
        store.answered.clear()
        await _advance(clock, _FEW_BEATS)
        beats = store.answered["beat"]
        gate.set()

    # Assert
    assert beats == _FEW_BEATS
    assert "Job store sweep failed" in caplog.text


async def test_job_claim_error_gives_the_slots_back() -> None:
    """A claim that fails frees its slots, and a later claim runs the job."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store, max_concurrent=1)
    first, second = asyncio.Event(), asyncio.Event()
    second.set()

    async with clock:
        async with tasks:
            await job.without_owner().submit(share(first))
            queued = await job.without_owner().submit(share(second))
            store.failing.add("claim")

            # Act
            first.set()
            await _advance(clock, 2)
            store.failing.clear()
            await _advance(clock, 2)

        # Assert
        info = await _read(store, queued.id)
        assert (info.status, info.result) == (JobStatus.SUCCEEDED, 42)


async def test_job_settle_error_is_tried_again_and_keeps_the_result() -> None:
    """A job whose end the store missed ends as it ran, once the store answers."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    store.fail_next["settle"] = 2

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(share(gate))

            # Act
            gate.set()
            await _advance(clock, 3)

        # Assert
        info = await _read(store, submitted.id)
        assert (info.status, info.result, info.done) == (
            JobStatus.SUCCEEDED,
            42,
            3,
        )


async def test_job_settle_error_past_the_lease_loses_only_that_job(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A job the store never takes the end of is lost, and the replica goes on."""
    # Arrange
    caplog.set_level(logging.WARNING, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    gate.set()

    async with clock:
        async with tasks:
            store.failing.add("settle")
            lost = await job.without_owner().submit(share(gate))

            # Act
            await _advance(clock, _PAST_THE_LEASE)
            store.failing.clear()
            await _advance(clock, _PAST_THE_LEASE)
            later = await job.without_owner().submit(share(gate))
            await _settled()

        # Assert
        assert "Job could not be ended in its store: import" in caplog.text
        info = await _read(store, lost.id)
        assert (info.status, info.error) == (JobStatus.FAILED, "Job lost")
        info = await _read(store, later.id)
        assert info.status is JobStatus.SUCCEEDED


async def test_job_counts_reach_the_store_after_a_failed_beat() -> None:
    """Counts a failed beat did not write go with the next one."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(share(gate))
            await _settled()
            store.fail_next["beat"] = 1

            # Act
            await _advance(clock, 2)
            info = await _read(store, submitted.id)
            gate.set()

        # Assert
        assert (info.status, info.done) == (JobStatus.RUNNING, 3)


async def test_job_submit_in_flight_at_stop_runs_its_body() -> None:
    """A submit the store answers after stop still runs the job it started."""
    # Arrange
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", max_concurrent=2, backend=store)(
        _notes_stopping
    )
    seen: list[bool] = []
    answer = store.gates["submit"] = asyncio.Event()

    async def _answer_later() -> None:
        await _settled()
        answer.set()

    # Act
    async with tasks:
        submitting = [
            asyncio.create_task(job.without_owner().submit(share(seen)))
            for _ in range(2)
        ]
        await _settled()
        answering = asyncio.create_task(_answer_later())
    submitted = [await submit for submit in submitting]
    await answering

    # Assert
    assert [info.status for info in submitted] == [JobStatus.RUNNING] * 2
    assert seen == [True, True]
    for info in submitted:
        ended = await _read(store, info.id)
        assert ended.status is JobStatus.SUCCEEDED


async def test_job_task_cancelled_before_its_first_step_ends_cancelled() -> (
    None
):
    """A job task cancelled before it ran ends `cancelled`, not `running`."""
    # Arrange
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)

    async with tasks:
        submitted = await job.without_owner().submit(share(asyncio.Event()))

        # Act
        task = job._runs[submitted.id].task
        assert task is not None
        task.cancel()

    # Assert
    info = await _read(store, submitted.id)
    assert info.status is JobStatus.CANCELLED


async def test_job_submit_waits_for_a_claim_in_flight_instead_of_refusing() -> (
    None
):
    """An idle replica runs a submit at once, even while a claim is out."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store, max_queued=0)
    gate = asyncio.Event()
    gate.set()
    claim = store.gates["claim"] = asyncio.Event()

    async with clock, tasks:
        await _advance(clock, 1)
        submitting = asyncio.create_task(
            job.without_owner().submit(share(gate))
        )
        await _settled()

        # Act
        claim.set()
        submitted = await submitting
        await _settled()

    # Assert
    assert submitted.status is JobStatus.RUNNING


async def test_job_submit_answered_after_a_forced_stop_is_refused() -> None:
    """A forced stop does not wait for the store, and the late submit is refused."""
    # Arrange
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = _job(tasks, store)
    answer = store.gates["submit"] = asyncio.Event()

    async with tasks:
        submitting = asyncio.create_task(
            job.without_owner().submit(share(asyncio.Event()))
        )
        await _settled()

    # Act
    answer.set()

    # Assert
    with pytest.raises(JobRefusedError, match="shutting down"):
        await submitting
    assert (job._runs, job._running) == ({}, 0)


async def test_job_claim_in_flight_at_a_forced_stop_gives_its_slots_back() -> (
    None
):
    """A claim cut by a forced stop leaves no slot reserved."""
    # Arrange
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = _job(tasks, store, max_concurrent=3)
    store.gates["claim"] = asyncio.Event()

    # Act
    async with tasks:
        while not job._reserved:  # noqa: ASYNC110
            await asyncio.sleep(0.01)

    # Assert
    assert (job._running, job._reserved) == (0, 0)


async def test_job_beat_answered_after_the_job_ended_changes_nothing() -> None:
    """A beat that comes back after its job ended leaves that end as it is."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    beat = store.gates["beat"] = asyncio.Event()

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(share(gate))
            await _advance(clock, 1)
            gate.set()
            await _settled()

            # Act
            beat.set()
            await _settled()

        # Assert
        info = await _read(store, submitted.id)
    assert (info.status, info.result) == (JobStatus.SUCCEEDED, 42)


async def test_job_end_cut_by_a_forced_stop_is_written_once_more() -> None:
    """A forced stop during the end write tries it once more, as it ended."""
    # Arrange
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = _job(tasks, store)
    gate = asyncio.Event()
    gate.set()
    store.fail_next["settle"] = 1

    # Act
    async with tasks:
        submitted = await job.without_owner().submit(share(gate))
        await _settled()

    # Assert
    info = await _read(store, submitted.id)
    assert (info.status, info.result) == (JobStatus.SUCCEEDED, 42)
    assert not job._runs


class _StoreCrash(BaseException):
    """A crash that is not an error, such as an interrupt."""


class _CrashingStore(MemoryJobAdapter):
    """A store whose end write crashes."""

    def __init__(self) -> None:
        super().__init__()
        self.settles = 0

    async def settle(self, **_kwargs: Any) -> Settled:  # noqa: ANN401
        self.settles += 1
        raise _StoreCrash


async def test_job_store_crash_at_the_end_stops_the_replica() -> None:
    """A crash out of the end write propagates, as one from the body does."""
    # Arrange
    tasks = Tasks()
    store = _CrashingStore()
    job = _job(tasks, store)
    gate = asyncio.Event()
    gate.set()

    # Act
    with pytest.RaisesGroup(_StoreCrash, flatten_subgroups=True):
        async with tasks:
            await job.without_owner().submit(share(gate))
            await asyncio.Event().wait()

    # Assert
    assert store.settles == _END_WRITES


async def test_job_cancel_while_the_end_is_retried_keeps_the_end() -> None:
    """A cancel that comes after the body returned does not cut its end."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    gate.set()
    store.fail_next["settle"] = 2

    async with clock, tasks:
        submitted = await job.without_owner().submit(share(gate))
        await _settled()

        # Act
        await job.without_owner().cancel(submitted.id)
        await _advance(clock, 3)
        info = await _read(store, submitted.id)

    # Assert
    assert (info.status, info.result) == (JobStatus.SUCCEEDED, 42)


async def test_job_full_replica_queues_a_submit_after_an_empty_claim() -> None:
    """A claim that found nothing leaves no slot reserved."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store, max_concurrent=1)
    gate = asyncio.Event()

    async with clock, tasks:
        await _advance(clock, 1)
        await job.without_owner().submit(share(gate))

        # Act
        queued = await job.without_owner().submit(share(gate))
        gate.set()

    # Assert
    assert queued.status is JobStatus.QUEUED


async def _queue_as_another_replica(store: MemoryJobAdapter) -> str:
    """Store a queued job that returns at once, as another replica does."""
    gate = asyncio.Event()
    gate.set()
    submitted = await MemoryJobAdapter.submit(
        store,
        name="import",
        job_id=secrets.token_urlsafe(8),
        owner=None,
        payload=json.dumps({"gate": share(gate), "seen": share([])}),
        context={},
        max_queued=None,
        max_wait=None,
        max_run=None,
        keep=timedelta(hours=1),
        max_kept_succeeded=None,
        max_kept_failed=None,
        start_as=None,
        lease=LEASE,
    )
    assert submitted.record is not None
    return submitted.record.id


async def test_job_beat_the_store_never_answers_stops_the_body_at_the_lease(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A beat the store never answers counts as missed, as an outage does."""
    # Arrange
    caplog.set_level(logging.WARNING, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_records_cancel)
    seen: list[str] = []

    async with clock:
        async with tasks:
            await job.without_owner().submit(
                share(asyncio.Event()), share(seen)
            )
            store.gates["beat"] = asyncio.Event()

            # Act
            await _advance(clock, _LEASE_SECONDS - 1)
            before = list(seen)
            await _advance(clock, 1)
            at_the_lease = list(seen)
            del store.gates["beat"]
            later = await _queue_as_another_replica(store)
            await _advance(clock, _FEW_BEATS)

        # Assert
        assert (before, at_the_lease) == ([], ["cancelled"])
        assert "Job store unreachable for a whole lease" in caplog.text
        info = await _read(store, later)
        assert info.status is JobStatus.SUCCEEDED


def _fail_next_start(job: Job[...]) -> None:
    """Make the next start of a body of `job` raise."""
    group = job._group
    assert group is not None

    def _fails_once(body: Coroutine[Any, Any, None], **_: Any) -> None:  # noqa: ANN401
        del group.create_task
        body.close()
        msg = "cannot start"
        raise RuntimeError(msg)

    group.create_task = _fails_once  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]


async def test_job_that_cannot_start_fails_and_the_loop_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A claimed job that cannot start ends failed, and later jobs still run."""
    # Arrange
    caplog.set_level(logging.ERROR, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store, max_concurrent=1)(
        _records_cancel
    )

    async with clock:
        async with tasks:
            _fail_next_start(job)
            failed = await _queue_as_another_replica(store)

            # Act
            await _advance(clock, 1)
            later = await _queue_as_another_replica(store)
            await _advance(clock, _FEW_BEATS)

        # Assert
        assert "Job could not be started: import" in caplog.text
        info = await _read(store, failed)
        assert (info.status, info.error) == (JobStatus.FAILED, "Job failed")
        info = await _read(store, later)
        assert info.status is JobStatus.SUCCEEDED
        assert (job._running, job._runs) == (0, {})


async def test_job_that_cannot_start_is_left_to_its_lease_when_the_end_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A job that cannot start, and whose end the store refuses, is lost."""
    # Arrange
    caplog.set_level(logging.WARNING, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_records_cancel)

    async with clock:
        async with tasks:
            _fail_next_start(job)
            store.fail_next["settle"] = 1
            lost = await _queue_as_another_replica(store)

            # Act
            await _advance(clock, _PAST_THE_LEASE)

        # Assert
        assert "Job could not be ended in its store: import" in caplog.text
        info = await _read(store, lost)
        assert (info.status, info.error) == (JobStatus.FAILED, "Job lost")


async def test_job_claim_the_store_never_answers_keeps_running_jobs_held() -> (
    None
):
    """A claim stuck in the store does not hold back the beats."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = tasks.job(name="import", backend=store, max_concurrent=2)(
        _records_cancel
    )
    seen: list[str] = []
    claim = asyncio.Event()

    async with clock, tasks:
        submitted = await job.without_owner().submit(
            share(asyncio.Event()), share(seen)
        )
        store.gates["claim"] = claim

        # Act
        await _advance(clock, _PAST_THE_LEASE + _FEW_BEATS)
        info = await _read(store, submitted.id)
        stopped = list(seen)
        claim.set()

    # Assert
    assert stopped == []
    assert info.status is JobStatus.RUNNING


async def test_job_sweep_the_store_never_answers_keeps_running_jobs_held() -> (
    None
):
    """A sweep stuck in the store does not hold back the beats."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = tasks.job(name="import", backend=store)(_records_cancel)
    seen: list[str] = []
    reap = store.gates["reap"] = asyncio.Event()

    async with clock, tasks:
        submitted = await job.without_owner().submit(
            share(asyncio.Event()), share(seen)
        )

        # Act
        await _advance(clock, _PAST_THE_LEASE + 15)
        info = await _read(store, submitted.id)
        stopped = list(seen)
        reap.set()

    # Assert
    assert stopped == []
    assert info.status is JobStatus.RUNNING


async def test_job_end_the_store_never_answers_frees_the_slot_at_the_lease(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An end write stuck in the store is cut at the lease, and the slot freed."""
    # Arrange
    caplog.set_level(logging.WARNING, logger="grelmicro.task")
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = _job(tasks, store)
    gate = asyncio.Event()
    gate.set()
    settle = store.gates["settle"] = asyncio.Event()

    async with clock, tasks:
        await job.without_owner().submit(share(gate))

        # Act
        await _advance(clock, _PAST_THE_LEASE)
        left = (job._runs.copy(), job._running)
        settle.set()

    # Assert
    assert left == ({}, 0)
    assert "Job could not be ended in its store: import" in caplog.text


async def test_job_forced_stop_does_not_wait_for_an_end_the_store_never_takes() -> (
    None
):
    """Past `shutdown_timeout`, an end the store does not answer is cut short."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks(shutdown_timeout=0)
    job = tasks.job(name="import", backend=store)(_records_cancel)
    seen: list[str] = []
    settle = store.gates["settle"] = asyncio.Event()

    async with clock:
        await tasks.__aenter__()
        await job.without_owner().submit(share(asyncio.Event()), share(seen))
        await _settled()

        # Act
        leaving = asyncio.create_task(tasks.__aexit__(None, None, None))
        await _advance(clock, _FEW_BEATS)
        left = leaving.done()
        settle.set()
        await leaving

    # Assert
    assert seen == ["cancelled"]
    assert left


async def test_job_store_out_stops_an_async_body_at_max_run() -> None:
    """The replica stops a body at `max_run`, also when the store is out."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store, max_run=2)(_records_cancel)
    seen: list[str] = []

    async with clock:
        async with tasks:
            submitted = await job.without_owner().submit(
                share(asyncio.Event()), share(seen)
            )
            store.failing.add("beat")

            # Act
            await _advance(clock, _FEW_BEATS)
            stopped = list(seen)
            store.failing.clear()
            await _advance(clock, 1)

        # Assert
        assert stopped == ["cancelled"]
        info = await _read(store, submitted.id)
        assert (info.status, info.error) == (
            JobStatus.FAILED,
            "Job not finished in time",
        )


def _checkpoints(progress: Progress, started: str, seen: str) -> None:
    """Pass checkpoints until one stops the body, and note it in `seen`."""
    shared(started).set()
    try:
        while True:
            progress.checkpoint()
            time.sleep(0.001)
    finally:
        shared(seen).append("stopped")


async def test_job_store_out_stops_a_sync_body_at_max_run() -> None:
    """A sync body stops at its checkpoint past `max_run`, store out or not."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store, max_run=2)(_checkpoints)
    started = threading.Event()
    seen: list[str] = []

    async with clock, tasks:
        await job.without_owner().submit(share(started), share(seen))
        await asyncio.to_thread(started.wait)
        store.failing.add("beat")

        # Act
        await _advance(clock, _FEW_BEATS)
        while not seen:  # noqa: ASYNC110
            await asyncio.sleep(0.001)
        store.failing.clear()

    # Assert
    assert seen == ["stopped"]


class _LateStartStore(MemoryJobAdapter):
    """A store that starts a submitted job at once, but answers on a gate."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def submit(self, **kwargs: Any) -> Any:  # noqa: ANN401
        answer = await super().submit(**kwargs)
        await self.gate.wait()
        return answer


async def _notes_start(_progress: Progress, seen: str) -> None:
    """Note in `seen` that the body ran."""
    shared(seen).append("started")


@pytest.mark.parametrize(
    "late", [_LEASE_SECONDS, _PAST_THE_LEASE], ids=["at", "past"]
)
async def test_job_start_answered_after_its_lease_never_runs_the_body(
    late: int,
) -> None:
    """A start the store answers a lease late ends lost, the body never runs."""
    # Arrange
    clock = VirtualClock()
    store = _LateStartStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_notes_start)
    seen: list[str] = []

    async with clock:
        async with tasks:
            pending = asyncio.ensure_future(
                job.without_owner().submit(share(seen))
            )
            await _settled()
            await clock.advance(late)
            await _settled()

            # Act
            store.gate.set()
            submitted = await pending
            await _advance(clock, _FEW_BEATS)
            running = job._running

        info = await _read(store, submitted.id)

    # Assert
    assert seen == []
    assert running == 0
    assert (info.status, info.error) == (JobStatus.FAILED, JOB_LOST)


async def test_job_start_answered_past_its_max_run_never_runs_the_body() -> (
    None
):
    """A start the store answers past the job's `max_run` never runs the body."""
    # Arrange
    clock = VirtualClock()
    store = _LateStartStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store, max_run=5)(_notes_start)
    seen: list[str] = []

    async with clock:
        async with tasks:
            pending = asyncio.ensure_future(
                job.without_owner().submit(share(seen))
            )
            await _settled()
            await clock.advance(6)
            await _settled()

            # Act
            store.gate.set()
            submitted = await pending
            await _advance(clock, _FEW_BEATS)
            running = job._running

        info = await _read(store, submitted.id)

    # Assert
    assert seen == []
    assert running == 0
    assert (info.status, info.error) == (JobStatus.FAILED, JOB_TIMED_OUT)


class _LateStartFlakyStore(_FlakyStore):
    """A flaky store that starts a submitted job at once, but answers on a gate."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()

    async def submit(self, **kwargs: Any) -> Any:  # noqa: ANN401
        answer = await super().submit(**kwargs)
        await self.gate.wait()
        return answer


async def test_job_start_answered_late_stops_the_body_at_max_run_from_the_request() -> (
    None
):
    """The `max_run` of a start the store answers late counts from the request."""
    # Arrange
    clock = VirtualClock()
    store = _LateStartFlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store, max_run=5)(_records_cancel)
    gate = asyncio.Event()
    seen: list[str] = []

    async with clock, tasks:
        pending = asyncio.ensure_future(
            job.without_owner().submit(share(gate), share(seen))
        )
        await _settled()
        await clock.advance(3)
        await _settled()
        store.failing.add("beat")
        store.gate.set()
        await pending
        await _settled()

        # Act
        await _advance(clock, 3)
        stopped = list(seen)
        store.failing.clear()
        await _advance(clock, _FEW_BEATS)

    # Assert
    assert stopped == ["cancelled"]


class _KeepsItsOwnMaxRun(_FlakyStore):
    """A store holding each job with the `max_run` another replica gave it.

    It never starts a job at submit, so every job goes through a claim.
    """

    async def submit(self, **kwargs: Any) -> Any:  # noqa: ANN401
        kwargs["max_run"] = timedelta(seconds=5)
        kwargs["start_as"] = None
        return await super().submit(**kwargs)


async def test_job_store_out_stops_a_body_at_the_max_run_stored_with_it() -> (
    None
):
    """A replica with no `max_run` still stops a body at the job's own."""
    # Arrange
    clock = VirtualClock()
    store = _KeepsItsOwnMaxRun()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_records_cancel)
    gate = asyncio.Event()
    seen: list[str] = []

    async with clock, tasks:
        await job.without_owner().submit(share(gate), share(seen))
        await _advance(clock, 1)
        assert job._runs
        store.failing.add("beat")

        # Act
        await _advance(clock, 6)
        stopped = list(seen)
        store.failing.clear()
        await _advance(clock, _FEW_BEATS)

    # Assert
    assert stopped == ["cancelled"]


async def _cleans_up_until_stopped(_progress: Progress, seen: str) -> None:
    """Catch the first cancel, then clean up until cancelled again."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        shared(seen).append("cancelled")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            shared(seen).append("cleanup cancelled")
            raise
        raise


async def test_job_lost_lease_stops_a_body_still_cleaning_up_after_a_cancel() -> (
    None
):
    """A cancelled body that keeps running is stopped again once lost."""
    # Arrange
    clock = VirtualClock()
    store = _FlakyStore()
    tasks = Tasks()
    job = tasks.job(name="import", backend=store)(_cleans_up_until_stopped)
    seen: list[str] = []

    async with clock, tasks:
        view = job.without_owner()
        submitted = await view.submit(share(seen))
        await _settled()
        await view.cancel(submitted.id)
        await _settled()
        store.failing.add("beat")

        # Act
        await _advance(clock, _PAST_THE_LEASE)
        stopped = list(seen)
        store.failing.clear()

    # Assert
    assert stopped == ["cancelled", "cleanup cancelled"]
