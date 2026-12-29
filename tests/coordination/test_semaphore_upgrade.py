"""Prove an app that takes no semaphore keeps the schema it had on 0.45."""

from collections.abc import AsyncGenerator, Generator
from pathlib import Path

import pytest
from asyncpg.exceptions import UndefinedFunctionError
from testcontainers.community.postgres import PostgresContainer

from grelmicro.coordination import Coordination
from grelmicro.coordination.errors import LockAcquireError
from grelmicro.coordination.postgres import PostgresSemaphoreAdapter
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.sqlite import SQLiteProvider

pytestmark = [pytest.mark.timeout(60)]

TABLE = "grelmicro_semaphores"

_SQL_TABLE_EXISTS = "SELECT to_regclass($1) IS NOT NULL;"

_SQL_FUNCTION_EXISTS = (
    "SELECT EXISTS (SELECT 1 FROM pg_proc WHERE proname = $1);"
)


# --- SQLite ---


async def _sqlite_has_table(provider: SQLiteProvider) -> bool:
    """Tell whether the semaphore table exists in the SQLite file."""
    async with provider.client.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;",
        (TABLE,),
    ) as cursor:
        return await cursor.fetchone() is not None


async def test_sqlite_lock_only_app_creates_no_semaphore_table(
    tmp_path: Path,
) -> None:
    """Opening `Coordination(provider)` and taking a lock leaves no semaphore table."""
    # Arrange
    provider = SQLiteProvider(str(tmp_path / "app.db"))

    # Act
    async with provider, Coordination(provider) as coordination:
        async with coordination.lock("exports"):
            pass

        # Assert
        assert await _sqlite_has_table(provider) is False


async def test_sqlite_first_semaphore_call_creates_its_table(
    tmp_path: Path,
) -> None:
    """The semaphore table appears at the first permit, and serves it."""
    # Arrange
    provider = SQLiteProvider(str(tmp_path / "app.db"))
    async with provider, Coordination(provider) as coordination:
        semaphore = coordination.semaphore("exports", limit=2)

        # Act
        async with semaphore:
            held = await semaphore.holders()

        # Assert
        assert held == 1
        assert await _sqlite_has_table(provider) is True


# --- Postgres ---


@pytest.fixture(scope="module")
def postgres_url() -> Generator[str]:
    """Start one Postgres for the module, and return its URL."""
    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


@pytest.fixture
async def admin(postgres_url: str) -> AsyncGenerator[PostgresProvider]:
    """Provide an open provider on the role that owns the schema."""
    async with PostgresProvider(postgres_url) as postgres:
        yield postgres
        await postgres.client.execute(
            f"DROP TABLE IF EXISTS {TABLE};"
            f"DROP FUNCTION IF EXISTS {TABLE}_acquire_v1;"
        )


async def _postgres_has_table(provider: PostgresProvider) -> bool:
    """Tell whether the semaphore table exists in the database."""
    return bool(await provider.client.fetchval(_SQL_TABLE_EXISTS, TABLE))


async def _postgres_has_function(provider: PostgresProvider) -> bool:
    """Tell whether the semaphore grant function exists in the database."""
    return bool(
        await provider.client.fetchval(
            _SQL_FUNCTION_EXISTS, f"{TABLE}_acquire_v1"
        )
    )


@pytest.mark.integration
async def test_postgres_lock_only_app_creates_no_semaphore_schema(
    admin: PostgresProvider,
) -> None:
    """Opening `Coordination(provider)` and taking a lock adds no semaphore table or function."""
    # Act
    async with (
        Coordination(admin) as coordination,
        coordination.lock("exports"),
    ):
        pass

    # Assert
    assert await _postgres_has_table(admin) is False
    assert await _postgres_has_function(admin) is False


@pytest.mark.integration
async def test_postgres_first_semaphore_call_creates_its_schema(
    admin: PostgresProvider,
) -> None:
    """The table and its function appear at the first permit, not at open."""
    async with Coordination(admin) as coordination:
        opened_with_table = await _postgres_has_table(admin)
        semaphore = coordination.semaphore("exports", limit=2)

        async with semaphore:
            held = await semaphore.holders()

    assert opened_with_table is False
    assert held == 1
    assert await _postgres_has_table(admin) is True
    assert await _postgres_has_function(admin) is True


@pytest.mark.integration
async def test_postgres_without_auto_migrate_creates_nothing(
    admin: PostgresProvider,
) -> None:
    """With `auto_migrate=False` the first permit names the missing function."""
    backend = PostgresSemaphoreAdapter(provider=admin, auto_migrate=False)
    async with Coordination(semaphore=backend) as coordination:
        semaphore = coordination.semaphore("exports", limit=2)

        with pytest.raises(LockAcquireError) as caught:
            await semaphore.acquire_nowait()

    assert isinstance(caught.value.__cause__, UndefinedFunctionError)
    assert f"{TABLE}_acquire_v1" in str(caught.value.__cause__)
    assert await _postgres_has_table(admin) is False
    assert await _postgres_has_function(admin) is False
