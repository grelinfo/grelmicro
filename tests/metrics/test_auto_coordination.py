"""Auto-instrumentation tests for the coordination primitives.

A distributed lock fails quietly. The tests below prove every way it can
fail reaches a counter: a lock another worker holds, a backend that is
unreachable, and a lease lost before the work under it finished.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Self

import pytest

from grelmicro.coordination.errors import (
    LockAcquireError,
    LockExtendError,
    LockNotOwnedError,
)
from grelmicro.coordination.leaderelection import LeaderElection
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import (
    MemoryLeaderElectionAdapter,
    MemoryLockAdapter,
    MemoryReadWriteLockAdapter,
)
from grelmicro.coordination.readwritelock import ReadWriteLock
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.errors import (
    Grelmicro047Warning,
    OutOfContextError,
    _shared_lease_error,
    _shared_lease_warning,
)
from tests._future import SET_WORKER

if TYPE_CHECKING:
    from types import TracebackType

    from tests.metrics.conftest import MetricsHarness

pytestmark = [pytest.mark.timeout(5), pytest.mark.filterwarnings(SET_WORKER)]

LEASE = 5


class _FailingLockBackend:
    """Lock backend whose every call raises."""

    _loop: asyncio.AbstractEventLoop | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def acquire(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        raise RuntimeError(name or token or duration)

    async def release(self, *, name: str, token: str) -> bool:
        raise RuntimeError(name or token)

    async def locked(self, *, name: str) -> bool:
        raise RuntimeError(name)

    async def owned(self, *, name: str, token: str) -> bool:
        raise RuntimeError(name or token)


def _outcomes(
    metrics_reader: MetricsHarness, name: str
) -> set[tuple[str, str]]:
    """Return the (mode, outcome) pairs recorded on `name`."""
    return {
        (
            str(attrs["grelmicro.lock.mode"]),
            str(attrs["grelmicro.outcome"]),
        )
        for _, attrs in metrics_reader.points(name)
    }


async def test_lock_cancelled_mid_release_drops_the_gauge(
    metrics_reader: MetricsHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task cancelled while it releases still takes its holder off the gauge."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        started = asyncio.Event()
        resume = asyncio.Event()
        release = backend.release

        async def paused(*, name: str, token: str) -> bool:
            started.set()
            await resume.wait()
            return await release(name=name, token=token)

        monkeypatch.setattr(backend, "release", paused)

        async def body() -> None:
            async with lock:
                pass

        task = asyncio.create_task(body())
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert metrics_reader.points("grelmicro.lock.holders")[0][0] == 0


async def test_lock_counts_an_acquired_attempt_and_holds_the_gauge(
    metrics_reader: MetricsHarness,
) -> None:
    """Taking and releasing a lock counts an attempt and moves the holders."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        async with lock:
            assert metrics_reader.points("grelmicro.lock.holders")[0][0] == 1

    assert _outcomes(metrics_reader, "grelmicro.lock.attempts") == {
        ("exclusive", "acquired")
    }
    attrs = metrics_reader.points("grelmicro.lock.attempts")[0][1]
    assert attrs["grelmicro.lock.name"] == "orders"
    assert metrics_reader.points("grelmicro.lock.holders")[0][0] == 0


async def test_lock_counts_an_unavailable_attempt(
    metrics_reader: MetricsHarness,
) -> None:
    """A lock another worker holds counts as unavailable, never as an error."""
    async with MemoryLockAdapter() as backend:
        holder = Lock(
            "orders", backend=backend, worker="a", lease_duration=LEASE
        )
        rival = Lock(
            "orders", backend=backend, worker="b", lease_duration=LEASE
        )
        async with holder:
            with pytest.raises(Exception, match="not acquired"):
                await rival.acquire_nowait()

    assert ("exclusive", "unavailable") in _outcomes(
        metrics_reader, "grelmicro.lock.attempts"
    )


async def test_lock_counts_a_backend_error_attempt(
    metrics_reader: MetricsHarness,
) -> None:
    """An unreachable backend counts as an error, so it can be alerted on."""
    lock = Lock("orders", backend=_FailingLockBackend(), lease_duration=LEASE)

    with pytest.raises(LockAcquireError):
        await lock.acquire_nowait()

    assert _outcomes(metrics_reader, "grelmicro.lock.attempts") == {
        ("exclusive", "error")
    }


