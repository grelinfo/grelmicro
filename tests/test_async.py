"""Tests for grelmicro._async utilities."""

import asyncio
import contextvars
import functools
import gc
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from grelmicro._async import is_async_callable, run_in_thread, run_to_completion

ANSWER = 42


async def _async_fn() -> None:
    """Plain async function."""


def _sync_fn() -> None:
    """Plain sync function."""


class _AsyncCallable:
    async def __call__(self) -> None:
        """Instance with async __call__."""


class _SyncCallable:
    def __call__(self) -> None:
        """Instance with sync __call__."""


def test_plain_async_function() -> None:
    """A plain async def is detected as async."""
    assert is_async_callable(_async_fn) is True


def test_plain_sync_function() -> None:
    """A plain def is detected as sync."""
    assert is_async_callable(_sync_fn) is False


def test_async_callable_class() -> None:
    """An instance with ``async def __call__`` is async."""
    assert is_async_callable(_AsyncCallable()) is True


def test_sync_callable_class() -> None:
    """An instance with plain ``__call__`` is sync."""
    assert is_async_callable(_SyncCallable()) is False


def test_class_with_async_call_is_not_async() -> None:
    """Calling a class builds an instance, so the class itself is sync."""
    assert is_async_callable(_AsyncCallable) is False


def test_partial_of_async_is_async() -> None:
    """``functools.partial(async_fn)`` is detected as async."""
    assert is_async_callable(functools.partial(_async_fn)) is True


def test_nested_partial_of_async_is_async() -> None:
    """Nested partials unwrap recursively."""
    assert (
        is_async_callable(functools.partial(functools.partial(_async_fn)))
        is True
    )


def test_partial_of_sync_is_sync() -> None:
    """``functools.partial`` of a sync function stays sync."""
    assert is_async_callable(functools.partial(_sync_fn)) is False


async def test_sleep_or_stop_returns_false_on_timeout() -> None:
    """With no stop set, the full interval elapses and returns False."""
    from grelmicro._async import sleep_or_stop  # noqa: PLC0415

    assert await sleep_or_stop(0.01, asyncio.Event()) is False


async def test_sleep_or_stop_returns_true_when_already_set() -> None:
    """A stop already set returns True without sleeping."""
    from grelmicro._async import sleep_or_stop  # noqa: PLC0415

    stop = asyncio.Event()
    stop.set()
    assert await sleep_or_stop(60, stop) is True


async def test_sleep_or_stop_wakes_on_stop_during_wait() -> None:
    """A stop set during the wait wakes early and returns True."""
    from grelmicro._async import sleep_or_stop  # noqa: PLC0415

    stop = asyncio.Event()

    async def trip() -> None:
        await asyncio.sleep(0.01)
        stop.set()

    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as tg:
            tg.create_task(trip())
            assert await sleep_or_stop(60, stop) is True


async def test_sleep_or_stop_none_is_plain_sleep() -> None:
    """A None stop behaves like asyncio.sleep and returns False."""
    from grelmicro._async import sleep_or_stop  # noqa: PLC0415

    assert await sleep_or_stop(0.01, None) is False


async def test_run_to_completion_returns_the_result() -> None:
    """Uncancelled, the work's result comes back."""

    async def work() -> int:
        return ANSWER

    assert await run_to_completion(work(), what="work") == ANSWER


async def test_run_to_completion_raises_the_work_error() -> None:
    """Uncancelled, the work's error is raised."""

    async def work() -> None:
        msg = "work failed"
        raise ValueError(msg)

    with pytest.raises(ValueError, match="work failed"):
        await run_to_completion(work(), what="work")


async def test_run_to_completion_finishes_before_the_cancel() -> None:
    """Cancelled twice, the caller still waits for the work, then is cancelled."""
    resume = asyncio.Event()
    done: list[bool] = []

    async def work() -> None:
        await resume.wait()
        done.append(True)

    task = asyncio.create_task(run_to_completion(work(), what="work"))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert done == [True]


