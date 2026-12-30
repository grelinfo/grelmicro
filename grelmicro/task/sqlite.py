"""SQLite Job Adapter.

Every move a job makes is one `BEGIN IMMEDIATE` transaction, so it is one
atomic step for every process that opens the same file, timed by the SQLite
clock.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import asynccontextmanager, closing, suppress
from datetime import UTC, datetime, timedelta
from logging import getLogger
from random import uniform
from time import monotonic
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    NamedTuple,
    Self,
    cast,
)

from typing_extensions import Doc

from grelmicro._async import run_to_completion
from grelmicro._duration import MILLISECOND, round_up
from grelmicro._json import json_dumps_str, json_loads
from grelmicro._unset import call_site
from grelmicro.coordination.sqlite import _immediate, _rollback
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.task._protocol import (
    CLAIM_CATCH_UP,
    FIRST,
    JOB_LOST,
    JOB_NOT_STARTED,
    JOB_TIMED_OUT,
    Beat,
    BeatReply,
    Claimed,
    EndStatus,
    JobBackend,
    JobRecord,
    JobStatus,
    Listed,
    ProgressUpdate,
    Settled,
    Submitted,
    kept_trims,
    page_of,
    read_cursor,
    scan_limit,
)

logger = getLogger("grelmicro.task")

if TYPE_CHECKING:
    import builtins
    from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
    from types import TracebackType

    from aiosqlite import Connection, Cursor

    from grelmicro.types import BackendScope

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_SQL_NOW = (
    "SELECT CAST(round((julianday('now') - 2440587.5) * 86400000.0) "
    "AS INTEGER);"
)
"""The SQLite clock, in whole milliseconds since the epoch."""

_RECORD = (
    "id, name, status, version, done, total, result, error, "
    "cancel_requested, created_at, started_at, finished_at"
)
"""The columns a `JobRecord` is read from, in order."""

_END = """
    payload = NULL,
    context = NULL,
    version = version + 1,
    finished_at = :now,
    due_at = NULL,
    run_by = NULL,
    expires_at = :now + keep_ms{ends}
"""
"""What every move to an end state writes besides the status and error.

`keep_ms` is NULL for no limit, so `expires_at` is NULL then. `ends` writes
`end_order` when the table has it.
"""

_ENDS = """,
    end_order = (
        SELECT coalesce(max(end_order), 0) + 1 FROM {table_name}
        WHERE end_order IS NOT NULL
    )
"""
"""What a move to an end state writes in `end_order`.

The jobs one statement ends share one `end_order`, past every job ended
before. The filter lets SQLite read the last one from the `end_order`
index, not the whole table.
"""

_CATCH_UP = (
    """
    UPDATE {table_name} SET
        status = 'failed',
        error = CASE
            WHEN status = 'queued' THEN :not_started
            WHEN run_by <= due_at THEN :timed_out
            ELSE :lost
        END,
        runner = NULL,
    """
    + _END
    + """
    WHERE {where}
      AND status IN ('queued', 'running')
      AND due_at <= :now
    {returning};
    """
)
"""End the jobs `where` selects that are past their lease, `max_wait` or
`max_run`.

A running job's `due_at` is the earlier of its lease end and its `run_by`, so
`run_by <= due_at` means `max_run` passed first.
"""

_CAPPED = (
    "CASE WHEN status = 'succeeded' THEN max_kept_succeeded "
    "ELSE max_kept_failed END IS NOT NULL"
)
"""Whether an ended job carries a cap of its kind, so a cap counts it."""

_ENDED = "name, status = 'succeeded', max_kept_failed, {end_order}, seq"
"""What a move to `failed` returns for the cap of each job it ended.

`end_order` is the column, or 0 when the table has none.
"""

_END_ORDER = "end_order"
"""The column that holds the order jobs ended in."""

_SQL_ADD_COLUMN = "ALTER TABLE {table_name} ADD COLUMN end_order INTEGER;"
"""What widens a job table created before `end_order`."""

_READ_RETRY = 5.0
"""Seconds before a job call reads the schema again after a read failed.

With `auto_migrate=False` only. The wait doubles after each read that
fails, up to `_READ_RETRY_MAX`, and each wait is drawn between its half and
itself.
"""

_READ_RETRY_MAX = 600.0
"""The longest wait between two reads of the schema."""

_READ_DOUBLINGS = 7
"""How many times the wait doubles at most, enough to reach the longest."""

_SQL_END_ORDER_INDEX = """
    CREATE INDEX IF NOT EXISTS {table_name}_end_order_idx
        ON {table_name} (end_order) WHERE end_order IS NOT NULL;
"""
"""The index an end reads the last `end_order` from.

It holds only the jobs ended since the upgrade, so it builds fast on an
older table. A cap reads the few ended jobs of one name and kind from the
kept index, and sorts them by end order.
"""

_SQL_END_ORDER_INDEX_TAKEN = """
    SELECT count(*) FROM sqlite_master
    WHERE name = :index COLLATE NOCASE
      AND NOT (type = 'index' AND tbl_name = :table COLLATE NOCASE);
