"""A release that has started finishes on the backend, even when its task is cancelled.

A request whose client disconnects, or a worker shutting down, cancels the
task leaving `async with lock:`. If that cancel abandoned the backend call,
the lease would stay held until it expires and every other holder would wait
for it.
"""

from __future__ import annotations

import ast
import asyncio
import gc
import logging
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

import grelmicro
from grelmicro.coordination.errors import LockReleaseError
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import (
    MemoryLockAdapter,
    MemoryReadWriteLockAdapter,
)
from grelmicro.coordination.readwritelock import ReadWriteLock
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.errors import LockTimeoutError

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Coroutine,
    )

    from pytest_mock import MockerFixture

pytestmark = [pytest.mark.timeout(5)]


@pytest.fixture
async def lock_backend() -> AsyncGenerator[MemoryLockAdapter]:
    """Return an open in-process lock backend."""
    async with MemoryLockAdapter() as backend:
        yield backend


@pytest.fixture
async def rw_backend() -> AsyncGenerator[MemoryReadWriteLockAdapter]:
    """Return an open in-process read-write lock backend."""
    async with MemoryReadWriteLockAdapter() as backend:
        yield backend


def _pause(
    mocker: MockerFixture, backend: object, method: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold `backend.method` until the returned `resume` event is set.

    Returns `(started, resume)`: `started` is set once the call reached
    the backend.
    """
    started = asyncio.Event()
    resume = asyncio.Event()
    original: Callable[..., Awaitable[object]] = getattr(backend, method)

    async def paused(**kwargs: object) -> object:
        started.set()
        await resume.wait()
        return await original(**kwargs)

    mocker.patch.object(backend, method, side_effect=paused)
    return started, resume


async def _cancel_while_releasing(
    body: Callable[[], Coroutine[object, object, None]],
    started: asyncio.Event,
    resume: asyncio.Event,
) -> None:
    """Run `body`, cancel it once its release reached the backend, then resume it."""
    task = asyncio.create_task(body())
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_lock_release_finishes_when_cancelled(
    lock_backend: MemoryLockAdapter, mocker: MockerFixture
) -> None:
    """Leaving `async with lock:` under a cancel still frees the lock."""
    lock = Lock("orders", backend=lock_backend)
    started, resume = _pause(mocker, lock_backend, "release")

    async def body() -> None:
        async with lock:
            pass

    await _cancel_while_releasing(body, started, resume)

    assert not await lock.locked()


async def test_read_release_finishes_when_cancelled(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """Leaving `async with lock.read:` under a cancel still frees the read lease."""
    lock = ReadWriteLock("catalog", backend=rw_backend)
    started, resume = _pause(mocker, rw_backend, "release_read")

    async def body() -> None:
        async with lock.read:
            pass

    await _cancel_while_releasing(body, started, resume)

    async with asyncio.timeout(1), lock.write:
        pass


async def test_write_release_finishes_when_cancelled(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """Leaving `async with lock.write:` under a cancel still frees the write lease."""
    lock = ReadWriteLock("catalog", backend=rw_backend)
    started, resume = _pause(mocker, rw_backend, "release_write")

    async def body() -> None:
        async with lock.write:
            pass

    await _cancel_while_releasing(body, started, resume)

    async with asyncio.timeout(1), lock.read:
        pass


async def test_task_lock_release_finishes_when_cancelled(
    lock_backend: MemoryLockAdapter, mocker: MockerFixture
) -> None:
    """Leaving `async with task_lock:` under a cancel still frees the claim."""
    task_lock = TaskLock(
        "report",
        backend=lock_backend,
        min_hold_duration=timedelta(milliseconds=1),
    )
    started, resume = _pause(mocker, lock_backend, "release")

    async def body() -> None:
        async with task_lock:
            await asyncio.sleep(0.01)

    await _cancel_while_releasing(body, started, resume)

    assert not await task_lock.locked()


async def test_lock_release_is_bounded_by_the_lease(
    lock_backend: MemoryLockAdapter, mocker: MockerFixture
) -> None:
    """A release the backend never answers gives up once the lease is over."""
    lock = Lock(
        "orders",
        backend=lock_backend,
        lease_duration=timedelta(milliseconds=50),
    )
    await lock.acquire()
    never = asyncio.Event()

    async def hang(**_: object) -> bool:
        await never.wait()
        return True

    mocker.patch.object(lock_backend, "release", side_effect=hang)

    with pytest.raises(LockReleaseError):
        await lock.release()


async def test_lock_release_keeps_a_cancel_outside_the_release(
    lock_backend: MemoryLockAdapter,
) -> None:
    """A cancel that lands after the release still cancels the task."""
    lock = Lock("orders", backend=lock_backend)

    async def body() -> None:
        async with lock:
            pass
        await asyncio.Event().wait()

    task = asyncio.create_task(body())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await lock.locked()


async def test_write_intent_is_withdrawn_when_cancelled_twice(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """A writer cancelled while it waits still withdraws its intent, even if cancelled again."""
    lock = ReadWriteLock("catalog", backend=rw_backend, retry_interval=0.001)
    started, resume = _pause(mocker, rw_backend, "cancel_intent")

    async def write() -> None:
        async with lock.write:
            pass

    async with lock.read:
        task = asyncio.create_task(write())
        await asyncio.sleep(0.01)
        task.cancel()
        await started.wait()
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with asyncio.timeout(1), lock.read:
        pass


async def test_read_lease_is_forgotten_when_cancelled_mid_release(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """A task that survives a cancel mid-release holds no read lease after it."""
    lock = ReadWriteLock("catalog", backend=rw_backend)
    started, resume = _pause(mocker, rw_backend, "release_read")
    owned: list[bool] = []

    async def body() -> None:
        try:
            async with lock.read:
                pass
        except asyncio.CancelledError:
            owned.append(await lock.read.owned())
            raise

    await _cancel_while_releasing(body, started, resume)

    assert owned == [False]


async def test_lock_release_past_the_lease_stops_holding(
    lock_backend: MemoryLockAdapter, mocker: MockerFixture
) -> None:
    """A release that ran past the lease no longer counts the task as holder."""
    lock = Lock(
        "orders",
        backend=lock_backend,
        lease_duration=timedelta(milliseconds=50),
    )
    await lock.acquire()
    never = asyncio.Event()

    async def hang(**_: object) -> bool:
        await never.wait()
        return True

    mocker.patch.object(lock_backend, "release", side_effect=hang)

    with pytest.raises(LockReleaseError):
        await lock.release()

    mocker.stopall()
    await lock.acquire()


async def test_read_release_past_the_lease_stops_holding(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """A read release that ran past the lease leaves the task holding nothing."""
    lock = ReadWriteLock(
        "catalog", backend=rw_backend, lease_duration=timedelta(milliseconds=50)
    )
    await lock.read.acquire()
    never = asyncio.Event()

    async def hang(**_: object) -> bool:
        await never.wait()
        return True

    mocker.patch.object(rw_backend, "release_read", side_effect=hang)

    with pytest.raises(LockReleaseError):
        await lock.read.release()

    mocker.stopall()
    await lock.read.acquire()


async def test_task_lock_shortened_hold_finishes_when_cancelled(
    lock_backend: MemoryLockAdapter, mocker: MockerFixture
) -> None:
    """Leaving early under a cancel still shortens the claim to the minimum hold."""
    task_lock = TaskLock(
        "report",
        backend=lock_backend,
        min_hold_duration=timedelta(milliseconds=200),
        lease_duration=60,
    )
    entered = asyncio.Event()
    leave = asyncio.Event()

    async def body() -> None:
        async with task_lock:
            entered.set()
            await leave.wait()

    task = asyncio.create_task(body())
    await entered.wait()
    started, resume = _pause(mocker, lock_backend, "acquire")
    leave.set()
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.3)

    assert not await task_lock.locked()


async def test_write_release_past_the_lease_stops_holding(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """A write release that ran past the lease leaves the task holding nothing."""
    lock = ReadWriteLock(
        "catalog", backend=rw_backend, lease_duration=timedelta(milliseconds=50)
    )
    await lock.write.acquire()
    never = asyncio.Event()

    async def hang(**_: object) -> bool:
        await never.wait()
        return True

    mocker.patch.object(rw_backend, "release_write", side_effect=hang)

    with pytest.raises(LockReleaseError):
        await lock.write.release()

    mocker.stopall()
    await lock.write.acquire()


async def test_write_timeout_with_a_stuck_intent_withdrawal_gives_up(
    rw_backend: MemoryReadWriteLockAdapter, mocker: MockerFixture
) -> None:
    """A withdrawal that hangs past the lease no longer holds the writer back."""
    lock = ReadWriteLock(
        "catalog", backend=rw_backend, lease_duration=timedelta(milliseconds=50)
    )
    await rw_backend.acquire_read(
        name="rwlock:catalog", token="reader", duration=timedelta(seconds=10)
    )
    never = asyncio.Event()

    async def hang(**_: object) -> bool:
        await never.wait()
        return True

    mocker.patch.object(rw_backend, "cancel_intent", side_effect=hang)

    with pytest.raises(LockTimeoutError):
        await lock.write.acquire(timeout=0)


async def test_a_release_that_fails_after_the_cancel_is_logged_with_the_lock(
    lock_backend: MemoryLockAdapter,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancelled acquire whose cleanup release fails warns once, naming the lock.

    The acquire is cancelled while the backend still answers it. Its cleanup
    release then fails. Before, asyncio reported the release task's error as
    never retrieved, with a traceback and no lock name.
    """
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: seen.append(context))
    lock = Lock("cart", backend=lock_backend, lease_duration=5)
    asked = asyncio.Event()
    release_started = asyncio.Event()
    fail_release = asyncio.Event()

    async def slow_acquire(**_kwargs: object) -> int | None:
        asked.set()
        await asyncio.sleep(10)
        return None

    async def failing_release(**_kwargs: object) -> bool:
        release_started.set()
        await fail_release.wait()
        msg = "backend gone"
        raise ConnectionError(msg)

    mocker.patch.object(lock_backend, "acquire", side_effect=slow_acquire)
    mocker.patch.object(lock_backend, "release", side_effect=failing_release)

    try:
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            task = asyncio.create_task(lock.acquire_nowait())
            await asked.wait()
            task.cancel()
            await release_started.wait()
            task.cancel()
            fail_release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            del task
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)

    assert [
        c for c in seen if "never retrieved" in str(c.get("message", ""))
    ] == []
    records = [
        r
        for r in caplog.records
        if r.name.startswith("grelmicro") and r.levelno == logging.WARNING
    ]
    assert len(records) == 1
    assert "'cart'" in records[0].getMessage()
    assert "LockReleaseError" in records[0].getMessage()


