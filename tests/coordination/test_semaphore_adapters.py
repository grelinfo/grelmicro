"""Test the semaphore adapter wiring outside the conformance suite."""

from datetime import timedelta
from functools import partial
from types import TracebackType
from typing import Self
from unittest.mock import AsyncMock, MagicMock

import anyio
import anyio.lowlevel
import pytest

from grelmicro.coordination import Semaphore
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import MemorySemaphoreAdapter
from grelmicro.coordination.postgres import (
    PostgresLockAdapter,
    PostgresSemaphoreAdapter,
)
from grelmicro.coordination.readwritelock import ReadWriteLock
from grelmicro.coordination.redis import (
    RedisLeaderElectionAdapter,
    RedisLockAdapter,
    RedisReadWriteLockAdapter,
    RedisSemaphoreAdapter,
)
from grelmicro.coordination.sqlite import SQLiteSemaphoreAdapter
from grelmicro.errors import SettingsValidationError
from grelmicro.providers import Provider
from grelmicro.providers.memory import MemoryProvider
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider
from tests._postgres import executed_statements, mock_pool

pytestmark = [pytest.mark.timeout(10)]

REDIS_URL = "redis://:test_password@test_host:1234/0"
POSTGRES_URL = "postgresql://test:test@test_host:5432/test"

NAMES = ("exports", "exports:r", "exports:i", "fence:exports", "le_us:x", "a")
"""Names that end or start like the keys other patterns build."""

PERMIT_CALLS = (
    "acquire_permit",
    "renew_permit",
    "release_permit",
    "permits_held",
    "owns_permit",
)
"""Every `SemaphoreBackend` call that reads or writes permits."""

MIGRATION = 3
"""Statements one Postgres migration runs: the guard, the table, the function."""


async def _yield(*_args: object) -> None:
    """Stand in for a statement that hands the loop to another task."""
    await anyio.lowlevel.checkpoint()


async def _call(adapter: PostgresSemaphoreAdapter, call: str) -> object:
    """Run one permit call with valid arguments."""
    lease = timedelta(seconds=5)
    match call:
        case "acquire_permit":
            return await adapter.acquire_permit(
                name="exports", token="t", limit=1, duration=lease
            )
        case "renew_permit":
            return await adapter.renew_permit(
                name="exports", token="t", duration=lease
            )
        case "release_permit":
            return await adapter.release_permit(name="exports", token="t")
        case "permits_held":
            return await adapter.permits_held(name="exports")
        case _:
            return await adapter.owns_permit(name="exports", token="t")


class _StubProvider:
    """Minimal provider-shaped stub tracking enter and exit calls."""

    is_cluster = False
    prefix = ""
    table_names = None

    def __init__(self) -> None:
        self.client = MagicMock()
        self.connection_lock = _NoLock()
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self) -> Self:
        self.enter_count += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.exit_count += 1


