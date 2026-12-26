"""Tests for Postgres Circuit Breaker Adapter."""

import asyncio
import logging
import warnings
from collections.abc import AsyncGenerator, Awaitable, Generator
from datetime import timedelta

import pytest
from pytest_mock import MockerFixture
from testcontainers.community.postgres import PostgresContainer

from grelmicro._duration import microseconds, seconds_to_microseconds
from grelmicro.clock import VirtualClock
from grelmicro.errors import Grelmicro047Warning, SettingsValidationError
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerState,
    CircuitBreakerStrategy,
    ConsecutiveCountConfig,
)
from grelmicro.resilience.circuitbreaker.postgres import (
    _TABLE_NAME_MAX,
    PostgresCircuitBreakerAdapter,
    _round_function,
)
from grelmicro.resilience.errors import CircuitBreakerError
from tests._clock import run_passes
from tests.resilience._postgres_0_45_9_functions import CIRCUIT_BREAKER
from tests.resilience._rounds import (
    ROUND_SCENARIOS,
    ReadRound,
    Scenario,
    each_half_open_round_stores_a_larger_number,
    rounds_never_repeat_across_a_close,
    transitions_keep_the_round,
)

pytestmark = [pytest.mark.timeout(5)]

URL = "postgresql://test:test@test_host:5432/test"

RESET_TIMEOUT = timedelta(seconds=5)
"""Cool-down the end-to-end breakers are built with."""

INTERVAL = 60.0
"""Janitor interval, in virtual seconds."""

PASSES = 2
"""Janitor passes a test lets run."""

MINUTE_US = 60 * 1_000_000
"""A short sweep lifetime, in microseconds."""


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = PostgresProvider(URL)

    backend = PostgresCircuitBreakerAdapter(
        provider=provider, table_name="grelmicro_circuit_breaker"
    )

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_no_provider_builds_implicit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the backend builds its own from env vars."""
    monkeypatch.setenv("POSTGRES_URL", URL)

    backend = PostgresCircuitBreakerAdapter(
        table_name="grelmicro_circuit_breaker"
    )

    assert backend.provider.url == URL
    assert backend._owns_provider is True


def test_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """`prefix=` is stored on the backend."""
    monkeypatch.setenv("POSTGRES_URL", URL)

    backend = PostgresCircuitBreakerAdapter(
        prefix="myapp:", table_name="grelmicro_circuit_breaker"
    )

    assert backend._prefix == "myapp:"
    assert backend._key_prefix == "myapp:cb:"


def test_invalid_table_name_raises() -> None:
    """An invalid SQL identifier is rejected."""
    with pytest.raises(ValueError, match="not a valid SQL identifier"):
        PostgresCircuitBreakerAdapter(table_name="bad name;")


def test_is_shared() -> None:
    """`PostgresCircuitBreakerAdapter.is_shared` is True."""
    assert PostgresCircuitBreakerAdapter.is_shared is True


def test_bind_rejects_unknown_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bind` raises NotImplementedError on an unknown algorithm kind."""
    monkeypatch.setenv("POSTGRES_URL", URL)
    backend = PostgresCircuitBreakerAdapter(
        table_name="grelmicro_circuit_breaker"
    )

    class Fake:
        kind = "slow_call"

    with pytest.raises(NotImplementedError, match="slow_call"):
        backend.bind(name="x", config=Fake())  # ty: ignore[invalid-argument-type]


# --- Integration tests against a real Postgres container ---


_INTEGRATION_TIMEOUT = pytest.mark.timeout(30)


@pytest.fixture(scope="module")
def container() -> Generator[PostgresContainer]:
    """Docker container running Postgres."""
    with PostgresContainer() as pg_container:
        yield pg_container


@pytest.fixture
async def backend(
    container: PostgresContainer,
) -> AsyncGenerator[PostgresCircuitBreakerAdapter]:
    """Postgres circuit breaker adapter bound to a clean table per test."""
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    async with (
        provider,
        PostgresCircuitBreakerAdapter(
            provider=provider, table_name="grelmicro_circuit_breaker"
        ) as adapter,
    ):
        await provider.client.execute("TRUNCATE grelmicro_circuit_breaker;")
        yield adapter


