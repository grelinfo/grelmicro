"""Test Task Lock."""

import asyncio
import threading
import time
from asyncio import sleep
from collections.abc import AsyncGenerator
from datetime import timedelta
from time import monotonic

import pytest
from pydantic import ValidationError
from pytest_mock import MockerFixture

from grelmicro.coordination._protocol import LockBackend
from grelmicro.coordination._tokens import generate_task_token
from grelmicro.coordination.errors import (
    LockAcquireError,
    LockExtendError,
    LockLockedCheckError,
    LockNotOwnedError,
    LockReentrantError,
    LockReleaseError,
)
from grelmicro.coordination.lock import Lock, LockConfig
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.coordination.tasklock import TaskLock, TaskLockConfig
from grelmicro.errors import (
    EventLoopDeadlockError,
    OutOfContextError,
    SettingsValidationError,
)
from grelmicro.errors import WouldBlockError as WouldBlock

pytestmark = [pytest.mark.timeout(10)]

LOCK_NAME = "test_task_lock"
BACKEND_LOCK_NAME = f"tasklock:{LOCK_NAME}"
LOCK_AT_LEAST_FOR = 5
LOCK_AT_MOST_FOR = 10
WORKER_1 = "worker_1"
WORKER_2 = "worker_2"


@pytest.fixture
async def backend() -> AsyncGenerator[LockBackend]:
    """Return Memory Synchronization Backend."""
    async with MemoryLockAdapter() as backend:
        yield backend


@pytest.fixture
def task_lock(backend: LockBackend) -> TaskLock:
    """Return a task lock on the memory backend, not yet held."""
    return TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )


@pytest.fixture
async def held_task_lock(task_lock: TaskLock) -> TaskLock:
    """Return `task_lock` held without entering it, so its exit never runs."""
    token = generate_task_token(task_lock.config.worker, task_lock._token_nonce)
    await task_lock._do_acquire(token, duration=task_lock.config.lease_duration)
    task_lock._acquired_at = monotonic()
    task_lock._held_token = token
    return task_lock


# --- Config Validation ---


def test_tasklock_config_valid() -> None:
    """Test TaskLockConfig with valid values."""
    config = TaskLockConfig(
        worker="worker",
        min_hold_duration=LOCK_AT_LEAST_FOR,
        lease_duration=LOCK_AT_MOST_FOR,
    )
    assert config.min_hold_duration == timedelta(seconds=LOCK_AT_LEAST_FOR)
    assert config.lease_duration == timedelta(seconds=LOCK_AT_MOST_FOR)


def test_tasklock_config_at_least_greater_than_at_most() -> None:
    """Test TaskLockConfig raises when min_hold_duration > lease_duration."""
    with pytest.raises(
        ValidationError, match="min_hold_duration must be less than or equal to"
    ):
        TaskLockConfig(
            worker="worker",
            min_hold_duration=10,
            lease_duration=5,
        )


def test_tasklock_config_at_least_not_positive() -> None:
    """Test TaskLockConfig raises when min_hold_duration is not positive."""
    with pytest.raises(ValidationError):
        TaskLockConfig(
            worker="worker",
            min_hold_duration=0,
            lease_duration=10,
        )


def test_tasklock_config_at_most_not_positive() -> None:
    """Test TaskLockConfig raises when lease_duration is not positive."""
    with pytest.raises(ValidationError):
        TaskLockConfig(
            worker="worker",
            min_hold_duration=1,
            lease_duration=0,
        )


def test_tasklock_config_equal_values() -> None:
    """Test TaskLockConfig with min_hold_duration == lease_duration."""
    config = TaskLockConfig(
        worker="worker",
        min_hold_duration=10,
        lease_duration=10,
    )
    assert config.min_hold_duration == config.lease_duration


# --- Namespace isolation ---


async def test_tasklock_key_prefix(backend: LockBackend) -> None:
    """Test TaskLock uses prefixed key on the backend."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )

    async with task_lock:
        # Backend key should be prefixed
        assert await backend.locked(name=BACKEND_LOCK_NAME) is True
        # Raw name should NOT be locked
        assert await backend.locked(name=LOCK_NAME) is False


async def test_tasklock_no_collision_with_lock(backend: LockBackend) -> None:
    """Test TaskLock and Lock with same name don't collide."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    lock = Lock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        lease_duration=10,
    )

    async with task_lock:
        # Lock with same name should not be locked
        assert await lock.locked() is False


