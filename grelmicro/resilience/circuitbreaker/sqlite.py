"""SQLite circuit-breaker adapter."""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from datetime import timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, ClassVar, Self

from typing_extensions import Doc

from grelmicro._duration import (
    clock_microseconds,
    clock_microseconds_up,
    microseconds,
    microseconds_to_seconds,
    seconds_to_microseconds,
)
from grelmicro._unset import call_site
from grelmicro.clock import monotonic
from grelmicro.clock._seam import sleep
from grelmicro.coordination._base import jittered_interval
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.resilience._protocol import (
    CircuitBreakerBackend,
    CircuitBreakerSnapshot,
    CircuitBreakerStrategy,
    _Admission,
    _outside_its_round,
    _RoundAwareStrategy,
)
from grelmicro.resilience._sqlite import write_transaction
from grelmicro.resilience.circuitbreaker import (
    _ROUND_COUNTER,
    _STATE_TTL,
    _STATE_TTL_RESET_FACTOR,
    CircuitBreakerState,
    _next_round,
    _resolve_state_ttl,
    _window,
)

logger = getLogger("grelmicro")

_CLEANUP_LIMIT = 100
"""Rows a single sweep may delete, bounding its cost."""

_CLEANUP_FIRST_DELAY = 30.0
"""Seconds before the first sweep, so short-lived workers reclaim too."""

_CLEANUP_JITTER = 0.2
"""Interval jitter, so processes do not sweep in lockstep."""

if TYPE_CHECKING:
    from types import TracebackType

    import aiosqlite

    from grelmicro.resilience.circuitbreaker.consecutive_count import (
        ConsecutiveCountConfig,
    )
    from grelmicro.resilience.circuitbreaker.failure_rate import (
        FailureRateConfig,
    )
    from grelmicro.types import BackendScope


