"""Shared async utilities."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
from typing import TYPE_CHECKING, Any, NoReturn, TypeGuard

from grelmicro.errors import EventLoopDeadlockError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from concurrent.futures import Executor

_finishing: set[asyncio.Task[Any]] = set()
"""Tasks `run_to_completion` is waiting on, kept alive until they end."""

_logger = logging.getLogger("grelmicro")


def raise_backend_not_open(what: str) -> NoReturn:
    """Raise for a sync adapter used before its backend captured a loop.

    Call this only on the failure branch of ``if loop is None``. ``what``
    names the caller, for example ``"Lock 'orders'"``.

    Raises:
        RuntimeError: Always.
    """
    msg = (
        f"{what} cannot be used from a worker thread before its backend "
        "is opened. Wrap startup with `async with micro:` or "
        "`async with backend:`."
    )
    raise RuntimeError(msg)


def on_backend_loop(loop: asyncio.AbstractEventLoop) -> bool:
    """Return True when the calling thread is the one running ``loop``.

    A sync adapter hands its work to ``loop`` and blocks on the result,
    which never arrives when the caller is that loop. A caller on another
    loop, or on a thread with no loop at all, is served normally.
    """
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


def raise_event_loop_deadlock(what: str, instead: str) -> NoReturn:
    """Raise for a sync entry point used on the loop that has to serve it.

    Call this only on the failure branch of ``if on_backend_loop(loop)``.
    ``what`` names the caller, for example ``"Lock 'orders' `from_thread`"``.
    ``instead`` is the sentence that tells the caller the way in.

    Raises:
        EventLoopDeadlockError: Always. Not an ``Exception``, so
            ``except Exception``, a retry, and a fallback all pass it
            through.
    """
    msg = (
        f"{what} was used from the event loop that has to do the work, so "
        "the call would wait forever on the loop it is blocking. "
        f"{instead}"
    )
    raise EventLoopDeadlockError(msg)


async def sleep_or_stop(seconds: float, stop: asyncio.Event | None) -> bool:
    """Sleep up to ``seconds``, waking early when ``stop`` is set.

    Returns ``True`` when a stop was requested (either already set or
    raised during the wait), so a background loop can break and unwind
    cleanly. Returns ``False`` when the full interval elapsed and the
    loop should run again. With ``stop`` of ``None`` this is a plain
    ``asyncio.sleep`` that always returns ``False``.
    """
    if stop is None:
        await asyncio.sleep(seconds)
        return False
    if stop.is_set():
        return True
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        return False
    return True


async def run_to_completion[T](
    work: Coroutine[Any, Any, T], *, what: str | None = None
) -> T:
    """Await `work` to its end, even when the caller is cancelled meanwhile.

    `work` runs as a task of its own, and the caller keeps waiting for it
    through every cancellation delivered in the meantime. Once `work` has
    ended, a cancellation the caller received is raised, whatever `work`
    returned or raised. Otherwise its result is returned, or its error
    raised.

    An error `work` raised under such a cancellation is read, so asyncio
    never reports it as never retrieved, and logged once as a warning on
    the `grelmicro` logger. `what` names the work in that line, such as
    "release of lock 'cart'". It defaults to the coroutine's name. Only the
    error's class and its cause's class are logged, never their text, which
    can hold a value from the backend.

    `work` has to bound its own wait, since nothing here gives up on it.
    """
    task = asyncio.ensure_future(work)
    _finishing.add(task)
    task.add_done_callback(_finishing.discard)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            # Waiting never cancels `task` and never raises its error.
            await asyncio.wait((task,))
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        if not task.cancelled() and (dropped := task.exception()) is not None:
            # A coroutine object has the name of its function at runtime.
            name = what or str(getattr(work, "__qualname__", "work"))
            _log_dropped(name, dropped)
        raise cancelled
    return task.result()


def _log_dropped(what: str, error: BaseException) -> None:
    """Log an error that a cancellation of the caller replaces."""
    cause = error.__cause__ or error.__context__
    _logger.warning(
        "%s failed after its caller was cancelled: %s%s",
        what,
        type(error).__name__,
        f" (cause: {type(cause).__name__})" if cause is not None else "",
    )


async def run_in_thread[**P, T](
    executor: Executor | None,
    func: Callable[P, T],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """Run `func` on a thread of `executor`, in a copy of the caller's context.

    `None` runs it on the event loop's default executor, like
    `asyncio.to_thread`. `func` reads the caller's context variables, and
    its own writes stay in the copy.
    """
    loop = asyncio.get_running_loop()
    context = contextvars.copy_context()
    return await loop.run_in_executor(
        executor, functools.partial(context.run, func, *args, **kwargs)
    )


def is_async_callable(
    obj: Any,  # noqa: ANN401
) -> TypeGuard[Callable[..., Awaitable[Any]]]:
    """Return True if ``obj`` is an async callable.

    Unwraps nested ``functools.partial`` wrappers, then checks both
    the object itself and its ``__call__``, so partials of async
    functions and callable instances with ``async def __call__`` are
    both recognised. A class is not async, since calling it builds an
    instance.

    Narrows like ``inspect.iscoroutinefunction`` does, so a decorator
    picking its wrapper can await what it has just recognised.
    """
    while isinstance(obj, functools.partial):
        obj = obj.func
    return inspect.iscoroutinefunction(obj) or (
        not isinstance(obj, type)
        and callable(obj)
        and inspect.iscoroutinefunction(obj.__call__)
    )
