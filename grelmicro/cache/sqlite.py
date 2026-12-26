"""SQLite Cache Adapter."""

from __future__ import annotations

import asyncio
import contextlib
import math
import re
import sqlite3
from datetime import timedelta
from logging import getLogger
from time import time, time_ns
from typing import TYPE_CHECKING, Annotated, ClassVar, Self

from typing_extensions import Doc

from grelmicro._duration import SECOND, nanoseconds
from grelmicro.cache._protocol import CacheBackend
from grelmicro.clock._seam import sleep
from grelmicro.coordination._base import jittered_interval
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider

logger = getLogger("grelmicro")

_JANITOR_LIMIT = 1000
"""Rows a single sweep may delete, bounding how long it holds the write."""

_KEYS_PER_STATEMENT = 500
"""Keys per `IN (...)` list, well under SQLite's bound on bound parameters.

The bound is 999 before SQLite 3.32 and 32766 since.
"""

_JANITOR_JITTER = 0.2
"""Interval jitter, so replicas do not sweep in lockstep."""


def _chunks(keys: list[str]) -> Iterator[list[str]]:
    """Split keys into lists short enough for one `IN (...)` statement."""
    for start in range(0, len(keys), _KEYS_PER_STATEMENT):
        yield keys[start : start + _KEYS_PER_STATEMENT]


def _expires_at(now_ns: int, ttl: timedelta) -> float:
    """Return when an entry written at `now_ns` expires, in epoch seconds.

    The sum is exact in whole nanoseconds. The float it returns is the
    next one up from the nearest, so it is never before the TTL ends.
    """
    return math.nextafter(
        (now_ns + nanoseconds(ttl)) / nanoseconds(SECOND), math.inf
    )


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator, Mapping, Sequence
    from types import TracebackType

    import aiosqlite

    from grelmicro.types import BackendScope


@contextlib.asynccontextmanager
async def _transaction(conn: aiosqlite.Connection) -> AsyncGenerator[None]:
    """Run the body inside `BEGIN IMMEDIATE`, and commit when it returns.

    Any exception rolls the transaction back and propagates, including a
    cancellation while the `BEGIN` or the `COMMIT` waits.
    """
    try:
        await conn.execute("BEGIN IMMEDIATE;")
        yield
        await conn.execute("COMMIT;")
    except BaseException:
        with contextlib.suppress(sqlite3.OperationalError):
            await conn.execute("ROLLBACK;")
        raise


