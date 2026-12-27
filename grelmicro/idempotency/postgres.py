"""Postgres Idempotency Store."""

from __future__ import annotations

import asyncio
import contextlib
import re
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, ClassVar, Self, cast

import asyncpg
from typing_extensions import Doc

from grelmicro._duration import microseconds
from grelmicro.clock._seam import monotonic, sleep
from grelmicro.coordination._base import jittered_interval
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyHandleError,
    IdempotencyStateError,
    IdempotencyTransactionError,
    IdempotencyWaitTimeoutError,
)
from grelmicro.providers._sqlalchemy import EnginePool
from grelmicro.providers.postgres import (
    PostgresProvider,
    _apply_schema,
    _longest_table_name,
    _storable_key,
)

if TYPE_CHECKING:
    from datetime import timedelta
    from types import TracebackType

    from grelmicro.types import BackendScope

__all__ = ["PostgresIdempotencyAdapter"]

logger = getLogger("grelmicro")

_ADVISORY_NAMESPACE = 0x67726C69_646D7000
"""Advisory-lock seed for idempotency keys.

Each lock id is a 64-bit hash of the table, the name and the key under this
seed. Two keys, or a key and another advisory lock, can still get the same
id. A request then waits for a lock it did not need, and nothing else
happens.
"""

_POLL_FIRST = 0.01
"""Seconds before the first retry of a key another transaction holds."""

_POLL_MAX = 0.1
"""Longest pause between two tries of a held key."""

_JANITOR_JITTER = 0.2
"""Interval jitter, so replicas do not clean up in lockstep."""

_JANITOR_BATCH = 1000
"""Records one delete may remove, bounding how long it holds them."""

_TABLE_NAME_MAX = _longest_table_name(
    "_guard", "_guard_pkey", "_pkey", "_expires_at_idx", "_response_not_stored"
)
"""The longest table name that keeps every name built from it whole."""


