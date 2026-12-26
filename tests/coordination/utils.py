"""Test utilities for Lock."""

import asyncio
import time
from asyncio import Event
from datetime import timedelta

from grelmicro.coordination._base import BaseLock
from tests.task._helpers import cancel_group


async def wait_first_acquired(locks: list[BaseLock]) -> None:
    """Wait for the first lock to be acquired."""

    async def wrapper(lock: BaseLock, event: Event) -> None:
        """Send event when lock is acquired."""
        await asyncio.wait_for(lock.acquire(), 1)
        event.set()

    async def _run() -> None:
        async with asyncio.TaskGroup() as task_group:
            event = Event()
            for lock in locks:
                task_group.create_task(wrapper(lock, event))
            await event.wait()
            cancel_group(task_group)

    await asyncio.wait_for(_run(), 1)


LONG_LEASE = timedelta(seconds=30)
"""A lease no timed check outlives, for warming a backend up."""


async def sleep_until(deadline: float) -> None:
    """Sleep until `deadline`, a `time.monotonic()` reading, if it is ahead.

    A check timed from a lease's start must not sleep a negative delay when
    a slow call already used the time up.
    """
    await asyncio.sleep(max(0.0, deadline - time.monotonic()))
