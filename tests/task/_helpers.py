"""Shared test helpers for task and sync tests."""

from __future__ import annotations

import asyncio
import time
import types
from collections.abc import Callable, Coroutine
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from grelmicro.clock import VirtualClock

if TYPE_CHECKING:
    from pytest_mock import MockFixture

ReadyTask = Callable[..., Coroutine[Any, Any, Any]]


async def start_task(
    tg: asyncio.TaskGroup,
    task: ReadyTask,
    *args: Any,  # noqa: ANN401
    **kwargs: Any,  # noqa: ANN401
) -> asyncio.Task[Any]:
    """Schedule ``task(ready=Future, *args, **kwargs)`` and await readiness."""
    loop = asyncio.get_running_loop()
    ready: asyncio.Future[None] = loop.create_future()
    handle = tg.create_task(task(*args, ready=ready, **kwargs))
    await ready
    return handle


def cancel_group(tg: asyncio.TaskGroup) -> None:
    """Cancel every still-running child task in the group."""
    for child in list(tg._tasks):
        child.cancel()


VIRTUAL_STEP = 0.001
"""How far the virtual clock moves per event loop turn, in seconds."""

VIRTUAL_WAIT = "virtual-sleep-or-stop"
"""The name of the tasks a `sleep_or_stop_on` wait runs."""


def sleep_or_stop_on(
    clock: VirtualClock,
) -> Callable[[float, asyncio.Event | None], Coroutine[Any, Any, bool]]:
    """Return a `sleep_or_stop` that sleeps on `clock` and wakes on `stop`."""

    async def sleep_or_stop(seconds: float, stop: asyncio.Event | None) -> bool:
        if stop is None:
            await clock.sleep(seconds)
            return False
        if stop.is_set():
            return True
        waits = {
            asyncio.create_task(stop.wait(), name=VIRTUAL_WAIT),
            asyncio.create_task(clock.sleep(seconds), name=VIRTUAL_WAIT),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return stop.is_set()

    return sleep_or_stop


def run_on_virtual_time(mocker: MockFixture) -> VirtualClock:
    """Run the task loop, claim extension, task lock and memory backend on a virtual clock.

    Lease expiry, extension waits, retry deadlines and the interval sleep
    then depend on the clock the test advances, never on how fast the
    machine runs.
    """
    clock = VirtualClock()
    mocker.patch(
        "grelmicro.task._interval.sleep_or_stop", sleep_or_stop_on(clock)
    )
    mocker.patch(
        "grelmicro.task._interval.time",
        types.SimpleNamespace(monotonic=clock.monotonic, time=time.time),
    )
    mocker.patch("grelmicro.coordination.tasklock.monotonic", clock.monotonic)
    mocker.patch("grelmicro.coordination.memory.monotonic", clock.monotonic)
    return clock


async def advance(clock: VirtualClock, seconds: float) -> None:
    """Move `clock` forward by `seconds`, one `VIRTUAL_STEP` per loop turn."""
    end = clock.monotonic() + seconds
    while clock.monotonic() < end:
        await clock.advance(VIRTUAL_STEP)


async def run_virtually[T](
    clock: VirtualClock, work: Coroutine[Any, Any, T], *, limit: float = 60.0
) -> T:
    """Await `work` while moving `clock` forward one step per loop turn.

    Raises:
        TimeoutError: If `work` still runs `limit` virtual seconds later.
            It is cancelled first.
    """
    run = asyncio.create_task(work)
    end = clock.monotonic() + limit
    while not run.done():
        if clock.monotonic() >= end:
            run.cancel()
            with suppress(asyncio.CancelledError):
                await run
            msg = f"still running after {limit} virtual seconds"
            raise TimeoutError(msg)
        await clock.advance(VIRTUAL_STEP)
    return await run
