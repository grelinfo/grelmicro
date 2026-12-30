"""SQLite coordination adapters."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self, cast

from typing_extensions import Doc

from grelmicro._async import run_to_completion
from grelmicro._duration import MILLISECOND, round_up
from grelmicro._json import json_loads
from grelmicro._unset import (
    DefaultTableName,
    default_name_site,
)
from grelmicro.coordination._protocol import (
    LeaderElectionBackend,
    LeaderRecord,
    LockBackend,
    ReadWriteLockBackend,
    ReadWriteLockState,
    ScheduleBackend,
    SemaphoreBackend,
    WriteGrant,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.providers._table_names import resolve_table_name
from grelmicro.providers.sqlite import SQLiteProvider, _check_default_table

if TYPE_CHECKING:
    from types import TracebackType

    from aiosqlite import Connection

    from grelmicro.types import BackendScope


_NOW = "strftime('%Y-%m-%d %H:%M:%f', 'now')"
"""The current UTC time as SQLite text, to the millisecond."""

_EXPIRE_AFTER = "strftime('%Y-%m-%d %H:%M:%f', 'now', '+' || ? || ' seconds')"
"""The UTC time a lease of `?` seconds from now ends, to the millisecond."""


def _expiry(column: str) -> str:
    """Return SQL that reads the expiry stored in `column` to the millisecond.

    An expiry stored in whole seconds holds through the last millisecond
    of that second.
    """
    return f"substr({column} || '.999', 1, 23)"


_TIME_SQL = {
    "now": _NOW,
    "expire_after": _EXPIRE_AFTER,
    "expiry": _expiry("expire_at"),
    "writer_expiry": _expiry("writer_expire_at"),
}
"""The time fragments a lease statement is formatted with."""


@asynccontextmanager
async def _immediate(provider: SQLiteProvider) -> AsyncGenerator[Connection]:
    """Run a body inside `BEGIN IMMEDIATE` on the provider's connection.

    The provider's lock serializes the single connection within the process,
    and the transaction's write lock serializes across processes sharing the
    file. The transaction commits when the body returns. It rolls back when
    the begin, the body or the commit raises or is cancelled, before the
    provider's lock is released.
    """
    conn = provider.client
    async with provider.connection_lock:
        try:
            await conn.execute("BEGIN IMMEDIATE;")
            yield conn
            await conn.execute("COMMIT;")
        except BaseException:
            await run_to_completion(
                _rollback(conn), what="rollback of a SQLite transaction"
            )
            raise


async def _rollback(conn: Connection) -> None:
    """Roll back the open transaction on `conn`, if there is one."""
    with suppress(sqlite3.OperationalError):
        await conn.execute("ROLLBACK;")


def _seconds_text(duration: timedelta) -> str:
    """Return `duration` as seconds text for `_EXPIRE_AFTER`, such as `"12.500"`.

    The duration is rounded up to the millisecond.
    """
    milliseconds = round_up(duration, MILLISECOND)
    return f"{milliseconds // 1000}.{milliseconds % 1000:03d}"


class SQLiteLockAdapter(LockBackend):
    """SQLite Lock Adapter.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `LockBackend` protocol for distributed locks on a single
    host. Pass an explicit `provider=` to share a connection with other
    components, or rely on the default `env_prefix=` to build one from
    environment variables.

    Fencing tokens live in a `fence` column on the lock row. Acquire runs
    inside a `BEGIN IMMEDIATE` transaction, bumps the fence on every
    free-to-held transition, keeps it on a same-holder extend, and returns it
    with `RETURNING fence`. Release clears the holder and expiry but keeps the
    row and its fence, so the fence is strictly monotonic per name across
    release and re-acquire cycles.

    The provider's lock serializes the single connection within the process,
    and the transaction's write lock serializes across processes sharing the
    same file.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.coordination import Coordination
    from grelmicro.providers.sqlite import SQLiteProvider

    sqlite = SQLiteProvider("app.db")
    micro = Grelmicro(uses=[sqlite, Coordination(lock=sqlite)])
    ```
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLE_IF_NOT_EXISTS = """
                CREATE TABLE IF NOT EXISTS {table_name} (
                    name TEXT PRIMARY KEY,
                    token TEXT,
                    expire_at TEXT,
                    fence INTEGER NOT NULL DEFAULT 0
                );
                """

    _SQL_ACQUIRE_OR_EXTEND = """
                INSERT INTO {table_name} (name, token, expire_at, fence)
                VALUES (?, ?, {expire_after}, 1)
                ON CONFLICT (name) DO UPDATE
                SET token = EXCLUDED.token,
                    expire_at = EXCLUDED.expire_at,
                    fence = CASE
                        WHEN {table_name}.token = EXCLUDED.token
                             AND {expiry} >= {now}
                        THEN {table_name}.fence
                        ELSE {table_name}.fence + 1
                    END
                WHERE {table_name}.token = EXCLUDED.token
                   OR {table_name}.token IS NULL
                   OR {table_name}.expire_at IS NULL
                   OR {expiry} < {now}
                RETURNING fence;
                """

    _SQL_RELEASE = """
            UPDATE {table_name}
            SET token = NULL, expire_at = NULL
            WHERE name = ? AND token = ? AND {expiry} >= {now}
            RETURNING 1;
            """

    _SQL_RELEASE_ALL_EXPIRED = """
        UPDATE {table_name}
        SET token = NULL, expire_at = NULL
        WHERE {expiry} < {now};
        """

    _SQL_LOCKED = """
        SELECT 1 FROM {table_name}
        WHERE name = ? AND token IS NOT NULL AND {expiry} >= {now};
        """

    _SQL_OWNED = """
        SELECT 1 FROM {table_name}
        WHERE name = ? AND token = ? AND {expiry} >= {now};
        """

    def __init__(
        self,
        *,
        provider: Annotated[
            SQLiteProvider | None,
            Doc(
                """
                A pre-built `SQLiteProvider`. When set, the adapter
                borrows the provider's connection and does not manage
                its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves
                the path from `SQLITE_PATH` by default.
                """,
            ),
        ] = "SQLITE_",
        table_name: Annotated[
            str,
            Doc(
                """
                The table name to store the locks. Defaults to
                `grelmicro_locks`, which was `locks` before 0.46.0. Left at
                its default, opening refuses a database that holds only
                `locks`.
                """
            ),
        ] = DefaultTableName("grelmicro_locks"),
    ) -> None:
        """Initialize the lock backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        table_name = resolve_table_name(table_name, self._provider.table_names)
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._default_site = default_name_site(table_name)
        self._sql = {
            key: template.format(table_name=table_name, **_TIME_SQL)
            for key, template in {
                "acquire": self._SQL_ACQUIRE_OR_EXTEND,
                "release": self._SQL_RELEASE,
                "locked": self._SQL_LOCKED,
                "owned": self._SQL_OWNED,
            }.items()
        }
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and its provider when owned."""
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            self._loop = asyncio.get_running_loop()
            async with self._provider.connection_lock:
                await _check_default_table(
                    self._provider.client,
                    self._table_name,
                    adapter="SQLiteLockAdapter",
                    at=self._default_site,
                )
                await self._provider.client.execute(
                    self._SQL_CREATE_TABLE_IF_NOT_EXISTS.format(
                        table_name=self._table_name
                    ),
                )
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone.

        The provider closes even when the expired-lease cleanup fails.
        """
        try:
            async with self._provider.connection_lock:
                await self._provider.client.execute(
                    self._SQL_RELEASE_ALL_EXPIRED.format(
                        table_name=self._table_name, **_TIME_SQL
                    ),
                )
        finally:
            if self._owns_provider:
                await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def acquire(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Acquire a lock, returning the fencing token or `None`.

        Runs the read-modify-write inside a `BEGIN IMMEDIATE` transaction so
        the fence high-water update is serialized against concurrent writers.
        """
        async with (
            _immediate(self._provider) as conn,
            conn.execute(
                self._sql["acquire"], (name, token, _seconds_text(duration))
            ) as cursor,
        ):
            result = await cursor.fetchone()
        return int(result[0]) if result is not None else None

    async def release(self, *, name: str, token: str) -> bool:
        """Release the lock."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["release"], (name, token)) as cursor,
        ):
            result = await cursor.fetchone()
        return result is not None

    async def locked(self, *, name: str) -> bool:
        """Check if the lock is acquired."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["locked"], (name,)) as cursor,
        ):
            result = await cursor.fetchone()
        return result is not None

    async def owned(self, *, name: str, token: str) -> bool:
        """Check if the lock is owned."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["owned"], (name, token)) as cursor,
        ):
            result = await cursor.fetchone()
        return result is not None


class SQLiteReadWriteLockAdapter(ReadWriteLockBackend):
    """SQLite Read-Write Lock Adapter.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `ReadWriteLockBackend` protocol on a single host. One row
    per lock holds the writer token, the writer's expiry, and the generation
    counter. A side table holds one row per reader lease and one per writer
    intent.

    Every operation runs inside a `BEGIN IMMEDIATE` transaction, so the reap,
    the decision, and the write apply as one step. The provider's lock
    serializes the single connection within the process, and the
    transaction's write lock serializes across processes sharing the file.

    Lease durations are rounded up to the millisecond, the resolution
    SQLite date functions work at.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLES = (
        """
        CREATE TABLE IF NOT EXISTS {table_name} (
            name TEXT PRIMARY KEY,
            writer TEXT,
            writer_expire_at TEXT,
            generation INTEGER NOT NULL DEFAULT 0
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS {table_name}_holders (
            name TEXT NOT NULL,
            token TEXT NOT NULL,
            kind TEXT NOT NULL,
            expire_at TEXT NOT NULL,
            PRIMARY KEY (name, token, kind)
        );
        """,
    )

    _SQL_REAP = """
        DELETE FROM {table_name}_holders
        WHERE name = ? AND {expiry} < {now};
    """

    _SQL_ENSURE_ROW = """
        INSERT INTO {table_name} (name) VALUES (?)
        ON CONFLICT (name) DO NOTHING;
    """

    _SQL_SELECT_LOCK = """
        SELECT writer, writer_expire_at, generation,
               (writer IS NOT NULL
                AND {writer_expiry} >= {now})
        FROM {table_name} WHERE name = ?;
    """

    _SQL_COUNT_HOLDERS = """
        SELECT count(*) FROM {table_name}_holders
        WHERE name = ? AND kind = ? AND {expiry} >= {now};
    """

    _SQL_HOLDER_EXISTS = """
        SELECT 1 FROM {table_name}_holders
        WHERE name = ? AND token = ? AND kind = ?
          AND {expiry} >= {now};
    """

    _SQL_UPSERT_HOLDER = """
        INSERT INTO {table_name}_holders (name, token, kind, expire_at)
        VALUES (?, ?, ?, {expire_after})
        ON CONFLICT (name, token, kind)
        DO UPDATE SET expire_at = excluded.expire_at;
    """

    _SQL_DELETE_HOLDER = """
        DELETE FROM {table_name}_holders
        WHERE name = ? AND token = ? AND kind = ?
          AND {expiry} >= {now}
        RETURNING 1;
    """

    _SQL_SET_WRITER = """
        UPDATE {table_name}
        SET writer = ?,
            writer_expire_at = {expire_after},
            generation = generation + 1
        WHERE name = ?
        RETURNING generation;
    """

    _SQL_RENEW_WRITER = """
        UPDATE {table_name}
        SET writer_expire_at = {expire_after}
        WHERE name = ?;
    """

    _SQL_CLEAR_WRITER = """
        UPDATE {table_name}
        SET writer = NULL, writer_expire_at = NULL
        WHERE name = ? AND writer = ?
          AND {writer_expiry} >= {now}
        RETURNING generation;
    """

    def __init__(
        self,
        *,
        provider: Annotated[
            SQLiteProvider | None,
            Doc(
                """
                A pre-built `SQLiteProvider`. When set, the adapter borrows
                the provider's connection and does not manage its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves the
                path from `SQLITE_PATH` by default.
                """,
            ),
        ] = "SQLITE_",
        table_name: Annotated[
            str,
            Doc(
                """
                The table name to store the read-write locks. Its holders
                live in a side table named `{table_name}_holders`. Defaults
                to `grelmicro_rwlocks`, which was `rwlocks` before 0.46.0.
                Left at its default, opening refuses a database that holds
                only `rwlocks`.
                """
            ),
        ] = DefaultTableName("grelmicro_rwlocks"),
    ) -> None:
        """Initialize the read-write lock backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        table_name = resolve_table_name(table_name, self._provider.table_names)
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._default_site = default_name_site(table_name)
        self._sql = {
            key: template.format(table_name=table_name, **_TIME_SQL)
            for key, template in {
                "reap": self._SQL_REAP,
                "ensure_row": self._SQL_ENSURE_ROW,
                "select_lock": self._SQL_SELECT_LOCK,
                "count_holders": self._SQL_COUNT_HOLDERS,
                "holder_exists": self._SQL_HOLDER_EXISTS,
                "upsert_holder": self._SQL_UPSERT_HOLDER,
                "delete_holder": self._SQL_DELETE_HOLDER,
                "set_writer": self._SQL_SET_WRITER,
                "renew_writer": self._SQL_RENEW_WRITER,
                "clear_writer": self._SQL_CLEAR_WRITER,
            }.items()
        }
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and its provider when owned."""
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            self._loop = asyncio.get_running_loop()
            async with self._provider.connection_lock:
                await _check_default_table(
                    self._provider.client,
                    self._table_name,
                    adapter="SQLiteReadWriteLockAdapter",
                    at=self._default_site,
                )
                for sql in self._SQL_CREATE_TABLES:
                    await self._provider.client.execute(
                        sql.format(table_name=self._table_name)
                    )
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def _fetch(
        self, conn: Connection, key: str, params: tuple[object, ...]
    ) -> Any:  # noqa: ANN401
        """Run a statement and return its first row."""
        async with conn.execute(self._sql[key], params) as cursor:
            return await cursor.fetchone()

    async def acquire_read(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Acquire a read lease, returning the generation or `None`."""
        seconds = _seconds_text(duration)
        async with _immediate(self._provider) as conn:
            await conn.execute(self._sql["reap"], (name,))
            await conn.execute(self._sql["ensure_row"], (name,))
            row = await self._fetch(conn, "select_lock", (name,))
            assert row is not None  # noqa: S101
            generation, writing = int(row[2]), bool(row[3])
            held = await self._fetch(conn, "holder_exists", (name, token, "r"))
            if held is None:
                if writing:
                    return None
                intents = await self._fetch(conn, "count_holders", (name, "i"))
                assert intents is not None  # noqa: S101
                if int(intents[0]) > 0:
                    return None
            await conn.execute(
                self._sql["upsert_holder"], (name, token, "r", seconds)
            )
            return generation

    async def acquire_write(
        self, *, name: str, token: str, duration: timedelta, intent: bool = True
    ) -> WriteGrant | None:
        """Acquire the write lease, returning the grant or `None`."""
        seconds = _seconds_text(duration)
        async with _immediate(self._provider) as conn:
            await conn.execute(self._sql["reap"], (name,))
            await conn.execute(self._sql["ensure_row"], (name,))
            row = await self._fetch(conn, "select_lock", (name,))
            assert row is not None  # noqa: S101
            writer, generation, writing = row[0], int(row[2]), bool(row[3])
            if writing and writer == token:
                await conn.execute(self._sql["renew_writer"], (seconds, name))
                return WriteGrant(fencing_token=generation, poisoned=False)
            readers = await self._fetch(conn, "count_holders", (name, "r"))
            assert readers is not None  # noqa: S101
            if writing or int(readers[0]) > 0:
                if intent:
                    await conn.execute(
                        self._sql["upsert_holder"],
                        (name, token, "i", seconds),
                    )
                return None
            await conn.execute(
                f"DELETE FROM {self._table_name}_holders"  # noqa: S608
                " WHERE name = ? AND token = ? AND kind = 'i';",
                (name, token),
            )
            granted = await self._fetch(
                conn, "set_writer", (token, seconds, name)
            )
            assert granted is not None  # noqa: S101
            return WriteGrant(
                fencing_token=int(granted[0]), poisoned=writer is not None
            )

    async def release_read(self, *, name: str, token: str) -> bool:
        """Drop a read lease."""
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "delete_holder", (name, token, "r"))
            return row is not None

    async def release_write(self, *, name: str, token: str) -> bool:
        """Drop the write lease, leaving the lock clean."""
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "clear_writer", (name, token))
            return row is not None

    async def cancel_intent(self, *, name: str, token: str) -> bool:
        """Withdraw a writer intent."""
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "delete_holder", (name, token, "i"))
            return row is not None

    async def downgrade(
        self, *, name: str, token: str, duration: timedelta
    ) -> int | None:
        """Turn a held write lease into a read lease."""
        seconds = _seconds_text(duration)
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "clear_writer", (name, token))
            if row is None:
                return None
            await conn.execute(
                self._sql["upsert_holder"], (name, token, "r", seconds)
            )
            return int(row[0])

    async def state(self, *, name: str) -> ReadWriteLockState:
        """Return a point-in-time view of the lock."""
        async with _immediate(self._provider) as conn:
            await conn.execute(self._sql["reap"], (name,))
            row = await self._fetch(conn, "select_lock", (name,))
            if row is None:
                return ReadWriteLockState(
                    generation=0,
                    writing=False,
                    readers=0,
                    waiting_writers=0,
                )
            readers = await self._fetch(conn, "count_holders", (name, "r"))
            intents = await self._fetch(conn, "count_holders", (name, "i"))
            assert readers is not None  # noqa: S101
            assert intents is not None  # noqa: S101
            return ReadWriteLockState(
                generation=int(row[2]),
                writing=bool(row[3]),
                readers=int(readers[0]),
                waiting_writers=int(intents[0]),
            )

    async def owned_read(self, *, name: str, token: str) -> bool:
        """Check whether `token` holds a live read lease."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(
                self._sql["holder_exists"], (name, token, "r")
            ) as cursor,
        ):
            return await cursor.fetchone() is not None

    async def owned_write(self, *, name: str, token: str) -> bool:
        """Check whether `token` holds the live write lease."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["select_lock"], (name,)) as cursor,
        ):
            row = await cursor.fetchone()
        return row is not None and row[0] == token and bool(row[3])


class SQLiteSemaphoreAdapter(SemaphoreBackend):
    """SQLite Semaphore Adapter.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `SemaphoreBackend` protocol on a single host. One row per
    live permit holds its token and its expiry.

    A grant runs inside a `BEGIN IMMEDIATE` transaction, so the reap, the
    count, and the insert apply as one step. The provider's lock serializes
    the single connection within the process, and the transaction's write
    lock serializes across processes sharing the file. Every expiry is read
    from SQLite's own `'now'`, so each process on the host uses one clock.

    Lease durations are rounded up to the millisecond, the resolution
    SQLite date functions work at.

    The table is created at the first permit call, not on open, so an app
    that takes no semaphore adds nothing to its file.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            name TEXT NOT NULL,
            token TEXT NOT NULL,
            expire_at TEXT NOT NULL,
            PRIMARY KEY (name, token)
        );
    """

    _SQL_REAP = """
        DELETE FROM {table_name} WHERE name = ? AND expire_at <= {now};
    """

    _SQL_RENEW = """
        UPDATE {table_name} SET expire_at = {expire_after}
        WHERE name = ? AND token = ? AND expire_at > {now}
        RETURNING 1;
    """

    _SQL_COUNT = """
        SELECT count(*) FROM {table_name} WHERE name = ? AND expire_at > {now};
    """

    _SQL_INSERT = """
        INSERT INTO {table_name} (name, token, expire_at)
        VALUES (?, ?, {expire_after});
    """

    _SQL_RELEASE = """
        DELETE FROM {table_name}
        WHERE name = ? AND token = ? AND expire_at > {now}
        RETURNING 1;
    """

    _SQL_OWNS = """
        SELECT 1 FROM {table_name}
        WHERE name = ? AND token = ? AND expire_at > {now};
    """

    def __init__(
        self,
        *,
        provider: Annotated[
            SQLiteProvider | None,
            Doc(
                """
                A pre-built `SQLiteProvider`. When set, the adapter borrows
                the provider's connection and does not manage its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves the
                path from `SQLITE_PATH` by default.
                """,
            ),
        ] = "SQLITE_",
        table_name: Annotated[
            str,
            Doc("The table that stores one row per live permit."),
        ] = "grelmicro_semaphores",
    ) -> None:
        """Initialize the semaphore backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._sql = {
            key: template.format(table_name=table_name, **_TIME_SQL)
            for key, template in {
                "reap": self._SQL_REAP,
                "renew": self._SQL_RENEW,
                "count": self._SQL_COUNT,
                "insert": self._SQL_INSERT,
                "release": self._SQL_RELEASE,
                "owns": self._SQL_OWNS,
            }.items()
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        self._migrated = False

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and its provider when owned.

        The table waits for the first permit call.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        self._loop = asyncio.get_running_loop()
        self._migrated = False
        return self

    async def _ensure_schema(self) -> None:
        """Create the table once, before the first permit call runs."""
        if self._migrated:
            return
        async with self._provider.connection_lock:
            if not self._migrated:
                await self._provider.client.execute(
                    self._SQL_CREATE_TABLE.format(table_name=self._table_name)
                )
                self._migrated = True

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def _fetch(
        self, conn: Connection, key: str, params: tuple[object, ...]
    ) -> Any:  # noqa: ANN401
        """Run a statement and return its first row."""
        async with conn.execute(self._sql[key], params) as cursor:
            return await cursor.fetchone()

    async def acquire_permit(
        self, *, name: str, token: str, limit: int, duration: timedelta
    ) -> bool:
        """Take a permit, or renew the one `token` holds."""
        await self._ensure_schema()
        seconds = _seconds_text(duration)
        async with _immediate(self._provider) as conn:
            await conn.execute(self._sql["reap"], (name,))
            if await self._fetch(conn, "renew", (seconds, name, token)):
                return True
            held = await self._fetch(conn, "count", (name,))
            assert held is not None  # noqa: S101
            if int(held[0]) >= limit:
                return False
            await conn.execute(self._sql["insert"], (name, token, seconds))
            return True

    async def renew_permit(
        self, *, name: str, token: str, duration: timedelta
    ) -> bool:
        """Extend the live permit `token` holds."""
        await self._ensure_schema()
        seconds = _seconds_text(duration)
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "renew", (seconds, name, token))
            return row is not None

    async def release_permit(self, *, name: str, token: str) -> bool:
        """Drop the live permit `token` holds."""
        await self._ensure_schema()
        async with _immediate(self._provider) as conn:
            row = await self._fetch(conn, "release", (name, token))
            return row is not None

    async def permits_held(self, *, name: str) -> int:
        """Return how many live permits `name` holds."""
        await self._ensure_schema()
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["count"], (name,)) as cursor,
        ):
            row = await cursor.fetchone()
        assert row is not None  # noqa: S101
        return int(row[0])

    async def owns_permit(self, *, name: str, token: str) -> bool:
        """Check whether `token` holds a live permit."""
        await self._ensure_schema()
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["owns"], (name, token)) as cursor,
        ):
            return await cursor.fetchone() is not None


class SQLiteScheduleAdapter(ScheduleBackend):
    """SQLite Schedule Adapter.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `ScheduleBackend` protocol for durable distributed cron on a
    single host. Pass an explicit `provider=` to share a connection with other
    components, or rely on the default `env_prefix=` to build one from
    environment variables.

    The `last_fired` epoch is stored as a `REAL` column on a row keyed by
    `name`, and the claim decision runs in a single UPSERT gated by a `WHERE`
    clause. The cursor's `rowcount` tells whether this call performed the
    write, so the compare-and-set is atomic across processes sharing the file.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.coordination import Coordination
    from grelmicro.providers.sqlite import SQLiteProvider

    sqlite = SQLiteProvider("app.db")
    micro = Grelmicro(uses=[sqlite, Coordination(schedule=sqlite)])
    ```
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLE_IF_NOT_EXISTS = """
                CREATE TABLE IF NOT EXISTS {table_name} (
                    name TEXT PRIMARY KEY,
                    last_fired REAL NOT NULL
                );
                """

    _SQL_CLAIM = """
                INSERT INTO {table_name} (name, last_fired)
                VALUES (?, ?)
                ON CONFLICT (name) DO UPDATE
                SET last_fired = excluded.last_fired
                WHERE last_fired < excluded.last_fired;
                """

    _SQL_LAST_FIRED = """
        SELECT last_fired FROM {table_name} WHERE name = ?;
        """

    def __init__(
        self,
        *,
        provider: Annotated[
            SQLiteProvider | None,
            Doc(
                """
                A pre-built `SQLiteProvider`. When set, the adapter
                borrows the provider's connection and does not manage
                its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves
                the path from `SQLITE_PATH` by default.
                """,
            ),
        ] = "SQLITE_",
        table_name: Annotated[
            str,
            Doc(
                """
                The table name to store the schedules. Defaults to
                `grelmicro_schedules`, which was `schedules` before 0.46.0.
                Left at its default, opening refuses a database that holds
                only `schedules`.
                """
            ),
        ] = DefaultTableName("grelmicro_schedules"),
    ) -> None:
        """Initialize the schedule backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        table_name = resolve_table_name(table_name, self._provider.table_names)
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._default_site = default_name_site(table_name)
        self._claim_sql = self._SQL_CLAIM.format(table_name=table_name)
        self._last_fired_sql = self._SQL_LAST_FIRED.format(
            table_name=table_name
        )
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and its provider when owned."""
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            self._loop = asyncio.get_running_loop()
            async with self._provider.connection_lock:
                await _check_default_table(
                    self._provider.client,
                    self._table_name,
                    adapter="SQLiteScheduleAdapter",
                    at=self._default_site,
                )
                await self._provider.client.execute(
                    self._SQL_CREATE_TABLE_IF_NOT_EXISTS.format(
                        table_name=self._table_name
                    ),
                )
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def claim(self, name: str, due: float) -> bool:
        """Atomically claim the fire at `due`.

        Runs the gated UPSERT inside a `BEGIN IMMEDIATE` transaction so the
        compare-and-set is serialized against concurrent writers. The provider's
        lock serializes the single connection within the process, and the
        transaction's write lock serializes across processes sharing the file.
        An insert or a successful update changes one row (won), the gated update
        changes none (lost).
        """
        async with (
            _immediate(self._provider) as conn,
            conn.execute(self._claim_sql, (name, due)) as cursor,
        ):
            changes = cursor.rowcount
        return changes == 1

    async def last_fired(self, name: str) -> float | None:
        """Return the stored `last_fired` epoch, or `None`."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._last_fired_sql, (name,)) as cursor,
        ):
            result = await cursor.fetchone()
        return float(result[0]) if result is not None else None


class SQLiteLeaderElectionAdapter(LeaderElectionBackend):
    """SQLite Leader Election Adapter.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `LeaderElectionBackend` protocol on a single host. One row
    per election holds the `LeaderRecord`: the holder, the lease in whole
    milliseconds, when it was acquired and last renewed, when it expires,
    the number of holder changes, and the metadata as JSON.

    `acquire_or_renew` runs one gated UPSERT inside a `BEGIN IMMEDIATE`
    transaction. It inserts a fresh lease, renews a live lease held by the
    same token, or takes over an expired one. A live lease held by another
    token is left alone and read back. Every time comes from the SQLite
    clock and is stored to the millisecond, and lease durations are rounded
    up to the millisecond.

    The expired row is kept in place so a takeover can read the previous
    holder and bump `transitions`. Release expires the row in place, so the
    next holder counts a transition too. Only `acquire_or_renew`, `release`, and `get`
    treat an expired lease as vacant.

    The provider's lock serializes the single connection within the process,
    and the transaction's write lock serializes across processes sharing the
    same file.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.coordination import Coordination
    from grelmicro.providers.sqlite import SQLiteProvider

    sqlite = SQLiteProvider("app.db")
    micro = Grelmicro(uses=[sqlite, Coordination(leaderelection=sqlite)])
    ```
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLE_IF_NOT_EXISTS = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            name TEXT PRIMARY KEY,
            holder TEXT NOT NULL,
            lease_ms INTEGER NOT NULL,
            acquired_at TEXT NOT NULL,
            renewed_at TEXT NOT NULL,
            expire_at TEXT NOT NULL,
            transitions INTEGER NOT NULL DEFAULT 0,
            metadata TEXT NOT NULL DEFAULT '{{}}'
        );
        """

    _RECORD = "holder, lease_ms, acquired_at, renewed_at, transitions, metadata"
    """The columns a `LeaderRecord` is read from, in order."""

    _SQL_ACQUIRE_OR_RENEW = """
        INSERT INTO {table_name} (
            name, holder, lease_ms, acquired_at,
            renewed_at, expire_at, transitions, metadata
        )
        VALUES (?, ?, ?, {now}, {now}, {expire_after}, 0, ?)
        ON CONFLICT (name) DO UPDATE
        SET holder = excluded.holder,
            lease_ms = excluded.lease_ms,
            acquired_at = CASE
                WHEN {table_name}.expire_at > {now}
                THEN {table_name}.acquired_at
                ELSE excluded.acquired_at
            END,
            renewed_at = excluded.renewed_at,
            expire_at = excluded.expire_at,
            transitions = CASE
                WHEN {table_name}.holder = excluded.holder
                THEN {table_name}.transitions
                ELSE {table_name}.transitions + 1
            END,
            metadata = excluded.metadata
        WHERE {table_name}.holder = excluded.holder
           OR {table_name}.expire_at <= {now}
        RETURNING {record};
        """

    _SQL_CURRENT = """
        SELECT {record} FROM {table_name} WHERE name = ?;
        """

    _SQL_GET = """
        SELECT {record} FROM {table_name}
        WHERE name = ? AND expire_at > {now};
        """

    _SQL_RELEASE = """
        UPDATE {table_name}
        SET expire_at = {now}
        WHERE name = ? AND holder = ? AND expire_at > {now}
        RETURNING 1;
        """

    def __init__(
        self,
        *,
        provider: Annotated[
            SQLiteProvider | None,
            Doc(
                """
                A pre-built `SQLiteProvider`. When set, the adapter
                borrows the provider's connection and does not manage
                its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves
                the path from `SQLITE_PATH` by default.
                """,
            ),
        ] = "SQLITE_",
        table_name: Annotated[
            str, Doc("The table name to store the leader election leases.")
        ] = "grelmicro_leader_election",
    ) -> None:
        """Initialize the leader election backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._sql = {
            key: template.format(
                table_name=table_name, record=self._RECORD, **_TIME_SQL
            )
            for key, template in {
                "acquire_or_renew": self._SQL_ACQUIRE_OR_RENEW,
                "current": self._SQL_CURRENT,
                "get": self._SQL_GET,
                "release": self._SQL_RELEASE,
            }.items()
        }

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the provider when owned, then create the table."""
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            async with self._provider.connection_lock:
                await self._provider.client.execute(
                    self._SQL_CREATE_TABLE_IF_NOT_EXISTS.format(
                        table_name=self._table_name
                    ),
                )
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def acquire_or_renew(
        self,
        *,
        name: str,
        token: str,
        duration: timedelta,
        metadata: Mapping[str, str] | None = None,
    ) -> LeaderRecord:
        """Acquire or renew the lease, returning the resulting record.

        A live lease held by another token is left alone and its record is
        returned.
        """
        params = (
            name,
            token,
            round_up(duration, MILLISECOND),
            _seconds_text(duration),
            json.dumps(dict(metadata or {})),
        )
        async with _immediate(self._provider) as conn:
            async with conn.execute(
                self._sql["acquire_or_renew"], params
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                async with conn.execute(
                    self._sql["current"], (name,)
                ) as cursor:
                    row = await cursor.fetchone()
        return self._to_record(row)

    async def release(self, *, name: str, token: str) -> bool:
        """Release the lease when `token` holds it and it is still live."""
        async with (
            _immediate(self._provider) as conn,
            conn.execute(self._sql["release"], (name, token)) as cursor,
        ):
            row = await cursor.fetchone()
        return row is not None

    async def get(self, *, name: str) -> LeaderRecord | None:
        """Return the current live record, or `None`."""
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._sql["get"], (name,)) as cursor,
        ):
            row = await cursor.fetchone()
        return self._to_record(row) if row is not None else None

    @staticmethod
    def _to_record(row: Any) -> LeaderRecord:  # noqa: ANN401
        """Build a `LeaderRecord` from a row of `_RECORD` columns."""
        holder, lease_ms, acquired_at, renewed_at, transitions, metadata = row
        return LeaderRecord(
            holder=holder,
            lease_duration=timedelta(milliseconds=lease_ms),
            acquired_at=_utc(acquired_at),
            renewed_at=_utc(renewed_at),
            transitions=int(transitions),
            metadata=cast("dict[str, str]", json_loads(metadata)),
        )


def _utc(text: str) -> datetime:
    """Read a SQLite UTC time text, such as `2026-01-31 12:00:00.250`."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)
