"""Tests for SQLite Backends."""

import asyncio
import sqlite3
from datetime import timedelta
from pathlib import Path

import aiosqlite
import pytest
from pytest_mock import MockerFixture

from grelmicro.cache.sqlite import SQLiteCacheAdapter
from grelmicro.coordination.errors import LockAcquireError
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.sqlite import (
    SQLiteLeaderElectionAdapter,
    SQLiteLockAdapter,
    SQLiteReadWriteLockAdapter,
    SQLiteScheduleAdapter,
)
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider
from tests._faults import cancel_midflight

pytestmark = [pytest.mark.timeout(5)]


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
def test_sync_backend_table_name_invalid(table_name: str) -> None:
    """Test Synchronization Backend Table Name Invalid."""
    # Act / Assert
    with pytest.raises(
        ValueError, match=r"Table name '.*' is not a valid SQL identifier"
    ):
        SQLiteLockAdapter(
            provider=SQLiteProvider(":memory:"), table_name=table_name
        )


async def test_sync_backend_out_of_context_errors() -> None:
    """Test Synchronization Backend Out Of Context Errors."""
    # Arrange
    backend = SQLiteLockAdapter(
        provider=SQLiteProvider(":memory:"), table_name="locks"
    )
    name = "lock"
    key = "token"

    # Act / Assert
    with pytest.raises(OutOfContextError):
        await backend.acquire(
            name=name, token=key, duration=timedelta(seconds=1)
        )
    with pytest.raises(OutOfContextError):
        await backend.release(name=name, token=key)
    with pytest.raises(OutOfContextError):
        await backend.locked(name=name)
    with pytest.raises(OutOfContextError):
        await backend.owned(name=name, token=key)


def test_no_provider_builds_implicit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the adapter builds one from `SQLITE_PATH`."""
    # Arrange
    monkeypatch.setenv("SQLITE_PATH", "locks.db")

    # Act
    backend = SQLiteLockAdapter(table_name="locks")

    # Assert
    assert backend.provider.path == "locks.db"
    assert backend._owns_provider is True


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    # Arrange
    provider = SQLiteProvider("locks.db")

    # Act
    backend = SQLiteLockAdapter(provider=provider, table_name="locks")

    # Assert
    assert backend.provider is provider
    assert backend._owns_provider is False


def test_rebind_provider_borrows() -> None:
    """`_rebind_provider` swaps the provider and marks it borrowed."""
    # Arrange
    backend = SQLiteLockAdapter(
        provider=SQLiteProvider("a.db"), table_name="locks"
    )
    shared = SQLiteProvider("shared.db")

    # Act
    backend._rebind_provider(shared)

    # Assert
    assert backend.provider is shared
    assert backend._owns_provider is False


def test_sqlite_env_var_settings_validation_error() -> None:
    """Test SQLite Settings Validation Error."""
    # Assert / Act
    with pytest.raises(SettingsValidationError, match="SQLITE_PATH"):
        SQLiteLockAdapter(table_name="locks")


def test_sync_backend_custom_table_name() -> None:
    """Test Synchronization Backend Custom Table Name."""
    # Act
    backend = SQLiteLockAdapter(
        provider=SQLiteProvider(":memory:"), table_name="my_locks"
    )

    # Assert
    assert backend._table_name == "my_locks"


async def test_owned_provider_opens_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An implicit (owned) provider is opened on enter and closed on exit."""
    # Arrange
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    backend = SQLiteLockAdapter(
        table_name="locks"
    )  # builds and owns the provider

    # Act
    async with backend:
        fence = await backend.acquire(
            name="lock", token="token", duration=timedelta(seconds=1)
        )

    # Assert
    assert fence == 1
    with pytest.raises(OutOfContextError):
        _ = backend.provider.client


async def test_borrowed_provider_stays_open(tmp_path: Path) -> None:
    """A borrowed provider outlives the adapter that used it."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "shared.db")

    # Act
    async with provider:
        async with SQLiteLockAdapter(
            provider=provider, table_name="locks"
        ) as backend:
            await backend.acquire(
                name="lock", token="token", duration=timedelta(seconds=1)
            )

        # Assert
        assert provider.client is not None


async def test_shares_one_connection_with_another_component(
    tmp_path: Path,
) -> None:
    """A lock and a cache on one provider run on the same connection."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "shared.db")

    # Act
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as lock,
        SQLiteCacheAdapter(provider=provider) as cache,
    ):
        await lock.acquire(
            name="lock", token="token", duration=timedelta(seconds=1)
        )
        await cache.set(key="k", value=b"v", ttl=timedelta(seconds=10))

        # Assert
        assert lock.provider.client is cache.provider.client


