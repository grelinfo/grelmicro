"""Tests for the Postgres Rate Limiter Adapter."""

import asyncio

import pytest
from pytest_mock import MockerFixture

from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience.ratelimiter import (
    SlidingWindowConfig,
    TokenBucketConfig,
)
from grelmicro.resilience.ratelimiter.postgres import PostgresRateLimiterAdapter
from tests.resilience._postgres_0_45_9_functions import RATE_LIMITER

pytestmark = [pytest.mark.timeout(5)]

URL = "postgresql://test_user:test_password@test_host:1234/test_db"


@pytest.mark.parametrize(
    "table_name",
    [
        "rate limiter",
        "%rl",
        "rl;table",
        "rl' OR '1'='1",
        "rl; DROP TABLE users; --",
    ],
)
def test_table_name_invalid(table_name: str) -> None:
    """Invalid SQL identifiers for the table name raise."""
    with pytest.raises(
        ValueError, match=r"Table name '.*' is not a valid SQL identifier"
    ):
        PostgresRateLimiterAdapter(
            provider=PostgresProvider(URL), table_name=table_name
        )


def test_adapter_with_implicit_env_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("POSTGRES_URL", URL)

    backend = PostgresRateLimiterAdapter(table_name="grelmicro_rate_limiter")

    assert backend.provider.url == URL
    assert backend._owns_provider is True


def test_adapter_borrows_external_provider() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = PostgresProvider(URL)
    backend = PostgresRateLimiterAdapter(
        provider=provider, table_name="grelmicro_rate_limiter"
    )

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_adapter_env_prefix_passed_to_implicit_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`env_prefix=` reaches the implicit provider."""
    monkeypatch.setenv("WRITE_POSTGRES_URL", URL)

    backend = PostgresRateLimiterAdapter(
        env_prefix="WRITE_POSTGRES_", table_name="grelmicro_rate_limiter"
    )

    assert backend.provider.url == URL
    assert backend.provider.env_prefix == "WRITE_POSTGRES_"


def test_env_validation_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Implicit provider surfaces `SettingsValidationError`."""
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)

    with pytest.raises(SettingsValidationError):
        PostgresRateLimiterAdapter(table_name="grelmicro_rate_limiter")


def test_custom_table_name() -> None:
    """Custom `table_name=` is stored on the adapter."""
    backend = PostgresRateLimiterAdapter(
        provider=PostgresProvider(URL), table_name="my_rate_limiter"
    )

    assert backend._table_name == "my_rate_limiter"


def test_prefix_stored() -> None:
    """`prefix=` is stored on the adapter."""
    backend = PostgresRateLimiterAdapter(
        provider=PostgresProvider(URL),
        prefix="myapp:",
        table_name="grelmicro_rate_limiter",
    )

    assert backend._prefix == "myapp:"


def test_auto_migrate_flag() -> None:
    """`auto_migrate=` is stored on the adapter."""
    backend = PostgresRateLimiterAdapter(
        provider=PostgresProvider(URL),
        auto_migrate=False,
        table_name="grelmicro_rate_limiter",
    )

    assert backend._auto_migrate is False


def test_provider_ratelimiter_factory() -> None:
    """`PostgresProvider.ratelimiter_backend()` builds a `PostgresRateLimiterAdapter`."""
    provider = PostgresProvider(URL)

    backend = provider.ratelimiter_backend(table_name="grelmicro_rate_limiter")

    assert isinstance(backend, PostgresRateLimiterAdapter)
    assert backend.provider is provider
    assert backend._owns_provider is False


def test_advisory_lock_uses_namespaced_64bit_hash() -> None:
    """PL/pgSQL functions take the lock under a grelmicro-seeded 64-bit hash."""
    from grelmicro.resilience.ratelimiter import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    ns = pg_mod._RATE_LIMITER_ADVISORY_NAMESPACE
    expected = f"hashtextextended(p_key, {ns})"
    for sql_template in (
        pg_mod.PostgresRateLimiterAdapter._SQL_CREATE_FN_TB_ACQUIRE,
        pg_mod.PostgresRateLimiterAdapter._SQL_CREATE_FN_GCRA_ACQUIRE,
    ):
        rendered = sql_template.format(table_name="t", lock_namespace=ns)
        assert "pg_advisory_xact_lock" in rendered
        assert expected in rendered


