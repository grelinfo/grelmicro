"""Tests for the failure-rate algorithm on Postgres."""

import asyncio
import secrets
from collections.abc import AsyncGenerator, Generator

import pytest
from pytest_mock import MockerFixture
from testcontainers.community.postgres import PostgresContainer

from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerState,
    ConsecutiveCountConfig,
    FailureRateConfig,
)
from grelmicro.resilience.circuitbreaker import postgres as pg_mod
from grelmicro.resilience.circuitbreaker.postgres import (
    PostgresCircuitBreakerAdapter,
)
from tests._postgres import executed_statements, mock_pool
from tests.resilience._failure_rate import (
    PAST_RESET,
    RESET_TIMEOUT,
    SCENARIOS,
    Scenario,
    breaker,
    calls,
)

pytestmark = [pytest.mark.timeout(30)]

TABLE = "grelmicro_circuit_breaker"

MAX_STORED = 1 + 3 * 3
"""Integers a three-second window stores at most: the width, three triples."""

OLD_ERRORS = 3
"""Consecutive errors a 0.45 row holds before the table is widened."""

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
"""The table as 0.45 created it, with no window column."""


def test_bind_without_the_schema_refuses_with_the_sql() -> None:
    """A schema the app manages without the window raises with the SQL."""
    # Arrange
    adapter = PostgresCircuitBreakerAdapter(
        provider=PostgresProvider("postgresql://test:test@localhost:1/test"),
        table_name="my_breakers",
        auto_migrate=False,
    )

    # Act
    with pytest.raises(SettingsValidationError) as raised:
        adapter.bind(name="pay", config=FailureRateConfig())

    # Assert
    message = str(raised.value)
    assert (
        "ALTER TABLE my_breakers ADD COLUMN IF NOT EXISTS fr_window BIGINT[];"
        in message
    )
    assert "CREATE OR REPLACE FUNCTION my_breakers_cb_fr_record_v1(" in message


@pytest.fixture(scope="module")
def container() -> Generator[PostgresContainer]:
    """Docker container running Postgres."""
    with PostgresContainer() as pg_container:
        yield pg_container


def _url(container: PostgresContainer) -> str:
    return f"postgresql://test:test@localhost:{container.get_exposed_port(5432)}/test"


@pytest.fixture
async def backend(
    container: PostgresContainer,
) -> AsyncGenerator[PostgresCircuitBreakerAdapter]:
    """Postgres circuit breaker adapter on a clean table."""
    provider = PostgresProvider(_url(container))
    async with (
        provider,
        PostgresCircuitBreakerAdapter(
            provider=provider, table_name=TABLE, cleanup_interval=None
        ) as adapter,
    ):
        await provider.client.execute(f"TRUNCATE {TABLE};")
        yield adapter


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


async def _stored_window(
    backend: PostgresCircuitBreakerAdapter, name: str
) -> list[int] | None:
    return await backend.provider.client.fetchval(
        f"SELECT fr_window FROM {TABLE} WHERE name = $1;",  # noqa: S608
        f"{backend._key_prefix}{name}",
    )


@pytest.mark.integration
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_scenario(
    scenario: Scenario, backend: PostgresCircuitBreakerAdapter
) -> None:
    """The Postgres adapter runs every failure-rate scenario on its clock."""
    await scenario(backend, _sleep)