async def test_acquire_and_release_commit_for_other_processes(
    tmp_path: Path,
) -> None:
    """Acquire and release are durable, not left open on the connection.

    The provider's connection runs in autocommit, so both statements commit
    when they finish. A second connection stands in for another process: it
    can only see writes that actually committed, which an assertion on the
    adapter's own connection could not distinguish.
    """
    # Arrange
    path = tmp_path / "locks.db"
    provider = SQLiteProvider(path)

    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        # Act
        await backend.acquire(
            name="lock", token="token", duration=timedelta(seconds=60)
        )

        # Assert
        async with (
            aiosqlite.connect(path) as other,
            other.execute("SELECT token FROM locks WHERE name = 'lock';") as c,
        ):
            assert await c.fetchone() == ("token",)

        # Act
        released = await backend.release(name="lock", token="token")

        # Assert
        assert released is True
        async with (
            aiosqlite.connect(path) as other,
            other.execute("SELECT token FROM locks WHERE name = 'lock';") as c,
        ):
            assert await c.fetchone() == (None,)
        assert provider.client.in_transaction is False


async def test_acquire_rolls_back_on_error(tmp_path: Path) -> None:
    """A failing acquire rolls back the open transaction and re-raises."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "locks.db")
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        conn = provider.client
        await conn.execute("DROP TABLE locks;")

        # Act / Assert
        with pytest.raises(Exception, match="no such table"):
            await backend.acquire(
                name="lock", token="token", duration=timedelta(seconds=1)
            )

        assert conn.in_transaction is False

        # Restore the schema so the context manager exit can run cleanly.
        await conn.execute(
            SQLiteLockAdapter._SQL_CREATE_TABLE_IF_NOT_EXISTS.format(
                table_name="locks"
            )
        )


async def test_acquire_cancelled_during_begin_leaves_no_transaction_open(
    tmp_path: Path,
) -> None:
    """A cancel while the transaction begins rolls it back, so the next acquire works."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "locks.db")
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        # Act
        await cancel_midflight(
            lambda: backend.acquire(
                name="lock", token="first", duration=timedelta(seconds=1)
            )
        )
        fence = await backend.acquire(
            name="lock", token="second", duration=timedelta(seconds=1)
        )

        # Assert
        assert fence is not None
        assert provider.client.in_transaction is False


async def test_acquire_cancelled_while_begin_waits_leaves_no_transaction_open(
    tmp_path: Path,
) -> None:
    """A cancel while the begin waits for a writer rolls back, keeping the connection usable."""
    # Arrange
    path = tmp_path / "locks.db"
    provider = SQLiteProvider(path)
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        other = sqlite3.connect(path, isolation_level=None)
        other.execute("BEGIN IMMEDIATE;")
        task = asyncio.create_task(
            backend.acquire(
                name="lock", token="first", duration=timedelta(seconds=1)
            )
        )
        await asyncio.sleep(0.1)

        # Act
        task.cancel()
        other.execute("COMMIT;")
        other.close()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Assert
        assert provider.client.in_transaction is False
        fence = await backend.acquire(
            name="lock", token="second", duration=timedelta(seconds=1)
        )
        assert fence is not None


