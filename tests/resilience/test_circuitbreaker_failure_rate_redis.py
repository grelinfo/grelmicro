"""Tests for the failure-rate algorithm on Redis and Valkey."""

import asyncio
from collections.abc import AsyncGenerator, Generator

import pytest
from testcontainers.community.redis import RedisContainer

from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.valkey import ValkeyProvider
from grelmicro.resilience import CircuitBreaker, CircuitBreakerState
from grelmicro.resilience.circuitbreaker.redis import RedisCircuitBreakerAdapter
from tests._redis_cluster import CLUSTERS, cluster_provider, unique_prefix
from tests.resilience._failure_rate import (
    PAST_RESET,
    RESET_TIMEOUT,
    SCENARIOS,
    Scenario,
    breaker,
    calls,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(30)]

MAX_STORED = 1 + 3 * 3
"""Integers a three-second window stores at most: the width, three triples."""


@pytest.fixture(scope="module")
def container() -> Generator[RedisContainer]:
    """Docker container running Redis."""
    with RedisContainer() as redis_container:
        yield redis_container


@pytest.fixture(scope="module")
def valkey_container() -> Generator[RedisContainer]:
    """Docker container running Valkey."""
    with RedisContainer(image="valkey/valkey:8.1") as valkey_container:
        yield valkey_container


@pytest.fixture(params=["redis", "valkey", *CLUSTERS])
async def backend(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[RedisCircuitBreakerAdapter]:
    """Redis circuit breaker adapter on its own keyspace."""
    if request.param == "redis":
        container: RedisContainer = request.getfixturevalue("container")
        provider = RedisProvider(
            f"redis://localhost:{container.get_exposed_port(6379)}/0"
        )
    elif request.param == "valkey":
        valkey: RedisContainer = request.getfixturevalue("valkey_container")
        provider = ValkeyProvider(
            f"redis://localhost:{valkey.get_exposed_port(6379)}/0"
        )
    else:
        provider = cluster_provider(request, request.param)
    async with (
        provider,
        RedisCircuitBreakerAdapter(
            provider=provider, prefix=unique_prefix()
        ) as adapter,
    ):
        yield adapter


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_scenario(
    scenario: Scenario, backend: RedisCircuitBreakerAdapter
) -> None:
    """The Redis adapter runs every failure-rate scenario on its clock."""
    await scenario(backend, _sleep)


def _key(backend: RedisCircuitBreakerAdapter, name: str) -> str:
    return f"{backend._key_prefix}{name}"


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


async def test_stored_window_stays_bounded(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A busy circuit stores one triple per bucket, never more."""
    # Arrange
    cb = breaker(backend, name="busy", window=3, minimum_calls=1000)

    # Act
    for _ in range(10):
        await calls(cb, "SF")
        await asyncio.sleep(0.5)

    # Assert
    stored = await backend.provider.client.hget(
        _key(backend, "busy"), "fr_window"
    )
    assert stored is not None
    assert len(_text(stored).split(",")) <= MAX_STORED


async def test_window_shares_the_hash_and_its_lifetime(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """The window lives in the circuit's hash, which keeps a lifetime."""
    cb = breaker(backend, name="ttl")

    await calls(cb, "SF")

    client = backend.provider.client
    assert await client.hexists(_key(backend, "ttl"), "fr_window")
    assert await client.ttl(_key(backend, "ttl")) > 0


async def test_a_consecutive_count_breaker_on_the_same_name_shares_the_state(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A replica still on consecutive-count obeys the open circuit.

    It is what a replica of an earlier release runs during a rolling
    deploy that switches the algorithm. Its close drops the hash, so the
    window starts empty again.
    """
    # Arrange
    rate = breaker(backend, name="switch")
    count = CircuitBreaker.consecutive_count(
        "switch",
        error_threshold=5,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
        env_load=False,
    )
    await calls(rate, "FFFF")

    # Act
    await calls(count, "S")
    refused = count.state
    await asyncio.sleep(PAST_RESET)
    await calls(count, "S")

    # Assert
    assert refused is CircuitBreakerState.OPEN
    assert count.state is CircuitBreakerState.CLOSED
    client = backend.provider.client
    assert not await client.hexists(_key(backend, "switch"), "fr_window")
    await calls(rate, "FFF")
    assert rate.state is CircuitBreakerState.CLOSED, "3 calls since the close"


async def test_a_consecutive_count_circuit_stores_no_window(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """Consecutive-count writes the same fields as before."""
    count = CircuitBreaker.consecutive_count(
        "count", error_threshold=5, backend=backend, env_load=False
    )

    await calls(count, "FF")

    fields = await backend.provider.client.hkeys(_key(backend, "count"))
    assert "fr_window" not in {_text(field) for field in fields}