async def test_run_to_completion_keeps_an_outer_timeout() -> None:
    """An enclosing `asyncio.timeout` still reports its timeout once the work ends."""

    async def work() -> None:
        await asyncio.sleep(0.05)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await run_to_completion(work(), what="work")


async def test_run_to_completion_keeps_the_cancel_over_a_work_error() -> None:
    """A cancel the caller received wins over an error the work raises after it."""
    resume = asyncio.Event()

    async def work() -> None:
        await resume.wait()
        msg = "work failed"
        raise ValueError(msg)

    task = asyncio.create_task(run_to_completion(work(), what="work"))
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task


_REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("request_id")
"""A context variable the caller sets before `run_in_thread`."""


async def test_run_in_thread_runs_in_a_copy_of_the_caller_context() -> None:
    """The thread sees the caller's context variables, and its writes stay there."""
    # Arrange
    _REQUEST_ID.set("caller")

    def read_then_write() -> str:
        seen = _REQUEST_ID.get("unset")
        _REQUEST_ID.set("thread")
        return seen

    # Act
    seen = await run_in_thread(None, read_then_write)

    # Assert
    assert seen == "caller"
    assert _REQUEST_ID.get() == "caller"


async def test_run_in_thread_uses_the_given_executor() -> None:
    """A given executor runs the call on one of its own threads."""
    # Arrange
    with ThreadPoolExecutor(
        max_workers=1, thread_name_prefix="private"
    ) as executor:
        # Act
        name = await run_in_thread(
            executor, lambda: threading.current_thread().name
        )

    # Assert
    assert name.startswith("private")


async def test_run_in_thread_forwards_arguments() -> None:
    """Positional and keyword arguments reach the call."""

    # Arrange
    def add(a: int, *, b: int) -> int:
        return a + b

    # Act
    total = await run_in_thread(None, add, 40, b=2)

    # Assert
    assert total == ANSWER


def _never_retrieved(seen: list[dict[str, object]]) -> list[dict[str, object]]:
    """Return the loop reports that a task's error was never read."""
    return [c for c in seen if "never retrieved" in str(c.get("message", ""))]


async def test_run_to_completion_reads_a_work_error_the_cancel_hides(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A work error after the caller's cancel is read, and logged once."""
    loop = asyncio.get_running_loop()
    seen: list[dict[str, object]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: seen.append(context))
    resume = asyncio.Event()

    async def work() -> None:
        await resume.wait()
        msg = "work failed with a detail that stays out of the log"
        raise ValueError(msg)

    try:
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            task = asyncio.create_task(
                run_to_completion(work(), what="release of lock 'cart'")
            )
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            del task
            gc.collect()
            await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)

    assert _never_retrieved(seen) == []
    records = [r for r in caplog.records if r.name.startswith("grelmicro")]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    message = records[0].getMessage()
    assert "release of lock 'cart'" in message
    assert "ValueError" in message
    assert "detail that stays out" not in message


async def test_run_to_completion_logs_nothing_when_the_work_succeeds(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cancel over work that ends well logs nothing."""
    resume = asyncio.Event()

    async def work() -> None:
        await resume.wait()

    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        task = asyncio.create_task(run_to_completion(work(), what="anything"))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert [r for r in caplog.records if r.name.startswith("grelmicro")] == []


async def test_run_to_completion_names_unnamed_work_by_its_function(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With no `what`, the warning names the coroutine function."""
    resume = asyncio.Event()

    async def rollback_the_batch() -> None:
        await resume.wait()
        raise OSError

    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        task = asyncio.create_task(
            run_to_completion(rollback_the_batch(), what="rollback_the_batch")
        )
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    (record,) = [r for r in caplog.records if r.name.startswith("grelmicro")]
    assert "rollback_the_batch" in record.getMessage()
    assert "OSError" in record.getMessage()