"""
"""Whether another object than an index of the job table has the name of
the `end_order` index. SQLite matches names in any case, so this does too.
"""

_SQL_HAS_END_ORDER = """
    SELECT
        (SELECT count(*) FROM pragma_table_info(:table)),
        (
            SELECT count(*) FROM pragma_table_info(:table)
            WHERE name = :column COLLATE NOCASE
        );
"""
"""Whether the job table exists, and whether it has `end_order`.

SQLite matches column names in any case, so this does too.
"""

_ERRORS = {
    "lost": JOB_LOST,
    "not_started": JOB_NOT_STARTED,
    "timed_out": JOB_TIMED_OUT,
}
"""The errors a catch-up writes."""


class _Stored(NamedTuple):
    """A stored job, with what a reader never sees."""

    record: JobRecord
    owner: str | None
    runner: str | None
    started_at_submit: bool


def _refuse_reserved(table_name: str) -> None:
    """Refuse a table name SQLite does not take unquoted, such as `select`.

    Raises:
        SettingsValidationError: If SQLite reserves `table_name`.
    """
    with closing(sqlite3.connect(":memory:")) as probe:
        try:
            probe.execute(f"CREATE TABLE {table_name} (x)")
        except sqlite3.OperationalError:
            msg = f"Table name '{table_name}' is a reserved word in SQLite"
            raise SettingsValidationError(msg) from None


class SQLiteJobAdapter(JobBackend):
    """SQLite job storage backend.

    Borrows the connection and a shared lock from a `SQLiteProvider` and
    implements the `JobBackend` protocol on a single host. Each job is one
    row of `{table_name}`, keyed by its id.

    Every call runs inside one `BEGIN IMMEDIATE` transaction, so a job's move
    and the reads that guard it apply as one step. The provider's lock
    serializes the single connection within the process, and the
    transaction's write lock serializes across processes sharing the file.
    Leases, `max_wait`, `keep` and the creation and end times follow the
    SQLite clock, read once per transaction, to the millisecond. Durations
    are rounded up to the millisecond.

    SQLite does not expire rows on its own. A read treats a job past its
    retention as gone, and `purge` deletes it.

    The first job call creates the table, so an app that registers no job
    adds nothing to the file.

    Pass an explicit `provider=` to share a connection with other components,
    or rely on the default `env_prefix=` to build one from environment
    variables.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.sqlite import SQLiteProvider
    from grelmicro.task import Tasks

    tasks = Tasks()
    micro = Grelmicro(uses=[SQLiteProvider("app.db"), tasks])
    ```

    Read more in the [Task](../task.md#where-jobs-live) docs.
    """

    scope: ClassVar[BackendScope] = "host"
    """State is shared by the processes that open the same file."""

    _SQL_CREATE = (
        """
        CREATE TABLE IF NOT EXISTS {table_name} (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            owner TEXT,
            status TEXT NOT NULL,
            version INTEGER NOT NULL,
            done INTEGER NOT NULL DEFAULT 0,
            total INTEGER,
            result TEXT,
            error TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            payload TEXT,
            context TEXT,
            keep_ms INTEGER,
            max_run_ms INTEGER,
            max_kept_succeeded INTEGER,
            max_kept_failed INTEGER,
            runner TEXT,
            started_at_submit INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            finished_at INTEGER,
            due_at INTEGER,
            run_by INTEGER,
            expires_at INTEGER,
            end_order INTEGER
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS {table_name}_queue_idx
            ON {table_name} (name, seq) WHERE status = 'queued';
        """,
        """
        CREATE INDEX IF NOT EXISTS {table_name}_due_at_idx
            ON {table_name} (due_at) WHERE due_at IS NOT NULL;
        """,
        """
        CREATE INDEX IF NOT EXISTS {table_name}_expires_at_idx
            ON {table_name} (expires_at) WHERE expires_at IS NOT NULL;
        """,
        """
        CREATE INDEX IF NOT EXISTS {table_name}_owner_idx
            ON {table_name} (name, owner, seq) WHERE owner IS NOT NULL;
        """,
        """
        CREATE INDEX IF NOT EXISTS {table_name}_kept_idx
            ON {table_name} (name, (status = 'succeeded'), finished_at, seq)
            WHERE finished_at IS NOT NULL AND {capped};
        """,
    )
    """The table and its indexes, but `_SQL_END_ORDER_INDEX`.

    `seq` keeps submission order and never takes a value twice. `due_at` is
    the earlier of the lease end and the `run_by` of a running job, and the
    `max_wait` end of a queued one. `run_by` is when a running job passes its
    `max_run`. `expires_at` is when an ended job stops being kept, and
    `end_order` orders the ends. The owner index serves `list`, and the kept
    index the caps on ended jobs.
    """

    _SQL: ClassVar[dict[str, str]] = {
        "catch_up": _CATCH_UP.replace("{where}", "id = :id").replace(
            "{returning}", f"RETURNING error, {_ENDED}"
        ),
        "catch_up_ids": _CATCH_UP.replace(
            "{where}", "id IN (SELECT value FROM json_each(:ids))"
        ).replace("{returning}", f"RETURNING id, error, {_ENDED}"),
        "ended_ids": """
            SELECT id, name, error FROM {table_name}
            WHERE id IN (SELECT value FROM json_each(:ids))
              AND status = 'failed'
              AND runner IS NULL
              AND (expires_at IS NULL OR expires_at > :now);
        """,
        "due_ids": """
            SELECT seq, id FROM {table_name}
            WHERE id IN (SELECT value FROM json_each(:ids))
              AND status IN ('queued', 'running')
              AND due_at <= :now;
        """,
        "catch_up_queue": _CATCH_UP.replace(
            "{returning}", f"RETURNING {_ENDED}"
        )
        .replace(
            "{where}",
            """seq IN (
                SELECT seq FROM {table_name}
                WHERE name = :name
                  AND status = 'queued'
                  AND due_at <= :now
                ORDER BY seq
                LIMIT {catch_up}
            )""",
        )
        .replace("{catch_up}", str(CLAIM_CATCH_UP)),
        "catch_up_owner": _CATCH_UP.replace(
            "{returning}", f"RETURNING {_ENDED}"
        ).replace(
            "{where}",
            """name = :name
              AND owner = :owner
              AND seq >= :floor
              AND seq < :below""",
        ),
        "scan": """
            SELECT count(*), min(seq) FROM (
                SELECT seq FROM {table_name}
                WHERE name = :name AND owner = :owner AND seq < :below
                ORDER BY seq DESC
                LIMIT :bound
            );
        """,
        "list": """
            SELECT seq, {record} FROM {table_name}
            WHERE name = :name
              AND owner = :owner
              AND seq < :below
              AND seq >= :floor
              AND (expires_at IS NULL OR expires_at > :now)
              AND (:status IS NULL OR status = :status)
            ORDER BY seq DESC
            LIMIT :limit;
        """,
        "reap": _CATCH_UP.replace("{returning}", f"RETURNING {_ENDED}").replace(
            "{where}",
            """seq IN (
                SELECT seq FROM {table_name}
                WHERE status IN ('queued', 'running') AND due_at <= :now
                LIMIT :limit
            )""",
        ),
        "trim": """
            DELETE FROM {table_name} WHERE seq IN (
                SELECT seq FROM {table_name}
                WHERE name = :name
                  AND (status = 'succeeded') = :succeeded
                  AND finished_at IS NOT NULL
                  AND {capped}
                  AND (expires_at IS NULL OR expires_at > :now)
                  AND (
                      end_order IS NULL
                      OR (end_order, seq) <= (:end_order, :seq)
                  )
                ORDER BY end_order DESC, finished_at DESC, seq DESC
                LIMIT -1 OFFSET :cap
            );
        """,
        "trim_by_end_time": """
            DELETE FROM {table_name} WHERE seq IN (
                SELECT seq FROM {table_name}
                WHERE name = :name
                  AND (status = 'succeeded') = :succeeded
                  AND finished_at IS NOT NULL
                  AND {capped}
                  AND (expires_at IS NULL OR expires_at > :now)
                  AND (:seq IS NULL OR (finished_at, seq) <= (:now, :seq))
                ORDER BY finished_at DESC, seq DESC
                LIMIT -1 OFFSET :cap
            );
        """,
        "has_end_order": _SQL_HAS_END_ORDER,
        "end_order_index_taken": _SQL_END_ORDER_INDEX_TAKEN,
        "forget": """
            DELETE FROM {table_name} WHERE id = :id AND expires_at <= :now;
        """,
        "purge": """
            DELETE FROM {table_name} WHERE seq IN (
                SELECT seq FROM {table_name} WHERE expires_at <= :now
                LIMIT :limit
            );
        """,
        "find": """
            SELECT {record}, owner, runner, started_at_submit
            FROM {table_name} WHERE id = :id;
        """,
        "count_queued": """
            SELECT count(*) FROM {table_name}
            WHERE name = :name
              AND status = 'queued'
              AND (due_at IS NULL OR due_at > :now);
        """,
        "insert": """
            INSERT INTO {table_name} (
                id, name, owner, status, version, payload, context, keep_ms,
                max_run_ms, max_kept_succeeded, max_kept_failed, runner,
                started_at_submit, created_at, started_at, due_at, run_by
            )
            VALUES (
                :id, :name, :owner, :status, 1, :payload, :context, :keep,
                :max_run, :max_kept_succeeded, :max_kept_failed, :runner,
                :started, :now, :started_at, :due_at, :run_by
            )
            RETURNING {record};
        """,
        "claim": """
            UPDATE {table_name} SET
                status = 'running',
                runner = :runner,
                started_at = :now,
                run_by = :now + max_run_ms,
                due_at = min(
                    :now + :lease, coalesce(:now + max_run_ms, :now + :lease)
                ),
                version = version + 1
            WHERE seq IN (
                SELECT seq FROM {table_name}
                WHERE name = :name
                  AND status = 'queued'
                  AND (due_at IS NULL OR due_at > :now)
                ORDER BY seq
                LIMIT :free
            )
            RETURNING seq, {record}, payload, context, max_run_ms;
        """,
        "beat": """
            UPDATE {table_name} SET
                due_at = min(:now + :lease, coalesce(run_by, :now + :lease)),
                done = :done,
                total = :total,
                version = version + :changed
            WHERE id = :id;
        """,
        "settle": (
            """
            UPDATE {table_name} SET
                status = :status,
                error = :error,
                result = :result,
                done = :done,
                total = :total,
            """
            + _END
            + """
            WHERE id = :id
            RETURNING name, status = 'succeeded', CASE
                WHEN status = 'succeeded' THEN max_kept_succeeded
                ELSE max_kept_failed
            END, {end_order}, seq;
            """
        ),
        "cancel_queued": (
            """
            UPDATE {table_name} SET
                status = 'cancelled',
                cancel_requested = 1,
            """
            + _END
            + """
            WHERE id = :id
            RETURNING {record}, """
            + _ENDED
            + """;
            """
        ),
        "cancel_running": """
            UPDATE {table_name} SET
                cancel_requested = 1,
                version = version + 1
            WHERE id = :id
            RETURNING {record};
        """,
    }
    """Every statement, formatted with the table name.

    A table without `end_order` takes them with no `end_order`, and its caps
    use `trim_by_end_time`.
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
                Table that stores the jobs. Auto-created by the first
                job call (set `auto_migrate=False` to opt out). A word
                SQLite reserves, such as `select`, is refused.
                """,
            ),
        ] = "grelmicro_jobs",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                and its indexes in the transaction of its first job call,
                so an app with no job adds no table. Set to False when the
                schema is managed by your own migration tool.
                """,
            ),
        ] = True,
    ) -> None:
        """Initialize the job backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)
        _refuse_reserved(table_name)

        if provider is None:
            self._provider = SQLiteProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._migrated = not auto_migrate
        self._site = call_site()
        self._ordered: bool | None = True if auto_migrate else None
        self._read_failed = False
        self._read_after = 0.0
        self._read_rounds = 0
        self._sql = self._statements(ordered=auto_migrate)

    def _statements(self, *, ordered: bool) -> dict[str, str]:
        """Return every statement for this table, with `end_order` or not."""
        return {
            key: template.format(
                table_name=self._table_name,
                record=_RECORD,
                capped=_CAPPED,
                ends=_ENDS.format(table_name=self._table_name)
                if ordered
                else "",
                end_order=_END_ORDER if ordered else "0",
            )
            for key, template in self._SQL.items()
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
        """Open the provider when owned, and read a schema the app manages.

        With `auto_migrate=False` and the provider open, the read runs now,
        so a warning comes at startup. It is a plain read, outside any write
        transaction, so it never waits for another process that writes. A
        store entered before its provider reads the schema at its first job
        call instead.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        if self._ordered is None and self._provider._is_open():  # noqa: SLF001
            try:
                async with self._provider.connection_lock:
                    await self._check_schema(self._provider.client)
            except BaseException as error:
                if self._owns_provider:
                    await self._provider.__aexit__(
                        type(error), error, error.__traceback__
                    )
                raise
        return self

    async def _check_schema(self, conn: Connection) -> None:
        """Read a schema the app manages, at open or before the first job call.

        A job table without the `end_order` column warns with
        `Grelmicro047Warning`, at the line that built the adapter, and the
        adapter runs without the column. A missing table leaves the read to
        the next job call, and warns nothing. A read that fails, whatever
        the error, is logged with the SQL to run, and the adapter keeps the
        old order until a job call reads the schema again, after
        `_READ_RETRY` seconds, a wait that doubles after each read that
        fails.
        """
        try:
            columns, has_end_order = await self._fetch(
                conn, "has_end_order", table=self._table_name, column=_END_ORDER
            )
        except Exception as error:  # noqa: BLE001
            self._ordered = False
            self._sql = self._statements(ordered=False)
            self._read_failed = True
            doublings = min(self._read_rounds, _READ_DOUBLINGS)
            wait = min(_READ_RETRY * 2**doublings, _READ_RETRY_MAX)
            wait = uniform(wait / 2, wait)  # noqa: S311
            self._read_rounds += 1
            self._read_after = monotonic() + wait
            logger.warning(
                "SQLite job table %r: its schema could not be read: %s: %s. "
                "A job call after %.0f seconds reads it again. Until then "
                "the caps keep the jobs with the latest end time. This SQL "
                "adds what the caps need:\n%s",
                self._table_name,
                type(error).__name__,
                error,
                wait,
                self._repair_sql(has_end_order=None),
            )
            return
        self._read_failed = False
        if not columns:
            self._ordered = None
            return
        self._ordered = bool(has_end_order)
        self._sql = self._statements(ordered=self._ordered)
        if self._ordered:
            return
        self._warn_end_order("SQLiteJobAdapter(auto_migrate=False)")

    def _warn_end_order(self, adapter: str) -> None:
        """Warn that the job table has no `end_order`, with the SQL to add it.

        `adapter` is the call the warning names.
        """
        from grelmicro._deprecation import job_end_order  # noqa: PLC0415

        job_end_order(
            adapter=adapter,
            table=self._table_name,
            missing=f"column '{_END_ORDER}'",
            sql=self._repair_sql(has_end_order=False),
        ).warn_at(self._site)

    def _repair_sql(self, *, has_end_order: bool | None) -> str:
        """Return the SQL that adds `end_order` and its index.

        SQLite has no `ADD COLUMN IF NOT EXISTS`, so the column is added
        only when the table lacks it, or when that is not known. The index
        is created only when it does not exist.
        """
        return "\n".join(
            " ".join(sql.split()).format(table_name=self._table_name)
            for sql in (
                *(() if has_end_order else (_SQL_ADD_COLUMN,)),
                _SQL_END_ORDER_INDEX,
            )
        )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def submit(  # noqa: PLR0913
        self,
        *,
        name: str,
        job_id: str,
        owner: str | None,
        payload: str,
        context: Mapping[str, str],
        max_queued: int | None,
        max_wait: timedelta | None,
        max_run: timedelta | None,
        keep: timedelta | None,
        max_kept_succeeded: int | None,
        max_kept_failed: int | None,
        start_as: str | None,
        lease: timedelta,
    ) -> Submitted:
        """Store a job, or refuse it."""
        async with self._transaction() as (conn, now):
            stored = await self._find(conn, now, job_id)
            if stored is not None:
                if stored.record.name != name or stored.owner != owner:
                    return Submitted(None, started=False)
                started = (
                    stored.started_at_submit
                    and stored.record.status is JobStatus.RUNNING
                    and stored.runner == start_as
                )
                return Submitted(stored.record, started=started)
            await self._end(conn, "catch_up_queue", now, name=name)
            [queued] = await self._fetch(
                conn, "count_queued", name=name, now=now
            )
            runner = None if queued else start_as
            if (
                runner is None
                and max_queued is not None
                and queued >= max_queued
            ):
                return Submitted(None, started=False)
            max_run_ms = None if max_run is None else _ms(max_run)
            run_by = None
            if runner is None:
                due_at = None if max_wait is None else now + _ms(max_wait)
            else:
                due_at = now + _ms(lease)
                if max_run_ms is not None:
                    run_by = now + max_run_ms
                    due_at = min(due_at, run_by)
            row = await self._fetch(
                conn,
                "insert",
                now=now,
                id=job_id,
                name=name,
                owner=owner,
                status=(
                    JobStatus.QUEUED if runner is None else JobStatus.RUNNING
                ).value,
                payload=payload,
                context=json_dumps_str(dict(context)),
                keep=None if keep is None else _ms(keep),
                max_run=max_run_ms,
                max_kept_succeeded=max_kept_succeeded,
                max_kept_failed=max_kept_failed,
                runner=runner,
                started=runner is not None,
                started_at=None if runner is None else now,
                due_at=due_at,
                run_by=run_by,
            )
        return Submitted(_record(row), started=runner is not None)

    async def claim(
        self,
        *,
        slots: Mapping[str, int],
        runner: str,
        lease: timedelta,
    ) -> builtins.list[Claimed]:
        """Claim queued jobs up to each name's slots, oldest first per name."""
        names = [name for name, free in slots.items() if free > 0]
        if not names:
            return []
        claimed: builtins.list[Claimed] = []
        async with self._transaction() as (conn, now):
            for name in names:
                await self._end(conn, "catch_up_queue", now, name=name)
                async with _query(
                    conn,
                    self._sql["claim"],
                    {
                        "now": now,
                        "name": name,
                        "runner": runner,
                        "lease": _ms(lease),
                        "free": slots[name],
                    },
                ) as cursor:
                    rows = sorted(await cursor.fetchall(), key=lambda r: r[0])
                claimed += [
                    Claimed(
                        _record(row[1:]),
                        payload=row[13],
                        context=cast("dict[str, str]", json_loads(row[14])),
                        max_run=_duration(row[15]),
                    )
                    for row in rows
                ]
        return claimed

    async def beat(
        self,
        *,
        runner: str,
        beats: Sequence[Beat],
        lease: timedelta,
    ) -> builtins.list[BeatReply]:
        """Extend each held job's lease, write its progress, read its flag."""
        if not beats:
            return []
        replies: builtins.list[BeatReply] = []
        ids = list(dict.fromkeys(beat.job_id for beat in beats))
        async with self._transaction() as (conn, now):
            async with _query(
                conn,
                self._sql["ended_ids"],
                {"now": now, "ids": json.dumps(ids)},
            ) as cursor:
                before = {
                    job_id: (name, error)
                    for job_id, name, error in await cursor.fetchall()
                }
            caught = await self._catch_up_ids(conn, now, ids)
            for beat in beats:
                row, ended = await self._look_up(conn, now, beat.job_id)
                ended = (
                    ended or caught.get(beat.job_id) or before.get(beat.job_id)
                )
                if (
                    row is None
                    or row.record.name != beat.name
                    or row.record.status is not JobStatus.RUNNING
                    or row.runner != runner
                ):
                    replies.append(
                        BeatReply(
                            beat.name,
                            beat.job_id,
                            held=False,
                            cancel_requested=False,
                            error=_store_error(row, beat.name, ended),
                        )
                    )
                    continue
                done, total = row.record.done, row.record.total
                progress = beat.progress
                changed = progress is not None and (done, total) != (
                    progress.done,
                    progress.total,
                )
                if progress is not None:
                    done, total = progress.done, progress.total
                await self._run(
                    conn,
                    "beat",
                    now,
                    id=beat.job_id,
                    lease=_ms(lease),
                    done=done,
                    total=total,
                    changed=int(changed),
                )
                replies.append(
                    BeatReply(
                        beat.name,
                        beat.job_id,
                        held=True,
                        cancel_requested=row.record.cancel_requested,
                    )
                )
        return replies

    async def settle(
        self,
        *,
        name: str,
        job_id: str,
        runner: str,
        status: EndStatus,
        error: str | None,
        result: str | None,
        progress: ProgressUpdate | None,
    ) -> Settled:
        """End a running job, and start its retention."""
        async with self._transaction() as (conn, now):
            row, ended = await self._look_up(conn, now, job_id)
            if row is None or row.record.name != name or row.runner != runner:
                return Settled(
                    settled=False, error=_store_error(row, name, ended)
                )
            if row.record.status is not JobStatus.RUNNING:
                return Settled(settled=row.record.status is status, error=None)
            done, total = (
                (row.record.done, row.record.total)
                if progress is None
                else (progress.done, progress.total)
            )
            await self._end(
                conn,
                "settle",
                now,
                id=job_id,
                status=status.value,
                error=error,
                result=result,
                done=done,
                total=total,
            )
        return Settled(settled=True, error=None)

    async def get(
        self, *, name: str, job_id: str, owner: str | None
    ) -> JobRecord | None:
        """Return the job when `owner` owns it, else `None`."""
        async with self._transaction() as (conn, now):
            row = await self._owned(conn, now, name, job_id, owner)
        return None if row is None else row.record

    async def cancel(
        self, *, name: str, job_id: str, owner: str | None
    ) -> JobRecord | None:
        """Ask the job to stop when `owner` owns it, and return it."""
        async with self._transaction() as (conn, now):
            row = await self._owned(conn, now, name, job_id, owner)
            if row is None:
                return None
            record = row.record
            if record.status is JobStatus.QUEUED:
                ended = await self._fetch(
                    conn, "cancel_queued", now=now, id=job_id
                )
                await self._trim(conn, now, [ended[-5:]])
                return _record(ended)
            if (
                record.status is JobStatus.RUNNING
                and not record.cancel_requested
            ):
                flagged = await self._fetch(conn, "cancel_running", id=job_id)
                return _record(flagged)
        return record

    async def list(
        self,
        *,
        name: str,
        owner: str,
        status: JobStatus | None,
        limit: int,
        after: str | None,
    ) -> Listed:
        """Return the jobs of `name` that `owner` owns, newest submitted first.

        The jobs among the entries the page reads that are past a lease,
        `max_wait` or `max_run` end first, in the same transaction. The
        sweep ends the owner's other overdue jobs.
        """
        below = FIRST if after is None else read_cursor(after)
        bound = scan_limit(limit)
        async with self._transaction() as (conn, now):
            scanned, floor = await self._fetch(
                conn, "scan", name=name, owner=owner, below=below, bound=bound
            )
            if not scanned:
                return Listed([], None)
            await self._end(
                conn,
                "catch_up_owner",
                now,
                name=name,
                owner=owner,
                floor=floor,
                below=below,
            )
            async with _query(
                conn,
                self._sql["list"],
                {
                    "now": now,
                    "name": name,
                    "owner": owner,
                    "below": below,
                    "floor": floor,
                    "status": None if status is None else status.value,
                    "limit": limit + 1,
                },
            ) as cursor:
                rows = await cursor.fetchall()
        return page_of(
            [(row[0], _record(row[1:])) for row in rows],
            limit,
            floor if scanned == bound else None,
        )

    async def reap(self, *, limit: int) -> int:
        """End jobs past a lease, `max_wait` or `max_run`, of any name."""
        async with self._transaction() as (conn, now):
            return await self._end(conn, "reap", now, limit=limit)

    async def purge(self, *, limit: int) -> int:
        """Forget ended jobs past their retention, whatever their name.

        SQLite does not expire rows on its own, so this deletes up to `limit`
        of them and returns how many it deleted.
        """
        async with self._transaction() as (conn, now):
            return await self._run(conn, "purge", now, limit=limit)

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[tuple[Connection, int]]:
        """Run a body in one `BEGIN IMMEDIATE` transaction, at the SQLite time.

        The first job call of this adapter creates the table and its
        indexes in a transaction of their own, committed before the body's,
        unless `auto_migrate` is off. With it off, a transaction reads
        whether the table has `end_order` until the table exists.
        """
        if not self._migrated:
            await self._migrate()
        async with _immediate(self._provider) as conn:
            if self._ordered is None or (
                self._read_failed and monotonic() >= self._read_after
            ):
                await self._check_schema(conn)
            yield conn, await _now(conn)

    async def _migrate(self) -> None:
        """Create the table and its indexes, or widen an older table.

        The migration runs in a `BEGIN IMMEDIATE` transaction of its own. A
        `BEGIN` that fails or is cancelled rolls back and raises, as the job
        call's own would. After it, on
        a table that exists, no error of the migration reaches the job call.
        The transaction rolls back, the error is logged with the SQL to run,
        and a table without `end_order` keeps the old order and warns with
        `Grelmicro047Warning`. With no table, the error is raised, since no
        job call can run.
        """
        conn = self._provider.client
        async with self._provider.connection_lock:
            if self._migrated:
                return
            try:
                await conn.execute("BEGIN IMMEDIATE;")
            except BaseException:
                await run_to_completion(
                    _rollback(conn), what="rollback of a SQLite transaction"
                )
                raise
            try:
                await self._migrate_once(conn)
                await conn.execute("COMMIT;")
            except BaseException as error:
                with suppress(Exception):
                    await run_to_completion(
                        _rollback(conn), what="rollback of a SQLite transaction"
                    )
                if not isinstance(error, Exception):
                    raise
                await self._survive(conn, error)
            else:
                self._migrated = True

    async def _survive(self, conn: Connection, error: Exception) -> None:
        """Keep the job calls running after a migration error, as 0.45 did.

        The store keeps `end_order` when the table has it, and the old
        order otherwise. A table it cannot read keeps the old order.
        """
        try:
            columns, has_end_order = await self._fetch(
                conn, "has_end_order", table=self._table_name, column=_END_ORDER
            )
        except Exception:  # noqa: BLE001
            columns, has_end_order = None, 0
        if columns == 0:
            raise error
        self._migrated = True
        self._ordered = bool(has_end_order)
        self._sql = self._statements(ordered=self._ordered)
        logger.warning(
            "SQLite job table %r was not migrated: %s: %s. The caps keep %s. "
            "This SQL adds what the caps need:\n%s",
            self._table_name,
            type(error).__name__,
            error,
            "the jobs that ended last"
            if self._ordered
            else "the jobs with the latest end time",
            self._repair_sql(
                has_end_order=None if columns is None else bool(has_end_order)
            ),
        )
        if columns and not self._ordered:
            self._warn_end_order("SQLiteJobAdapter()")

    async def _migrate_once(self, conn: Connection) -> None:
        """Create the table and its indexes, or widen an older table.

        SQLite has no `ADD COLUMN IF NOT EXISTS`, so a table is widened only
        when it misses `end_order`. Where another object has the name of the
        `end_order` index, the table runs without that index, and the log
        says so.
        """
        for sql in self._SQL_CREATE:
            await conn.execute(
                sql.format(table_name=self._table_name, capped=_CAPPED)
            )
        _, has_end_order = await self._fetch(
            conn, "has_end_order", table=self._table_name, column=_END_ORDER
        )
        if not has_end_order:
            await conn.execute(
                _SQL_ADD_COLUMN.format(table_name=self._table_name)
            )
        index = f"{self._table_name}_end_order_idx"
        (taken,) = await self._fetch(
            conn, "end_order_index_taken", index=index, table=self._table_name
        )
        if taken:
            logger.warning(
                "SQLite job table %r runs without its index %r, since "
                "another object has that name. Rename that object, then run "
                "this SQL:\n%s",
                self._table_name,
                index,
                " ".join(_SQL_END_ORDER_INDEX.split()).format(
                    table_name=self._table_name
                ),
            )
            return
        await conn.execute(
            _SQL_END_ORDER_INDEX.format(table_name=self._table_name)
        )

    async def _run(
        self,
        conn: Connection,
        key: str,
        now: int,
        **params: Any,  # noqa: ANN401
    ) -> int:
        """Run a write at `now`, and return how many rows it changed."""
        async with _query(
            conn,
            self._sql[key],
            {"now": now, **_ERRORS} | params,
        ) as cursor:
            return cursor.rowcount

    async def _catch_up_ids(
        self, conn: Connection, now: int, ids: Sequence[str]
    ) -> dict[str, tuple[str, str]]:
        """End the jobs of `ids` that are overdue, and apply their caps.

        Return the name and error of each job it ended, by id. With
        `end_order`, one statement ends them. Without it, the jobs end and
        their caps apply one at a time, in submission order, so the cap of
        an older job never forgets a newer one. Each job read as due ends.
        """
        if self._ordered:
            async with _query(
                conn,
                self._sql["catch_up_ids"],
                {"now": now, "ids": json.dumps(ids), **_ERRORS},
            ) as cursor:
                rows = list(await cursor.fetchall())
            await self._trim(conn, now, [row[2:] for row in rows])
            return {row[0]: (row[2], row[1]) for row in rows}
        caught: dict[str, tuple[str, str]] = {}
        async with _query(
            conn, self._sql["due_ids"], {"now": now, "ids": json.dumps(ids)}
        ) as cursor:
            due = sorted(await cursor.fetchall(), key=lambda row: row[0])
        for _, job_id in due:
            _, ended = await self._look_up(conn, now, job_id)
            caught[job_id] = cast("tuple[str, str]", ended)
        return caught

    async def _end(
        self,
        conn: Connection,
        key: str,
        now: int,
        **params: Any,  # noqa: ANN401
    ) -> int:
        """Run a move to an end state, apply the caps, and return the count.

        The move returns the name, success, cap and submission order of each
        job it ended.
        """
        async with _query(
            conn,
            self._sql[key],
            {"now": now, **_ERRORS} | params,
        ) as cursor:
            ended = list(await cursor.fetchall())
        await self._trim(conn, now, ended)
        return len(ended)

    async def _trim(
        self, conn: Connection, now: int, ended: Iterable[Sequence[Any]]
    ) -> None:
        """Forget the oldest ended jobs past the cap of each job that ended.

        Each item of `ended` is a job's name, whether it succeeded, the cap
        of its kind (`None` for no cap), its end order and its submission
        order. Each cap applies in end order, to the jobs that ended up to
        its job. An end order of 0, from a table without `end_order`, keeps
        the jobs with the latest end time instead. The last cap of a name and
        kind then counts every ended job.
        """
        trims = kept_trims(ended)
        last = {(name, succeeded): seq for name, succeeded, _, _, seq in trims}
        for name, succeeded, cap, order, seq in trims:
            counts_all = not order and seq == last[name, succeeded]
            await self._run(
                conn,
                "trim" if order else "trim_by_end_time",
                now,
                name=name,
                succeeded=succeeded,
                cap=cap,
                end_order=order,
                seq=None if counts_all else seq,
            )

    async def _fetch(
        self,
        conn: Connection,
        key: str,
        **params: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """Run a statement, and return its one row."""
        async with _query(conn, self._sql[key], params) as cursor:
            return await cursor.fetchone()

    async def _find(
        self, conn: Connection, now: int, job_id: str
    ) -> _Stored | None:
        """Return the job as it is now, or `None` when it is gone."""
        stored, _ = await self._look_up(conn, now, job_id)
        return stored

    async def _look_up(
        self, conn: Connection, now: int, job_id: str
    ) -> tuple[_Stored | None, tuple[str, str] | None]:
        """Return the job as it is now, and what a catch-up ended now.

        That is the name and error of the job when this call ended it, so
        they stay known when the job is gone at once, with `keep` at zero.
        """
        ended = await self._fetch(
            conn, "catch_up", now=now, id=job_id, **_ERRORS
        )
        caught = None
        if ended is not None:
            caught = (ended[1], ended[0])
            await self._trim(conn, now, [ended[1:]])
        await self._run(conn, "forget", now, id=job_id)
        row = await self._fetch(conn, "find", id=job_id)
        if row is None:
            return None, caught
        return _Stored(_record(row), row[12], row[13], bool(row[14])), caught

    async def _owned(
        self,
        conn: Connection,
        now: int,
        name: str,
        job_id: str,
        owner: str | None,
    ) -> _Stored | None:
        """Return the job when it has this name and `owner` owns it."""
        row = await self._find(conn, now, job_id)
        if row is None or row.record.name != name or row.owner != owner:
            return None
        return row


async def _now(conn: Connection) -> int:
    """Read the SQLite clock, in whole milliseconds since the epoch."""
    async with _query(conn, _SQL_NOW) as cursor:
        [[now]] = await cursor.fetchall()
    return int(now)


@asynccontextmanager
async def _query(
    conn: Connection,
    sql: str,
    params: Mapping[str, Any] | None = None,
) -> AsyncGenerator[Cursor]:
    """Run a statement, and yield its cursor, whose rows are plain tuples.

    The rows are tuples whatever `row_factory` the connection sets.
    """
    async with conn.execute(sql, params) as cursor:
        cursor.row_factory = None
        yield cursor


def _store_error(
    row: _Stored | None, name: str, ended: tuple[str, str] | None
) -> str | None:
    """Return why the store ended a job `failed`, if it did.

    `ended` is the name and error of the job a catch-up ended in this call.
    """
    if ended is not None:
        return ended[1] if ended[0] == name else None
    if row is None or row.record.name != name or row.runner is not None:
        return None
    return row.record.error if row.record.status is JobStatus.FAILED else None


def _ms(duration: timedelta) -> int:
    """Return `duration` in whole milliseconds, rounded up. Zero at the least."""
    return max(round_up(duration, MILLISECOND), 0)


def _time(value: int | None) -> datetime | None:
    """Read a stored count of milliseconds since the epoch as a datetime."""
    return None if value is None else _EPOCH + timedelta(milliseconds=value)


def _record(row: Sequence[Any]) -> JobRecord:
    """Build a `JobRecord` from the `_RECORD` columns that start `row`."""
    return JobRecord(
        id=row[0],
        name=row[1],
        status=JobStatus(row[2]),
        version=row[3],
        done=row[4],
        total=row[5],
        result=row[6],
        error=row[7],
        cancel_requested=bool(row[8]),
        created_at=_EPOCH + timedelta(milliseconds=row[9]),
        started_at=_time(row[10]),
        finished_at=_time(row[11]),
    )


def _duration(stored: int | None) -> timedelta | None:
    """Read a stored count of milliseconds as a duration, `None` for no limit."""
    return None if stored is None else timedelta(milliseconds=stored)