@pytest.mark.integration
async def test_stored_window_stays_bounded(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A busy circuit stores one triple per bucket, never more."""
    # Arrange
    cb = breaker(backend, name="busy", window=3, minimum_calls=1000)

    # Act
    for _ in range(10):
        await calls(cb, "SF")
        await asyncio.sleep(0.5)

    # Assert
    stored = await _stored_window(backend, "busy")
    assert stored is not None
    assert len(stored) <= MAX_STORED


@pytest.mark.integration
async def test_a_consecutive_count_breaker_on_the_same_name_shares_the_state(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A replica still on consecutive-count obeys the open circuit.

    It is what a replica of an earlier release runs during a rolling
    deploy that switches the algorithm. Its close deletes the row, so the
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
    assert await _stored_window(backend, "switch") is None
    await calls(rate, "FFF")
    assert rate.state is CircuitBreakerState.CLOSED, "3 calls since the close"


@pytest.mark.integration
async def test_a_consecutive_count_row_stores_no_window(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """Consecutive-count writes the same columns as before."""
    count = CircuitBreaker.consecutive_count(
        "count", error_threshold=5, backend=backend, env_load=False
    )

    await calls(count, "FF")

    assert await _stored_window(backend, "count") is None


@pytest.mark.integration
async def test_auto_migrate_adds_the_window_to_a_0_45_table(
    container: PostgresContainer,
) -> None:
    """A 0.45 table gains `fr_window`, and keeps its consecutive-count rows."""
    # Arrange
    table = "grelmicro_cb_window_migrate"
    provider = PostgresProvider(_url(container))
    async with provider:
        await provider.client.execute(f"DROP TABLE IF EXISTS {table} CASCADE;")
        await provider.client.execute(_TABLE_0_45.format(table=table))
        await provider.client.execute(
            f"INSERT INTO {table} (name, state, cerr, updated_at) "  # noqa: S608
            "VALUES ('cb:old', 'CLOSED', $1, EXTRACT(EPOCH FROM now()));",
            OLD_ERRORS,
        )

        # Act
        async with PostgresCircuitBreakerAdapter(
            provider=provider, table_name=table, cleanup_interval=None
        ) as adapter:
            rate = breaker(adapter)
            await calls(rate, "FFFF")
            old = await adapter.bind(
                name="old", config=ConsecutiveCountConfig()
            ).get_snapshot()

    # Assert
    assert rate.state is CircuitBreakerState.OPEN
    assert old.consecutive_error_count == OLD_ERRORS


@pytest.mark.integration
async def test_the_sql_in_the_refusal_turns_the_algorithm_on(
    container: PostgresContainer,
) -> None:
    """Running the SQL the refusal gives makes the next start work."""
    # Arrange
    table = "grelmicro_cb_window_manual"
    provider = PostgresProvider(_url(container))
    async with provider:
        await provider.client.execute(f"DROP TABLE IF EXISTS {table} CASCADE;")
        async with PostgresCircuitBreakerAdapter(
            provider=provider, table_name=table, cleanup_interval=None
        ):
            pass
        await provider.client.execute(
            f"ALTER TABLE {table} DROP COLUMN fr_window;"
        )
        await provider.client.execute(f"DROP FUNCTION {table}_cb_fr_record_v1;")
        manual = PostgresCircuitBreakerAdapter(
            provider=provider,
            table_name=table,
            cleanup_interval=None,
            auto_migrate=False,
        )
        async with manual:
            with pytest.raises(SettingsValidationError) as raised:
                manual.bind(name="pay", config=FailureRateConfig())
        sql = str(raised.value).split("auto_migrate=True`:\n", 1)[1]

        # Act
        await provider.client.execute(sql)
        async with PostgresCircuitBreakerAdapter(
            provider=provider,
            table_name=table,
            cleanup_interval=None,
            auto_migrate=False,
        ) as adapter:
            rate = breaker(adapter)
            await calls(rate, "FFFF")

    # Assert
    assert rate.state is CircuitBreakerState.OPEN


def test_the_function_takes_the_lock_before_it_reads_the_clock() -> None:
    """The failure-rate function locks the breaker, then reads the clock."""
    # Arrange
    adapter = PostgresCircuitBreakerAdapter(
        provider=PostgresProvider("postgresql://test:test@localhost:1/test"),
        table_name=TABLE,
    )

    # Act
    sql = adapter._format(adapter._SQL_CREATE_FN_FR_RECORD)

    # Assert
    assert sql.index("pg_advisory_xact_lock") < sql.index("clock_timestamp")


@pytest.mark.integration
async def test_opening_that_waits_for_the_lock_counts_from_when_it_gets_it(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A circuit opened by a call queued behind the breaker lock opens when it runs.

    The cool-down is two seconds. The opening call waits 1.5 seconds for
    the lock, so the circuit is still open 0.6 seconds after it.
    """
    strategy = backend.bind(
        name="api",
        config=FailureRateConfig(
            failure_rate=1.0, minimum_calls=1, reset_timeout=2
        ),
    )
    provider = backend.provider

    # Arrange: another session holds the breaker lock.
    async with provider.client.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
            f"{backend._key_prefix}api",
            pg_mod._CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
        )
        opened = asyncio.create_task(strategy.record_outcome(success=False))
        await asyncio.sleep(1.5)
        await transaction.rollback()

    # Act
    await opened
    await asyncio.sleep(0.6)

    # Assert
    assert await strategy.try_acquire() is False