# --- Nested usage guard ---


async def test_tasklock_nested_raises(backend: LockBackend) -> None:
    """Test TaskLock raises LockReentrantError on nested async usage."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )

    async with task_lock:
        with pytest.raises(LockReentrantError):
            async with task_lock:
                pass


async def test_tasklock_from_thread_nested_raises(backend: LockBackend) -> None:
    """Test TaskLock raises LockReentrantError on nested thread usage."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )

    def sync() -> None:
        with task_lock.from_thread, pytest.raises(LockReentrantError):  # noqa: SIM117
            with task_lock.from_thread:
                pass

    await asyncio.to_thread(sync)


# --- Acquire + Release (elapsed >= min_hold_duration) ---


async def test_tasklock_acquire_release(backend: LockBackend) -> None:
    """Test TaskLock acquires and releases when elapsed >= min_hold_duration."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )

    locked_before = await backend.locked(name=BACKEND_LOCK_NAME)
    async with task_lock:
        locked_inside = await backend.locked(name=BACKEND_LOCK_NAME)
        await sleep(0.01)  # Ensure elapsed > min_hold_duration
    locked_after = await backend.locked(name=BACKEND_LOCK_NAME)

    assert locked_before is False
    assert locked_inside is True
    assert locked_after is False


# --- WouldBlock when already locked ---


async def test_tasklock_would_block(backend: LockBackend) -> None:
    """Test TaskLock raises WouldBlock when already locked by another worker."""
    task_lock_1 = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    task_lock_2 = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_2,
        min_hold_duration=1,
        lease_duration=10,
    )

    async with task_lock_1:
        with pytest.raises(WouldBlock):
            async with task_lock_2:
                pass  # Should not reach here


# --- Lock stays held after exit when elapsed < min_hold_duration ---


async def test_tasklock_stays_locked_when_elapsed_less_than_at_least(
    backend: LockBackend,
) -> None:
    """Test lock stays held after exit when elapsed < min_hold_duration."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=500),
        lease_duration=10,
    )

    async with task_lock:
        pass  # Completes almost instantly (elapsed << 0.5)

    # Lock should still be held
    locked_after = await backend.locked(name=BACKEND_LOCK_NAME)
    assert locked_after is True

    # Wait for min_hold_duration to expire
    await sleep(0.6)
    locked_expired = await backend.locked(name=BACKEND_LOCK_NAME)
    assert locked_expired is False


# --- Lock auto-expires after lease_duration ---


async def test_tasklock_auto_expires(backend: LockBackend) -> None:
    """Test lock auto-expires after lease_duration and raises on release."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=10),
        lease_duration=timedelta(milliseconds=50),
    )

    with pytest.raises(LockNotOwnedError):  # noqa: PT012
        async with task_lock:
            locked_inside = await backend.locked(name=BACKEND_LOCK_NAME)
            assert locked_inside is True
            await sleep(0.1)

    # Lock should have expired by now
    locked_after = await backend.locked(name=BACKEND_LOCK_NAME)
    assert locked_after is False


# --- Same worker can re-enter (re-acquire updates TTL) ---


async def test_tasklock_same_worker_reacquire(backend: LockBackend) -> None:
    """Test same worker can re-acquire (token-based re-entrancy)."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )

    async with task_lock:
        locked = await backend.locked(name=BACKEND_LOCK_NAME)
        assert locked is True
        await sleep(0.01)

    # After release, acquire again
    async with task_lock:
        locked = await backend.locked(name=BACKEND_LOCK_NAME)
        assert locked is True


# --- Warning on expired lock ---


