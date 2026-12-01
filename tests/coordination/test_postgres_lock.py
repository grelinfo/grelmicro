"""Tests for the Postgres Lock Adapter."""

from datetime import timedelta

import pytest
from pytest_mock import MockerFixture

from grelmicro.coordination.postgres import (
    PostgresLeaderElectionAdapter,
    PostgresLockAdapter,
    PostgresReadWriteLockAdapter,
    PostgresScheduleAdapter,
)
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.providers.postgres import PostgresProvider

pytestmark = [pytest.mark.timeout(5)]

URL = "postgresql://test_user:test_password@test_host:1234/test_db"


@pytest.mark.parametrize(
    "table_name",
    [
        "locks table",
        "%locks",
        "locks;table",
        "locks' OR '1'='1",
        "locks; DROP TABLE users; --",
    ],
)
def test_table_name_invalid(table_name: str) -> None:
    """Invalid SQL identifiers for the table name raise."""
    with pytest.raises(
        ValueError, match=r"Table name '.*' is not a valid SQL identifier"
    ):
        PostgresLockAdapter(
            provider=PostgresProvider(URL), table_name=table_name
        )


async def test_out_of_context_errors() -> None:
    """Adapter methods raise when called outside the context manager."""
    backend = PostgresLockAdapter(
        provider=PostgresProvider(URL), table_name="locks"
    )
    name = "lock"
    token = "token"

    with pytest.raises(OutOfContextError):
        await backend.acquire(
            name=name, token=token, duration=timedelta(seconds=1)
        )
    with pytest.raises(OutOfContextError):
        await backend.release(name=name, token=token)
    with pytest.raises(OutOfContextError):
        await backend.locked(name=name)
    with pytest.raises(OutOfContextError):
        await backend.owned(name=name, token=token)


def test_adapter_with_implicit_env_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("POSTGRES_URL", URL)

    backend = PostgresLockAdapter(table_name="locks")

    assert backend.provider.url == URL
    assert backend._owns_provider is True


def test_adapter_borrows_external_provider() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = PostgresProvider(URL)
    backend = PostgresLockAdapter(provider=provider, table_name="locks")

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_adapter_env_prefix_passed_to_implicit_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`env_prefix=` reaches the implicit provider."""
    monkeypatch.setenv("WRITE_POSTGRES_URL", URL)

    backend = PostgresLockAdapter(
        env_prefix="WRITE_POSTGRES_", table_name="locks"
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
        PostgresLockAdapter(table_name="locks")


def test_custom_table_name() -> None:
    """Custom `table_name=` is stored on the adapter."""
    backend = PostgresLockAdapter(
        provider=PostgresProvider(URL), table_name="my_locks"
    )

    assert backend._table_name == "my_locks"


@pytest.mark.parametrize(
    "adapter_type",
    [
        PostgresLockAdapter,
        PostgresReadWriteLockAdapter,
        PostgresScheduleAdapter,
        PostgresLeaderElectionAdapter,
    ],
)
async def test_failed_setup_closes_the_owned_provider(
    adapter_type: type[
        PostgresLockAdapter
        | PostgresReadWriteLockAdapter
        | PostgresScheduleAdapter
        | PostgresLeaderElectionAdapter
    ],
    mocker: MockerFixture,
) -> None:
    """A schema setup that fails after the owned provider opened closes it again."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = adapter_type(provider=provider, table_name="coordination")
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


@pytest.mark.parametrize(
    "adapter_type",
    [
        PostgresLockAdapter,
        PostgresReadWriteLockAdapter,
        PostgresScheduleAdapter,
        PostgresLeaderElectionAdapter,
    ],
)
async def test_failed_setup_leaves_a_given_provider_open(
    adapter_type: type[
        PostgresLockAdapter
        | PostgresReadWriteLockAdapter
        | PostgresScheduleAdapter
        | PostgresLeaderElectionAdapter
    ],
    mocker: MockerFixture,
) -> None:
    """A schema setup that fails leaves open a provider the caller passed in."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = adapter_type(provider=provider, table_name="coordination")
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


async def test_failed_shutdown_cleanup_still_closes_the_owned_provider(
    mocker: MockerFixture,
) -> None:
    """A failing expired-lease cleanup on exit still closes the owned provider."""
    # Arrange
    provider = PostgresProvider(URL)
    adapter = PostgresLockAdapter(provider=provider, table_name="locks")
    adapter._owns_provider = True
    pool = mocker.Mock()
    pool.execute = mocker.AsyncMock(side_effect=RuntimeError("cleanup failed"))
    mocker.patch.object(
        PostgresProvider,
        "client",
        new_callable=mocker.PropertyMock,
        return_value=pool,
    )
    closed = mocker.patch.object(provider, "__aexit__", new=mocker.AsyncMock())

    # Act
    with pytest.raises(RuntimeError, match="cleanup failed"):
        await adapter.__aexit__(None, None, None)

    # Assert
    closed.assert_awaited_once()