def _bind(
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A fresh breaker admits calls."""
    strategy = _bind(backend)
    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_record_error_opens_at_threshold(
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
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
async def test_record_success_closes_half_open_at_threshold(
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """`transition(OPEN, cool_down=X)` cools down for X, ignoring reset_timeout.

    The cool-down runs on the server clock, so the test moves the stored
    open 45 s back instead of waiting: past the 30 s cool-down and short of
    the 60 s reset timeout, on any machine.
    """
    strategy = _bind(backend, reset_timeout=timedelta(seconds=60))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(seconds=30)
    )

    assert await strategy.try_acquire() is False

    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker"
        " SET opened_at = opened_at - 45"
        " WHERE name = $1;",
        f"{backend._key_prefix}api",
    )

    assert await strategy.try_acquire() is True


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_manual_transition_visible_via_get_snapshot(
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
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


SWEEP_LIMIT = 4
"""Rows a bounded sweep is allowed to delete in tests."""

SWEEP_SURVIVORS = 6
"""Rows left behind once the bounded sweep hits its limit."""


async def _row_count(backend: PostgresCircuitBreakerAdapter) -> int:
    """Count the breaker rows, leaving out the half-open round counter."""
    return await backend.provider.client.fetchval(
        "SELECT count(*) FROM grelmicro_circuit_breaker"
        " WHERE name <> 'grelmicro:round';"
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_recovered_circuit_stores_nothing(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """Closing on recovery deletes the row, since absence means CLOSED."""
    strategy = _bind(
        backend,
        name="recover",
        error_threshold=1,
        success_threshold=1,
        reset_timeout=timedelta(milliseconds=10),
    )
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)
    assert await _row_count(backend) == 1

    await asyncio.sleep(0.05)
    await strategy.try_acquire()
    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.CLOSED
    assert await _row_count(backend) == 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_reset_stores_nothing(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A manual reset deletes the row rather than storing a CLOSED one."""
    strategy = _bind(backend, name="reset", error_threshold=1)
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)

    await strategy.transition(desired=CircuitBreakerState.CLOSED)

    assert await _row_count(backend) == 0
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.CLOSED


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_stale_circuit_reads_as_closed(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A circuit nobody has touched for its lifetime starts clean."""
    strategy = _bind(backend, name="stale", error_threshold=2)
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    snapshot = await strategy.record_outcome(success=False)

    # Counters restarted from one instead of reaching the threshold.
    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.consecutive_error_count == 1


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_cleanup_deletes_only_expired_unforced_rows(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """The sweep reclaims stale circuits and never an operator hold."""
    stale = _bind(backend, name="stale", error_threshold=5)
    forced = _bind(backend, name="forced")
    fresh = _bind(backend, name="fresh", error_threshold=5)
    await stale.record_outcome(success=False)
    await forced.transition(desired=CircuitBreakerState.FORCED_OPEN)
    await fresh.record_outcome(success=False)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0 "
        "WHERE name IN ('cb:stale', 'cb:forced');"
    )

    await backend.provider.client.execute(backend._cleanup_sql, MINUTE_US, 100)

    names = [
        r["name"]
        for r in await backend.provider.client.fetch(
            "SELECT name FROM grelmicro_circuit_breaker ORDER BY name;"
        )
    ]

    assert names == ["cb:forced", "cb:fresh"]


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_cleanup_is_bounded(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A sweep deletes at most the row limit it is given."""
    for index in range(10):
        await _bind(backend, name=f"t{index}").record_outcome(success=False)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    await backend.provider.client.execute(
        backend._cleanup_sql, MINUTE_US, SWEEP_LIMIT
    )

    assert await _row_count(backend) == SWEEP_SURVIVORS


def test_cleanup_interval_must_be_positive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-positive sweep interval is rejected at construction."""
    monkeypatch.setenv("POSTGRES_URL", URL)
    with pytest.raises(
        SettingsValidationError, match="cleanup_interval must be positive"
    ):
        PostgresCircuitBreakerAdapter(
            cleanup_interval=0, table_name="grelmicro_circuit_breaker"
        )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_janitor_sweeps_on_its_interval(
    container: PostgresContainer, clock: VirtualClock
) -> None:
    """The background sweep reclaims stale rows without being called."""
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    async with (
        provider,
        PostgresCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=INTERVAL,
            table_name="grelmicro_circuit_breaker",
        ) as adapter,
    ):
        await provider.client.execute("TRUNCATE grelmicro_circuit_breaker;")
        await _bind(adapter, name="stale").record_outcome(success=False)
        await provider.client.execute(
            "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
        )

        await run_passes(clock, INTERVAL)

        assert await _row_count(adapter) == 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_janitor_survives_a_failing_sweep(
    container: PostgresContainer,
    caplog: pytest.LogCaptureFixture,
    clock: VirtualClock,
) -> None:
    """A sweep error is logged and the loop keeps running."""
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    async with (
        provider,
        PostgresCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=INTERVAL,
            table_name="grelmicro_circuit_breaker",
        ) as adapter,
    ):
        adapter._cleanup_sql = "SELECT does_not_exist($1, $2);"
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            await run_passes(clock, INTERVAL, PASSES)

        assert adapter._janitor_task is not None
        assert not adapter._janitor_task.done()
        assert caplog.text.count("cleanup sweep failed") == PASSES


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_no_janitor_when_cleanup_is_disabled(
    container: PostgresContainer,
) -> None:
    """`cleanup_interval=None` starts no sweep and closes cleanly."""
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    async with (
        provider,
        PostgresCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=None,
            table_name="grelmicro_circuit_breaker",
        ) as adapter,
    ):
        assert adapter._janitor_task is None


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_get_snapshot_honours_the_lifetime(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A read of a stale circuit reports CLOSED, like every other backend."""
    strategy = _bind(backend, name="stale", error_threshold=1)
    await strategy.record_outcome(success=False)
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.OPEN

    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    assert (await strategy.get_snapshot()).state is CircuitBreakerState.CLOSED


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_get_snapshot_keeps_a_forced_circuit(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """An operator hold survives the lifetime on the read path too."""
    strategy = _bind(backend, name="forced")
    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    snapshot = await strategy.get_snapshot()

    assert snapshot.state is CircuitBreakerState.FORCED_OPEN


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_migrate_leaves_current_functions_alone(
    container: PostgresContainer,
) -> None:
    """A restart on a current install does not churn the function OIDs.

    A new OID invalidates every cached plan that references it, across
    every replica.
    """
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_stable"
    oids = "SELECT proname, oid FROM pg_proc WHERE proname LIKE $1 ORDER BY 1;"
    async with provider:
        async with PostgresCircuitBreakerAdapter(
            provider=provider, table_name=table
        ):
            pass
        before = await provider.client.fetch(oids, f"{table}_cb_%")

        # Act
        async with PostgresCircuitBreakerAdapter(
            provider=provider, table_name=table
        ):
            pass
        after = await provider.client.fetch(oids, f"{table}_cb_%")

        # Assert
        assert before
        assert [dict(row) for row in after] == [dict(row) for row in before]


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_abandon_returns_the_half_open_slot(
    backend: PostgresCircuitBreakerAdapter,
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
    backend: PostgresCircuitBreakerAdapter,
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
async def test_postgres_circuit_breaker_reset_timeout_under_a_second_refuses_a_probe_before_it_ends(
    backend: PostgresCircuitBreakerAdapter,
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
async def test_postgres_circuit_breaker_reset_timeout_under_a_second_admits_a_probe_once_it_ends(
    backend: PostgresCircuitBreakerAdapter,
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
async def test_postgres_circuit_breaker_cool_down_under_a_second_refuses_a_probe_before_it_ends(
    backend: PostgresCircuitBreakerAdapter,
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
async def test_postgres_circuit_breaker_cool_down_under_a_second_admits_a_probe_once_it_ends(
    backend: PostgresCircuitBreakerAdapter,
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
async def test_postgres_circuit_breaker_stores_reset_timeout_to_the_microsecond(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """The stored cool-down reads back as the exact microseconds asked."""
    # Arrange
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=NOT_WHOLE_MILLISECONDS
    )

    # Act
    await strategy.record_outcome(success=False)

    # Assert
    stored = await backend.provider.client.fetchval(
        "SELECT cool_down FROM grelmicro_circuit_breaker;"
    )
    assert seconds_to_microseconds(stored) == microseconds(
        NOT_WHOLE_MILLISECONDS
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_postgres_circuit_breaker_reads_a_circuit_opened_by_the_previous_version(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A row the previous version stored in float seconds stays open."""
    # Arrange
    await backend.provider.client.execute(
        "INSERT INTO grelmicro_circuit_breaker"
        " (name, state, opened_at, cool_down, updated_at)"
        " VALUES ($1, 'OPEN', EXTRACT(EPOCH FROM clock_timestamp()),"
        " $2, EXTRACT(EPOCH FROM clock_timestamp()));",
        f"{backend._key_prefix}api",
        RESET_TIMEOUT.total_seconds(),
    )
    strategy = _bind(backend, reset_timeout=RESET_TIMEOUT)

    # Act
    snapshot = await strategy.get_snapshot()

    # Assert
    assert snapshot.state is CircuitBreakerState.OPEN
    assert 0 < snapshot.retry_after <= RESET_TIMEOUT.total_seconds()


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_success_at_the_counter_limit_still_records(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A success on a closed circuit whose counter is at its limit records."""
    strategy = _bind(backend, name="busy")
    await strategy.record_outcome(success=True)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET csucc = 2147483647;"
    )

    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.consecutive_success_count == 2147483647  # noqa: PLR2004


async def test_failed_setup_leaves_a_borrowed_provider_open(
    mocker: MockerFixture,
) -> None:
    """A schema setup that fails leaves a provider the adapter borrows open."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = PostgresCircuitBreakerAdapter(
        provider=provider,
        cleanup_interval=None,
        table_name="grelmicro_circuit_breaker",
    )
    adapter._owns_provider = False
    closed = mocker.patch.object(provider, "__aexit__", new=mocker.AsyncMock())
    mocker.patch.object(
        adapter, "_migrate", side_effect=RuntimeError("setup failed")
    )

    # Act
    with pytest.raises(RuntimeError, match="setup failed"):
        await adapter.__aenter__()

    # Assert
    closed.assert_not_awaited()


async def test_failed_setup_closes_the_owned_provider(
    mocker: MockerFixture,
) -> None:
    """A schema setup that fails after the owned provider opened closes it again."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = PostgresCircuitBreakerAdapter(
        provider=provider,
        cleanup_interval=None,
        table_name="grelmicro_circuit_breaker",
    )
    adapter._owns_provider = True
    mocker.patch.object(provider, "__aenter__", new=mocker.AsyncMock())
    closed = mocker.patch.object(provider, "__aexit__", new=mocker.AsyncMock())
    mocker.patch.object(
        adapter, "_migrate", side_effect=RuntimeError("setup failed")
    )

    # Act
    with pytest.raises(RuntimeError, match="setup failed"):
        await adapter.__aenter__()

    # Assert
    closed.assert_awaited_once()
    assert adapter._loop is None


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
@pytest.mark.parametrize("scenario", ROUND_SCENARIOS)
async def test_an_outcome_counts_only_in_the_round_that_admitted_it(
    backend: PostgresCircuitBreakerAdapter,
    scenario: Scenario,
) -> None:
    """A call that ends after its circuit moved on changes no other round."""
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        # Several times the reset timeout, on the server clock.
        await asyncio.sleep(0.5)

    await scenario(backend, reset_timeout, wait_out)


_TABLE_0_45 = """
    CREATE TABLE {table} (
        name TEXT PRIMARY KEY,
        state TEXT NOT NULL DEFAULT 'CLOSED',
        opened_at DOUBLE PRECISION NOT NULL DEFAULT 0,
        cool_down DOUBLE PRECISION NOT NULL DEFAULT 0,
        cerr INT NOT NULL DEFAULT 0,
        csucc INT NOT NULL DEFAULT 0,
        ho_admit INT NOT NULL DEFAULT 0,
        updated_at DOUBLE PRECISION NOT NULL DEFAULT 0
    );
"""
"""The table as 0.45 created it, before the half-open round column."""

_HAS_ROUND = """
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = to_regclass($1) AND attname = 'ho_round'
          AND NOT attisdropped
    );
"""


def _adapter_on(
    provider: PostgresProvider, table: str, *, auto_migrate: bool = True
) -> PostgresCircuitBreakerAdapter:
    return PostgresCircuitBreakerAdapter(
        provider=provider,
        cleanup_interval=None,
        table_name=table,
        auto_migrate=auto_migrate,
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_each_half_open_round_stores_a_larger_number(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """Every half-open round of a Postgres circuit stores a larger number."""
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async def read_round(name: str) -> int:
        return await backend.provider.client.fetchval(
            "SELECT ho_round FROM grelmicro_circuit_breaker WHERE name = $1;",
            f"{backend._key_prefix}{name}",
        )

    await each_half_open_round_stores_a_larger_number(
        backend, reset_timeout, wait_out, read_round
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_auto_migrate_adds_the_round_column_to_a_0_45_table(
    container: PostgresContainer,
) -> None:
    """A 0.45 table gains the round column on start, once."""
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_round_migrate"
    async with provider:
        await provider.client.execute(f"DROP TABLE IF EXISTS {table};")
        await provider.client.execute(_TABLE_0_45.format(table=table))

        # Act
        for _ in range(2):
            async with _adapter_on(provider, table):
                pass

        # Assert
        assert await provider.client.fetchval(_HAS_ROUND, table)


_FUNCTIONS_0_45 = (
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_TRY_ACQUIRE,
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_RECORD_ERROR,
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_RECORD_SUCCESS,
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_TRANSITION,
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_CLEANUP,
    PostgresCircuitBreakerAdapter._SQL_CREATE_FN_GET_STATE,
)
"""The `_v2` functions, whose bodies are the ones 0.45 installs."""


async def _install_0_45(provider: PostgresProvider, table: str) -> None:
    """Build the schema a 0.45 start leaves: its table and its functions."""
    await provider.client.execute(f"DROP TABLE IF EXISTS {table} CASCADE;")
    for version in ("v2", "v3"):
        for function in ("try_acquire", "transition"):
            await provider.client.execute(
                f"DROP FUNCTION IF EXISTS {table}_cb_{function}_{version} "
                "CASCADE;"
            )
    await provider.client.execute(_TABLE_0_45.format(table=table))
    await _reinstall_0_45_functions(provider, table)


async def _reinstall_0_45_functions(
    provider: PostgresProvider, table: str
) -> None:
    """Install the `_v2` functions as a 0.45 start does."""
    adapter = _adapter_on(provider, table)
    for sql in _FUNCTIONS_0_45:
        await provider.client.execute(adapter._format(sql))


def _round_reader(
    adapter: PostgresCircuitBreakerAdapter, table: str
) -> ReadRound:
    """Return a reader of the round `adapter` stores in `table`."""
    sql = f"SELECT ho_round FROM {table} WHERE name = $1;"  # noqa: S608

    async def read_round(name: str) -> int:
        return await adapter.provider.client.fetchval(
            sql, f"{adapter._key_prefix}{name}"
        )

    return read_round


def _round_warnings(caught: list[warnings.WarningMessage]) -> list[str]:
    return [
        str(w.message)
        for w in caught
        if issubclass(w.category, Grelmicro047Warning)
    ]


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
@pytest.mark.parametrize(
    "partial",
    [
        pytest.param("", id="0.45 schema"),
        pytest.param("column", id="column only"),
        pytest.param("functions", id="functions only"),
    ],
)
async def test_a_schema_without_the_round_warns_once_and_still_works(
    container: PostgresContainer,
    partial: str,
) -> None:
    """A schema that misses the column or a `_v3` function runs on `_v2`."""
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_round_manual"
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async with provider:
        await _install_0_45(provider, table)
        adapter = _adapter_on(provider, table, auto_migrate=False)
        if partial == "column":
            await provider.client.execute(
                adapter._SQL_ADD_HO_ROUND.format(table_name=table)
            )
        if partial == "functions":
            for sql in adapter._SQL_ROUND_FUNCTIONS:
                await provider.client.execute(adapter._format(sql))

        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            async with adapter:
                for scenario in ROUND_SCENARIOS:
                    await scenario(adapter, reset_timeout, wait_out)

    # Assert
    messages = _round_warnings(caught)
    assert len(messages) == 1
    add_column = messages[0].index(
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS ho_round"
    )
    assert add_column < messages[0].index(f"{table}_cb_try_acquire_v3")
    assert add_column < messages[0].index(f"{table}_cb_transition_v3")


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_the_sql_in_the_warning_turns_the_round_on(
    container: PostgresContainer,
) -> None:
    """Running the SQL the warning gives lets the next start write rounds."""
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_round_sql"
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async with provider:
        await _install_0_45(provider, table)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            async with _adapter_on(provider, table, auto_migrate=False):
                pass
        message = _round_warnings(caught)[0]
        await provider.client.execute(message[message.index("ALTER") :])

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            async with _adapter_on(
                provider, table, auto_migrate=False
            ) as adapter:
                read_round = _round_reader(adapter, table)

                # Assert
                await each_half_open_round_stores_a_larger_number(
                    adapter, reset_timeout, wait_out, read_round
                )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_a_0_45_restart_leaves_the_round_written(
    container: PostgresContainer,
) -> None:
    """A 0.45 replica that installs its functions again stops no round."""
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_round_rolling"
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async with provider:
        await _install_0_45(provider, table)
        async with _adapter_on(provider, table) as adapter:
            # Act
            await _reinstall_0_45_functions(provider, table)

            read_round = _round_reader(adapter, table)

            # Assert
            await each_half_open_round_stores_a_larger_number(
                adapter, reset_timeout, wait_out, read_round
            )


@pytest.mark.parametrize(
    ("schema", "has_round"),
    [
        pytest.param((True, False, False), False, id="0.45 schema"),
        pytest.param((True, True, False), False, id="column only"),
        pytest.param((True, False, True), False, id="functions only"),
        pytest.param((True, True, True), True, id="complete"),
        pytest.param((False, False, False), False, id="no table"),
    ],
)
async def test_start_without_auto_migrate_checks_the_column_and_the_functions(
    mocker: MockerFixture,
    schema: tuple[bool, bool, bool],
    *,
    has_round: bool,
) -> None:
    """Only a table with the column and both `_v3` functions writes rounds.

    A table that misses one warns once, column first in the SQL.
    """
    # Arrange
    provider = PostgresProvider(URL)
    client = mocker.Mock(
        fetchrow=mocker.AsyncMock(return_value=schema),
        fetchval=mocker.AsyncMock(return_value=False),
    )
    mocker.patch.object(
        PostgresProvider, "client", new=mocker.PropertyMock(return_value=client)
    )
    adapter = _adapter_on(
        provider, "grelmicro_circuit_breaker", auto_migrate=False
    )
    adapter._owns_provider = False

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with adapter:
            pass

    # Assert
    messages = _round_warnings(caught)
    assert adapter._schema.has_round is has_round
    assert len(messages) == int(schema[0] and not has_round)
    for message in messages:
        add_column = message.index(
            "ALTER TABLE grelmicro_circuit_breaker ADD COLUMN IF NOT EXISTS "
            "ho_round BIGINT NOT NULL DEFAULT 0;"
        )
        assert add_column < message.index(
            "CREATE OR REPLACE FUNCTION "
            "grelmicro_circuit_breaker_cb_try_acquire_v3("
        )
        assert add_column < message.index(
            "CREATE OR REPLACE FUNCTION "
            "grelmicro_circuit_breaker_cb_transition_v3("
        )


_V2_SUFFIXES = (
    "_updated_at_idx",
    "_cb_try_acquire_v2",
    "_cb_record_error_v2",
    "_cb_record_success_v2",
    "_cb_transition_v2",
    "_cb_cleanup_v2",
    "_cb_get_state_v2",
)
"""The names 0.45 builds from a table name."""


@pytest.mark.parametrize("length", range(1, _TABLE_NAME_MAX + 1))
def test_round_function_names_never_collide_once_cut(length: int) -> None:
    """The `_v3` names fit 63 bytes and differ from every 0.45 name once cut."""
    # Arrange
    table = "t" * length
    cut = {(table + suffix)[:63] for suffix in _V2_SUFFIXES}

    # Act
    names = {
        _round_function(table, function)
        for function in ("try_acquire", "transition")
    }

    # Assert
    assert len(names) == 2  # noqa: PLR2004
    assert all(len(name.encode()) <= 63 for name in names)  # noqa: PLR2004
    assert names.isdisjoint(cut)
    assert names == {
        _round_function(table, function)
        for function in ("try_acquire", "transition")
    }


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_the_longest_table_name_writes_rounds(
    container: PostgresContainer,
) -> None:
    """The longest table name the adapter takes runs and writes rounds."""
    # Arrange
    port = container.get_exposed_port(5432)
    provider = PostgresProvider(f"postgresql://test:test@localhost:{port}/test")
    table = "grelmicro_cb_" + "x" * (_TABLE_NAME_MAX - len("grelmicro_cb_"))
    reset_timeout = timedelta(milliseconds=100)

    async def wait_out() -> None:
        await asyncio.sleep(0.5)

    async with provider:
        await provider.client.execute(f"DROP TABLE IF EXISTS {table} CASCADE;")
        adapter = _adapter_on(provider, table)
        async with adapter:
            # Act and assert
            for scenario in ROUND_SCENARIOS:
                await scenario(adapter, reset_timeout, wait_out)
            await each_half_open_round_stores_a_larger_number(
                adapter, reset_timeout, wait_out, _round_reader(adapter, table)
            )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_rounds_never_repeat_across_a_close(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A Postgres circuit never repeats a round, a close between."""

    async def step_clock() -> None:
        pass

    await rounds_never_repeat_across_a_close(
        backend,
        _round_reader(backend, "grelmicro_circuit_breaker"),
        step_clock,
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_transitions_keep_the_round(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A Postgres circuit keeps its round through every other transition."""
    await transitions_keep_the_round(
        backend, _round_reader(backend, "grelmicro_circuit_breaker")
    )


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
@pytest.mark.parametrize("opening", ["record_outcome", "transition"])
@pytest.mark.parametrize(
    "old_replica_started",
    [pytest.param(False, id="alone"), pytest.param(True, id="old-replica")],
)
async def test_opening_that_waits_for_the_lock_counts_from_when_it_gets_it(
    backend: PostgresCircuitBreakerAdapter,
    opening: str,
    old_replica_started: bool,  # noqa: FBT001
) -> None:
    """A circuit opened by a call queued behind the breaker lock opens when it runs.

    The cool-down is two seconds. The opening call waits 1.5 seconds for
    the lock, so the circuit is still open 0.6 seconds after it.

    A replica on an older release that starts next to this one installs
    its own functions again, and this store still keeps its own timing.
    """
    from grelmicro.resilience.circuitbreaker import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    strategy = _bind(backend, error_threshold=1, reset_timeout=2)
    provider = backend.provider
    if old_replica_started:
        for sql in CIRCUIT_BREAKER:
            await provider.client.execute(sql)

    # Arrange: another session holds the breaker lock.
    async with provider.client.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
            "cb:api",
            pg_mod._CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
        )
        if opening == "record_outcome":
            opened = asyncio.create_task(strategy.record_outcome(success=False))
        else:
            opened = asyncio.create_task(
                strategy.transition(
                    desired=CircuitBreakerState.OPEN,
                    cool_down=timedelta(seconds=2),
                )
            )
        await asyncio.sleep(1.5)
        await transaction.rollback()

    # Act
    await opened
    await asyncio.sleep(0.6)

    # Assert
    assert await strategy.try_acquire() is False


async def _hold_breaker_lock_while(
    backend: PostgresCircuitBreakerAdapter, name: str, call: Awaitable[object]
) -> None:
    """Run `call` while another session holds the breaker lock for 1.5 s."""
    from grelmicro.resilience.circuitbreaker import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    async with backend.provider.client.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
            f"{backend._key_prefix}{name}",
            pg_mod._CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
        )
        task = asyncio.ensure_future(call)
        await asyncio.sleep(1.5)
        await transaction.rollback()
    await task


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_round_and_lock_timing_hold_together(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A circuit opened behind the lock cools down in full, then numbers its round.

    Fails when either fix is lost: a probe 0.6 seconds after the opening
    means the timing after the lock is gone, and a probe with no round
    number means the half-open round is gone.
    """
    strategy = _bind(backend, error_threshold=1, reset_timeout=2)
    await _hold_breaker_lock_while(
        backend, "api", strategy.record_outcome(success=False)
    )

    await asyncio.sleep(0.6)
    refused_early = not await strategy.try_acquire()
    await asyncio.sleep(1.6)
    probe = await strategy.try_acquire()
    round_number = await backend.provider.client.fetchval(
        "SELECT ho_round FROM grelmicro_circuit_breaker WHERE name = $1;",
        f"{backend._key_prefix}api",
    )

    assert refused_early
    assert probe is True
    assert round_number > 0


@pytest.mark.integration
@_INTEGRATION_TIMEOUT
async def test_old_and_new_replicas_run_together(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A 0.45.9 replica next to this one shares rows and the lock, and changes nothing.

    The 0.45.9 replica installs its functions again and calls its `_v2`
    functions, as it does at start and on every call.
    """
    from grelmicro.resilience.circuitbreaker import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    client = backend.provider.client
    for sql in CIRCUIT_BREAKER:
        await client.execute(sql)
    name = f"{backend._key_prefix}shared"
    new = _bind(backend, name="shared", error_threshold=1, reset_timeout=2)

    # The old replica opens the circuit: the new one sees it open.
    await client.fetchrow(
        "SELECT * FROM grelmicro_circuit_breaker_cb_record_error_v2($1, 1, $2);",
        name,
        2_000_000,
    )
    assert await new.try_acquire() is False

    # The old replica waits on the lock the new one takes.
    async with client.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
            name,
            pg_mod._CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
        )
        old_call = asyncio.ensure_future(
            client.fetchval(
                "SELECT grelmicro_circuit_breaker_cb_try_acquire_v2($1, 1);",
                name,
            )
        )
        await asyncio.sleep(0.3)
        waited = not old_call.done()
        await transaction.rollback()
    await old_call
    assert waited

    # The new replica keeps its timing and its round.
    fresh = _bind(backend, name="fresh", error_threshold=1, reset_timeout=2)
    await _hold_breaker_lock_while(
        backend, "fresh", fresh.record_outcome(success=False)
    )
    await asyncio.sleep(0.6)
    assert await fresh.try_acquire() is False
    await asyncio.sleep(1.6)
    assert await fresh.try_acquire() is True
    assert (
        await client.fetchval(
            "SELECT ho_round FROM grelmicro_circuit_breaker WHERE name = $1;",
            f"{backend._key_prefix}fresh",
        )
        > 0
    )