async def test_tasklock_release_expired_raises(
    backend: LockBackend,
) -> None:
    """Test TaskLock raises LockNotOwnedError when lock expired before release."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=10),
        lease_duration=timedelta(milliseconds=50),
    )

    with pytest.raises(LockNotOwnedError):
        async with task_lock:
            await sleep(0.1)  # Wait for lock to expire


# --- Backend errors ---


async def test_tasklock_acquire_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock raises LockAcquireError on backend error during acquire."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
    )
    mocker.patch.object(
        backend, "acquire", side_effect=Exception("Backend Error")
    )

    with pytest.raises(LockAcquireError):
        async with task_lock:
            pass


async def test_tasklock_locked_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock raises LockLockedCheckError on backend error during locked check."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
    )
    mocker.patch.object(
        backend, "locked", side_effect=Exception("Backend Error")
    )

    with pytest.raises(LockLockedCheckError):
        await task_lock.locked()


async def test_tasklock_release_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock raises LockReleaseError on backend error during release."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )

    # Acquire successfully, then fail on release
    with pytest.raises(LockReleaseError):  # noqa: PT012
        async with task_lock:
            await sleep(0.01)  # Ensure elapsed > min_hold_duration
            # Patch release after successful acquire
            mocker.patch.object(
                backend, "release", side_effect=Exception("Backend Error")
            )


async def test_tasklock_reacquire_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock raises LockReleaseError on backend error during re-acquire in exit."""
    min_hold_duration = timedelta(seconds=10)
    lease_duration = timedelta(seconds=60)
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=min_hold_duration,
        lease_duration=lease_duration,
    )

    original_acquire = backend.acquire

    async def fail_on_reacquire(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        # Let initial acquire succeed, fail on re-acquire (shorter duration)
        if duration < lease_duration:
            msg = "Backend Error"
            raise Exception(msg)  # noqa: TRY002
        return await original_acquire(name=name, token=token, duration=duration)

    mocker.patch.object(backend, "acquire", side_effect=fail_on_reacquire)

    with pytest.raises(LockReleaseError):
        async with task_lock:
            pass


async def test_tasklock_state_cleaned_up_after_failed_reacquire(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock clears state even when re-acquire fails with an exception.

    _do_exit() must clear _acquired_at and rotate the nonce before calling
    the backend. This ensures the lock instance is always left in a clean
    state, regardless of backend errors. The TTL (lease_duration) acts
    as deadlock protection for the backend-side lock.
    """
    min_hold_duration = timedelta(seconds=10)
    lease_duration = timedelta(seconds=60)
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=min_hold_duration,
        lease_duration=lease_duration,
    )

    original_acquire = backend.acquire

    async def fail_on_reacquire(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        # Let initial acquire succeed, fail on re-acquire (shorter duration)
        if duration < lease_duration:
            msg = "Transient backend error"
            raise Exception(msg)  # noqa: TRY002
        return await original_acquire(name=name, token=token, duration=duration)

    mocker.patch.object(backend, "acquire", side_effect=fail_on_reacquire)

    # First usage: acquire succeeds, re-acquire in exit fails
    with pytest.raises(LockReleaseError):
        async with task_lock:
            pass

    # State is cleaned up despite the error
    assert task_lock._acquired_at is None


async def test_tasklock_reacquire_lost_raises(
    backend: LockBackend,
    mocker: MockerFixture,
) -> None:
    """Test TaskLock raises LockNotOwnedError when re-acquire returns False."""
    min_hold_duration = timedelta(seconds=10)
    lease_duration = timedelta(seconds=60)
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=min_hold_duration,
        lease_duration=lease_duration,
    )

    original_acquire = backend.acquire

    async def reject_reacquire(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        # Let initial acquire succeed, return None (not acquired) on re-acquire
        if duration < lease_duration:
            return None
        return await original_acquire(name=name, token=token, duration=duration)

    mocker.patch.object(backend, "acquire", side_effect=reject_reacquire)

    with pytest.raises(LockNotOwnedError):
        async with task_lock:
            pass


# --- from_thread ---


async def test_tasklock_from_thread_acquire_release(
    backend: LockBackend,
) -> None:
    """Test TaskLock from thread acquires and releases when elapsed >= min_hold_duration."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )
    locked_before = False
    locked_inside = False
    locked_after = False

    def sync() -> None:
        nonlocal locked_before, locked_inside, locked_after

        locked_before = task_lock.from_thread.locked()
        with task_lock.from_thread:
            locked_inside = task_lock.from_thread.locked()
            time.sleep(0.01)  # Ensure elapsed > min_hold_duration
        locked_after = task_lock.from_thread.locked()

    await asyncio.to_thread(sync)

    assert locked_before is False
    assert locked_inside is True
    assert locked_after is False


async def test_tasklock_from_thread_on_the_event_loop_thread_is_refused(
    backend: LockBackend,
) -> None:
    """A call made from the backend's own loop would wait on itself."""
    task_lock = TaskLock(LOCK_NAME, backend=backend, worker=WORKER_1)

    with pytest.raises(EventLoopDeadlockError, match="`from_thread`"):
        task_lock.from_thread.locked()


async def test_tasklock_from_thread_on_another_loop_is_served(
    backend: LockBackend,
) -> None:
    """Only the backend's own loop would wait on itself."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )

    def enter_on_a_second_loop() -> bool:
        async def inner() -> bool:
            with task_lock.from_thread:
                return task_lock.from_thread.locked()

        return asyncio.run(inner())

    assert await asyncio.to_thread(enter_on_a_second_loop) is True


async def test_tasklock_from_thread_would_block(backend: LockBackend) -> None:
    """Test TaskLock from thread raises WouldBlock when already locked."""
    task_lock_1 = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    task_lock_2 = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_2,
        min_hold_duration=1,
        lease_duration=10,
    )

    def sync() -> None:
        with (
            task_lock_1.from_thread,
            pytest.raises(WouldBlock),
            task_lock_2.from_thread,
        ):
            pass

    await asyncio.to_thread(sync)


async def test_tasklock_from_thread_lets_one_of_two_threads_in(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Two threads entering one task lock at once: one runs, the other would block."""
    # Arrange
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    acquire = backend.acquire

    async def slow_acquire(**kwargs: object) -> int | None:
        await sleep(0.05)
        return await acquire(**kwargs)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    mocker.patch.object(backend, "acquire", side_effect=slow_acquire)
    barrier = threading.Barrier(2)
    entered: list[str] = []
    refused: list[str] = []

    def enter(name: str) -> None:
        barrier.wait()
        try:
            with task_lock.from_thread:
                entered.append(name)
                time.sleep(0.1)
        except WouldBlock:
            refused.append(name)

    # Act
    await asyncio.gather(
        asyncio.to_thread(enter, "a"), asyncio.to_thread(enter, "b")
    )

    # Assert
    assert len(entered) == 1
    assert len(refused) == 1


async def test_tasklock_from_thread_stays_locked(backend: LockBackend) -> None:
    """Test TaskLock from thread stays locked when elapsed < min_hold_duration."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=500),
        lease_duration=10,
    )
    locked_after = False

    def sync() -> None:
        nonlocal locked_after

        with task_lock.from_thread:
            pass  # Completes almost instantly (elapsed << 0.5)
        locked_after = task_lock.from_thread.locked()

    await asyncio.to_thread(sync)

    assert locked_after is True


async def test_tasklock_from_thread_acquire_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock from thread raises LockAcquireError on backend error."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
    )
    mocker.patch.object(
        backend, "acquire", side_effect=Exception("Backend Error")
    )

    def sync() -> None:
        with pytest.raises(LockAcquireError), task_lock.from_thread:
            pass

    await asyncio.to_thread(sync)


async def test_tasklock_from_thread_release_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock from thread raises LockReleaseError on backend error during release."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=1),
        lease_duration=10,
    )

    def sync() -> None:
        with pytest.raises(LockReleaseError):  # noqa: PT012, SIM117
            with task_lock.from_thread:
                time.sleep(0.01)  # Ensure elapsed > min_hold_duration
                mocker.patch.object(
                    backend, "release", side_effect=Exception("Backend Error")
                )

    await asyncio.to_thread(sync)


async def test_tasklock_from_thread_reacquire_backend_error(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """Test TaskLock from thread raises LockReleaseError on backend error during re-acquire."""
    min_hold_duration = timedelta(seconds=10)
    lease_duration = timedelta(seconds=60)
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=min_hold_duration,
        lease_duration=lease_duration,
    )

    original_acquire = backend.acquire

    async def fail_on_reacquire(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        if duration < lease_duration:
            msg = "Backend Error"
            raise Exception(msg)  # noqa: TRY002
        return await original_acquire(name=name, token=token, duration=duration)

    mocker.patch.object(backend, "acquire", side_effect=fail_on_reacquire)

    def sync() -> None:
        with pytest.raises(LockReleaseError), task_lock.from_thread:
            pass

    await asyncio.to_thread(sync)


async def test_tasklock_from_thread_release_expired_raises(
    backend: LockBackend,
) -> None:
    """Test TaskLock from thread raises LockNotOwnedError when lock expired."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=10),
        lease_duration=timedelta(milliseconds=50),
    )

    def sync() -> None:
        with pytest.raises(LockNotOwnedError):  # noqa: SIM117
            with task_lock.from_thread:
                time.sleep(0.1)  # Wait for lock to expire

    await asyncio.to_thread(sync)


async def test_task_lock_config_property(backend: LockBackend) -> None:
    """Test TaskLock config property returns the config."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        min_hold_duration=1,
        lease_duration=10,
    )
    expected_min = timedelta(seconds=1)
    expected_max = timedelta(seconds=10)
    assert task_lock.name == LOCK_NAME
    config = task_lock.config
    assert config.min_hold_duration == expected_min
    assert config.lease_duration == expected_max


async def test_task_lock_exit_without_acquire(backend: LockBackend) -> None:
    """Test TaskLock exit without acquire raises LockNotOwnedError."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        min_hold_duration=1,
        lease_duration=10,
    )
    with pytest.raises(LockNotOwnedError):
        await task_lock.__aexit__(None, None, None)