async def test_lock_counts_an_extension(metrics_reader: MetricsHarness) -> None:
    """Extending a held lease counts a successful extension."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        async with lock:
            await lock.extend()

    assert _outcomes(metrics_reader, "grelmicro.lock.extensions") == {
        ("exclusive", "success")
    }


async def test_lock_counts_a_lost_extension(
    metrics_reader: MetricsHarness,
) -> None:
    """A lease another worker took over counts as lost, not as an error."""

    class _Gone(MemoryLockAdapter):
        async def acquire(self, **kwargs: object) -> int | None:  # noqa: ARG002
            return None

    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        async with lock:
            lock._backend = _Gone()
            with pytest.raises(LockNotOwnedError):
                await lock.extend()
            lock._backend = backend

    assert ("exclusive", "lost") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )


async def test_lock_counts_an_extension_the_backend_refused(
    metrics_reader: MetricsHarness,
) -> None:
    """An extension that never reached the backend counts as an error."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        async with lock:
            lock._backend = _FailingLockBackend()
            with pytest.raises(LockExtendError):
                await lock.extend()
            lock._backend = backend

    assert ("exclusive", "error") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )


async def test_read_and_write_leases_are_told_apart(
    metrics_reader: MetricsHarness,
) -> None:
    """The mode attribute separates a read lease from a write lease."""
    async with MemoryReadWriteLockAdapter() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        async with lock.read:
            pass
        async with lock.write:
            pass

    assert _outcomes(metrics_reader, "grelmicro.lock.attempts") == {
        ("read", "acquired"),
        ("write", "acquired"),
    }


async def test_read_and_write_extensions_are_told_apart(
    metrics_reader: MetricsHarness,
) -> None:
    """Extending either lease counts an extension under its own mode."""
    async with MemoryReadWriteLockAdapter() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        async with lock.read:
            await lock.read.extend()
        async with lock.write:
            await lock.write.extend()

    assert _outcomes(metrics_reader, "grelmicro.lock.extensions") == {
        ("read", "success"),
        ("write", "success"),
    }


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_a_lease_lost_on_extension_is_counted(
    metrics_reader: MetricsHarness, mode: str
) -> None:
    """A read or write lease taken over mid-work counts as lost."""

    class _Gone(MemoryReadWriteLockAdapter):
        async def acquire_read(self, **kwargs: object) -> int | None:  # noqa: ARG002
            return None

        async def acquire_write(self, **kwargs: object) -> Any:  # noqa: ANN401, ARG002
            return None

    async with MemoryReadWriteLockAdapter() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        side = getattr(lock, mode)
        async with side:
            lock._backend = _Gone()
            with pytest.raises(LockNotOwnedError):
                await side.extend()
            lock._backend = backend
            # The holder is counted until the block releases it by token.
            held = _holders(metrics_reader, mode)
        state = await backend.state(name=lock._lock_name)

    assert (mode, "lost") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )
    assert held == 1
    assert _holders(metrics_reader, mode) == 0
    assert state.readers == 0
    assert not state.writing


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_an_extension_the_backend_refused_is_counted(
    metrics_reader: MetricsHarness, mode: str
) -> None:
    """A read or write extension that never reached the backend is an error."""

    class _Failing(MemoryReadWriteLockAdapter):
        async def acquire_read(self, **kwargs: object) -> int | None:
            raise RuntimeError(kwargs)

        async def acquire_write(self, **kwargs: object) -> Any:  # noqa: ANN401
            raise RuntimeError(kwargs)

    async with MemoryReadWriteLockAdapter() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        side = getattr(lock, mode)
        async with side:
            lock._backend = _Failing()
            with pytest.raises(LockExtendError):
                await side.extend()
            lock._backend = backend

    assert (mode, "error") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )


async def test_task_lock_counts_its_own_mode(
    metrics_reader: MetricsHarness,
) -> None:
    """A task lock reports under the `task` mode, apart from a plain lock."""
    async with MemoryLockAdapter() as backend:
        lock = TaskLock(
            "sweep",
            backend=backend,
            lease_duration=LEASE,
            min_hold_duration=timedelta(milliseconds=10),
        )
        async with lock:
            await lock.extend()

    assert _outcomes(metrics_reader, "grelmicro.lock.attempts") == {
        ("task", "acquired")
    }
    assert _outcomes(metrics_reader, "grelmicro.lock.extensions") == {
        ("task", "success")
    }
    assert metrics_reader.points("grelmicro.lock.holders")[0][0] == 0