class SQLiteCircuitBreakerAdapter(CircuitBreakerBackend):
    """SQLite circuit breaker adapter.

    Builds a per-breaker
    [`CircuitBreakerStrategy`][grelmicro.resilience.CircuitBreakerStrategy]
    that stores state in a row of `{table_name}` keyed by breaker name.
    Every admission and counter update runs as a read-modify-write inside
    a `BEGIN IMMEDIATE` transaction, which takes the write lock up front,
    guarded by the provider's lock that serializes the single connection
    within the process. Processes sharing the file converge on the same
    state.

    The breaker coordinates state for processes sharing one SQLite file
    on a single host. SQLite is a local file, so it does not span hosts.
    For fleet-wide state use
    [`RedisCircuitBreakerAdapter`][grelmicro.resilience.RedisCircuitBreakerAdapter]
    or
    [`PostgresCircuitBreakerAdapter`][grelmicro.resilience.PostgresCircuitBreakerAdapter].

    Runs the consecutive-count and the failure-rate algorithms. A
    failure-rate circuit keeps its recent outcomes in the `fr_window`
    column, which a process of an earlier release leaves alone.

    `last_error` and `last_error_time` stay per-replica.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.sqlite import SQLiteProvider
    from grelmicro.resilience import CircuitBreakerComponent, CircuitBreaker

    sqlite = SQLiteProvider("app.db")
    micro = Grelmicro(uses=[sqlite, CircuitBreakerComponent(sqlite)])
    payments = CircuitBreaker("payments")
    ```

    Read more in the [Circuit Breaker](../resilience/circuit-breaker.md) docs.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    is_shared: ClassVar[bool] = True

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            name TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'CLOSED',
            opened_at REAL NOT NULL DEFAULT 0,
            cool_down REAL NOT NULL DEFAULT 0,
            cerr INTEGER NOT NULL DEFAULT 0,
            csucc INTEGER NOT NULL DEFAULT 0,
            ho_admit INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            ho_round INTEGER NOT NULL DEFAULT 0,
            fr_window TEXT
        );
    """

    _SQL_COLUMNS = """
        SELECT count(*), coalesce(sum(name = 'updated_at'), 0),
            coalesce(sum(name = 'ho_round'), 0),
            coalesce(sum(name = 'fr_window'), 0)
            FROM pragma_table_info('{table_name}');
    """
    """Whether the table exists, has `updated_at`, `ho_round` and `fr_window`."""

    _SQL_ADD_UPDATED_AT = """
        ALTER TABLE {table_name} ADD COLUMN updated_at REAL NOT NULL DEFAULT 0;
    """

    _SQL_ADD_HO_ROUND = (
        "ALTER TABLE {table_name} "
        "ADD COLUMN ho_round INTEGER NOT NULL DEFAULT 0;"
    )

    _SQL_ADD_FR_WINDOW = "ALTER TABLE {table_name} ADD COLUMN fr_window TEXT;"
    """The column a failure-rate circuit keeps its window in."""

    _SQL_CREATE_INDEX = """
        CREATE INDEX IF NOT EXISTS {table_name}_updated_at_idx
            ON {table_name} (updated_at);
    """

    _SQL_CLEANUP = """
        DELETE FROM {table_name} WHERE rowid IN (
            SELECT rowid FROM {table_name}
                WHERE state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND CAST(round(updated_at * 1000000) AS INTEGER) + MAX(
                      ?, ? * CAST(round(cool_down * 1000000) AS INTEGER)
                  ) <= ?
                LIMIT ?
        );
    """

    _KEY_PREFIX = "cb:"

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
                """
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `SQLiteProvider` when `provider` is not set. Resolves
                the path from `SQLITE_PATH` by default.
                """
            ),
        ] = "SQLITE_",
        prefix: Annotated[
            str,
            Doc(
                """
                Prefix prepended to every breaker name the adapter
                writes. Use it to avoid collisions with other consumers
                of the same SQLite table.
                """
            ),
        ] = "",
        table_name: Annotated[
            str,
            Doc(
                """
                Table that stores circuit-breaker state. Auto-created
                on first connect (set `auto_migrate=False` to opt out).
                """
            ),
        ] = "grelmicro_circuit_breaker",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                on `__aenter__`. Set to False when the schema is
                managed by your own migration tool.
                """
            ),
        ] = True,
        cleanup_interval: Annotated[
            float | None,
            Doc(
                """
                Period in seconds between sweeps that delete circuits
                nobody has called for a day. Defaults to one hour. Pass
                `None` to disable the sweep, which leaves a dynamic key
                set to grow without bound.

                Each sweep deletes a bounded number of rows, so it
                stays off the admission path.
                """
            ),
        ] = 3600.0,
    ) -> None:
        """Initialize the circuit breaker adapter."""
        if cleanup_interval is not None and cleanup_interval <= 0:
            msg = "cleanup_interval must be positive"
            raise SettingsValidationError(msg)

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
        self._prefix = prefix
        self._key_prefix = f"{prefix}{self._KEY_PREFIX}"
        self._table_name = table_name
        self._auto_migrate = auto_migrate
        self._cleanup_interval = cleanup_interval
        self._cleanup_sql = self._SQL_CLEANUP.format(table_name=table_name)
        self._janitor_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._site = call_site()
        self._schema = _Schema(table_name)

    @property
    def provider(self) -> SQLiteProvider:
        """The bound `SQLiteProvider`."""
        return self._provider

    def _rebind_provider(self, provider: SQLiteProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and install the schema when `auto_migrate=True`.

        With `auto_migrate=False`, a table without the `ho_round` column
        warns with `Grelmicro047Warning`, and the adapter leaves the column
        out. A setup that fails closes the provider again when the adapter
        owns it.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        self._loop = asyncio.get_running_loop()
        try:
            if self._auto_migrate:
                await self._migrate()
            else:
                await self._check_schema()
        except BaseException as error:
            self._loop = None
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        if self._cleanup_interval is not None:
            self._janitor_task = asyncio.create_task(self._janitor_loop())
        return self

    async def _migrate(self) -> None:
        """Install the schema in one write transaction.

        The transaction holds the file's write lock, so processes that
        start together widen an older table one after the other, and each
        checks for the column inside it.
        """
        client = self._provider.client
        async with write_transaction(client, self._provider.connection_lock):
            await client.execute(
                self._SQL_CREATE_TABLE.format(table_name=self._table_name)
            )
            # SQLite has no ADD COLUMN IF NOT EXISTS, so an existing
            # table is widened only when a column is really missing.
            (
                _,
                has_updated_at,
                has_round,
                has_window,
            ) = await self._schema.columns(client)
            if not has_updated_at:
                await client.execute(
                    self._SQL_ADD_UPDATED_AT.format(table_name=self._table_name)
                )
            if not has_round:
                await client.execute(
                    self._SQL_ADD_HO_ROUND.format(table_name=self._table_name)
                )
            if not has_window:
                await client.execute(
                    self._SQL_ADD_FR_WINDOW.format(table_name=self._table_name)
                )
            await client.execute(
                self._SQL_CREATE_INDEX.format(table_name=self._table_name)
            )
        self._schema.has_round = True
        self._schema.has_window = True

    async def _check_schema(self) -> None:
        """Read whether a table the app manages has `ho_round`.

        A table without it warns with `Grelmicro047Warning`. A missing table
        warns nothing.
        """
        async with self._provider.connection_lock:
            exists = await self._schema.check(self._provider.client)
        if not exists or self._schema.has_round:
            return
        from grelmicro._deprecation import (  # noqa: PLC0415
            circuit_breaker_round,
        )

        circuit_breaker_round(
            adapter=type(self).__name__,
            table=self._table_name,
            missing="the `ho_round` column",
            sql=self._SQL_ADD_HO_ROUND.format(table_name=self._table_name),
        ).warn_at(self._site)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        self._loop = None
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._janitor_task
            self._janitor_task = None
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def _janitor_loop(self) -> None:
        """Sweep expired circuits on an interval until the adapter closes.

        The interval is jittered so processes sharing one file do not
        all sweep at the same instant. The first sweep runs shortly
        after startup, so a short-lived worker still reclaims something.
        """
        interval = self._cleanup_interval or 0.0
        delay = min(_CLEANUP_FIRST_DELAY, interval)
        while True:
            await sleep(jittered_interval(delay, _CLEANUP_JITTER))
            delay = interval
            try:
                client = self._provider.client
                async with write_transaction(
                    client, self._provider.connection_lock
                ):
                    await client.execute(
                        self._cleanup_sql,
                        (
                            _STATE_TTL_US,
                            _STATE_TTL_RESET_FACTOR,
                            clock_microseconds(),
                            _CLEANUP_LIMIT,
                        ),
                    )
            except Exception:
                logger.warning(
                    "Circuit breaker cleanup sweep failed", exc_info=True
                )

    def bind(
        self,
        *,
        name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
    ) -> CircuitBreakerStrategy:
        """Build a strategy for the named breaker and config.

        Dispatches on the `config.kind` discriminator.

        Raises:
            SettingsValidationError: If `config` is failure-rate and the
                table, which the app manages with `auto_migrate=False`,
                has no `fr_window` column.
        """
        if config.kind == "consecutive_count":
            return _SQLiteConsecutiveCountStrategy(
                conn=self._provider.client,
                lock=self._provider.connection_lock,
                name=f"{self._key_prefix}{name}",
                table_name=self._table_name,
                config=config,
                schema=self._schema,
            )
        if config.kind == "failure_rate":
            if not self._schema.has_window:
                sql = self._SQL_ADD_FR_WINDOW.format(
                    table_name=self._table_name
                )
                msg = (
                    f"CircuitBreaker({name!r}) runs the failure-rate "
                    f"algorithm, which needs the `fr_window` column in the "
                    f"table '{self._table_name}'. Run this SQL and start "
                    f"again, or set `auto_migrate=True`:\n{sql}"
                )
                raise SettingsValidationError(msg)
            return _SQLiteFailureRateStrategy(
                conn=self._provider.client,
                lock=self._provider.connection_lock,
                name=f"{self._key_prefix}{name}",
                table_name=self._table_name,
                config=config,
                schema=self._schema,
            )
        msg = f"Unsupported circuit breaker algorithm: {config.kind!r}"
        raise NotImplementedError(msg)


class _SQLiteConsecutiveCountStrategy(_RoundAwareStrategy):
    """SQLite consecutive-count strategy.

    Ports the Postgres PL/pgSQL state machine to Python. Each method
    runs its read, counter update, and any state transition inside a
    single `BEGIN IMMEDIATE` transaction guarded by the provider lock,
    so the whole step applies atomically across processes sharing the
    file.
    """

    _SQL_DELETE = "DELETE FROM {table_name} WHERE name = ?;"

    _SQL_ROUND = "SELECT ho_round FROM {table_name} WHERE name = ?;"
    _SQL_TAKE_ROUND = """
        INSERT INTO {table_name} (name, state, ho_round)
        VALUES (?, 'FORCED_CLOSED', ?)
        ON CONFLICT (name) DO UPDATE SET ho_round = excluded.ho_round;
    """
    """Store the last half-open round number in its own row."""

    _SQL_SELECT = (
        "SELECT state, opened_at, cool_down, cerr, csucc, ho_admit, "
        "updated_at{round} FROM {table_name} WHERE name = ?;"
    )
    _SQL_UPSERT = """
        INSERT INTO {table_name}
            (name, state, opened_at, cool_down, cerr, csucc, ho_admit,
             updated_at{round})
        VALUES (?, ?, ?, ?, ?, ?, ?, ?{round_value})
        ON CONFLICT (name) DO UPDATE SET
            state = excluded.state,
            opened_at = excluded.opened_at,
            cool_down = excluded.cool_down,
            cerr = excluded.cerr,
            csucc = excluded.csucc,
            ho_admit = excluded.ho_admit,
            updated_at = excluded.updated_at{round_update};
    """
    """Write a row, with `ho_round` only when the table has it."""

    def __init__(
        self,
        *,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        name: str,
        table_name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
        schema: _Schema,
    ) -> None:
        """Bind the strategy to the breaker's name and config.

        The cool-down is kept in whole microseconds. `schema` tells whether
        the table has `ho_round`, once the adapter opened.
        """
        self._conn = conn
        self._lock = lock
        self._name = name
        if config.kind == "consecutive_count":
            self._error_threshold = config.error_threshold
        self._success_threshold = config.success_threshold
        self._reset_timeout_us = microseconds(config.reset_timeout)
        self._half_open_capacity = config.half_open_capacity
        self._schema = schema
        self._select_sql, self._select_round_sql = (
            self._SQL_SELECT.format(table_name=table_name, round=column)
            for column in ("", ", ho_round")
        )
        self._upsert_sql = self._SQL_UPSERT.format(
            table_name=table_name, round="", round_value="", round_update=""
        )
        self._upsert_round_sql = self._SQL_UPSERT.format(
            table_name=table_name,
            round=", ho_round",
            round_value=", ?",
            round_update=",\n            ho_round = excluded.ho_round",
        )
        self._delete_sql = self._SQL_DELETE.format(table_name=table_name)
        self._round_sql = self._SQL_ROUND.format(table_name=table_name)
        self._take_round_sql = self._SQL_TAKE_ROUND.format(
            table_name=table_name
        )

    async def _read(self) -> _Row:
        await self._schema.refresh(self._conn)
        async with self._conn.execute(
            self._select_round_sql
            if self._schema.has_round
            else self._select_sql,
            (self._name,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return _Row()
        state = CircuitBreakerState(row[0])
        cool_down_us = seconds_to_microseconds(row[2])
        # Lazy expiry: a circuit nobody has touched for its lifetime
        # reads as a clean CLOSED instead of carrying stale counters.
        # An operator hold has no lifetime.
        if state not in _FORCED_STATES and (
            seconds_to_microseconds(row[6])
            + microseconds(
                _resolve_state_ttl(timedelta(microseconds=cool_down_us))
            )
            <= clock_microseconds()
        ):
            return _Row()
        return _Row(
            state=state,
            opened_at_us=seconds_to_microseconds(row[1]),
            cool_down_us=cool_down_us,
            cerr=int(row[3]),
            csucc=int(row[4]),
            ho_admit=int(row[5]),
            ho_round=int(row[7]) if self._schema.has_round else 0,
        )

    async def _take_round(self) -> int:
        """Give out the next half-open round number, in the transaction.

        The last number lives in its own row, which a close leaves alone,
        so a number is never given out twice.
        """
        async with self._conn.execute(
            self._round_sql, (_ROUND_COUNTER,)
        ) as cursor:
            last = await cursor.fetchone()
        number = _next_round(int(last[0]) if last else 0, clock_microseconds())
        await self._conn.execute(self._take_round_sql, (_ROUND_COUNTER, number))
        return number

    async def _delete(self) -> None:
        """Drop the row, which every reader already treats as CLOSED."""
        await self._conn.execute(self._delete_sql, (self._name,))

    async def _write(self, row: _Row) -> None:
        values = (
            self._name,
            row.state.value,
            microseconds_to_seconds(row.opened_at_us),
            microseconds_to_seconds(row.cool_down_us),
            row.cerr,
            row.csucc,
            row.ho_admit,
            microseconds_to_seconds(clock_microseconds_up()),
        )
        if self._schema.has_round:
            await self._conn.execute(
                self._upsert_round_sql, (*values, row.ho_round)
            )
        else:
            await self._conn.execute(self._upsert_sql, values)

    async def _admit(self) -> _Admission:
        """Atomic admission inside a write transaction."""
        async with write_transaction(self._conn, self._lock):
            return await self._admit_in_transaction()

    async def _admit_in_transaction(self) -> _Admission:
        row = await self._read()
        if row.state in (
            CircuitBreakerState.CLOSED,
            CircuitBreakerState.FORCED_CLOSED,
        ):
            return _Admission.CLOSED
        if row.state == CircuitBreakerState.FORCED_OPEN:
            return _Admission.REFUSED
        if row.state == CircuitBreakerState.OPEN:
            if clock_microseconds() >= row.opened_at_us + row.cool_down_us:
                row.state = CircuitBreakerState.HALF_OPEN
                row.opened_at_us = 0
                row.cool_down_us = 0
                row.cerr = 0
                row.csucc = 0
                row.ho_admit = 0
                if self._schema.has_round:
                    row.ho_round = await self._take_round()
                await self._write(row)
            else:
                return _Admission.REFUSED
        if (
            row.state == CircuitBreakerState.HALF_OPEN
            and row.ho_admit < self._half_open_capacity
        ):
            row.ho_admit += 1
            await self._write(row)
            return _Admission.PROBE
        return _Admission.REFUSED

    async def _give_back(self, admission: _Admission) -> None:
        """Give back a probe slot the call never used."""
        if admission is _Admission.CLOSED:
            return
        async with write_transaction(self._conn, self._lock):
            row = await self._read()
            if row.state == CircuitBreakerState.HALF_OPEN and row.ho_admit > 0:
                row.ho_admit -= 1
                await self._write(row)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Atomic outcome record with conditional state transition."""
        async with write_transaction(self._conn, self._lock):
            return await self._record_in_transaction(
                success=success, admission=admission
            )

    async def _record_in_transaction(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        row = await self._read()
        if row.state in (
            CircuitBreakerState.FORCED_OPEN,
            CircuitBreakerState.FORCED_CLOSED,
            CircuitBreakerState.OPEN,
        ) or _outside_its_round(
            admission, half_open=row.state == CircuitBreakerState.HALF_OPEN
        ):
            return _snapshot_of(row)

        if success:
            row.csucc += 1
            row.cerr = 0
            if row.state == CircuitBreakerState.HALF_OPEN:
                if row.ho_admit > 0:  # pragma: no branch
                    row.ho_admit -= 1
                if row.csucc >= self._success_threshold:
                    # A closed circuit with cleared counters is what a
                    # missing row already means, so store nothing.
                    await self._delete()
                    return _DEFAULT_SNAPSHOT
        else:
            row.cerr += 1
            row.csucc = 0
            if row.state == CircuitBreakerState.HALF_OPEN and row.ho_admit > 0:
                row.ho_admit -= 1
            if row.cerr >= self._error_threshold:
                row.state = CircuitBreakerState.OPEN
                row.opened_at_us = clock_microseconds_up()
                row.cool_down_us = self._reset_timeout_us
                row.cerr = 0
                row.csucc = 0
                row.ho_admit = 0

        await self._write(row)
        return _snapshot_of(row)

    async def transition(
        self,
        *,
        desired: CircuitBreakerState,
        cool_down: timedelta | None = None,
    ) -> None:
        """Manual transition. Last-write-wins."""
        async with write_transaction(self._conn, self._lock):
            if desired == CircuitBreakerState.CLOSED:
                await self._delete()
                return
            row = _Row(state=desired, ho_round=(await self._read()).ho_round)
            if (
                desired == CircuitBreakerState.HALF_OPEN
                and self._schema.has_round
            ):
                row.ho_round = await self._take_round()
            if desired == CircuitBreakerState.OPEN:
                row.opened_at_us = clock_microseconds_up()
                row.cool_down_us = (
                    microseconds(cool_down)
                    if cool_down is not None
                    else self._reset_timeout_us
                )
            await self._write(row)

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        """Read the current snapshot."""
        async with self._lock:
            row = await self._read()
        return _snapshot_of(row)


class _SQLiteFailureRateStrategy(_SQLiteConsecutiveCountStrategy):
    """SQLite failure-rate strategy.

    Admits, gives back, transitions and reads as the consecutive-count
    strategy does, on the same row. An outcome of a closed circuit also
    reads and writes the row's `fr_window`, in the same transaction. The
    window is counted on the wall clock every process sharing the file
    reads. Every close deletes the row, so the window starts empty again.
    """

    _SQL_READ_WINDOW = "SELECT fr_window FROM {table_name} WHERE name = ?;"
    _SQL_WRITE_WINDOW = "UPDATE {table_name} SET fr_window = ? WHERE name = ?;"

    def __init__(
        self,
        *,
        conn: aiosqlite.Connection,
        lock: asyncio.Lock,
        name: str,
        table_name: str,
        config: FailureRateConfig,
        schema: _Schema,
    ) -> None:
        """Bind the strategy and plan the window's buckets once."""
        super().__init__(
            conn=conn,
            lock=lock,
            name=name,
            table_name=table_name,
            config=config,
            schema=schema,
        )
        self._failure_rate = config.failure_rate
        self._minimum_calls = config.minimum_calls
        self._buckets, self._width_us = _window.plan(config.window)
        self._read_window_sql = self._SQL_READ_WINDOW.format(
            table_name=table_name
        )
        self._write_window_sql = self._SQL_WRITE_WINDOW.format(
            table_name=table_name
        )

    async def _read_window(self) -> list[int] | None:
        """Return the stored window, or `None` when there is none to read.

        A window past its lifetime holds only buckets older than the
        window, which `_window.record` drops.
        """
        async with self._conn.execute(
            self._read_window_sql, (self._name,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or not row[0]:
            return None
        try:
            return [int(value) for value in str(row[0]).split(",")]
        except ValueError:
            return None

    async def _write_window(self, window: list[int] | None) -> None:
        """Store `window` on the row, which `_write` already wrote."""
        await self._conn.execute(
            self._write_window_sql,
            (
                None if window is None else ",".join(map(str, window)),
                self._name,
            ),
        )

    async def _open(self, row: _Row) -> CircuitBreakerSnapshot:
        """Open the circuit, which starts its next window empty."""
        row.state = CircuitBreakerState.OPEN
        row.opened_at_us = clock_microseconds_up()
        row.cool_down_us = self._reset_timeout_us
        row.cerr = 0
        row.csucc = 0
        row.ho_admit = 0
        await self._write(row)
        await self._write_window(None)
        return _snapshot_of(row)

    async def _record_in_transaction(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        row = await self._read()
        if row.state in (
            CircuitBreakerState.FORCED_OPEN,
            CircuitBreakerState.FORCED_CLOSED,
            CircuitBreakerState.OPEN,
        ) or _outside_its_round(
            admission, half_open=row.state == CircuitBreakerState.HALF_OPEN
        ):
            return _snapshot_of(row)

        if row.state == CircuitBreakerState.HALF_OPEN:
            if row.ho_admit > 0:  # pragma: no branch
                row.ho_admit -= 1
            if not success:
                return await self._open(row)
            row.csucc += 1
            row.cerr = 0
            if row.csucc >= self._success_threshold:
                await self._delete()
                return _DEFAULT_SNAPSHOT
            await self._write(row)
            return _snapshot_of(row)

        window, calls, failures = _window.record(
            await self._read_window(),
            now_us=clock_microseconds(),
            width_us=self._width_us,
            buckets=self._buckets,
            failed=not success,
        )
        if _window.trips(
            calls,
            failures,
            failure_rate=self._failure_rate,
            minimum_calls=self._minimum_calls,
        ):
            return await self._open(row)
        await self._write(row)
        await self._write_window(window)
        return _snapshot_of(row)


_FORCED_STATES = (
    CircuitBreakerState.FORCED_OPEN,
    CircuitBreakerState.FORCED_CLOSED,
)
"""States held by an operator, which no lifetime may release."""

_DEFAULT_SNAPSHOT = CircuitBreakerSnapshot(
    state=CircuitBreakerState.CLOSED,
    opened_at=0.0,
    consecutive_error_count=0,
    consecutive_success_count=0,
)
"""What every reader sees for a circuit with no stored row."""


class _Row:
    """Mutable in-memory copy of a breaker row, its times in microseconds.

    `bind`-time defaults match the `CLOSED` virtual state used when the
    row is absent.
    """

    __slots__ = (
        "cerr",
        "cool_down_us",
        "csucc",
        "ho_admit",
        "ho_round",
        "opened_at_us",
        "state",
    )

    def __init__(
        self,
        *,
        state: CircuitBreakerState = CircuitBreakerState.CLOSED,
        opened_at_us: int = 0,
        cool_down_us: int = 0,
        cerr: int = 0,
        csucc: int = 0,
        ho_admit: int = 0,
        ho_round: int = 0,
    ) -> None:
        self.state = state
        self.opened_at_us = opened_at_us
        self.cool_down_us = cool_down_us
        self.cerr = cerr
        self.csucc = csucc
        self.ho_admit = ho_admit
        self.ho_round = ho_round


_NO_TABLE = (0, 0, 0, 0)
"""What reading the columns of a missing table returns."""


_SCHEMA_RECHECK = 60.0
"""Seconds between two reads of a table that has no `ho_round` yet."""


class _Schema:
    """Whether an adapter's table has `ho_round`, read again until it does.

    A table without the column, or with no table at all, is read again at
    most once per `_SCHEMA_RECHECK`, so a column or a table added while the
    adapter runs is taken up.
    """

    __slots__ = ("_checked_at", "_table_name", "has_round", "has_window")

    def __init__(self, table_name: str) -> None:
        self._table_name = table_name
        self._checked_at = 0.0
        self.has_round = False
        """Whether the table has the `ho_round` column."""
        self.has_window = False
        """Whether the table has the `fr_window` column, read at start."""

    async def columns(
        self, conn: aiosqlite.Connection
    ) -> tuple[int, int, int, int]:
        """Return the table's column count, then whether it has each new one."""
        async with conn.execute(
            SQLiteCircuitBreakerAdapter._SQL_COLUMNS.format(  # noqa: SLF001
                table_name=self._table_name
            )
        ) as cursor:
            row = await cursor.fetchone() or _NO_TABLE
        return row[0], row[1], row[2], row[3]

    async def check(self, conn: aiosqlite.Connection) -> bool:
        """Read whether the table has `ho_round`, and return whether it exists.

        It never warns, so a call that reads the table again never fails
        under a warning filter.
        """
        self._checked_at = monotonic()
        columns, _, has_round, has_window = await self.columns(conn)
        self.has_round = bool(has_round)
        self.has_window = self.has_window or bool(has_window)
        return bool(columns)

    async def refresh(self, conn: aiosqlite.Connection) -> None:
        """Read the table again when it lacks `ho_round` and the wait is over.

        A table that appears without the column warns at the next start.
        """
        if self.has_round or monotonic() < self._checked_at + _SCHEMA_RECHECK:
            return
        await self.check(conn)


def _snapshot_of(row: _Row) -> CircuitBreakerSnapshot:
    return CircuitBreakerSnapshot(
        state=row.state,
        opened_at=microseconds_to_seconds(row.opened_at_us),
        consecutive_error_count=row.cerr,
        consecutive_success_count=row.csucc,
        retry_after=_retry_after(row),
    )


def _retry_after(row: _Row) -> float:
    """Return the seconds an `OPEN` circuit still has to wait out.

    `opened_at` is stamped with the wall clock by whichever process wrote
    the row, and every reader of a SQLite file shares that clock.
    """
    if row.state != CircuitBreakerState.OPEN:
        return 0.0
    return microseconds_to_seconds(
        max(0, row.opened_at_us + row.cool_down_us - clock_microseconds())
    )


_STATE_TTL_US = microseconds(_STATE_TTL)
"""The idle lifetime of a stored circuit, in microseconds."""