async def test_failed_setup_leaves_a_borrowed_provider_open(
    mocker: MockerFixture,
) -> None:
    """A schema setup that fails leaves a provider the adapter borrows open."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = PostgresRateLimiterAdapter(
        provider=provider, table_name="grelmicro_rate_limiter"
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
    adapter = PostgresRateLimiterAdapter(
        provider=provider, table_name="grelmicro_rate_limiter"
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


@pytest.mark.integration
@pytest.mark.timeout(60)
async def test_reset_waits_for_an_acquire_in_flight_on_the_key() -> None:
    """A reset during an acquire of the same key also clears what it wrote."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    from grelmicro.resilience.ratelimiter import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        provider = PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        )
        async with (
            provider,
            PostgresRateLimiterAdapter(
                provider=provider, table_name="grelmicro_rate_limiter"
            ) as adapter,
        ):
            strategy = adapter.bind(
                TokenBucketConfig(capacity=5, refill_rate=0.001)
            )
            key = "tb:held"
            namespace = pg_mod._RATE_LIMITER_ADVISORY_NAMESPACE

            # Arrange: an acquire holds the key's lock and has written
            # its state, not yet committed.
            async with provider.client.acquire() as conn:
                transaction = conn.transaction()
                await transaction.start()
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
                    key,
                    namespace,
                )
                await conn.execute(
                    "INSERT INTO grelmicro_rate_limiter (key, tokens, updated_at)"
                    " VALUES ($1, 0, clock_timestamp())",
                    key,
                )

                # Act
                resetting = asyncio.create_task(strategy.reset(key="held"))
                await asyncio.sleep(0.2)
                await transaction.commit()
                await resetting

            # Assert
            peeked = await strategy.peek(key="held")
            assert peeked.remaining == 5  # noqa: PLR2004


@pytest.mark.integration
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "old_replica_started",
    [pytest.param(False, id="alone"), pytest.param(True, id="old-replica")],
)
async def test_acquire_that_waits_for_the_key_lock_counts_from_when_it_gets_it(
    old_replica_started: bool,  # noqa: FBT001
) -> None:
    """An acquire queued behind the key's lock is timed when it runs.

    One request per second is allowed. The first acquire waits 1.5 seconds
    for the lock, so a second acquire right after it falls in the same
    second and is refused.

    A replica on an older release that starts next to this one installs
    its own functions again, and this store still keeps its own timing.
    """
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    from grelmicro.resilience.ratelimiter import (  # noqa: PLC0415
        postgres as pg_mod,
    )

    namespace = pg_mod._RATE_LIMITER_ADVISORY_NAMESPACE
    configs = {
        "tb:": TokenBucketConfig(capacity=1, refill_rate=1.0),
        "gcra_us:": SlidingWindowConfig(limit=1, window=1),
    }
    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        provider = PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        )
        async with (
            provider,
            PostgresRateLimiterAdapter(
                provider=provider, table_name="grelmicro_rate_limiter"
            ) as adapter,
        ):
            if old_replica_started:
                for sql in RATE_LIMITER:
                    await provider.client.execute(sql)
            for prefix, config in configs.items():
                strategy = adapter.bind(config)

                # Arrange: another session holds the key's lock.
                async with provider.client.acquire() as conn:
                    transaction = conn.transaction()
                    await transaction.start()
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
                        f"{prefix}held",
                        namespace,
                    )
                    first = asyncio.create_task(
                        strategy.acquire(key="held", cost=1)
                    )
                    await asyncio.sleep(1.5)
                    await transaction.rollback()

                # Act
                admitted = await first
                second = await strategy.acquire(key="held", cost=1)

                # Assert
                assert admitted.allowed, prefix
                assert not second.allowed, prefix


@pytest.mark.integration
@pytest.mark.timeout(60)
async def test_schema_with_only_earlier_functions_warns_and_still_limits() -> (
    None
):
    """`auto_migrate=False` on a schema an earlier release installed warns and limits."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    from grelmicro.errors import Grelmicro047Warning  # noqa: PLC0415

    table = "grelmicro_rate_limiter"
    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        provider = PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        )
        async with provider:
            # Arrange: the schema as an earlier release left it.
            async with PostgresRateLimiterAdapter(
                provider=provider, table_name=table
            ):
                pass
            await provider.client.execute(
                f"DROP FUNCTION {table}_tb_acquire_v2, {table}_gcra_acquire_v2"
            )
            for sql in RATE_LIMITER:
                await provider.client.execute(sql)
            async with PostgresRateLimiterAdapter(
                provider=provider, table_name=table, auto_migrate=False
            ) as adapter:
                for config in (
                    TokenBucketConfig(capacity=1, refill_rate=0.001),
                    SlidingWindowConfig(limit=1, window=60),
                ):
                    strategy = adapter.bind(config)

                    # Act
                    with pytest.warns(
                        Grelmicro047Warning, match="auto_migrate"
                    ):
                        first = await strategy.acquire(key="old", cost=1)
                    second = await strategy.acquire(key="old", cost=1)

                    # Assert
                    assert first.allowed
                    assert not second.allowed
