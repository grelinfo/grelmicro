"""A distributed semaphore must cap holders across processes, not only tasks.

Each worker process runs several tasks that take a permit, record when they
held it, and give it back. The parent sweeps the intervals and fails when
more than `LIMIT` overlap. A second test kills a holder outright and checks
that its permit comes back once its lease ends, and not before.

Intervals are stamped with `time.time()`, the clock every process on the
host shares.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import pytest

from .harness import run_workers

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator
    from multiprocessing.synchronize import Barrier, Event

    from grelmicro.coordination import SemaphoreBackend

    from .harness import Results

pytestmark = [pytest.mark.slow, pytest.mark.timeout(180)]

WORKERS = 4
"""Processes that contend."""

TASKS = 3
"""Tasks in each process."""

ROUNDS = 3
"""Permits each task takes, one after another."""

LIMIT = 3
"""Permits shared by every process."""

HOLD_SECONDS = 0.05
"""How long a task keeps its permit."""

LEASE_SECONDS = 2
"""Lease of the permit the killed holder never gives back."""

NAME = "multiprocess-semaphore"


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("redis", marks=[pytest.mark.integration]),
        pytest.param("postgres", marks=[pytest.mark.integration]),
    ],
    scope="module",
)
def store(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, str]]:
    """Yield a backend kind and the address every process reaches it at."""
    kind = request.param
    if kind == "sqlite":
        yield kind, str(tmp_path_factory.mktemp("semaphore") / "shared.db")
    elif kind == "redis":
        from testcontainers.community.redis import (  # noqa: PLC0415
            RedisContainer,
        )

        with RedisContainer() as container:
            port = container.get_exposed_port(6379)
            yield kind, f"redis://localhost:{port}/0"
    else:
        from testcontainers.community.postgres import (  # noqa: PLC0415
            PostgresContainer,
        )

        with PostgresContainer() as container:
            port = container.get_exposed_port(5432)
            yield kind, f"postgresql://test:test@localhost:{port}/test"


@asynccontextmanager
async def _backend(kind: str, address: str) -> AsyncGenerator[SemaphoreBackend]:
    """Open a provider of `kind` and the semaphore backend on it."""
    if kind == "sqlite":
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteSemaphoreAdapter,
        )
        from grelmicro.providers.sqlite import SQLiteProvider  # noqa: PLC0415

        provider = SQLiteProvider(address)
        adapter = SQLiteSemaphoreAdapter(provider=provider)
    elif kind == "redis":
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisSemaphoreAdapter,
        )
        from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

        provider = RedisProvider(address)
        adapter = RedisSemaphoreAdapter(provider=provider)
    else:
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresSemaphoreAdapter,
        )
        from grelmicro.providers.postgres import (  # noqa: PLC0415
            PostgresProvider,
        )

        provider = PostgresProvider(address)
        adapter = PostgresSemaphoreAdapter(provider=provider)
    async with provider, adapter:
        yield adapter


def take_permits(
    barrier: Barrier, results: Results, kind: str, address: str
) -> None:
    """Run `TASKS` tasks that each take a permit `ROUNDS` times."""
    asyncio.run(_take_permits(barrier, results, kind, address))


async def _take_permits(
    barrier: Barrier, results: Results, kind: str, address: str
) -> None:
    from grelmicro.coordination import Semaphore  # noqa: PLC0415

    async with _backend(kind, address) as backend:
        semaphore = Semaphore(
            NAME, limit=LIMIT, backend=backend, retry_interval=0.005
        )
        barrier.wait()

        async def task() -> None:
            for _ in range(ROUNDS):
                async with semaphore:
                    entered = time.time()
                    await asyncio.sleep(HOLD_SECONDS)
                    results.append((os.getpid(), entered, time.time()))

        await asyncio.gather(*(task() for _ in range(TASKS)))


def _peak(intervals: list[tuple[float, float]]) -> int:
    """Return the most intervals that overlap at any instant."""
    events = sorted(
        [(start, 1) for start, _ in intervals]
        + [(end, -1) for _, end in intervals]
    )
    peak = inside = 0
    for _, step in events:
        inside += step
        peak = max(peak, inside)
    return peak


def test_never_more_than_limit_holders_across_processes(
    store: tuple[str, str],
) -> None:
    """Holders in every process together never exceed `LIMIT`."""
    # Act
    held = run_workers(take_permits, WORKERS, *store, timeout=120)

    # Assert
    assert len(held) == WORKERS * TASKS * ROUNDS
    assert len({pid for pid, _, _ in held}) == WORKERS
    assert _peak([(start, end) for _, start, end in held]) == LIMIT


def hold_and_wait(kind: str, address: str, holding: Event) -> None:
    """Take the only permit, say so, then wait to be killed."""
    asyncio.run(_hold_and_wait(kind, address, holding))


async def _hold_and_wait(kind: str, address: str, holding: Event) -> None:
    from grelmicro.coordination import Semaphore  # noqa: PLC0415

    async with _backend(kind, address) as backend:
        semaphore = Semaphore(
            f"{NAME}-killed",
            limit=1,
            backend=backend,
            lease_duration=LEASE_SECONDS,
        )
        await semaphore.acquire()
        holding.set()
        await asyncio.sleep(120)


async def _wait_for_the_permit(kind: str, address: str) -> tuple[bool, float]:
    """Return whether the permit was free at once, and when it came back."""
    from grelmicro.coordination import Semaphore  # noqa: PLC0415
    from grelmicro.errors import WouldBlockError  # noqa: PLC0415

    async with _backend(kind, address) as backend:
        semaphore = Semaphore(
            f"{NAME}-killed", limit=1, backend=backend, retry_interval=0.01
        )
        free_at_once = True
        try:
            await semaphore.acquire_nowait()
        except WouldBlockError:
            free_at_once = False
        else:  # pragma: no cover
            await semaphore.release()
            return free_at_once, time.monotonic()
        await semaphore.acquire(timeout=LEASE_SECONDS * 5)
        came_back = time.monotonic()
        await semaphore.release()
        return free_at_once, came_back


def test_a_killed_holder_frees_its_permit_after_its_lease(
    store: tuple[str, str],
) -> None:
    """A holder killed with SIGKILL frees its permit when its lease ends."""
    # Arrange
    context = multiprocessing.get_context("spawn")
    holding = context.Event()
    holder = context.Process(target=hold_and_wait, args=(*store, holding))
    holder.start()
    try:
        assert holding.wait(60)
        granted_by = time.monotonic()

        # Act
        assert holder.pid is not None
        os.kill(holder.pid, signal.SIGKILL)
        holder.join(10)
        free_at_once, came_back = asyncio.run(_wait_for_the_permit(*store))
    finally:
        if holder.is_alive():  # pragma: no cover
            holder.kill()
            holder.join(10)

    # Assert
    assert holder.exitcode == -signal.SIGKILL
    assert not free_at_once
    assert LEASE_SECONDS - 0.5 < came_back - granted_by < LEASE_SECONDS + 3
