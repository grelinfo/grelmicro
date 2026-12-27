"""Tests for Redis Circuit Breaker Adapter."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from datetime import timedelta

import pytest
from testcontainers.community.redis import RedisContainer

from grelmicro._duration import microseconds, seconds_to_microseconds
from grelmicro.health import HealthChecks
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.valkey import ValkeyProvider
from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerState,
    CircuitBreakerStrategy,
    ConsecutiveCountConfig,
)
from grelmicro.resilience.circuitbreaker.redis import RedisCircuitBreakerAdapter
from grelmicro.resilience.errors import CircuitBreakerError
from tests._redis_cluster import CLUSTERS, cluster_provider, unique_prefix
from tests.resilience._rounds import (
    ROUND_SCENARIOS,
    ReadRound,
    Scenario,
    each_half_open_round_stores_a_larger_number,
    rounds_never_repeat_across_a_close,
    transitions_keep_the_round,
)

pytestmark = [pytest.mark.timeout(5)]

URL = "redis://:test_password@test_host:1234/0"

RESET_TIMEOUT = timedelta(seconds=5)
"""Cool-down the end-to-end breakers are built with."""


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = RedisProvider(URL)

    backend = RedisCircuitBreakerAdapter(provider=provider)

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_no_provider_builds_implicit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the backend builds its own from env vars."""
    monkeypatch.setenv("REDIS_URL", URL)

    backend = RedisCircuitBreakerAdapter()

    assert backend.provider.url == URL
    assert backend._owns_provider is True


def test_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """`prefix=` comes before the breaker key."""
    monkeypatch.setenv("REDIS_URL", URL)

    backend = RedisCircuitBreakerAdapter(prefix="myapp:")
    strategy = backend.bind(name="pay", config=ConsecutiveCountConfig())

    assert backend._prefix == "myapp:"
    assert strategy._key == "myapp:cb:pay"  # ty: ignore[missing-attribute]


def test_is_shared() -> None:
    """`RedisCircuitBreakerAdapter.is_shared` is True."""
    assert RedisCircuitBreakerAdapter.is_shared is True