async def test_task_lock_counts_an_unavailable_attempt(
    metrics_reader: MetricsHarness,
) -> None:
    """A fire another worker already claimed counts as unavailable."""
    async with MemoryLockAdapter() as backend:
        holder = TaskLock(
            "sweep", backend=backend, worker="a", lease_duration=LEASE
        )
        rival = TaskLock(
            "sweep", backend=backend, worker="b", lease_duration=LEASE
        )
        async with holder:
            with pytest.raises(Exception, match="not acquired"):
                await rival.__aenter__()

    assert ("task", "unavailable") in _outcomes(
        metrics_reader, "grelmicro.lock.attempts"
    )


async def test_task_lock_counts_a_backend_error(
    metrics_reader: MetricsHarness,
) -> None:
    """An unreachable backend counts an error on the acquire and the extension."""
    lock = TaskLock(
        "sweep", backend=_FailingLockBackend(), lease_duration=LEASE
    )

    with pytest.raises(LockAcquireError):
        await lock.__aenter__()

    assert ("task", "error") in _outcomes(
        metrics_reader, "grelmicro.lock.attempts"
    )


@pytest.mark.parametrize("kind", ["lock", "task"])
async def test_an_unresolved_backend_counts_an_error(
    metrics_reader: MetricsHarness, kind: str
) -> None:
    """A lock that resolves no backend counts an error, as a lock and a task lock."""
    lock = Lock("sweep") if kind == "lock" else TaskLock("sweep")
    expected = "exclusive" if kind == "lock" else "task"

    with pytest.raises(OutOfContextError):
        await lock.__aenter__()

    assert (expected, "error") in _outcomes(
        metrics_reader, "grelmicro.lock.attempts"
    )


async def test_task_lock_counts_a_lost_extension(
    metrics_reader: MetricsHarness,
) -> None:
    """A lease gone before `extend` counts as lost, not as an error."""

    class _Gone(MemoryLockAdapter):
        async def acquire(self, **kwargs: object) -> int | None:  # noqa: ARG002
            return None

    async with MemoryLockAdapter() as backend:
        lock = TaskLock("sweep", backend=backend, lease_duration=LEASE)
        await lock.__aenter__()
        lock._backend = _Gone()
        with pytest.raises(LockNotOwnedError):
            await lock.extend()

    assert ("task", "lost") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )


async def test_leader_election_counts_the_leader(
    metrics_reader: MetricsHarness,
) -> None:
    """The elected worker counts an acquired attempt and reads 1 on the gauge."""
    async with MemoryLeaderElectionAdapter() as backend:
        election = LeaderElection("orders", backend=backend, worker="a")
        await election._try_acquire_or_renew(election._config)

    attempts = metrics_reader.points("grelmicro.leader_election.attempts")
    assert attempts[0][1] == {
        "grelmicro.leader_election.name": "orders",
        "grelmicro.outcome": "acquired",
    }
    leading = metrics_reader.points("grelmicro.leader_election.leading")
    assert leading[0][0] == 1
    assert leading[0][1] == {"grelmicro.leader_election.name": "orders"}


async def test_leader_election_counts_a_standby(
    metrics_reader: MetricsHarness,
) -> None:
    """A worker another replica leads counts unavailable and reads 0."""
    async with MemoryLeaderElectionAdapter() as backend:
        leader = LeaderElection("orders", backend=backend, worker="a")
        standby = LeaderElection("orders", backend=backend, worker="b")
        await leader._try_acquire_or_renew(leader._config)
        await standby._try_acquire_or_renew(standby._config)

    outcomes = {
        str(attrs["grelmicro.outcome"])
        for _, attrs in metrics_reader.points(
            "grelmicro.leader_election.attempts"
        )
    }
    assert outcomes == {"acquired", "unavailable"}


async def test_leader_election_counts_a_backend_error(
    metrics_reader: MetricsHarness,
) -> None:
    """An unreachable backend counts an error, so a dark fleet is visible."""

    class _Failing(MemoryLeaderElectionAdapter):
        async def acquire_or_renew(self, **kwargs: object) -> Any:  # noqa: ANN401
            raise RuntimeError(kwargs)

    async with _Failing() as backend:
        election = LeaderElection("orders", backend=backend, worker="a")
        await election._try_acquire_or_renew(election._config)

    attempts = metrics_reader.points("grelmicro.leader_election.attempts")
    assert attempts[0][1]["grelmicro.outcome"] == "error"
    assert metrics_reader.points("grelmicro.leader_election.leading")[0][0] == 0


def _holders(metrics_reader: MetricsHarness, mode: str) -> float:
    """Return the holder count recorded for `mode`."""
    return next(
        value
        for value, attrs in metrics_reader.points("grelmicro.lock.holders")
        if attrs["grelmicro.lock.mode"] == mode
    )


