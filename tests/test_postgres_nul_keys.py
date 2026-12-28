"""Every Postgres store that takes a caller's key takes one with a NUL.

Postgres text cannot hold the NUL character, which the other backends
take. A store keys its rows on the stored form of such a key instead. The
first test lists every Postgres store, so a new one cannot miss this: it
must come with a scenario here, or be listed with its reason.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Generator
from datetime import timedelta

import pytest
from pydantic import BaseModel

from grelmicro.cache.postgres import PostgresCacheAdapter
from grelmicro.coordination.postgres import (
    PostgresLeaderElectionAdapter,
    PostgresLockAdapter,
    PostgresReadWriteLockAdapter,
    PostgresScheduleAdapter,
    PostgresSemaphoreAdapter,
)
from grelmicro.idempotency import Idempotency
from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter
from grelmicro.outbox.postgres import PostgresOutboxAdapter
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience import ConsecutiveCountConfig, SlidingWindowConfig
from grelmicro.resilience.circuitbreaker.postgres import (
    PostgresCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.postgres import PostgresRateLimiterAdapter
from grelmicro.task.postgres import PostgresJobAdapter
from tests._postgres import postgres_stores

type Scenario = Callable[[PostgresProvider], Awaitable[None]]


class _Answer(BaseModel):
    """What an idempotent call returns."""

    value: int


async def _cache(provider: PostgresProvider) -> None:
    async with PostgresCacheAdapter(
        provider=provider, table_name="nul_cache"
    ) as cache:
        await cache.set(key="k\x00a", value=b"a", ttl=timedelta(seconds=60))
        assert await cache.get(key="k\x00a") == b"a"
        assert await cache.get(key="k\x00b") is None


async def _rate_limiter(provider: PostgresProvider) -> None:
    async with PostgresRateLimiterAdapter(
        provider=provider, table_name="nul_rate_limiter"
    ) as adapter:
        strategy = adapter.bind(SlidingWindowConfig(limit=1, window=60))
        assert (await strategy.acquire(key="k\x00a", cost=1)).allowed
        assert not (await strategy.acquire(key="k\x00a", cost=1)).allowed
        assert (await strategy.acquire(key="k\x00b", cost=1)).allowed


async def _idempotency(provider: PostgresProvider) -> None:
    async with PostgresIdempotencyAdapter(
        provider=provider, table_name="nul_idempotency"
    ) as store:
        orders = Idempotency[_Answer]("orders", backend=store)
        ran: list[int] = []

        async def once(value: int, key: str) -> _Answer:
            async def work() -> _Answer:
                ran.append(value)
                return _Answer(value=value)

            async with (
                provider.client.acquire() as conn,
                conn.transaction(),
            ):
                return await orders.run_within(conn, key, work)

        assert await once(1, "k\x00a") == _Answer(value=1)
        assert await once(2, "k\x00a") == _Answer(value=1)
        assert await once(3, "k\x00b") == _Answer(value=3)
        assert ran == [1, 3]


async def _circuit_breaker(provider: PostgresProvider) -> None:
    async with PostgresCircuitBreakerAdapter(
        provider=provider, table_name="nul_circuit_breaker"
    ) as adapter:
        config = ConsecutiveCountConfig(error_threshold=1, reset_timeout=60)
        failing = adapter.bind(name="api:k\x00a", config=config)
        other = adapter.bind(name="api:k\x00b", config=config)
        await failing.record_outcome(success=False)
        assert await failing.try_acquire() is False
        assert await other.try_acquire() is True


_LEASE = timedelta(seconds=60)
_DUE = 100.0
"""The UTC epoch of a schedule fire."""


async def _lock(provider: PostgresProvider) -> None:
    async with PostgresLockAdapter(
        provider=provider, table_name="nul_lock"
    ) as lock:
        fence = await lock.acquire(
            name="k\x00a", token="t\x00a", duration=_LEASE
        )
        assert fence is not None
        assert await lock.owned(name="k\x00a", token="t\x00a")
        assert not await lock.owned(name="k\x00a", token="t\x00b")
        assert not await lock.locked(name="k\x00b")
        assert await lock.release(name="k\x00a", token="t\x00a")
        assert not await lock.locked(name="k\x00a")


async def _read_write_lock(provider: PostgresProvider) -> None:
    async with PostgresReadWriteLockAdapter(
        provider=provider, table_name="nul_read_write_lock"
    ) as lock:
        generation = await lock.acquire_read(
            name="k\x00a", token="t\x00a", duration=_LEASE
        )
        assert generation is not None
        assert await lock.owned_read(name="k\x00a", token="t\x00a")
        assert not await lock.owned_read(name="k\x00a", token="t\x00b")
        assert not await lock.owned_read(name="k\x00b", token="t\x00a")
        assert await lock.release_read(name="k\x00a", token="t\x00a")
        assert not await lock.owned_read(name="k\x00a", token="t\x00a")


async def _schedule(provider: PostgresProvider) -> None:
    async with PostgresScheduleAdapter(
        provider=provider, table_name="nul_schedule"
    ) as schedule:
        assert await schedule.claim("s\x00a", _DUE)
        assert not await schedule.claim("s\x00a", _DUE)
        assert await schedule.last_fired("s\x00a") == _DUE
        assert await schedule.last_fired("s\x00b") is None


async def _leader_election(provider: PostgresProvider) -> None:
    async with PostgresLeaderElectionAdapter(
        provider=provider, table_name="nul_leader_election"
    ) as election:
        record = await election.acquire_or_renew(
            name="k\x00a", token="t\x00a", duration=_LEASE
        )
        assert record.holder == "t\x00a"
        current = await election.get(name="k\x00a")
        assert current is not None
        assert current.holder == "t\x00a"
        assert await election.get(name="k\x00b") is None
        assert await election.release(name="k\x00a", token="t\x00a")


async def _semaphore(provider: PostgresProvider) -> None:
    async with PostgresSemaphoreAdapter(
        provider=provider, table_name="nul_semaphore"
    ) as semaphore:
        assert await semaphore.acquire_permit(
            name="k\x00a", token="t\x00a", limit=1, duration=_LEASE
        )
        assert not await semaphore.acquire_permit(
            name="k\x00a", token="t\x00b", limit=1, duration=_LEASE
        )
        assert await semaphore.acquire_permit(
            name="k\x00b", token="t\x00b", limit=1, duration=_LEASE
        )
        assert await semaphore.owns_permit(name="k\x00a", token="t\x00a")
        assert not await semaphore.owns_permit(name="k\x00a", token="t\x00b")
        assert await semaphore.renew_permit(
            name="k\x00a", token="t\x00a", duration=_LEASE
        )
        assert await semaphore.permits_held(name="k\x00a") == 1
        assert await semaphore.release_permit(name="k\x00a", token="t\x00a")
        assert await semaphore.permits_held(name="k\x00a") == 0
        assert await semaphore.permits_held(name="k\x00b") == 1


async def _job(provider: PostgresProvider) -> None:
    async with PostgresJobAdapter(
        provider=provider, table_name="nul_job"
    ) as jobs:
        submitted = await jobs.submit(
            name="reports",
            job_id="j-a",
            owner="o\x00a",
            payload="{}",
            context={},
            max_queued=None,
            max_wait=None,
            max_run=None,
            keep=timedelta(hours=1),
            max_kept_succeeded=None,
            max_kept_failed=None,
            start_as=None,
            lease=_LEASE,
        )
        assert submitted.record is not None
        found = await jobs.get(name="reports", job_id="j-a", owner="o\x00a")
        assert found is not None
        assert found.id == "j-a"
        assert (
            await jobs.get(name="reports", job_id="j-a", owner="o\x00b") is None
        )
        assert (
            await jobs.get(name="reports", job_id="j-a\x00", owner="o\x00a")
            is None
        )


NUL_KEY_SCENARIOS: dict[type, Scenario] = {
    PostgresCacheAdapter: _cache,
    PostgresRateLimiterAdapter: _rate_limiter,
    PostgresIdempotencyAdapter: _idempotency,
    PostgresCircuitBreakerAdapter: _circuit_breaker,
    PostgresLockAdapter: _lock,
    PostgresReadWriteLockAdapter: _read_write_lock,
    PostgresScheduleAdapter: _schedule,
    PostgresLeaderElectionAdapter: _leader_election,
    PostgresSemaphoreAdapter: _semaphore,
    PostgresJobAdapter: _job,
}
"""A round trip of a key with a NUL, by store."""

EXEMPT: dict[type, str] = {
    PostgresOutboxAdapter: (
        "Stores a message's topic, key and dedup key to hand them back to "
        "its handler, so a stored form would change what the handler reads."
    ),
}
"""Stores that keep a caller's text as it is, and why."""


def test_every_postgres_store_is_checked_for_nul_keys() -> None:
    """Each Postgres store has a NUL key scenario, or is listed with its reason."""
    listed = set(NUL_KEY_SCENARIOS) | set(EXEMPT)

    assert postgres_stores() == listed


@pytest.fixture(scope="module")
def url() -> Generator[str]:
    """Start Postgres."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


@pytest.mark.integration
@pytest.mark.timeout(120, func_only=True)
@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(fn, id=cls.__name__)
        for cls, fn in NUL_KEY_SCENARIOS.items()
    ],
)
async def test_store_takes_a_key_with_a_nul(
    url: str, scenario: Scenario
) -> None:
    """A key with a NUL is stored, found again, and kept apart from others."""
    async with PostgresProvider(url) as provider:
        await scenario(provider)
