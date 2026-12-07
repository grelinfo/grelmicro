"""Find the Postgres idempotency stores a test opened and left open.

An open store runs a cleanup task that sleeps through the clock seam. Left
open past its test, the task stays on the shared event loop, and a later
test that advances a `VirtualClock` far ahead wakes it once for every
interval it skips. That test then stalls for minutes. The suite watches
every store opened during a test and fails the test that leaves one open.
"""

import weakref
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from typing import Any

import pytest

from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter

_opened: weakref.WeakSet[PostgresIdempotencyAdapter] = weakref.WeakSet()
"""The stores opened while a test was being watched."""

_watching: list[bool] = [False]
"""Whether a test is being watched right now."""


@contextmanager
def track_opens() -> Generator[None]:
    """Record each store opened from now on while a test is watched."""
    original: Callable[[PostgresIdempotencyAdapter], Awaitable[Any]] = (
        PostgresIdempotencyAdapter.__aenter__
    )

    async def opening(self: PostgresIdempotencyAdapter) -> Any:  # noqa: ANN401
        opened = await original(self)
        if _watching[0]:
            _opened.add(self)
        return opened

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(PostgresIdempotencyAdapter, "__aenter__", opening)
        yield


@contextmanager
def watching() -> Generator[None]:
    """Watch the stores opened inside the block."""
    _opened.clear()
    _watching[0] = True
    try:
        yield
    finally:
        _watching[0] = False


def left_open() -> list[PostgresIdempotencyAdapter]:
    """Return the watched stores whose cleanup task still runs."""
    return [
        store
        for store in _opened
        if store._janitor_task is not None and not store._janitor_task.done()
    ]


def stop_cleanup(stores: list[PostgresIdempotencyAdapter]) -> None:
    """Cancel the cleanup task of each store, so it cannot stall later tests."""
    for store in stores:
        task = store._janitor_task
        if task is not None:  # pragma: no branch
            task.cancel()