# --- reconfigure ---


async def test_tasklock_reconfigure_swaps_config(backend: LockBackend) -> None:
    """Reconfigure publishes the new config."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    new_config = task_lock.config.model_copy(
        update={
            "min_hold_duration": timedelta(seconds=2),
            "lease_duration": timedelta(seconds=20),
        },
    )

    await task_lock.reconfigure(new_config)

    assert task_lock.config == new_config


async def test_tasklock_reconfigure_same_config_is_noop(
    backend: LockBackend,
) -> None:
    """Equal configs short-circuit."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    same = task_lock.config.model_copy()

    await task_lock.reconfigure(same)

    assert task_lock.config == same


async def test_tasklock_reconfigure_rejects_worker_change(
    backend: LockBackend,
) -> None:
    """Changing `worker` is not allowed: it is part of the live token."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    new_config = task_lock.config.model_copy(update={"worker": WORKER_2})

    with pytest.raises(SettingsValidationError, match="worker is immutable"):
        await task_lock.reconfigure(new_config)


async def test_tasklock_reconfigure_changes_max_lock_for_next_acquire(
    backend: LockBackend,
    mocker: MockerFixture,
) -> None:
    """Acquire after reconfigure passes the new lease_duration to the backend."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    spy = mocker.spy(backend, "acquire")
    new_config = task_lock.config.model_copy(
        update={"lease_duration": timedelta(seconds=42)}
    )

    await task_lock.reconfigure(new_config)
    async with task_lock:
        pass

    # First call is the entry acquire (uses lease_duration);
    # the second is the exit re-acquire that holds the lock until
    # min_hold_duration elapsed.
    assert spy.call_args_list[0].kwargs["duration"] == timedelta(seconds=42)