@pytest.mark.parametrize("commit_runs", [False, True])
async def test_acquire_cancelled_during_commit_leaves_no_transaction_open(
    tmp_path: Path,
    commit_runs: bool,  # noqa: FBT001
) -> None:
    """A cancel while the commit waits rolls back, so the connection stays usable."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "locks.db")
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        conn = provider.client
        execute = conn.execute
        committing = asyncio.Event()

        async def commit_late(sql: str) -> object:
            committing.set()
            if commit_runs:
                result = await execute(sql)
                await asyncio.sleep(1)
                return result
            await asyncio.sleep(1)
            return await execute(sql)

        def slow_commit(sql: str, *args: object) -> object:
            if sql == "COMMIT;":
                return commit_late(sql)
            return execute(sql, *args)

        conn.execute = slow_commit  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]
        task = asyncio.create_task(
            backend.acquire(
                name="lock", token="first", duration=timedelta(seconds=1)
            )
        )
        await committing.wait()

        # Act
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        conn.execute = execute  # type: ignore[method-assign]

        # Assert
        assert conn.in_transaction is False
        fence = await backend.acquire(
            name="lock",
            token="first" if commit_runs else "second",
            duration=timedelta(seconds=1),
        )
        assert fence is not None


async def test_tasklock_holder_takes_back_its_own_hold(tmp_path: Path) -> None:
    """A hold rounded up to the millisecond lets its own holder back in on time.

    SQLite can keep a lease up to a millisecond past what was asked. The
    instance that set the hold still gets through once the hold ran out on
    its own clock.
    """
    hold = timedelta(milliseconds=300)
    provider = SQLiteProvider(str(tmp_path / "hold.db"))
    async with (
        provider,
        SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
    ):
        holder = TaskLock(
            "hold", backend=backend, min_hold_duration=hold, lease_duration=10
        )
        async with holder:
            pass
        await asyncio.sleep(hold.total_seconds())

        async with holder:
            pass


async def test_lock_on_a_closed_provider_names_opening_it() -> None:
    """A lock on a Provider that is not open says so instead of retrying."""
    # Arrange
    provider = SQLiteProvider(":memory:")
    lock = Lock(
        "closed",
        backend=SQLiteLockAdapter(provider=provider, table_name="locks"),
    )

    # Act
    with pytest.raises(LockAcquireError) as error:
        await lock.acquire()

    # Assert
    msg = str(error.value)
    assert isinstance(error.value.__cause__, OutOfContextError)
    assert "The backend is not open." in msg
    assert "retry" not in msg


@pytest.mark.parametrize(
    "adapter_type",
    [
        SQLiteLockAdapter,
        SQLiteReadWriteLockAdapter,
        SQLiteScheduleAdapter,
        SQLiteLeaderElectionAdapter,
    ],
)
async def test_failed_setup_closes_the_owned_provider(
    tmp_path: Path,
    adapter_type: type[
        SQLiteLockAdapter
        | SQLiteReadWriteLockAdapter
        | SQLiteScheduleAdapter
        | SQLiteLeaderElectionAdapter
    ],
    mocker: MockerFixture,
) -> None:
    """A table setup that fails after the owned provider opened closes it again."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "coordination.db")
    adapter = adapter_type(provider=provider, table_name="coordination")
    adapter._owns_provider = True
    closed = mocker.spy(provider, "__aexit__")
    broken = "CREATE TABLE {table_name} (;"
    if isinstance(adapter, SQLiteReadWriteLockAdapter):
        adapter._SQL_CREATE_TABLES = (broken, broken)
    else:
        adapter._SQL_CREATE_TABLE_IF_NOT_EXISTS = broken

    # Act
    with pytest.raises(sqlite3.OperationalError):
        await adapter.__aenter__()

    # Assert
    closed.assert_awaited_once()
    with pytest.raises(OutOfContextError):
        _ = provider.client


@pytest.mark.parametrize(
    "adapter_type",
    [
        SQLiteLockAdapter,
        SQLiteReadWriteLockAdapter,
        SQLiteScheduleAdapter,
        SQLiteLeaderElectionAdapter,
    ],
)
async def test_failed_setup_leaves_a_given_provider_open(
    tmp_path: Path,
    adapter_type: type[
        SQLiteLockAdapter
        | SQLiteReadWriteLockAdapter
        | SQLiteScheduleAdapter
        | SQLiteLeaderElectionAdapter
    ],
) -> None:
    """A table setup that fails leaves open a provider the caller passed in."""
    # Arrange
    async with SQLiteProvider(tmp_path / "coordination.db") as provider:
        adapter = adapter_type(provider=provider, table_name="coordination")
        broken = "CREATE TABLE {table_name} (;"
        if isinstance(adapter, SQLiteReadWriteLockAdapter):
            adapter._SQL_CREATE_TABLES = (broken, broken)
        else:
            adapter._SQL_CREATE_TABLE_IF_NOT_EXISTS = broken

        # Act
        with pytest.raises(sqlite3.OperationalError):
            await adapter.__aenter__()

        # Assert
        assert provider.client is not None


async def test_failed_shutdown_cleanup_still_closes_the_owned_provider(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """A failing expired-lease cleanup on exit still closes the owned provider."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "locks.db")
    adapter = SQLiteLockAdapter(provider=provider, table_name="locks")
    adapter._owns_provider = True
    await adapter.__aenter__()
    mocker.patch.object(
        aiosqlite.Connection,
        "execute",
        side_effect=sqlite3.OperationalError("cleanup failed"),
    )

    # Act
    with pytest.raises(sqlite3.OperationalError, match="cleanup failed"):
        await adapter.__aexit__(None, None, None)

    # Assert
    with pytest.raises(OutOfContextError):
        _ = provider.client
