"""The one store loop a replica runs for all its jobs.

Jobs on one store share one loop, so the store sees the same calls for one job
as for many: one `beat` and at most one `claim` each second, and one sweep now
and then. Beats, claims and sweeps run apart, so a claim or a sweep the store
is slow to answer never holds back the beat that keeps the leases. The loop
opens and closes only a store the job built itself. Whoever built any other
store opens and closes it.

A store call that fails is tried again at the next beat. A beat or a sweep
still waiting for the store when the lease runs out is cut and counts as
failed, and so is a claim the store has not answered within a lease. When no
beat reached the store for a whole lease, the store has given the jobs to
others, so the loop asks every body to stop.
"""

# ruff: noqa: SLF001

from __future__ import annotations

import asyncio
import contextlib
import secrets
from datetime import timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Protocol
from weakref import WeakKeyDictionary

from grelmicro.clock._seam import monotonic, sleep
from grelmicro.task._protocol import JOB_FAILED, JobStatus

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from grelmicro.task._protocol import Beat, BeatReply, Claimed, JobBackend

__all__ = ["BEAT", "LEASE", "SWEEP", "JobStoreLoop", "store_loop", "until"]

logger = getLogger("grelmicro.task")

LEASE = timedelta(seconds=30)
"""How long a job stays held without a beat."""

BEAT = timedelta(seconds=1)
"""How often a replica extends leases, writes counts and reads cancels."""

SWEEP = timedelta(seconds=10)
"""How often a replica sweeps the store."""

_SWEEP_LIMIT = 100
"""How many jobs one store call of a sweep ends or forgets at most."""


async def until[T](deadline: float, call: Awaitable[T]) -> T:
    """Return what `call` returns, or cancel it at `deadline`.

    Works in a task already being cancelled too, such as one cleaning up after
    a forced stop. Any other cancel goes through as a cancel.

    Raises:
        TimeoutError: If `call` has not returned by `deadline`.
    """
    current = asyncio.current_task()
    assert current is not None  # noqa: S101
    cancelling = current.cancelling()
    expired = False

    async def _expire() -> None:
        nonlocal expired
        await sleep(deadline - monotonic())
        expired = True
        current.cancel()

    timer = asyncio.ensure_future(_expire())
    try:
        return await call
    except asyncio.CancelledError:
        if expired and current.uncancel() == cancelling:
            raise TimeoutError from None
        raise
    finally:
        timer.cancel()


class _Member(Protocol):
    """What the loop needs from a job on its store."""

    @property
    def name(self) -> str:
        """The job's name, unique on the store."""
        ...  # pragma: no cover

    def _reserve_slots(self) -> int:
        """Reserve and return every free slot, none when it takes no more."""
        ...  # pragma: no cover

    def _give_back_slots(self, slots: int) -> None:
        """Give back slots a claim did not use."""
        ...  # pragma: no cover

    def _stop_runs(self) -> None:
        """Ask every job this member runs to stop."""
        ...  # pragma: no cover

    def _accept(self, job: Claimed, asked_at: float) -> None:
        """Start a job claimed at `asked_at` in a reserved slot."""
        ...  # pragma: no cover

    def _beats(self) -> list[Beat]:
        """Return one entry per job this member runs."""
        ...  # pragma: no cover

    def _read_reply(self, reply: BeatReply) -> None:
        """Act on what a beat found for one of its jobs."""
        ...  # pragma: no cover


