"""SQLite Outbox Adapter.

Every write is one `BEGIN IMMEDIATE` transaction on the provider's
connection, timed by the SQLite clock, so it is one atomic step for every
process that opens the same file. SQLite has no `LISTEN`/`NOTIFY`, so the
relay finds new messages on its poll interval only.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from functools import partial
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Literal,
    Self,
    cast,
)
from uuid import UUID

import aiosqlite
from typing_extensions import Doc

from grelmicro._duration import MILLISECOND, round_up
from grelmicro._json import json_dumps_str, json_loads
from grelmicro.clock._seam import sleep
from grelmicro.coordination.sqlite import _immediate
from grelmicro.errors import SettingsValidationError
from grelmicro.outbox._message import OutboxRecord
from grelmicro.outbox._protocol import OutboxBackend
from grelmicro.outbox.errors import OutboxHandleError, OutboxTransactionError
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.task.sqlite import _refuse_reserved

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import timedelta
    from types import TracebackType

    from sqlalchemy.engine import CursorResult

    from grelmicro.types import BackendScope


_NOW = "CAST(round((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER)"
"""The SQLite clock, in whole milliseconds since the epoch.

SQLite reads the clock once per statement, so every use in one statement
sees the same time.
"""

_DUE = (
    "state IN ('pending', 'processing') "
    "AND available_at <= {now} "
    "AND topic IN (SELECT value FROM json_each(:topics))"
)
"""The messages a claim takes: not settled, due, and for a handled topic.