async def test_tasklock_reconfigure_rejects_different_config_type(
    backend: LockBackend,
) -> None:
    """The mixin rejects config types different from the current one."""
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )

    with pytest.raises(TypeError, match="TaskLockConfig"):
        await task_lock.reconfigure(LockConfig(worker=WORKER_1))  # ty: ignore[invalid-argument-type]


# --- extend ---


def test_tasklock_refresh_attribute_access_raises_attribute_error() -> None:
    """`TaskLock` extends a lease with `extend()` and has no `refresh()`."""
    # Act & Assert
    with pytest.raises(AttributeError):
        _ = TaskLock.refresh  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_tasklock_extend_when_holding_keeps_the_lock(
    task_lock: TaskLock, backend: LockBackend
) -> None:
    """`extend()` extends the lease when the task is still holding."""
    # Arrange
    async with task_lock:
        # Act
        await task_lock.extend()
        locked = await backend.locked(name=BACKEND_LOCK_NAME)

    # Assert
    assert locked is True


async def test_tasklock_extend_not_holding_raises_lock_not_owned_error(
    task_lock: TaskLock,
) -> None:
    """`extend()` raises LockNotOwnedError when not holding the lock."""
    # Act & Assert
    with pytest.raises(LockNotOwnedError):
        await task_lock.extend()