class PostgresIdempotencyAdapter:
    """Postgres idempotency store that writes in the caller's transaction.

    `Idempotency(..., backend=store).within(conn, key)` claims the key on
    `conn`, inside the transaction the caller opened. The claim, the work
    and the stored response then commit together or not at all.

    A duplicate waits for the transaction that holds its key, on any
    replica. It replays the response once that transaction commits, and
    runs the work when it rolls back.

    Pass the store in `Grelmicro(uses=[...])` so the app opens it. Opening
    creates the tables when `auto_migrate` is True and starts a cleanup of
    expired records every `cleanup_interval` seconds, one minute by
    default.

    Example:
    ```python
    from grelmicro.idempotency import Idempotency
    from grelmicro.providers.postgres import PostgresProvider

    postgres = PostgresProvider("postgresql://localhost:5432/app")
    store = postgres.idempotency_backend()
    orders = Idempotency("orders", backend=store)
    ```

    Read more in the [Idempotency](../idempotency/index.md#in-your-transaction)
    docs.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name}_guard (
            id smallint PRIMARY KEY CHECK (false)
        );
        CREATE TABLE IF NOT EXISTS {table_name} (
            name text NOT NULL,
            key text NOT NULL,
            fingerprint text,
            response bytea,
            expires_at timestamptz NOT NULL,
            pending smallint DEFAULT 1
                CONSTRAINT {table_name}_response_not_stored
                REFERENCES {table_name}_guard (id)
                DEFERRABLE INITIALLY DEFERRED,
            PRIMARY KEY (name, key)
        );
        CREATE INDEX IF NOT EXISTS {table_name}_expires_at_idx
            ON {table_name} (expires_at);
    """

    _SQL_TRY_LOCK = (
        "SELECT pg_try_advisory_xact_lock(hashtextextended($1, $2));"
    )

    _SQL_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended($1, $2));"
    """Wait in Postgres for the transaction that holds the key, then hold it.

    The wait is a lock wait, so the deadlock detector sees it. The lock is
    held until this transaction ends, like the one `_SQL_TRY_LOCK` takes.
    """

    _SQL_CLAIM = (
        "INSERT INTO {table_name} (name, key, fingerprint, expires_at) "
        "VALUES ($1, $2, $3, "
        "clock_timestamp() + $4::bigint * INTERVAL '1 microsecond') "
        "ON CONFLICT (name, key) DO NOTHING RETURNING 1;"
    )

    _SQL_READ = (
        "SELECT fingerprint, response, pending, "
        "expires_at <= clock_timestamp() AS expired "
        "FROM {table_name} WHERE name = $1 AND key = $2;"
    )

    _SQL_TAKEOVER = (
        "UPDATE {table_name} SET fingerprint = $3, response = NULL, "
        "pending = 1, "
        "expires_at = clock_timestamp() + $4::bigint * INTERVAL '1 microsecond' "
        "WHERE name = $1 AND key = $2 AND expires_at <= clock_timestamp() "
        "RETURNING 1;"
    )

    _SQL_STORE = (
        "UPDATE {table_name} SET response = $3, pending = NULL, "
        "expires_at = clock_timestamp() + $4::bigint * INTERVAL '1 microsecond' "
        "WHERE name = $1 AND key = $2 AND pending IS NOT NULL;"
    )

    _SQL_SWEEP = (
        "DELETE FROM {table_name} WHERE (name, key) IN ("
        "  SELECT name, key FROM {table_name}"
        "    WHERE expires_at <= clock_timestamp() AND pending IS NULL"
        "    LIMIT $1 FOR UPDATE SKIP LOCKED"
        ") AND expires_at <= clock_timestamp() AND pending IS NULL;"
    )

    def __init__(
        self,
        *,
        provider: Annotated[
            PostgresProvider | None,
            Doc(
                """
                A pre-built `PostgresProvider`. When set, the store
                borrows the provider's pool and does not manage its
                lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `PostgresProvider` when `provider` is not set. Defaults
                to `POSTGRES_`. Use a custom prefix to split pools.
                """,
            ),
        ] = "POSTGRES_",
        table_name: Annotated[
            str,
            Doc(
                """
                Table that stores the records. A second table named
                `{table_name}_guard` stays empty and refuses a commit that
                claimed a key without storing its response. Both are
                created on open (set `auto_migrate=False` to opt out).
                The name is read in lower case, as Postgres reads any
                unquoted name.
                """,
            ),
        ] = "grelmicro_idempotency",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the store creates its tables on
                `__aenter__`. Set to False when the schema is managed by
                your own migration tool, with `create_table_sql()`.
                """,
            ),
        ] = True,
        cleanup_interval: Annotated[
            float | None,
            Doc(
                """
                Period in seconds between cleanups that delete expired
                stored records. Defaults to one minute. Pass `None` to
                disable the cleanup: expired records are still never
                replayed, only their rows stay in the table.
                """,
            ),
        ] = 60.0,
    ) -> None:
        """Initialize the Postgres idempotency store."""
        if cleanup_interval is not None and cleanup_interval <= 0:
            msg = "cleanup_interval must be positive"
            raise SettingsValidationError(msg)
        table_name = _validate_table(table_name)
        if provider is None:
            self._provider = PostgresProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._table_name = table_name
        self._auto_migrate = auto_migrate
        self._cleanup_interval = cleanup_interval
        self._claim_sql = self._SQL_CLAIM.format(table_name=table_name)
        self._read_sql = self._SQL_READ.format(table_name=table_name)
        self._takeover_sql = self._SQL_TAKEOVER.format(table_name=table_name)
        self._store_sql = self._SQL_STORE.format(table_name=table_name)
        self._sweep_sql = self._SQL_SWEEP.format(table_name=table_name)
        self._janitor_task: asyncio.Task[None] | None = None
        self._open = False
        self._opens = 0

    @property
    def provider(self) -> PostgresProvider:
        """The bound `PostgresProvider`."""
        return self._provider

    def _rebind_provider(self, provider: PostgresProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    @classmethod
    def create_table_sql(
        cls,
        table_name: Annotated[
            str, Doc("Table name to render the DDL for.")
        ] = "grelmicro_idempotency",
    ) -> str:
        """Return the DDL that creates the record table and its guard table.

        These are the exact statements `auto_migrate` runs, so a migration
        that runs them stays in step with the library. They are idempotent
        (`CREATE ... IF NOT EXISTS`). Run them from your own migration when
        `auto_migrate=False`, for example in an Alembic revision:

        ```python
        op.execute(PostgresIdempotencyAdapter.create_table_sql())
        ```
        """
        return cls._SQL_CREATE_TABLE.format(
            table_name=_validate_table(table_name)
        )

    @classmethod
    def drop_table_sql(
        cls,
        table_name: Annotated[
            str, Doc("Table name to render the DDL for.")
        ] = "grelmicro_idempotency",
    ) -> str:
        """Return `DROP TABLE IF EXISTS` for the record and guard tables.

        The pairing downgrade for `create_table_sql`. The index drops with
        the table.
        """
        table_name = _validate_table(table_name)
        return f"DROP TABLE IF EXISTS {table_name}, {table_name}_guard;"

    async def __aenter__(self) -> Self:
        """Open the provider when owned, create the tables, start the cleanup.

        A failing schema setup closes the provider again when owned.
        Opening a store that is already open counts one more owner and
        changes nothing else, so one cleanup runs however many components
        share the store. It closes when the last owner closes it.
        """
        if self._opens:
            self._opens += 1
            return self
        if self._owns_provider:
            await self._provider.__aenter__()
        if self._auto_migrate:
            try:
                await self._migrate()
            except BaseException as error:
                if self._owns_provider:
                    await self._provider.__aexit__(
                        type(error), error, error.__traceback__
                    )
                raise
        if self._cleanup_interval is not None:
            self._janitor_task = asyncio.create_task(self._janitor_loop())
        self._open = True
        self._opens = 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Stop the cleanup and close the provider when owned.

        Closing one of several owners only counts it off. The last one to
        close stops the cleanup.
        """
        if self._opens > 1:
            self._opens -= 1
            return
        self._opens = 0
        self._open = False
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._janitor_task
            self._janitor_task = None
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def _migrate(self) -> None:
        """Create the tables, guarded so replicas do not race."""
        async with (
            self._provider.client.acquire() as conn,
            conn.transaction(),
        ):
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", self._table_name
            )
            await _apply_schema(conn, self.create_table_sql(self._table_name))

    def _connection(self, handle: object) -> asyncpg.Connection:
        """Return `handle` as a connection inside an open transaction.

        Raises:
            OutOfContextError: If the store is not open.
            IdempotencyHandleError: If `handle` is a pool or not an asyncpg
                connection.
            IdempotencyTransactionError: If no transaction is open on it.
        """
        if not self._open:
            raise OutOfContextError(self, "within")
        if isinstance(handle, (asyncpg.Pool, EnginePool)):
            msg = (
                "within needs a connection inside a transaction, not a pool. "
                "A pool hands out a fresh connection, so the record would "
                "land in a separate transaction."
            )
            raise IdempotencyHandleError(msg)
        if not (
            hasattr(handle, "is_in_transaction") and hasattr(handle, "fetchval")
        ):
            msg = (
                "within needs an asyncpg connection inside a transaction, "
                f"got {type(handle).__name__}."
            )
            raise IdempotencyHandleError(msg)
        conn = cast("asyncpg.Connection", handle)
        if id(conn) in _CLAIMED:
            msg = (
                "within cannot claim a key on the connection of a request "
                "IdempotentRequests already claimed a key for. One request "
                "claims one key, so two never wait on each other's lock."
            )
            raise IdempotencyStateError(msg)
        self._check_transaction(conn)
        return conn

    @staticmethod
    def _check_transaction(conn: asyncpg.Connection) -> None:
        """Raise `IdempotencyTransactionError` when `conn` has no transaction."""
        if not conn.is_in_transaction():
            msg = (
                "within needs a handle inside an open transaction. Wrap the "
                "block in conn.transaction() so the record commits with your "
                "work, and leave the block before you commit."
            )
            raise IdempotencyTransactionError(msg)

    @staticmethod
    def _lock_key(table: str, name: str, key: str) -> str:
        """Return the text the advisory lock of `key` in `name` hashes.

        The table and the name each come after their length, so no other
        table, name and key give the same text.
        """
        return f"{len(table)}:{table}:{len(name)}:{name}:{key}"

    async def _claim(
        self,
        conn: asyncpg.Connection,
        *,
        name: str,
        key: str,
        fingerprint: str | None,
        ttl: timedelta,
        max_wait: float | None,
    ) -> bytes | None:
        """Claim `key` in the transaction on `conn`.

        Returns None when this transaction now owns the key and runs the
        work, or the stored response to replay. A stored response replays
        from a read that takes no lock, so replays never queue.

        Raises:
            IdempotencyWaitTimeoutError: If another transaction still holds
                the key after `max_wait` seconds.
            IdempotencyConflictError: If the stored fingerprint differs.
            IdempotencyStateError: If this transaction already claimed the
                key and stored no response yet.
        """
        stored = await self._replay(conn, name, key, fingerprint)
        if stored is not None:
            return stored
        lock_key = self._lock_key(self._table_name, name, _storable_key(key))
        namespace = _ADVISORY_NAMESPACE
        deadline = None if max_wait is None else monotonic() + max_wait
        pause = _POLL_FIRST
        while not await conn.fetchval(self._SQL_TRY_LOCK, lock_key, namespace):
            if deadline is None:
                await conn.execute(self._SQL_LOCK, lock_key, namespace)
                stored = await self._replay(conn, name, key, fingerprint)
                if stored is not None:
                    return stored
                break
            left = deadline - monotonic()
            if left <= 0:
                raise IdempotencyWaitTimeoutError(
                    name=name, key=key, timeout=max_wait or 0
                )
            await sleep(min(pause, left))
            pause = min(pause * 2, _POLL_MAX)
            stored = await self._replay(conn, name, key, fingerprint)
            if stored is not None:
                return stored
        return await self._take(
            conn,
            name=name,
            key=key,
            fingerprint=fingerprint,
            whole=microseconds(ttl),
        )

    async def _replay(
        self,
        conn: asyncpg.Connection,
        name: str,
        key: str,
        fingerprint: str | None,
    ) -> bytes | None:
        """Return the stored response of a live record, or None.

        A missing, pending or expired record returns None, and the claim
        goes on under the lock.

        Raises:
            IdempotencyConflictError: If the stored fingerprint differs.
        """
        row = await conn.fetchrow(self._read_sql, name, _storable_key(key))
        if row is None or row["pending"] is not None or row["expired"]:
            return None
        _check_fingerprint(row["fingerprint"], fingerprint, name, key)
        return row["response"]

    async def _take(
        self,
        conn: asyncpg.Connection,
        *,
        name: str,
        key: str,
        fingerprint: str | None,
        whole: int,
    ) -> bytes | None:
        """Insert the claim of `key`, holding its advisory lock.

        Returns None when this transaction owns the key, or the response
        of a record committed meanwhile.
        """
        while True:
            if await conn.fetchval(
                self._claim_sql, name, _storable_key(key), fingerprint, whole
            ):
                return None
            row = await conn.fetchrow(self._read_sql, name, _storable_key(key))
            if row is None:
                continue
            if row["pending"] is not None:
                msg = (
                    f"Idempotency({name!r}) claimed key {key!r} twice in one "
                    f"transaction. Store the response of the first block "
                    f"before you use the key again."
                )
                raise IdempotencyStateError(msg)
            if row["expired"]:
                if await conn.fetchval(
                    self._takeover_sql,
                    name,
                    _storable_key(key),
                    fingerprint,
                    whole,
                ):
                    return None
                continue
            _check_fingerprint(row["fingerprint"], fingerprint, name, key)
            return row["response"]

    async def _store(
        self,
        conn: asyncpg.Connection,
        *,
        name: str,
        key: str,
        response: bytes,
        ttl: timedelta,
    ) -> None:
        """Write the response of a claimed key, which ends the claim.

        Raises:
            IdempotencyTransactionError: If the transaction is no longer
                open.
            IdempotencyStateError: If the claim is gone, for example
                undone by rolling back a savepoint opened before the block.
        """
        self._check_transaction(conn)
        status = await conn.execute(
            self._store_sql,
            name,
            _storable_key(key),
            response,
            microseconds(ttl),
        )
        if status != "UPDATE 1":
            msg = (
                f"Idempotency({name!r}) found no claim of key {key!r} to "
                f"store the response in. The claim was undone inside the "
                f"block, for example by rolling back a savepoint opened "
                f"before it."
            )
            raise IdempotencyStateError(msg)

    async def _peek(
        self, conn: asyncpg.Connection, name: str, key: str
    ) -> tuple[str | None, bytes] | None:
        """Return the fingerprint and response of a live record, or None.

        A plain read that takes no lock. A missing, pending or expired
        record returns None.
        """
        row = await conn.fetchrow(self._read_sql, name, _storable_key(key))
        if row is None or row["pending"] is not None or row["expired"]:
            return None
        return row["fingerprint"], row["response"]

    async def _sweep(self) -> int:
        """Delete expired stored records in batches. Returns the count deleted.

        A record still claimed by a transaction is never deleted. Each
        delete removes at most `_JANITOR_BATCH` records, and the sweep goes
        on until a batch comes back short.
        """
        deleted = 0
        while True:
            status = await self._provider.client.execute(
                self._sweep_sql, _JANITOR_BATCH
            )
            count = int(status.split()[-1])
            deleted += count
            if count < _JANITOR_BATCH:
                return deleted

    async def _janitor_loop(self) -> None:
        """Delete expired records every `cleanup_interval` seconds.

        The interval is jittered so replicas sharing one database do not
        clean up at the same instant. A failed cleanup is logged and the
        next one runs on time.
        """
        interval = self._cleanup_interval or 0.0
        while True:
            await sleep(jittered_interval(interval, _JANITOR_JITTER))
            try:
                await self._sweep()
            except Exception:
                logger.warning(
                    "Idempotency cleanup sweep failed", exc_info=True
                )