class JobStoreLoop:
    """Beats, claims and sweeps one store, for every job of a replica on it."""

    def __init__(self, backend: JobBackend, *, opens: bool) -> None:
        self._backend = backend
        self._opens = opens
        self.runner = secrets.token_urlsafe(16)
        """The token this replica holds its jobs with."""
        self._members: dict[str, _Member] = {}
        self._wake = asyncio.Event()
        self._round = asyncio.Lock()
        self._joining = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    def wake(self) -> None:
        """Look for queued jobs now, instead of at the next beat."""
        self._wake.set()

    async def join(self, member: _Member) -> None:
        """Add `member`, opening the store for the first one.

        Raises:
            ValueError: If a job with the same name is already on the store.
        """
        async with self._joining:
            if member.name in self._members:
                msg = f"A job named {member.name!r} is already on this store"
                raise ValueError(msg)
            if self._task is None:
                if self._opens:
                    try:
                        await self._backend.__aenter__()
                    except BaseException:
                        _loops.pop(self._backend, None)
                        raise
                self._task = asyncio.create_task(self._run())
            self._members[member.name] = member

    async def finish_round(self) -> None:
        """Wait for the claim in progress, and what it handed out."""
        async with self._round:
            pass

    async def leave(self, member: _Member) -> None:
        """Remove `member`, closing the store after the last one."""
        async with self._joining:
            del self._members[member.name]
            if self._members:
                return
            _loops.pop(self._backend, None)
            task = self._task
            assert task is not None  # noqa: S101
            self._task = None
            task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            finally:
                if self._opens:
                    await self._backend.__aexit__(None, None, None)

    async def _run(self) -> None:
        """Beat, claim and sweep until cancelled."""
        async with asyncio.TaskGroup() as group:
            group.create_task(self._beat_loop())
            group.create_task(self._claim_loop())
            group.create_task(self._sweep_loop())

    async def _beat_loop(self) -> None:
        """Beat every second, or at once when the last beat took longer."""
        held_at = beat_at = monotonic()
        while True:
            await sleep(max(0.0, beat_at + BEAT.total_seconds() - monotonic()))
            beat_at = monotonic()
            lease_ends = held_at + LEASE.total_seconds()
            try:
                error = await until(lease_ends, self._beat())
            except TimeoutError as timeout:
                error = timeout
            held_at = (
                beat_at if error is None else self._missed_beat(held_at, error)
            )
            self._wake.set()

    def _missed_beat(self, held_at: float, error: Exception) -> float:
        """Stop every body once no beat reached the store for a lease.

        Returns when the jobs were last held, or now when they were let go.
        """
        if monotonic() - held_at < LEASE.total_seconds():
            logger.debug("Job beat failed, retrying", exc_info=error)
            return held_at
        logger.warning(
            "Job store unreachable for a whole lease, stopping its jobs",
            exc_info=error,
        )
        for member in self._members.values():
            member._stop_runs()
        return monotonic()

    async def _sweep_loop(self) -> None:
        """Sweep the store every `SWEEP`."""
        while True:
            await sleep(SWEEP.total_seconds())
            await self._sweep(monotonic() + LEASE.total_seconds())

    async def _sweep(self, deadline: float) -> None:
        """End jobs past their lease or wait, and forget expired ones.

        Each step goes on in batches of `_SWEEP_LIMIT` while a batch comes
        back full, and lets the other tasks run between two batches. A sweep
        still running at `deadline` is cut.
        """
        try:
            for step in (self._backend.reap, self._backend.purge):
                full = True
                while full:
                    done = await until(deadline, step(limit=_SWEEP_LIMIT))
                    full = done == _SWEEP_LIMIT
                    await asyncio.sleep(0)
        except Exception:
            logger.warning("Job store sweep failed", exc_info=True)

    async def _beat(self) -> Exception | None:
        """Extend each lease, write new counts, and read each cancel flag.

        Returns the store's error, or `None` when it answered. A reply for a
        job whose member left meanwhile is dropped.
        """
        beats = [
            beat
            for member in self._members.values()
            for beat in member._beats()
        ]
        if not beats:
            return None
        try:
            replies = await self._backend.beat(
                runner=self.runner, beats=beats, lease=LEASE
            )
        except Exception as error:  # noqa: BLE001
            return error
        for reply in replies:
            member = self._members.get(reply.name)
            if member is not None:
                member._read_reply(reply)
        return None

    async def _claim_loop(self) -> None:
        """Run queued jobs, oldest first, when woken."""
        while True:
            await self._wake.wait()
            self._wake.clear()
            await self._claim()

    async def _claim(self) -> None:
        """Claim queued jobs for every free slot, in one store call.

        A job claimed for a member that left meanwhile cannot start. The
        slots a claim did not use go back to the members that reserved
        them, also when the claim is cut.
        """
        async with self._round:
            reserved: dict[str, _Member] = {}
            slots: dict[str, int] = {}
            for name, member in self._members.items():
                if (free := member._reserve_slots()) > 0:
                    reserved[name] = member
                    slots[name] = free
            if not slots:
                return
            unstarted: list[Claimed] = []
            try:
                asked_at = monotonic()
                try:
                    claimed = await until(
                        monotonic() + LEASE.total_seconds(),
                        self._backend.claim(
                            slots=slots, runner=self.runner, lease=LEASE
                        ),
                    )
                except Exception:
                    logger.debug("Job claim failed, retrying", exc_info=True)
                    claimed = []
                unstarted = self._start_claimed(claimed, slots, asked_at)
            finally:
                for name, unused in slots.items():
                    reserved[name]._give_back_slots(unused)
            for job in unstarted:
                await self._fail(job)

    def _start_claimed(
        self, claimed: list[Claimed], slots: dict[str, int], asked_at: float
    ) -> list[Claimed]:
        """Start each claimed job, counting the slot it took off `slots`.

        Returns the jobs that could not start.
        """
        unstarted = []
        for job in claimed:
            member = self._members.get(job.record.name)
            if member is None:
                logger.warning(
                    "Job could not be started, it left the store: %s",
                    job.record.name,
                )
                unstarted.append(job)
                continue
            try:
                member._accept(job, asked_at)
            except Exception:
                logger.exception(
                    "Job could not be started: %s", job.record.name
                )
                unstarted.append(job)
            else:
                slots[job.record.name] -= 1
        return unstarted

    async def _fail(self, job: Claimed, error: str = JOB_FAILED) -> None:
        """End a claimed job that could not start as `failed` with `error`.

        A store that does not take it leaves the job to end when its lease
        runs out.
        """
        try:
            await until(
                monotonic() + LEASE.total_seconds(),
                self._backend.settle(
                    name=job.record.name,
                    job_id=job.record.id,
                    runner=self.runner,
                    status=JobStatus.FAILED,
                    error=error,
                    result=None,
                    progress=None,
                ),
            )
        except Exception:
            logger.warning(
                "Job could not be ended in its store: %s",
                job.record.name,
                exc_info=True,
            )


_loops: WeakKeyDictionary[JobBackend, JobStoreLoop] = WeakKeyDictionary()
"""The loop of each store this replica has open."""


def store_loop(backend: JobBackend, *, opens: bool = True) -> JobStoreLoop:
    """Return the loop of `backend`, a new one when it has none.

    `opens` says whether a new loop opens and closes the store. Only a store
    the job built is opened here. Whoever built any other store opens it.
    """
    loop = _loops.get(backend)
    if loop is None:
        loop = _loops[backend] = JobStoreLoop(backend, opens=opens)
    return loop