async def test_tasklock_extend_lease_lost_raises_lock_not_owned_error(
    held_task_lock: TaskLock, backend: LockBackend, mocker: MockerFixture
) -> None:
    """`extend()` raises LockNotOwnedError when the backend reports the lease is gone."""
    # Arrange
    mocker.patch.object(backend, "acquire", return_value=None)

    # Act & Assert
    with pytest.raises(LockNotOwnedError):
        await held_task_lock.extend()


@pytest.mark.parametrize("extend", ["extend", "_extend_held"])
async def test_tasklock_extend_after_a_peer_held_the_lease_raises_lock_not_owned_error(
    backend: LockBackend, extend: str
) -> None:
    """An extension raises LockNotOwnedError once the expired lease passed to a peer."""

    # Arrange
    def short(worker: str) -> TaskLock:
        return TaskLock(
            LOCK_NAME,
            backend=backend,
            worker=worker,
            min_hold_duration=timedelta(milliseconds=10),
            lease_duration=timedelta(milliseconds=20),
        )

    task_lock, peer = short(WORKER_1), short(WORKER_2)
    extended = False

    # Act
    with pytest.raises(LockNotOwnedError):  # noqa: PT012
        async with task_lock:
            await sleep(0.05)
            async with peer:
                pass
            await sleep(0.03)
            await getattr(task_lock, extend)()
            extended = True

    # Assert
    assert not extended
    assert not await backend.locked(name=BACKEND_LOCK_NAME)


@pytest.mark.parametrize("extend", ["extend", "_extend_held"])
async def test_tasklock_extend_after_its_lease_expired_unclaimed_raises_lock_not_owned_error(
    backend: LockBackend, extend: str
) -> None:
    """An extension raises LockNotOwnedError once the lease expired, even with no peer."""
    # Arrange
    task_lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=timedelta(milliseconds=10),
        lease_duration=timedelta(milliseconds=20),
    )
    extended = False

    # Act
    with pytest.raises(LockNotOwnedError):  # noqa: PT012
        async with task_lock:
            await sleep(0.05)
            await getattr(task_lock, extend)()
            extended = True

    # Assert
    assert not extended
    assert not await backend.locked(name=BACKEND_LOCK_NAME)


async def test_tasklock_extend_backend_failure_raises_lock_extend_error(
    held_task_lock: TaskLock, backend: LockBackend, mocker: MockerFixture
) -> None:
    """`extend()` raises LockExtendError when the backend call fails."""
    # Arrange
    mocker.patch.object(backend, "acquire", side_effect=RuntimeError("down"))

    # Act & Assert
    with pytest.raises(LockExtendError):
        await held_task_lock.extend()


async def test_tasklock_extend_held_backend_failure_raises_lock_extend_error(
    held_task_lock: TaskLock, backend: LockBackend, mocker: MockerFixture
) -> None:
    """The extension a task gate runs raises LockExtendError when the backend call fails."""
    # Arrange
    mocker.patch.object(backend, "acquire", side_effect=RuntimeError("down"))

    # Act & Assert
    with pytest.raises(LockExtendError):
        await held_task_lock._extend_held()


async def test_tasklock_extend_held_lease_lost_raises_lock_not_owned_error(
    held_task_lock: TaskLock, backend: LockBackend, mocker: MockerFixture
) -> None:
    """The extension a task gate runs raises LockNotOwnedError when the lease is gone."""
    # Arrange
    mocker.patch.object(backend, "acquire", return_value=None)

    # Act & Assert
    with pytest.raises(LockNotOwnedError):
        await held_task_lock._extend_held()