@pytest.mark.integration
async def test_a_name_with_a_nul_keeps_a_window_of_its_own(
    backend: PostgresCircuitBreakerAdapter,
) -> None:
    """A name with any character keeps its own circuit."""
    config = FailureRateConfig(failure_rate=1.0, minimum_calls=1)
    failing = backend.bind(name="api:k\x00a", config=config)
    other = backend.bind(name="api:k\x00b", config=config)

    await failing.record_outcome(success=False)

    assert await failing.try_acquire() is False
    assert await other.try_acquire() is True


async def test_migrate_installs_the_failure_rate_function_through_apply_schema(
    mocker: MockerFixture,
) -> None:
    """The failure-rate schema goes through `_apply_schema`, as the rest does.

    `_apply_schema` lets a role that does not own the schema start once the
    owner installed it. A statement run around it would refuse that role.
    """
    # Arrange
    pool = mock_pool()
    mocker.patch.object(
        PostgresProvider, "client", new=mocker.PropertyMock(return_value=pool)
    )
    applied = mocker.patch.object(pg_mod, "_apply_schema", mocker.AsyncMock())
    adapter = PostgresCircuitBreakerAdapter(
        provider=PostgresProvider("postgresql://test:test@localhost:1/test"),
        table_name=TABLE,
    )

    # Act
    await adapter._migrate()

    # Assert
    schema = [call.args[1] for call in applied.await_args_list]
    assert any(f"{TABLE}_cb_fr_record_v1(" in sql for sql in schema)
    assert any("ADD COLUMN IF NOT EXISTS fr_window" in sql for sql in schema)
    assert [
        sql for sql in executed_statements(pool) if "pg_advisory" not in sql
    ] == []


@pytest.mark.integration
async def test_a_role_that_owns_nothing_runs_a_failure_rate_breaker(
    container: PostgresContainer, backend: PostgresCircuitBreakerAdapter
) -> None:
    """Once the owner installed the schema, an app role opens a circuit.

    The role has table rights only, so each schema statement is refused
    and skipped as in place.
    """
    # Arrange: the `backend` fixture installed the schema as the owner.
    role = f"app_{secrets.token_hex(4)}"
    await backend.provider.client.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public"
        f" TO {role};"
    )
    app = PostgresProvider(
        _url(container).replace("test:test@", f"{role}:app@")
    )
    try:
        async with (
            app,
            PostgresCircuitBreakerAdapter(
                provider=app, table_name=TABLE, cleanup_interval=None
            ) as adapter,
        ):
            strategy = adapter.bind(
                name="api",
                config=FailureRateConfig(failure_rate=1.0, minimum_calls=1),
            )

            # Act
            await strategy.record_outcome(success=False)

            # Assert
            assert await strategy.try_acquire() is False
    finally:
        await backend.provider.client.execute(
            f"DROP OWNED BY {role}; DROP ROLE {role};"
        )