The state test is written as the claim index's filter, so SQLite reads
the index.
"""


class SQLiteOutboxAdapter(OutboxBackend):
    """SQLite outbox storage backend.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `OutboxBackend` protocol on a single host. `enqueue`
    runs inside the caller's transaction, on an `aiosqlite` connection or
    a SQLAlchemy `AsyncSession` opened on the same file. The relay claims
    a batch in one `BEGIN IMMEDIATE` transaction with a visibility lease,
    so the processes sharing the file claim disjoint sets with no leader.

    SQLite cannot signal a commit to another connection, so the relay
    wakes on `poll_interval` only. A poll that finds nothing due only
    reads, so an idle relay never takes the write lock.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.outbox import Outbox
    from grelmicro.providers.sqlite import SQLiteProvider

    sqlite = SQLiteProvider("app.db")
    outbox = Outbox(sqlite, requires="host", poll_interval=0.5)
    micro = Grelmicro(uses=[sqlite, outbox])
    ```

    Read more in the [Outbox](../outbox/index.md#sqlite) docs.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes on one host that open the file."""

    _SQL_MIGRATE = (
        """
        CREATE TABLE IF NOT EXISTS {table} (
            id TEXT PRIMARY KEY NOT NULL,
            topic TEXT NOT NULL,
            key TEXT,
            payload TEXT NOT NULL,
            headers TEXT NOT NULL DEFAULT '{{}}',
            dedup_key TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            available_at INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending',
            last_error TEXT,
            delivered_at INTEGER,
            created_at INTEGER NOT NULL
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS {table}_claim_idx
            ON {table} (available_at, id)
            WHERE state IN ('pending', 'processing');
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS {table}_dedup_idx
            ON {table} (dedup_key)
            WHERE dedup_key IS NOT NULL;
        """,
    )
    """The table and its indexes. Times are milliseconds since the epoch."""

    _SQL_ENQUEUE = """
        INSERT INTO {table}
            (id, topic, key, payload, headers, dedup_key,
             available_at, created_at)
        VALUES
            (:id, :topic, :key, :payload, :headers, :dedup_key,
             {now} + :delay_ms, {now})
        ON CONFLICT (dedup_key) WHERE dedup_key IS NOT NULL DO NOTHING;
    """

    _SQL_ANY_DUE = "SELECT 1 FROM {table} WHERE {due} LIMIT 1;"
    """Whether a claim would find a message, read without the write lock."""

    _SQL_CLAIM = """
        UPDATE {table} SET
            state = 'processing',
            available_at = {now} + :lease_ms,
            attempts = attempts + 1
        WHERE id IN (
            SELECT id FROM {table}
            WHERE {due}
            ORDER BY available_at, id
            LIMIT :limit
        )
        RETURNING id, topic, key, payload, headers, attempts;
    """

    _SQL_DELETE = "DELETE FROM {table} WHERE id = :id AND attempts = :attempts;"

    _SQL_MARK_DELIVERED = (
        "UPDATE {table} SET state = 'delivered', last_error = NULL, "
        "delivered_at = {now} WHERE id = :id AND attempts = :attempts;"
    )

    _SQL_RETRY = (
        "UPDATE {table} SET state = 'pending', "
        "available_at = {now} + :delay_ms, last_error = :error "
        "WHERE id = :id AND attempts = :attempts;"
    )

    _SQL_DEAD = (
        "UPDATE {table} SET state = 'dead', last_error = :error, "
        "available_at = {now} WHERE id = :id AND attempts = :attempts;"
    )
    """Dead-letter a message.

    A dead row is never claimed, so `available_at` records when it was
    dead-lettered, which is what `purge` ages it from.
    """

    _SQL_REDRIVE = (
        "UPDATE {table} SET state = 'pending', "
        "available_at = {now}, attempts = 0, last_error = NULL "
        "WHERE state = 'dead' AND (:topic IS NULL OR topic = :topic);"
    )

    _SQL_PURGE = (
        "DELETE FROM {table} "
        "WHERE state IN (SELECT value FROM json_each(:states)) "
        "AND (:older_ms IS NULL "
        "OR CASE WHEN state = 'dead' THEN available_at "
        "ELSE COALESCE(delivered_at, created_at) END "
        "< {now} - :older_ms);"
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
        table: Annotated[
            str,
            Doc(
                """
                Table that stores staged messages. A word SQLite
                reserves, such as `select`, is refused.
                """,
            ),
        ] = "grelmicro_outbox",
        auto_migrate: Annotated[
            bool,
            Doc("Create the table and its indexes on `__aenter__`."),
        ] = True,
    ) -> None:
        """Initialize the SQLite outbox backend."""
        _validate_table(table)
        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._table = table
        self._auto_migrate = auto_migrate
        render = partial(
            str.format, table=table, now=_NOW, due=_DUE.format(now=_NOW)
        )
        self._enqueue_sql = render(self._SQL_ENQUEUE)
        self._any_due_sql = render(self._SQL_ANY_DUE)
        self._claim_sql = render(self._SQL_CLAIM)
        self._delete_sql = render(self._SQL_DELETE)
        self._delivered_sql = render(self._SQL_MARK_DELIVERED)
        self._retry_sql = render(self._SQL_RETRY)
        self._dead_sql = render(self._SQL_DEAD)
        self._redrive_sql = render(self._SQL_REDRIVE)
        self._purge_sql = render(self._SQL_PURGE)

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    @classmethod
    def create_table_sql(
        cls,
        table: Annotated[
            str, Doc("Table name to render the DDL for.")
        ] = "grelmicro_outbox",
    ) -> tuple[str, ...]:
        """Return the statements that create the outbox table and its indexes.

        These are the exact statements `auto_migrate` runs, so a migration
        that runs them stays in step with the library. They are idempotent
        (`CREATE ... IF NOT EXISTS`). SQLite runs one statement per call,
        so they come as a tuple. Run them from your own migration when
        `auto_migrate=False`, for example in an Alembic revision:

        ```python
        for statement in SQLiteOutboxAdapter.create_table_sql():
            op.execute(statement)
        ```
        """
        _validate_table(table)
        return tuple(
            " ".join(sql.split()).format(table=table)
            for sql in cls._SQL_MIGRATE
        )

    @classmethod
    def drop_table_sql(
        cls,
        table: Annotated[
            str, Doc("Table name to render the DDL for.")
        ] = "grelmicro_outbox",
    ) -> str:
        """Return `DROP TABLE IF EXISTS` for the outbox table.

        The pairing downgrade for `create_table_sql`. The indexes drop with
        the table.
        """
        return f"DROP TABLE IF EXISTS {_validate_table(table)};"

    async def __aenter__(self) -> Self:
        """Open the provider when owned and install the schema."""
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            if self._auto_migrate:
                async with _immediate(self._provider) as conn:
                    for sql in self.create_table_sql(self._table):
                        await conn.execute(sql)
        except BaseException:
            await self.__aexit__(None, None, None)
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

    async def enqueue(self, handle: Any, record: OutboxRecord) -> bool:  # noqa: ANN401
        """Stage a record inside the caller's transaction."""
        params = {
            "id": str(record.id),
            "topic": record.topic,
            "key": record.key,
            "payload": json_dumps_str(dict(record.payload)),
            "headers": json_dumps_str(dict(record.headers)),
            "dedup_key": record.dedup_key,
            "delay_ms": _available_in_ms(record),
        }
        shared = self._provider._conn  # noqa: SLF001
        if isinstance(handle, SQLiteProvider) or (
            shared is not None and handle is shared
        ):
            raise OutboxHandleError(_SHARED_MESSAGE)
        if isinstance(handle, aiosqlite.Connection):
            if not handle.in_transaction:
                raise OutboxTransactionError(_TXN_MESSAGE)
            async with handle.execute(self._enqueue_sql, params) as cursor:
                return cursor.rowcount > 0
        return await self._enqueue_sqlalchemy(handle, params)

    async def _enqueue_sqlalchemy(
        self,
        session: Any,  # noqa: ANN401
        params: Mapping[str, Any],
    ) -> bool:
        """Insert on a SQLAlchemy session or connection in a transaction.

        Accepts an async `AsyncSession` or `AsyncConnection` and their
        subclasses, so SQLModel's `AsyncSession` works too. A sync `Session`
        is rejected, since its `execute` is not awaitable, and so is a
        session bound to another database than SQLite.
        """
        try:
            from sqlalchemy import text  # noqa: PLC0415
            from sqlalchemy.ext.asyncio import (  # noqa: PLC0415
                AsyncConnection,
                AsyncSession,
            )
        except ImportError:  # pragma: no cover
            is_async_session = False
        else:
            is_async_session = isinstance(
                session, (AsyncSession, AsyncConnection)
            )
        if not is_async_session:
            msg = (
                "publish needs an aiosqlite connection or a SQLAlchemy "
                f"AsyncSession in a transaction, got {type(session).__name__}."
            )
            raise OutboxHandleError(msg)
        dialect = _dialect_name(session)
        if dialect not in {None, "sqlite"}:
            msg = (
                "publish on a SQLite outbox needs a session on the SQLite "
                f"file, got a session on {dialect}. The message would land "
                "in a database the relay never reads."
            )
            raise OutboxHandleError(msg)
        if not session.in_transaction():
            raise OutboxTransactionError(_TXN_MESSAGE)
        # SQLModel overrides the session run method to nudge toward its typed
        # query helper, which does not apply to a Core statement. Bind
        # SQLAlchemy's own method so SQLModel users are not warned on every
        # publish. For a plain session or connection this is identical.
        run = (
            partial(AsyncSession.execute, session)
            if isinstance(session, AsyncSession)
            else session.execute
        )
        result = await run(text(self._enqueue_sql), dict(params))
        return cast("CursorResult[Any]", result).rowcount > 0

    async def claim(
        self, *, topics: Sequence[str], limit: int, lease: timedelta
    ) -> list[OutboxRecord]:
        """Claim up to `limit` due messages for the given topics.

        A read finds whether any message is due first, so a poll that finds
        nothing never takes the write lock.
        """
        if not topics:
            return []
        params = {
            "topics": json_dumps_str(list(topics)),
            "limit": limit,
            "lease_ms": round_up(lease, MILLISECOND),
        }
        conn = self._provider.client
        async with (
            self._provider.connection_lock,
            conn.execute(self._any_due_sql, params) as cursor,
        ):
            cursor.row_factory = None
            if await cursor.fetchone() is None:
                return []
        async with (
            _immediate(self._provider) as conn,
            conn.execute(self._claim_sql, params) as cursor,
        ):
            cursor.row_factory = None
            rows = await cursor.fetchall()
        records = [
            OutboxRecord(
                id=UUID(row[0]),
                topic=row[1],
                key=row[2],
                payload=_load_object(row[3]),
                headers=_load_object(row[4]),
                attempts=row[5],
            )
            for row in rows
        ]
        records.sort(key=lambda record: record.id)
        return records

    async def complete(
        self, *, message_id: UUID, attempts: int, keep: bool
    ) -> None:
        """Mark a message delivered by deleting or flagging its row."""
        sql = self._delivered_sql if keep else self._delete_sql
        await self._execute(sql, {"id": str(message_id), "attempts": attempts})

    async def reschedule(
        self,
        *,
        message_id: UUID,
        attempts: int,
        delay: float,
        error: str,
        dead: bool,
    ) -> None:
        """Reschedule a failed message or dead-letter it."""
        params: dict[str, Any] = {
            "id": str(message_id),
            "attempts": attempts,
            "error": error,
        }
        if dead:
            await self._execute(self._dead_sql, params)
        else:
            params["delay_ms"] = _seconds_to_ms(delay)
            await self._execute(self._retry_sql, params)

    async def redrive(self, *, topic: str | None = None) -> int:
        """Move dead messages back to pending. Returns the count moved."""
        return await self._execute(self._redrive_sql, {"topic": topic})

    async def purge(
        self,
        *,
        older_than: timedelta | None = None,
        states: tuple[Literal["delivered", "dead"], ...] = (
            "delivered",
            "dead",
        ),
    ) -> int:
        """Delete terminal rows in the given states. Returns the count removed."""
        return await self._execute(
            self._purge_sql,
            {
                "states": json_dumps_str(list(states)),
                "older_ms": None
                if older_than is None
                else round_up(older_than, MILLISECOND),
            },
        )

    async def wait_notify(self, *, timeout: float) -> None:  # noqa: ASYNC109
        """Sleep for `timeout`: SQLite has no commit signal to wake on."""
        await sleep(timeout)

    async def _execute(self, sql: str, params: Mapping[str, Any]) -> int:
        """Run one write in its own transaction. Returns the rows it changed."""
        async with (
            _immediate(self._provider) as conn,
            conn.execute(sql, params) as cursor,
        ):
            return cursor.rowcount


_TXN_MESSAGE = (
    "publish needs a handle inside an open transaction. Run BEGIN IMMEDIATE "
    "on the connection, or wrap the call in session.begin(), so the message "
    "commits with your write."
)

_SHARED_MESSAGE = (
    "publish needs your own connection to the SQLite file, inside a "
    "transaction, not the SQLiteProvider or its connection. The relay and "
    "the other stores run their own transactions on the provider's "
    "connection, so a message staged on it would not commit with your write."
)


def _validate_table(table: str) -> str:
    """Return the table name, rejecting anything SQLite does not take unquoted.

    Raises:
        SettingsValidationError: If the name is not a SQL identifier, or is
            a word SQLite reserves.
    """
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table):
        msg = f"Table name '{table}' is not a valid SQL identifier"
        raise SettingsValidationError(msg)
    _refuse_reserved(table)
    return table


def _dialect_name(session: Any) -> str | None:  # noqa: ANN401
    """Return the database a SQLAlchemy session or connection runs on.

    None when a session has no single bind to read it from.
    """
    bind = getattr(session, "bind", None)
    dialect = getattr(bind, "dialect", None) or getattr(
        session, "dialect", None
    )
    return getattr(dialect, "name", None)


def _available_in_ms(record: OutboxRecord) -> int:
    """Return the whole milliseconds before a record becomes available."""
    if record.available_at is None:
        return 0
    delay = (record.available_at - datetime.now(UTC)).total_seconds()
    return _seconds_to_ms(delay)


def _seconds_to_ms(seconds: float) -> int:
    """Return `seconds` in whole milliseconds, rounded up, never below 0."""
    return max(0, math.ceil(round(seconds * 1000, 6)))


def _load_object(value: str | bytes | None) -> dict[str, Any]:
    """Decode a JSON text column into a plain dict.

    A NULL column or a value that is not a JSON object reads as empty.
    """
    if value is None:
        return {}
    loaded = json_loads(value)
    return loaded if isinstance(loaded, dict) else {}