class _NoLock:
    """An async context manager that guards nothing."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


# --- Redis ---


def test_redis_implicit_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("REDIS_URL", REDIS_URL)

    adapter = RedisSemaphoreAdapter()

    assert adapter.provider.url == REDIS_URL
    assert adapter._owns_provider is True


def test_redis_rebind_provider() -> None:
    """A rebound provider is borrowed and the scripts follow it."""
    adapter = RedisSemaphoreAdapter(provider=RedisProvider(REDIS_URL))
    other = RedisProvider(REDIS_URL)

    adapter._rebind_provider(other)

    assert adapter.provider is other
    assert adapter._owns_provider is False


async def test_redis_owned_provider_opens_and_closes() -> None:
    """When owned, the adapter opens and closes its provider."""
    stub = _StubProvider()
    adapter = RedisSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]
    adapter._owns_provider = True

    async with adapter:
        pass

    assert stub.enter_count == 1
    assert stub.exit_count == 1


@pytest.mark.parametrize(
    "provider",
    [RedisProvider(REDIS_URL), ValkeyProvider("valkey://test_host:1234/0")],
    ids=["redis", "valkey"],
)
def test_redis_provider_factory(provider: RedisProvider) -> None:
    """Both Redis providers build the semaphore adapter on themselves."""
    adapter = provider.semaphore_backend()

    assert isinstance(adapter, RedisSemaphoreAdapter)
    assert adapter.provider is provider


def test_one_key_per_semaphore() -> None:
    """A semaphore name is one key, so no call can cross a slot."""
    adapter = RedisSemaphoreAdapter(provider=RedisProvider(REDIS_URL))

    assert adapter._key("semaphore:exports") == "semaphore:exports"


@pytest.mark.parametrize("provider_prefix", ["", "app:"])
def test_no_semaphore_key_reaches_another_pattern(provider_prefix: str) -> None:
    """No semaphore name reaches a key a lock, read-write lock or leader uses.

    A lock name can reach another lock's key on Redis (`fence:`, `:r`,
    `:i`, `le_us:`). A semaphore adds one key under its own `semaphore:`
    marker and no suffix, so neither side reaches the other.
    """
    # Arrange
    provider = RedisProvider(REDIS_URL, prefix=provider_prefix)
    semaphore = RedisSemaphoreAdapter(provider=provider)
    lock = RedisLockAdapter(provider=provider)
    rwlock = RedisReadWriteLockAdapter(provider=provider)
    leader = RedisLeaderElectionAdapter(provider=provider)

    # Act
    ours = {
        semaphore._key(Semaphore(name, limit=1, env_load=False)._lock_name)
        for name in NAMES
    }
    theirs: set[str] = set()
    for name in NAMES:
        lock_name = Lock(name, env_load=False)._lock_name
        theirs |= {lock._key(lock_name), lock._fence_key(lock_name)}
        theirs |= set(
            rwlock._keys(ReadWriteLock(name, env_load=False)._lock_name)
        )
        theirs.add(leader._key(name))

    # Assert
    assert len(ours) == len(NAMES)
    assert not ours & theirs


# --- Postgres ---


def test_postgres_table_name_must_be_an_identifier() -> None:
    """A table name that is not an identifier is refused at construction."""
    with pytest.raises(SettingsValidationError, match="valid SQL identifier"):
        PostgresSemaphoreAdapter(table_name="s; DROP TABLE users")


def test_postgres_table_name_must_fit_its_function_name() -> None:
    """A table name too long for its function name is refused."""
    with pytest.raises(SettingsValidationError, match="table_name"):
        PostgresSemaphoreAdapter(table_name="t" * 60)


def test_postgres_implicit_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("POSTGRES_URL", POSTGRES_URL)

    adapter = PostgresSemaphoreAdapter()

    assert adapter._owns_provider is True


def test_postgres_rebind_provider() -> None:
    """A rebound provider is borrowed rather than owned."""
    adapter = PostgresSemaphoreAdapter(provider=PostgresProvider(POSTGRES_URL))
    other = PostgresProvider(POSTGRES_URL)

    adapter._rebind_provider(other)

    assert adapter.provider is other
    assert adapter._owns_provider is False


async def test_postgres_owned_provider_opens_and_closes() -> None:
    """When owned, the adapter opens and closes its provider."""
    stub = _StubProvider()
    adapter = PostgresSemaphoreAdapter(
        provider=stub,  # ty: ignore[invalid-argument-type]
        auto_migrate=False,
    )
    adapter._owns_provider = True

    async with adapter:
        pass

    assert stub.enter_count == 1
    assert stub.exit_count == 1


async def test_postgres_opens_without_touching_the_schema() -> None:
    """Opening runs no SQL, so an app that takes no semaphore adds nothing."""
    # Arrange
    stub = _StubProvider()
    stub.client = mock_pool()
    adapter = PostgresSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    # Act
    async with adapter:
        pass

    # Assert
    assert executed_statements(stub.client) == []


@pytest.mark.parametrize("call", PERMIT_CALLS)
async def test_postgres_first_permit_call_migrates_once(call: str) -> None:
    """Each permit call installs the table and the grant function first, once."""
    # Arrange
    stub = _StubProvider()
    stub.client = mock_pool()
    stub.client.fetchval = AsyncMock(return_value=0)
    adapter = PostgresSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    # Act
    calls = (call, call)
    async with adapter:
        for each in calls:
            await _call(adapter, each)

    # Assert
    statements = executed_statements(stub.client)
    assert len(statements) == MIGRATION
    assert "pg_advisory_xact_lock" in statements[0]
    assert "CREATE TABLE IF NOT EXISTS grelmicro_semaphores" in statements[1]
    assert "grelmicro_semaphores_acquire_v1" in statements[2]
    assert "{" not in statements[2]
    assert stub.client.fetchval.await_count == len(calls)


async def test_postgres_concurrent_first_calls_migrate_once() -> None:
    """Two first calls racing in one process install the schema once."""
    # Arrange
    stub = _StubProvider()
    stub.client = mock_pool()
    stub.client.fetchval = AsyncMock(return_value=0)
    stub.client.connection.execute.side_effect = _yield
    adapter = PostgresSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    # Act
    async with adapter, anyio.create_task_group() as group:
        group.start_soon(_call, adapter, "permits_held")
        group.start_soon(_call, adapter, "permits_held")

    # Assert
    assert len(executed_statements(stub.client)) == MIGRATION


async def test_postgres_without_auto_migrate_never_migrates() -> None:
    """With `auto_migrate=False`, permit calls run no DDL."""
    # Arrange
    stub = _StubProvider()
    stub.client = mock_pool()
    stub.client.fetchval = AsyncMock(return_value=0)
    adapter = PostgresSemaphoreAdapter(
        provider=stub,  # ty: ignore[invalid-argument-type]
        auto_migrate=False,
    )

    # Act
    for call in PERMIT_CALLS:
        await _call(adapter, call)

    # Assert
    assert executed_statements(stub.client) == []


async def test_postgres_failed_migration_is_retried() -> None:
    """A migration that fails raises at the call, and the next call tries again."""
    # Arrange
    stub = _StubProvider()
    stub.client = mock_pool()
    stub.client.fetchval = AsyncMock(return_value=0)
    stub.client.connection.execute.side_effect = [RuntimeError("no rights")]
    adapter = PostgresSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    async with adapter:
        # Act
        with pytest.raises(RuntimeError, match="no rights"):
            await adapter.permits_held(name="exports")
        stub.client.connection.execute.side_effect = None
        held = await adapter.permits_held(name="exports")

    # Assert
    assert held == 0
    assert len(executed_statements(stub.client)) == 1 + MIGRATION


def test_postgres_provider_factory() -> None:
    """`PostgresProvider.semaphore_backend()` returns a bound adapter."""
    provider = PostgresProvider(POSTGRES_URL)

    adapter = provider.semaphore_backend()

    assert isinstance(adapter, PostgresSemaphoreAdapter)
    assert adapter.provider is provider


def test_postgres_semaphores_have_their_own_table() -> None:
    """Permits never land in the lock table."""
    provider = PostgresProvider(POSTGRES_URL)

    assert provider.semaphore_backend()._table_name == "grelmicro_semaphores"
    assert PostgresLockAdapter(provider=provider)._table_name != (
        "grelmicro_semaphores"
    )


# --- SQLite ---


def test_sqlite_table_name_must_be_an_identifier() -> None:
    """A table name that is not an identifier is refused at construction."""
    with pytest.raises(SettingsValidationError, match="valid SQL identifier"):
        SQLiteSemaphoreAdapter(table_name="s; DROP TABLE users")


def test_sqlite_implicit_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("SQLITE_PATH", ":memory:")

    adapter = SQLiteSemaphoreAdapter()

    assert adapter._owns_provider is True


def test_sqlite_rebind_provider() -> None:
    """A rebound provider is borrowed rather than owned."""
    adapter = SQLiteSemaphoreAdapter(provider=SQLiteProvider(":memory:"))
    other = SQLiteProvider(":memory:")

    adapter._rebind_provider(other)

    assert adapter.provider is other
    assert adapter._owns_provider is False


async def test_sqlite_owned_provider_opens_and_closes() -> None:
    """When owned, the adapter opens its provider, builds its table, closes it."""
    adapter = SQLiteSemaphoreAdapter(provider=SQLiteProvider(":memory:"))
    adapter._owns_provider = True

    async with adapter:
        assert await adapter.permits_held(name="semaphore:exports") == 0


async def test_sqlite_opens_without_touching_the_schema() -> None:
    """Opening runs no SQL, so an app that takes no semaphore adds nothing."""
    # Arrange
    stub = _StubProvider()
    adapter = SQLiteSemaphoreAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    # Act
    async with adapter:
        pass

    # Assert
    stub.client.execute.assert_not_called()


async def test_sqlite_failed_table_is_retried() -> None:
    """A table that cannot be built raises at the call, and the next call tries again."""
    # Arrange
    provider = SQLiteProvider(":memory:")
    adapter = SQLiteSemaphoreAdapter(provider=provider)
    async with provider, adapter:
        real = provider.client.execute
        provider.client.execute = AsyncMock(  # ty: ignore[invalid-assignment]
            side_effect=RuntimeError("read-only file")
        )

        # Act
        with pytest.raises(RuntimeError, match="read-only file"):
            await adapter.permits_held(name="exports")
        provider.client.execute = real  # ty: ignore[invalid-assignment]
        held = await adapter.permits_held(name="exports")

    # Assert
    assert held == 0


async def test_sqlite_concurrent_first_calls_build_the_table_once() -> None:
    """Two first calls racing in one process build the table once."""
    # Arrange
    provider = SQLiteProvider(":memory:")
    adapter = SQLiteSemaphoreAdapter(provider=provider)
    owns = partial(adapter.owns_permit, name="exports", token="t")
    async with provider, adapter:
        execute = MagicMock(wraps=provider.client.execute)
        provider.client.execute = execute  # ty: ignore[invalid-assignment]

        # Act
        async with anyio.create_task_group() as group:
            group.start_soon(owns)
            group.start_soon(owns)

    # Assert
    creates = [
        call
        for call in execute.call_args_list
        if "CREATE TABLE" in call.args[0]
    ]
    assert len(creates) == 1


async def test_sqlite_reopen_builds_the_table_again() -> None:
    """A new in-memory file after a reopen gets its table at the next call."""
    provider = SQLiteProvider(":memory:")
    adapter = SQLiteSemaphoreAdapter(provider=provider)
    async with provider, adapter:
        assert await adapter.permits_held(name="exports") == 0
    async with provider, adapter:
        assert await adapter.permits_held(name="exports") == 0


def test_sqlite_provider_factory() -> None:
    """`SQLiteProvider.semaphore_backend()` returns a bound adapter."""
    provider = SQLiteProvider(":memory:")

    adapter = provider.semaphore_backend()

    assert isinstance(adapter, SQLiteSemaphoreAdapter)
    assert adapter.provider is provider


# --- Memory and the base Provider ---


def test_memory_provider_caches_one_adapter() -> None:
    """`MemoryProvider.semaphore_backend()` hands back one shared adapter."""
    provider = MemoryProvider()

    first = provider.semaphore_backend()

    assert isinstance(first, MemorySemaphoreAdapter)
    assert provider.semaphore_backend() is first


def test_a_provider_without_semaphores_says_so() -> None:
    """A provider that ships no semaphore adapter names the keyword to use."""

    class _Bare(Provider):
        async def __aexit__(self, *args: object) -> None: ...

    with pytest.raises(NotImplementedError, match="Coordination\\(semaphore="):
        _Bare().semaphore_backend()
