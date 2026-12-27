"""Every Postgres store that takes a caller's key takes one with a NUL.

Postgres text cannot hold the NUL character, which the other backends
take. A store keys its rows on the stored form of such a key instead. The
first test lists every Postgres store, so a new one cannot miss this: it
must come with a scenario here, or be listed with its reason.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from collections.abc import Awaitable, Callable, Generator
from datetime import timedelta

import pytest
from pydantic import BaseModel

import grelmicro
from grelmicro.cache.postgres import PostgresCacheAdapter
from grelmicro.coordination.postgres import (
    PostgresLeaderElectionAdapter,
    PostgresLockAdapter,
    PostgresReadWriteLockAdapter,
    PostgresScheduleAdapter,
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


NUL_KEY_SCENARIOS: dict[type, Scenario] = {
    PostgresCacheAdapter: _cache,
    PostgresRateLimiterAdapter: _rate_limiter,
    PostgresIdempotencyAdapter: _idempotency,
    PostgresCircuitBreakerAdapter: _circuit_breaker,
}
"""A round trip of a key with a NUL, by store."""

NOT_YET: frozenset[type] = frozenset(
    {
        PostgresLockAdapter,
        PostgresReadWriteLockAdapter,
        PostgresScheduleAdapter,
        PostgresLeaderElectionAdapter,
        PostgresJobAdapter,
    }
)
"""Stores whose keys do not take the stored form yet.

Each one moves to `NUL_KEY_SCENARIOS` when it does.
"""

EXEMPT: dict[type, str] = {
    PostgresOutboxAdapter: (
        "Stores a message's topic, key and dedup key to hand them back to "
        "its handler, so a stored form would change what the handler reads."
    ),
}
"""Stores that keep a caller's text as it is, and why."""


def _postgres_stores() -> set[type]:
    """Return every Postgres store class grelmicro defines."""
    stores: set[type] = set()
    for module_info in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
        if not module_info.name.endswith(".postgres"):
            continue
        module = importlib.import_module(module_info.name)
        stores.update(
            cls
            for name, cls in inspect.getmembers(module, inspect.isclass)
            if cls.__module__ == module.__name__
            and name.startswith("Postgres")
            and name.endswith("Adapter")
        )
    return stores


def test_every_postgres_store_is_checked_for_nul_keys() -> None:
    """Each Postgres store has a NUL key scenario, or is listed with its reason."""
    listed = set(NUL_KEY_SCENARIOS) | NOT_YET | set(EXEMPT)

    assert _postgres_stores() == listed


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