async def test_a_failed_release_after_a_cancel_names_the_lock(
    lock_backend: MemoryLockAdapter,
    mocker: MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`release()` cancelled while the backend fails it warns with the lock name."""
    lock = Lock("cart", backend=lock_backend, lease_duration=5)
    await lock.acquire()
    release_started = asyncio.Event()
    fail_release = asyncio.Event()

    async def failing_release(**_kwargs: object) -> bool:
        release_started.set()
        await fail_release.wait()
        msg = "backend gone"
        raise ConnectionError(msg)

    mocker.patch.object(lock_backend, "release", side_effect=failing_release)

    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        task = asyncio.create_task(lock.release())
        await release_started.wait()
        task.cancel()
        fail_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    [record] = [
        r
        for r in caplog.records
        if r.name.startswith("grelmicro") and r.levelno == logging.WARNING
    ]
    assert "lock 'cart'" in record.getMessage()


def _run_to_completion_calls() -> list[tuple[str, ast.Call]]:
    """Return every call of `run_to_completion` in grelmicro, with its place."""
    return [
        (f"{path.name}:{node.lineno}", node)
        for path in sorted(Path(grelmicro.__file__).parent.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_to_completion"
    ]


def test_every_coordination_release_names_its_primitive() -> None:
    """Each call in a coordination pattern passes a `what=` that holds its name.

    A new release path that leaves the name out fails here, so the warning
    for a release error a cancel hides always says which lock it was.
    """
    calls = _run_to_completion_calls()
    assert calls
    unnamed = []
    for place, call in calls:
        what = next((k.value for k in call.keywords if k.arg == "what"), None)
        if what is None:
            unnamed.append(place)
        elif place.split(":")[0] in _PATTERNS:
            names = {
                n.attr for n in ast.walk(what) if isinstance(n, ast.Attribute)
            }
            if "_name" not in names:
                unnamed.append(place)
    assert unnamed == []


_PATTERNS = {
    "lock.py",
    "tasklock.py",
    "semaphore.py",
    "readwritelock.py",
    "leaderelection.py",
    "_hold.py",
}
"""The coordination modules whose releases name the primitive."""


_KINDS = {
    "lock.py": "of lock ",
    "tasklock.py": "of task lock ",
    "semaphore.py": "of semaphore ",
    "readwritelock.py": "of read-write lock ",
    "leaderelection.py": "of leader election ",
    "_hold.py": "of lock ",
}
"""The kind of primitive each module's releases name."""


def test_every_coordination_release_names_the_kind_of_its_primitive() -> None:
    """A task lock's release says task lock, not lock, and so on."""
    wrong = []
    for place, call in _run_to_completion_calls():
        module = place.split(":")[0]
        what = next(k.value for k in call.keywords if k.arg == "what")
        text = "".join(
            n.value
            for n in ast.walk(what)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        )
        if module in _KINDS and _KINDS[module] not in text:
            wrong.append(place)
    assert wrong == []