async def test_a_thread_extension_is_an_extension_not_an_acquire(
    metrics_reader: MetricsHarness,
) -> None:
    """A keepalive loop on a worker thread must not inflate the holders.

    The thread-side extend extends the lease it already holds. Counting it
    as a fresh acquire would drive the holder count up on every extension
    and leave the `lost` signal, which is the one to page on, unemitted.
    """
    extensions = 3

    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)

        def sync() -> None:
            lock.from_thread.acquire()
            for _ in range(extensions):
                lock.from_thread.extend()
            lock.from_thread.release()

        await asyncio.to_thread(sync)

    assert _holders(metrics_reader, "exclusive") == 0
    assert _outcomes(metrics_reader, "grelmicro.lock.extensions") == {
        ("exclusive", "success")
    }
    acquired = [
        value
        for value, attrs in metrics_reader.points("grelmicro.lock.attempts")
        if attrs["grelmicro.outcome"] == "acquired"
    ]
    assert acquired == [1]


async def test_a_release_that_owns_nothing_leaves_the_holders_alone(
    metrics_reader: MetricsHarness,
) -> None:
    """Releasing twice must not drive the holder count below zero."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)
        await lock.acquire()
        await lock.release()
        with pytest.raises(LockNotOwnedError):
            await lock.release()

    assert _holders(metrics_reader, "exclusive") == 0


async def test_a_downgrade_moves_the_holder_from_write_to_read(
    metrics_reader: MetricsHarness,
) -> None:
    """A downgrade gives up the write lease and takes a read one.

    Counting neither leaves the write side stranded above zero forever
    and drives the read side negative when the read lease is released.
    """
    async with MemoryReadWriteLockAdapter() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        async with lock.write as guard:
            await guard.downgrade()
            assert _holders(metrics_reader, "write") == 0
            assert _holders(metrics_reader, "read") == 1

    assert _holders(metrics_reader, "write") == 0
    assert _holders(metrics_reader, "read") == 0


async def test_a_released_election_stops_reporting_itself_as_leader(
    metrics_reader: MetricsHarness,
) -> None:
    """A stopped election reads 0, so a handover is not a split brain.

    The gauge is what the split-brain alert sums, and the process keeps
    serving `/metrics` after the election task stops.
    """
    async with MemoryLeaderElectionAdapter() as backend:
        election = LeaderElection("orders", backend=backend, worker="a")
        await election._try_acquire_or_renew(election._config)
        assert (
            metrics_reader.points("grelmicro.leader_election.leading")[0][0]
            == 1
        )
        await election._release()

    assert metrics_reader.points("grelmicro.leader_election.leading")[0][0] == 0
    assert not election.is_leader()


async def test_a_thread_extension_the_backend_refused_is_counted(
    metrics_reader: MetricsHarness,
) -> None:
    """A thread-side extension that never reached the backend is an error."""
    async with MemoryLockAdapter() as backend:
        lock = Lock("orders", backend=backend, lease_duration=LEASE)

        async def boom(**kwargs: object) -> int | None:
            raise RuntimeError(kwargs)

        def sync() -> None:
            lock.from_thread.acquire()
            # Swap the call rather than the backend, so the adapter keeps
            # the event loop it was opened on.
            original = backend.acquire
            backend.acquire = boom  # type: ignore[method-assign]
            with pytest.raises(LockExtendError):
                lock.from_thread.extend()
            backend.acquire = original  # type: ignore[method-assign]
            lock.from_thread.release()

        await asyncio.to_thread(sync)

    assert ("exclusive", "error") in _outcomes(
        metrics_reader, "grelmicro.lock.extensions"
    )


class _SharedLease(MemoryReadWriteLockAdapter, MemoryLockAdapter):
    """Lock backend that reports every name as sharing its Lease."""

    async def acquire(self, **kwargs: object) -> int | None:
        raise _shared_lease_warning(str(kwargs))

    async def acquire_read(self, **kwargs: object) -> int | None:
        raise _shared_lease_warning(str(kwargs))

    async def acquire_write(self, **kwargs: object) -> Any:  # noqa: ANN401
        raise _shared_lease_warning(str(kwargs))


@pytest.mark.parametrize("mode", ["exclusive", "task", "read", "write"])
async def test_a_shared_lease_counts_an_error_attempt(
    metrics_reader: MetricsHarness, mode: str
) -> None:
    """A name that shares its Lease counts an error attempt in every mode."""

    async def acquire(backend: _SharedLease) -> None:
        if mode == "exclusive":
            await Lock("orders", backend=backend).acquire_nowait()
        elif mode == "task":
            await TaskLock("orders", backend=backend).__aenter__()
        else:
            lock = ReadWriteLock("orders", backend=backend)
            await getattr(lock, mode).acquire_nowait()

    async with _SharedLease() as backend:
        with pytest.raises(Grelmicro047Warning):
            await acquire(backend)

    assert _outcomes(metrics_reader, "grelmicro.lock.attempts") == {
        (mode, "error")
    }


async def test_leader_election_counts_a_shared_lease_as_an_error(
    metrics_reader: MetricsHarness,
) -> None:
    """A name that shares its Lease counts an error attempt and reads 0."""

    class _Shared(MemoryLeaderElectionAdapter):
        async def acquire_or_renew(self, **kwargs: object) -> Any:  # noqa: ANN401
            raise _shared_lease_warning(str(kwargs))

    async with _Shared() as backend:
        election = LeaderElection("orders", backend=backend, worker="a")
        with pytest.raises(Grelmicro047Warning):
            await election._try_acquire_or_renew(election._config)

    attempts = metrics_reader.points("grelmicro.leader_election.attempts")
    assert attempts[0][1]["grelmicro.outcome"] == "error"
    assert metrics_reader.points("grelmicro.leader_election.leading")[0][0] == 0


class _LostDuringRelease(MemoryReadWriteLockAdapter):
    """Backend that refuses every lease as shared, and holds a release open.

    `entered` is set once a release or downgrade reached the backend, and
    the call answers only after `gate` is set.
    """

    lost = False
    granted = 0

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def acquire_read(self, **kwargs: Any) -> int | None:  # noqa: ANN401
        if self.lost:
            msg = "shared"
            raise _shared_lease_error(msg)
        return await super().acquire_read(**kwargs)

    async def acquire_write(self, **kwargs: Any) -> Any:  # noqa: ANN401
        if self.lost:
            msg = "shared"
            raise _shared_lease_error(msg)
        return await super().acquire_write(**kwargs)

    async def _held_open(self) -> None:
        self.entered.set()
        await self.gate.wait()

    async def release_read(self, **kwargs: Any) -> bool:  # noqa: ANN401, ARG002
        await self._held_open()
        return False

    async def release_write(self, **kwargs: Any) -> bool:  # noqa: ANN401, ARG002
        await self._held_open()
        return False

    async def downgrade(self, **kwargs: Any) -> int | None:  # noqa: ANN401, ARG002
        await self._held_open()
        return self.granted or None


async def _lose_while_open(backend: _LostDuringRelease, guard: Any) -> None:  # noqa: ANN401
    """Wait for the open call, lose `guard` on an extend, then let it answer."""
    await backend.entered.wait()
    backend.lost = True
    with pytest.raises(LockNotOwnedError):
        await guard.extend()
    backend.gate.set()


@pytest.mark.parametrize("holder", ["task", "thread"])
@pytest.mark.parametrize("mode", ["read", "write"])
async def test_a_lease_lost_while_its_release_runs_is_counted_once(
    metrics_reader: MetricsHarness, mode: str, holder: str
) -> None:
    """A release and a lost extension never drop the same holder twice."""
    async with _LostDuringRelease() as backend:
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        side = getattr(lock, mode)
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as worker:
            if holder == "task":
                guard = await side.acquire()
                release = side.release
            else:
                guard = await loop.run_in_executor(
                    worker, side.from_thread.acquire
                )

                async def release() -> None:
                    await loop.run_in_executor(worker, side.from_thread.release)

            lose = asyncio.create_task(_lose_while_open(backend, guard))
            with pytest.raises(LockNotOwnedError):
                await release()
            await lose

    assert _holders(metrics_reader, mode) == 0


@pytest.mark.parametrize("granted", [0, 7], ids=["refused", "granted"])
async def test_a_write_lease_lost_while_it_downgrades_is_counted_once(
    metrics_reader: MetricsHarness, granted: int
) -> None:
    """A downgrade and a lost extension never drop the writer twice."""
    async with _LostDuringRelease() as backend:
        backend.granted = granted
        lock = ReadWriteLock("catalog", backend=backend, lease_duration=LEASE)
        guard = await lock.write.acquire()
        lose = asyncio.create_task(_lose_while_open(backend, guard))

        if granted:
            await guard.downgrade()
        else:
            with pytest.raises(LockNotOwnedError):
                await guard.downgrade()
        await lose

    assert _holders(metrics_reader, "write") == 0