_CLAIMED: set[int] = set()
"""Connections a request claimed a key on, by identity, until released.

`within` and `run_within` refuse such a connection, so a request never
holds two advisory locks.
"""


def mark_claimed(conn: object) -> None:
    """Mark `conn` as holding the claim of its request."""
    _CLAIMED.add(id(conn))


def unmark_claimed(conn: object) -> None:
    """Forget the mark on `conn`, once its transaction ended."""
    _CLAIMED.discard(id(conn))


def _check_fingerprint(
    stored: str | None, given: str | None, name: str, key: str
) -> None:
    """Raise when both fingerprints are set and differ.

    Raises:
        IdempotencyConflictError: If `stored` and `given` differ.
    """
    if given is not None and stored is not None and stored != given:
        raise IdempotencyConflictError(name=name, key=key)


def _validate_table(table_name: str) -> str:
    """Return the table name as Postgres reads it, in lower case.

    The name is written unquoted in every statement, so Postgres folds it
    to lower case. Folding it here too gives `Orders` and `orders` the same
    advisory locks, as they share the same table.

    Raises:
        SettingsValidationError: If the name is not a SQL identifier, or
            is longer than the names built from it allow.
    """
    if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
        msg = f"Table name '{table_name}' is not a valid SQL identifier"
        raise SettingsValidationError(msg)
    if len(table_name) > _TABLE_NAME_MAX:
        msg = (
            f"Table name '{table_name}' is longer than {_TABLE_NAME_MAX} "
            "characters, so Postgres would cut its constraint names"
        )
        raise SettingsValidationError(msg)
    return table_name.lower()