def test_bind_rejects_unknown_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bind` raises NotImplementedError on an unknown algorithm kind."""
    monkeypatch.setenv("REDIS_URL", URL)
    backend = RedisCircuitBreakerAdapter()

    class Fake:
        kind = "failure_rate"

    with pytest.raises(NotImplementedError, match="failure_rate"):
        backend.bind(name="x", config=Fake())  # ty: ignore[invalid-argument-type]


# --- Integration tests against a real Redis container ---


LONG_RESET_TIMEOUT = timedelta(hours=1)
"""A cool-down long enough that the lifetime floor must exceed it."""

_INTEGRATION_TIMEOUT = pytest.mark.timeout(30, func_only=True)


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
    """Redis circuit breaker adapter bound to a fresh keyspace per test.

    Valkey and the clusters take a new prefix instead of a flush.
    """
    if request.param in {"valkey", *CLUSTERS}:
        if request.param == "valkey":
            valkey: RedisContainer = request.getfixturevalue("valkey_container")
            port = valkey.get_exposed_port(6379)
            provider = ValkeyProvider(f"redis://localhost:{port}/0")
        else:
            provider = cluster_provider(request, request.param)
        async with (
            provider,
            RedisCircuitBreakerAdapter(
                provider=provider, prefix=unique_prefix()
            ) as adapter,
        ):
            yield adapter
        return
    container: RedisContainer = request.getfixturevalue("container")
    port = container.get_exposed_port(6379)
    provider = RedisProvider(f"redis://localhost:{port}/0")
    async with provider:
        await provider.client.flushdb()
        async with RedisCircuitBreakerAdapter(provider=provider) as adapter:
            yield adapter


def _bind(
    backend: RedisCircuitBreakerAdapter,
    *,
    name: str = "api",
    error_threshold: int = 3,
    success_threshold: int = 2,
    reset_timeout: int | timedelta = 5,
    half_open_capacity: int = 1,
) -> CircuitBreakerStrategy:
    return backend.bind(
        name=name,
        config=ConsecutiveCountConfig(
            error_threshold=error_threshold,
            success_threshold=success_threshold,
            reset_timeout=reset_timeout,
            half_open_capacity=half_open_capacity,
        ),
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_try_acquire_closed_admits(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A fresh breaker admits calls."""
    strategy = _bind(backend)
    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_record_error_opens_at_threshold(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """Reaching the error threshold transitions to OPEN with `opened_at` set."""
    strategy = _bind(backend, error_threshold=3)
    for _ in range(2):
        snapshot = await strategy.record_outcome(success=False)
        assert snapshot.state is CircuitBreakerState.CLOSED

    snapshot = await strategy.record_outcome(success=False)
    assert snapshot.state is CircuitBreakerState.OPEN
    assert snapshot.opened_at > 0
    assert snapshot.consecutive_error_count == 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_open_rejects_until_reset_timeout_elapses(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """OPEN rejects calls until `reset_timeout`, then enters HALF_OPEN."""
    strategy = _bind(backend, reset_timeout=timedelta(milliseconds=500))

    # A long cool-down makes the rejection assert independent of scheduling:
    # a stalled runner cannot let the window elapse between the two calls.
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(seconds=60)
    )
    assert await strategy.try_acquire() is False

    # Re-open with a short cool-down and wait several times past it, so the
    # elapse assert has margin instead of racing a 0.1s gap.
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(milliseconds=100)
    )
    await asyncio.sleep(0.5)

    assert await strategy.try_acquire() is True
    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.HALF_OPEN


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_half_open_admission_cap_enforced_globally(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """N concurrent acquires in HALF_OPEN never exceed `half_open_capacity`."""
    cap = 2
    strategy = _bind(
        backend,
        half_open_capacity=cap,
        reset_timeout=timedelta(milliseconds=100),
    )
    await strategy.transition(desired=CircuitBreakerState.OPEN)
    await asyncio.sleep(0.5)  # 5x the 0.1s cool-down, not a 0.05s race

    results = await asyncio.gather(*(strategy.try_acquire() for _ in range(10)))

    assert sum(results) == cap


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_half_open_admits_next_probe_after_previous_completes(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """`half_open_capacity=1` admits a new probe after the previous one completes."""
    strategy = _bind(backend, half_open_capacity=1, success_threshold=10)
    await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)

    assert await strategy.try_acquire() is True
    await strategy.record_outcome(success=True)
    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_record_success_closes_half_open_at_threshold(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """HALF_OPEN transitions to CLOSED after `success_threshold` successes."""
    strategy = _bind(backend, success_threshold=2)
    await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)

    snapshot = await strategy.record_outcome(success=True)
    assert snapshot.state is CircuitBreakerState.HALF_OPEN

    snapshot = await strategy.record_outcome(success=True)
    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.opened_at == 0
    assert snapshot.consecutive_success_count == 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_transition_to_open_honors_custom_cool_down(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """`transition(OPEN, cool_down=X)` cools down for X, ignoring config.reset_timeout.

    The cool-down runs on the server clock, so the test moves the stored
    open 45 s back instead of waiting: past the 30 s cool-down and short of
    the 60 s reset timeout, on any machine.
    """
    strategy = _bind(backend, reset_timeout=timedelta(seconds=60))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(seconds=30)
    )

    assert await strategy.try_acquire() is False

    await backend.provider.client.hincrbyfloat(
        f"{backend._key_prefix}api", "opened_at", -45
    )

    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_manual_transition_visible_via_get_snapshot(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """`transition` is immediately visible to subsequent `get_snapshot` calls."""
    strategy = _bind(backend)
    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)

    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.FORCED_OPEN

    assert await strategy.try_acquire() is False


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_circuit_breaker_integration_end_to_end(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """`CircuitBreaker` wired to a shared backend opens after threshold errors."""

    class BoomError(Exception):
        pass

    cb = CircuitBreaker.consecutive_count(
        "payments",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )

    for _ in range(2):
        with pytest.raises(BoomError):
            async with cb:
                raise BoomError

    with pytest.raises(CircuitBreakerError) as refused:
        async with cb:
            pass

    assert cb.state is CircuitBreakerState.OPEN
    # Counted on the backend clock that stamped the open, so every replica
    # reports the same wait.
    assert 0 < refused.value.retry_after <= RESET_TIMEOUT.total_seconds()


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_two_breakers_share_state(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """Two `CircuitBreaker` instances with the same name see the same state."""

    class BoomError(Exception):
        pass

    cb_a = CircuitBreaker.consecutive_count(
        "shared",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )
    cb_b = CircuitBreaker.consecutive_count(
        "shared",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )

    for _ in range(2):
        with pytest.raises(BoomError):
            async with cb_a:
                raise BoomError

    with pytest.raises(CircuitBreakerError):
        async with cb_b:
            pass

    assert cb_b.state is CircuitBreakerState.OPEN


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_health_check_reports_open_on_an_idle_replica(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A breaker health check reports open on a replica that made no call."""

    class BoomError(Exception):
        pass

    def make_breaker() -> CircuitBreaker:
        return CircuitBreaker.consecutive_count(
            "shared",
            error_threshold=1,
            success_threshold=1,
            reset_timeout=RESET_TIMEOUT,
            backend=backend,
        )

    with pytest.raises(BoomError):
        async with make_breaker():
            raise BoomError
    idle = make_breaker()
    health = HealthChecks(cache_ttl=0)
    health.add_circuitbreaker(idle)

    report = await health.run()

    assert idle.state is CircuitBreakerState.CLOSED
    result = report["checks"]["circuitbreaker:shared"]
    assert result["status"] == "error"
    assert result["details"] == {"state": "OPEN", "retry_after": 5}


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_state_key_carries_a_lifetime(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A stored circuit expires instead of living forever."""
    strategy = _bind(backend, name="ttl", error_threshold=1)

    await strategy.try_acquire()
    await strategy.record_outcome(success=False)

    ttl = await backend.provider.client.ttl(f"{backend._key_prefix}ttl")

    assert ttl > 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_lifetime_outlasts_the_cool_down(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """The lifetime floor keeps an open circuit from forgetting itself."""
    strategy = _bind(
        backend,
        name="floor",
        error_threshold=1,
        reset_timeout=LONG_RESET_TIMEOUT,
    )

    await strategy.try_acquire()
    await strategy.record_outcome(success=False)

    ttl = await backend.provider.client.ttl(f"{backend._key_prefix}floor")

    assert ttl > LONG_RESET_TIMEOUT.total_seconds()


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_recovered_circuit_stores_nothing(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """Closing on recovery keeps only the round, which reads as CLOSED."""
    strategy = _bind(
        backend,
        name="recover",
        error_threshold=1,
        success_threshold=1,
        reset_timeout=timedelta(milliseconds=10),
    )
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)
    assert await backend.provider.client.exists(f"{backend._key_prefix}recover")

    await asyncio.sleep(0.05)
    await strategy.try_acquire()
    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.CLOSED
    fields = await backend.provider.client.hkeys(
        f"{backend._key_prefix}recover"
    )
    assert [
        field.decode() if isinstance(field, bytes) else field
        for field in fields
    ] == ["ho_round"]


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_reset_stores_nothing(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A manual reset deletes the key rather than storing a CLOSED one."""
    strategy = _bind(backend, name="reset", error_threshold=1)
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)

    await strategy.transition(desired=CircuitBreakerState.CLOSED)

    assert not await backend.provider.client.exists(
        f"{backend._key_prefix}reset"
    )
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.CLOSED


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_forced_states_never_expire(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """An operator hold outlives any lifetime."""
    strategy = _bind(backend, name="forced")

    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)

    ttl = await backend.provider.client.ttl(f"{backend._key_prefix}forced")

    assert ttl == -1
    assert (
        await strategy.get_snapshot()
    ).state is CircuitBreakerState.FORCED_OPEN


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_abandon_returns_the_half_open_slot(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A probe that produced no outcome must not hold its slot."""
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=timedelta(milliseconds=10)
    )
    await strategy.record_outcome(success=False)
    await asyncio.sleep(0.05)

    assert await strategy.try_acquire() is True
    assert await strategy.try_acquire() is False

    await strategy.abandon()

    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_abandon_outside_half_open_changes_nothing(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A closed circuit holds no slot to give back."""
    strategy = _bind(backend)

    await strategy.abandon()

    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.CLOSED


UNDER_A_SECOND = timedelta(milliseconds=300)
"""A cool-down under a second, which rounding to a whole second would break."""

PAST_UNDER_A_SECOND = 0.6
"""Seconds to wait past `UNDER_A_SECOND`, well inside a whole second."""

NOT_WHOLE_MILLISECONDS = timedelta(seconds=1, microseconds=500_001)
"""A reset timeout that is not a whole number of milliseconds."""


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_reset_timeout_under_a_second_refuses_a_probe_before_it_ends(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """An open circuit refuses a probe before its reset timeout ends."""
    # Arrange
    strategy = _bind(backend, error_threshold=1, reset_timeout=UNDER_A_SECOND)
    await strategy.record_outcome(success=False)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is False


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_reset_timeout_under_a_second_admits_a_probe_once_it_ends(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A reset timeout under a second is kept, not rounded to a second."""
    # Arrange
    strategy = _bind(backend, error_threshold=1, reset_timeout=UNDER_A_SECOND)
    await strategy.record_outcome(success=False)
    await asyncio.sleep(PAST_UNDER_A_SECOND)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_cool_down_under_a_second_refuses_a_probe_before_it_ends(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A manual cool-down refuses a probe before it ends."""
    # Arrange
    strategy = _bind(backend, reset_timeout=timedelta(minutes=1))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=UNDER_A_SECOND
    )

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is False


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_cool_down_under_a_second_admits_a_probe_once_it_ends(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A manual cool-down under a second is kept, whatever the config says."""
    # Arrange
    strategy = _bind(backend, reset_timeout=timedelta(minutes=1))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=UNDER_A_SECOND
    )
    await asyncio.sleep(PAST_UNDER_A_SECOND)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_stores_reset_timeout_to_the_microsecond(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """The stored cool-down is the exact microseconds asked, in seconds."""
    # Arrange
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=NOT_WHOLE_MILLISECONDS
    )

    # Act
    await strategy.record_outcome(success=False)

    # Assert
    stored = await backend.provider.client.hget(
        f"{backend._key_prefix}api", "cool_down"
    )
    assert seconds_to_microseconds(float(stored)) == microseconds(
        NOT_WHOLE_MILLISECONDS
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_redis_circuit_breaker_reads_a_circuit_opened_by_the_previous_version(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A circuit stored in float seconds by the previous version stays open."""
    # Arrange
    client = backend.provider.client
    seconds, micros = await client.time()
    await client.hset(
        f"{backend._key_prefix}api",
        mapping={
            "state": "OPEN",
            "opened_at": seconds + micros / 1_000_000,
            "cool_down": RESET_TIMEOUT.total_seconds(),
        },
    )
    strategy = _bind(backend, reset_timeout=RESET_TIMEOUT)

    # Act
    snapshot = await strategy.get_snapshot()

    # Assert
    assert snapshot.state is CircuitBreakerState.OPEN
    assert 0 < snapshot.retry_after <= RESET_TIMEOUT.total_seconds()


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
@pytest.mark.parametrize("scenario", ROUND_SCENARIOS)
async def test_an_outcome_counts_only_in_the_round_that_admitted_it(
    backend: RedisCircuitBreakerAdapter,
    scenario: Scenario,
) -> None:
    """A call that ends after its circuit moved on changes no other round."""
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        # Several times the reset timeout, on the server clock.
        await asyncio.sleep(0.5)

    await scenario(backend, reset_timeout, wait_out)


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_each_half_open_round_stores_a_larger_number(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """Every half-open round of a Redis circuit stores a larger number."""
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async def read_round(name: str) -> int:
        stored = await backend.provider.client.hget(
            f"{backend._key_prefix}{name}", "ho_round"
        )
        return int(stored)

    await each_half_open_round_stores_a_larger_number(
        backend, reset_timeout, wait_out, read_round
    )


def _redis_round_reader(backend: RedisCircuitBreakerAdapter) -> ReadRound:
    async def read_round(name: str) -> int:
        stored = await backend.provider.client.hget(
            f"{backend._key_prefix}{name}", "ho_round"
        )
        return int(stored)

    return read_round


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_rounds_never_repeat_across_a_close(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A Redis circuit never repeats a round, a close between."""

    async def step_clock() -> None:
        pass

    await rounds_never_repeat_across_a_close(
        backend, _redis_round_reader(backend), step_clock
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_transitions_keep_the_round(
    backend: RedisCircuitBreakerAdapter,
) -> None:
    """A Redis circuit keeps its round through every other transition."""
    await transitions_keep_the_round(backend, _redis_round_reader(backend))