async def test_tasklock_backend_out_of_context() -> None:
    """A `TaskLock` with no backend and no active app raises `OutOfContextError`."""
    task_lock = TaskLock(
        "out-of-context",
        worker=WORKER_1,
        min_hold_duration=1,
        lease_duration=10,
    )
    with pytest.raises(
        OutOfContextError, match="TaskLock\\('out-of-context'\\)"
    ):
        _ = task_lock.backend


async def test_task_lock_from_thread_unopened_backend_raises() -> None:
    """Worker-thread use before the backend is opened raises a clear error."""
    task_lock = TaskLock("unopened", backend=MemoryLockAdapter())

    def enter() -> None:
        task_lock.from_thread.__enter__()

    with pytest.raises(RuntimeError, match="async with micro:"):
        await asyncio.to_thread(enter)


class _RoundingLockAdapter(MemoryLockAdapter):
    """Memory adapter that keeps every lease longer than asked.

    Stands in for a backend that stores lease times in whole seconds.
    """

    async def acquire(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Acquire with the duration rounded up past what was asked."""
        return await super().acquire(
            name=name, token=token, duration=duration + ROUNDING
        )


ROUNDING = timedelta(milliseconds=500)
HOLD = timedelta(milliseconds=50)


async def test_tasklock_takes_back_its_own_hold_once_it_ran_out() -> None:
    """The instance that set a hold takes it back once it ran out locally.

    A backend that rounds lease times up keeps the hold past
    `min_hold_duration`. Only the instance that set it gets through.
    """
    async with _RoundingLockAdapter() as backend:
        holder = TaskLock(
            LOCK_NAME,
            backend=backend,
            worker=WORKER_1,
            min_hold_duration=HOLD,
            lease_duration=LOCK_AT_MOST_FOR,
        )
        peer = TaskLock(
            LOCK_NAME,
            backend=backend,
            worker=WORKER_2,
            min_hold_duration=HOLD,
            lease_duration=LOCK_AT_MOST_FOR,
        )
        async with holder:
            pass
        await sleep((HOLD * 2).total_seconds())

        with pytest.raises(WouldBlock):
            async with peer:
                pass
        async with holder:
            pass


async def test_tasklock_keeps_its_own_hold_until_it_ran_out(
    backend: LockBackend,
) -> None:
    """The instance that set a hold is refused until it runs out."""
    lock = TaskLock(
        LOCK_NAME,
        backend=backend,
        worker=WORKER_1,
        min_hold_duration=LOCK_AT_LEAST_FOR,
        lease_duration=LOCK_AT_MOST_FOR,
    )
    async with lock:
        pass
    with pytest.raises(WouldBlock):
        async with lock:
            pass


async def test_tasklock_extend_held_refused_when_not_held(
    backend: LockBackend,
) -> None:
    """Extending a lock that is not held raises `LockNotOwnedError`."""
    lock = TaskLock(LOCK_NAME, backend=backend, lease_duration=LOCK_AT_MOST_FOR)
    with pytest.raises(LockNotOwnedError):
        await lock._extend_held()


# --- Names ---

UNSAFE_NAMES = ["has space", "-leading-dash", ":leading-colon", "a" * 201]


@pytest.mark.parametrize("name", UNSAFE_NAMES)
def test_tasklock_unsafe_name_raises_settings_validation_error(
    name: str,
) -> None:
    """A name that is not a valid lock name is refused at construction."""
    # Act / Assert
    with pytest.raises(SettingsValidationError, match="Invalid lock name"):
        TaskLock(name, backend=MemoryLockAdapter())


@pytest.mark.parametrize("name", UNSAFE_NAMES)
def test_tasklock_from_config_unsafe_name_raises_settings_validation_error(
    name: str,
) -> None:
    """`from_config` refuses a name that is not a valid lock name."""
    # Arrange
    config = TaskLockConfig(worker=WORKER_1)

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="Invalid lock name"):
        TaskLock.from_config(name, config, backend=MemoryLockAdapter())


def test_tasklock_without_name_has_no_name() -> None:
    """A `TaskLock` built without a name reports none."""
    # Act
    lock = TaskLock(backend=MemoryLockAdapter())

    # Assert
    assert lock.name is None


async def test_tasklock_without_name_enter_raises_settings_validation_error(
    backend: LockBackend,
) -> None:
    """A standalone `TaskLock` without a name is refused on first use."""
    # Arrange
    lock = TaskLock(backend=backend, worker=WORKER_1)

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="TaskLock has no name"):
        async with lock:
            pass
    assert lock._acquired_at is None


async def test_tasklock_without_name_locked_raises_settings_validation_error(
    backend: LockBackend,
) -> None:
    """Checking a standalone `TaskLock` without a name is refused."""
    # Arrange
    lock = TaskLock(backend=backend)

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="gate"):
        await lock.locked()


async def test_tasklock_without_name_from_thread_raises_settings_validation_error(
    backend: LockBackend,
) -> None:
    """Entering a standalone `TaskLock` without a name from a thread is refused."""
    # Arrange
    lock = TaskLock(backend=backend)

    def enter() -> None:
        lock.from_thread.__enter__()

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="TaskLock has no name"):
        await asyncio.to_thread(enter)


async def test_tasklock_without_name_extend_raises_settings_validation_error(
    backend: LockBackend,
) -> None:
    """Extending a standalone `TaskLock` without a name is refused."""
    # Arrange
    lock = TaskLock(backend=backend)

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="TaskLock has no name"):
        await lock.extend()


async def test_tasklock_two_without_name_do_not_share_a_lock(
    backend: LockBackend,
) -> None:
    """Two standalone `TaskLock`s without a name never share one backend key."""
    # Arrange
    first = TaskLock(backend=backend, worker=WORKER_1)
    second = TaskLock(backend=backend, worker=WORKER_2)

    # Act / Assert
    for lock in (first, second):
        with pytest.raises(SettingsValidationError):
            async with lock:
                pass
    assert await backend.locked(name="tasklock:default") is False


async def test_tasklock_without_name_unopened_from_thread_raises_settings_validation_error() -> (
    None
):
    """A lock without a name is refused before its backend is checked."""
    # Arrange
    lock = TaskLock(backend=MemoryLockAdapter())

    def enter() -> None:
        lock.from_thread.__enter__()

    # Act / Assert
    with pytest.raises(SettingsValidationError, match="TaskLock has no name"):
        await asyncio.to_thread(enter)


_HOLD = timedelta(milliseconds=100)
_ROUNDED_UP = timedelta(seconds=5)


async def test_holder_takes_back_its_own_hold_from_another_task(
    backend: LockBackend, mocker: MockerFixture
) -> None:
    """The instance that set a hold gets back in from another asyncio task once the hold ran out."""
    # Arrange
    acquire = backend.acquire

    async def rounded_up(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        return await acquire(
            name=name, token=token, duration=duration + _ROUNDED_UP
        )

    mocker.patch.object(backend, "acquire", side_effect=rounded_up)
    task_lock = TaskLock(
        LOCK_NAME, backend=backend, min_hold_duration=_HOLD, lease_duration=10
    )

    async def run_once() -> None:
        async with task_lock:
            pass

    await asyncio.create_task(run_once())
    await sleep(_HOLD.total_seconds())

    # Act / Assert
    await asyncio.create_task(run_once())


async def test_enter_cancelled_after_the_grant_leaves_the_lock_free(
    task_lock: TaskLock, backend: LockBackend, mocker: MockerFixture
) -> None:
    """A cancel landing after the backend granted the claim releases it."""
    # Arrange
    acquire = backend.acquire
    applied = asyncio.Event()

    async def slow_answer(
        *, name: str, token: str, duration: timedelta
    ) -> int | None:
        granted = await acquire(name=name, token=token, duration=duration)
        applied.set()
        await sleep(1)
        return granted

    mocker.patch.object(backend, "acquire", side_effect=slow_answer)

    async def enter() -> None:
        async with task_lock:
            pass

    # Act
    task = asyncio.create_task(enter())
    await applied.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Assert
    assert await task_lock.locked() is False