class SQLiteCacheAdapter(CacheBackend):
    """SQLite cache storage backend.

    Borrows the connection and a shared lock from a `SQLiteProvider`
    and implements the cache protocol: `get`, `set` (with per-entry TTL
    via `expires_at`), `delete`, batch operations, tag-based
    invalidation, and a prefix-scoped `clear`. Entries live in a single
    table keyed on `key` with `value BLOB` and `expires_at REAL` (an
    epoch in seconds).

    Tags live in a companion table that maps each key to its tags. A
    foreign key with `ON DELETE CASCADE` removes a key's tag rows
    whenever the key row goes away, so deleting by tag, by key, or by
    janitor never leaves an orphan tag row behind.

    Writes run inside a `BEGIN IMMEDIATE` transaction (reads are a plain
    `SELECT`). The provider's lock serializes the single connection within
    the process, and the transaction's write lock serializes across
    processes sharing the same file. State survives process restarts.

    Pass an explicit `provider=` to share a connection with other
    components, or rely on the default `env_prefix=` to build one from
    environment variables.

    Set `cleanup_interval=` to enable a background janitor that deletes
    expired rows. Off by default. Lazy expiry on `get` keeps reads
    correct, the janitor only reclaims storage.

    Example:
    ```python
    from grelmicro.cache import Cache
    from grelmicro.providers.sqlite import SQLiteProvider

    sqlite = SQLiteProvider("app.db")
    cache = Cache(sqlite)
    ```

    Read more in the [Cache](../cache/index.md) docs.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            key TEXT PRIMARY KEY,
            value BLOB NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS {table_name}_expires_at_idx
            ON {table_name} (expires_at);
        CREATE TABLE IF NOT EXISTS {table_name}_tags (
            key TEXT REFERENCES {table_name} (key) ON DELETE CASCADE,
            tag TEXT,
            PRIMARY KEY (key, tag)
        );
        CREATE INDEX IF NOT EXISTS {table_name}_tags_tag_idx
            ON {table_name}_tags (tag);
    """

    _SQL_GET = (
        "SELECT value FROM {table_name} WHERE key = ? AND expires_at > ?;"
    )

    _SQL_SET = """
        INSERT INTO {table_name} (key, value, expires_at)
        VALUES (?, ?, ?)
        ON CONFLICT (key) DO UPDATE
            SET value = excluded.value, expires_at = excluded.expires_at;
    """

    _SQL_DELETE_TAGS_OF_KEY = "DELETE FROM {table_name}_tags WHERE key = ?;"

    _SQL_INSERT_TAG = (
        "INSERT INTO {table_name}_tags (key, tag) VALUES (?, ?) "
        "ON CONFLICT (key, tag) DO NOTHING;"
    )

    _SQL_DELETE = "DELETE FROM {table_name} WHERE key = ?;"

    _SQL_DELETE_BY_TAG = (
        "DELETE FROM {table_name} WHERE substr(key, 1, length(?2)) = ?2 "
        "AND key IN (SELECT key FROM {table_name}_tags WHERE tag = ?1);"
    )

    _SQL_CLEAR_PREFIX = (
        "DELETE FROM {table_name} WHERE substr(key, 1, length(?1)) = ?1;"
    )

    _SQL_CLEAR_ALL = "DELETE FROM {table_name};"

    _SQL_JANITOR = (
        "DELETE FROM {table_name} WHERE rowid IN ("
        "  SELECT rowid FROM {table_name} WHERE expires_at < ? LIMIT ?"
        ");"
    )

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
        prefix: Annotated[
            str,
            Doc("Prefix prepended to every key (cache namespace)."),
        ] = "",
        table_name: Annotated[
            str,
            Doc(
                """
                Table that stores cache entries. Auto-created on first
                connect (set `auto_migrate=False` to opt out).
                """,
            ),
        ] = "grelmicro_cache",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                on `__aenter__`. Set to False when the schema is
                managed by your own migration tool.
                """,
            ),
        ] = True,
        cleanup_interval: Annotated[
            float | None,
            Doc(
                """
                Period in seconds between janitor runs that delete
                rows expired for more than one hour. Default `None`
                disables the janitor: lazy expiry on `get` still
                works, only storage reclamation is skipped.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the SQLite cache backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)

        if cleanup_interval is not None and cleanup_interval <= 0:
            msg = "cleanup_interval must be positive"
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._key_prefix = prefix
        self._table_name = table_name
        self._auto_migrate = auto_migrate
        self._cleanup_interval = cleanup_interval
        self._get_sql = self._SQL_GET.format(table_name=table_name)
        self._set_sql = self._SQL_SET.format(table_name=table_name)
        self._delete_tags_of_key_sql = self._SQL_DELETE_TAGS_OF_KEY.format(
            table_name=table_name
        )
        self._insert_tag_sql = self._SQL_INSERT_TAG.format(
            table_name=table_name
        )
        self._delete_sql = self._SQL_DELETE.format(table_name=table_name)
        self._delete_by_tag_sql = self._SQL_DELETE_BY_TAG.format(
            table_name=table_name
        )
        self._clear_prefix_sql = self._SQL_CLEAR_PREFIX.format(
            table_name=table_name
        )
        self._clear_all_sql = self._SQL_CLEAR_ALL.format(table_name=table_name)
        self._janitor_sql = self._SQL_JANITOR.format(table_name=table_name)
        self._janitor_task: asyncio.Task[None] | None = None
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
        """Open the cache connection, install the schema, start the janitor.

        A failing schema setup closes the provider again when owned.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        self._loop = asyncio.get_running_loop()
        try:
            await self._install_schema()
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        if self._cleanup_interval is not None:
            self._janitor_task = asyncio.create_task(self._janitor_loop())
        return self

    async def _install_schema(self) -> None:
        """Turn on foreign keys and, with `auto_migrate`, create the tables."""
        # The provider's lock is held for the whole schema init, because
        # another component sharing the connection may have a transaction
        # open. `executescript` commits before it runs, which fails while
        # statements from that transaction are still in progress.
        async with self._provider.connection_lock:
            # `foreign_keys` is a per-connection setting, so it must be on
            # whether or not we own the schema. Otherwise the tag rows'
            # `ON DELETE CASCADE` is silently inert when `auto_migrate=False`.
            await self._provider.client.execute("PRAGMA foreign_keys=ON;")
            if self._auto_migrate:
                await self._provider.client.executescript(
                    self._SQL_CREATE_TABLE.format(table_name=self._table_name)
                )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the janitor and close the provider when owned."""
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._janitor_task
            self._janitor_task = None
        self._loop = None
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def get(self, *, key: str) -> bytes | None:
        """Get raw bytes by key.

        Returns None if the key is missing or expired.
        """
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(
                self._get_sql, (f"{self._key_prefix}{key}", time())
            ) as cursor,
        ):
            row = await cursor.fetchone()
        return row[0] if row is not None else None

    async def set(
        self,
        *,
        key: str,
        value: bytes,
        ttl: timedelta,
        tags: Sequence[str] = (),
    ) -> None:
        """Store raw bytes with a TTL and optional tags.

        The value upsert and the tag rows commit in one transaction.
        """
        full_key = f"{self._key_prefix}{key}"
        expires_at = _expires_at(time_ns(), ttl)
        conn = self._provider.client
        async with self._provider.connection_lock, _transaction(conn):
            await conn.execute(self._set_sql, (full_key, value, expires_at))
            await conn.execute(self._delete_tags_of_key_sql, (full_key,))
            if tags:
                await conn.executemany(
                    self._insert_tag_sql,
                    [(full_key, tag) for tag in tags],
                )

    async def get_many(self, *, keys: Sequence[str]) -> dict[str, bytes]:
        """Get raw bytes for many keys, returning only found entries."""
        if not keys:
            return {}
        full_keys = [f"{self._key_prefix}{key}" for key in keys]
        now = time()
        table = self._table_name
        conn = self._provider.client
        found: dict[str, bytes] = {}
        plen = len(self._key_prefix)
        async with self._provider.connection_lock:
            for chunk in _chunks(full_keys):
                marks = ",".join("?" * len(chunk))
                sql = f"SELECT key, value FROM {table} WHERE key IN ({marks}) AND expires_at > ?;"  # noqa: S608
                async with conn.execute(sql, (*chunk, now)) as cursor:
                    rows = await cursor.fetchall()
                found.update({row[0][plen:]: row[1] for row in rows})
        return found

    async def set_many(
        self,
        *,
        items: Mapping[str, bytes],
        ttl: timedelta,
        tags: Sequence[str] = (),
    ) -> None:
        """Store many keys with one TTL and optional tags.

        Every value upsert and its tag rows commit in one transaction.
        """
        if not items:
            return
        expires_at = _expires_at(time_ns(), ttl)
        conn = self._provider.client
        async with self._provider.connection_lock, _transaction(conn):
            for key, value in items.items():
                full_key = f"{self._key_prefix}{key}"
                await conn.execute(self._set_sql, (full_key, value, expires_at))
                await conn.execute(self._delete_tags_of_key_sql, (full_key,))
                if tags:
                    await conn.executemany(
                        self._insert_tag_sql,
                        [(full_key, tag) for tag in tags],
                    )

    async def delete(self, *, key: str) -> None:
        """Delete a key (no-op if absent).

        The cascade removes the key's tag rows.
        """
        conn = self._provider.client
        async with self._provider.connection_lock:
            await conn.execute(self._delete_sql, (f"{self._key_prefix}{key}",))

    async def delete_many(self, *, keys: Sequence[str]) -> None:
        """Delete many keys. The cascade removes their tag rows."""
        if not keys:
            return
        full_keys = [f"{self._key_prefix}{key}" for key in keys]
        conn = self._provider.client
        async with self._provider.connection_lock, _transaction(conn):
            for chunk in _chunks(full_keys):
                placeholders = ",".join("?" * len(chunk))
                sql = f"DELETE FROM {self._table_name} WHERE key IN ({placeholders});"  # noqa: S608
                await conn.execute(sql, chunk)

    async def delete_tags(self, *, tags: Sequence[str]) -> None:
        """Delete every key associated with any of the given tags.

        The cascade cleans the matching tag rows.
        """
        if not tags:
            return
        conn = self._provider.client
        async with self._provider.connection_lock, _transaction(conn):
            for tag in tags:
                await conn.execute(
                    self._delete_by_tag_sql, (tag, self._key_prefix)
                )

    async def clear(self) -> None:
        """Remove all entries matching the configured prefix.

        Falls back to a full table delete when no prefix is set. The
        cascade cleans the matching tag rows.
        """
        conn = self._provider.client
        async with self._provider.connection_lock:
            if self._key_prefix:
                await conn.execute(self._clear_prefix_sql, (self._key_prefix,))
            else:
                await conn.execute(self._clear_all_sql)

    async def _janitor_loop(self) -> None:
        """Periodically delete rows expired for more than one hour.

        Each pass deletes at most `_JANITOR_LIMIT` rows, so a large
        backlog is worked off over several passes instead of holding
        the write lock for one long delete. The interval is jittered so
        processes sharing one file do not sweep at the same instant.
        """
        interval = self._cleanup_interval or 0
        conn = self._provider.client
        while True:
            await sleep(jittered_interval(interval, _JANITOR_JITTER))
            try:
                async with self._provider.connection_lock:
                    await conn.execute(
                        self._janitor_sql, (time() - 3600, _JANITOR_LIMIT)
                    )
            except Exception:
                logger.warning("Cache cleanup sweep failed", exc_info=True)
