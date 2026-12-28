"""Postgres Job Adapter.

Every move a job makes is one `READ COMMITTED` transaction, so it is one
atomic step for every replica that connects to the same database, timed by
the Postgres clock.
"""

from __future__ import annotations

import asyncio
import re
from asyncio import sleep
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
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

from asyncpg.exceptions import (
    LockNotAvailableError,
    PostgresError,
    QueryCanceledError,
    UndefinedTableError,
)
from typing_extensions import Doc

from grelmicro._duration import microseconds
from grelmicro._json import json_dumps_str, json_loads
from grelmicro._unset import call_site
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import (
    PostgresProvider,
    _longest_table_name,
    _storable_key,
)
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

if TYPE_CHECKING:
    import builtins
    from collections.abc import AsyncGenerator, Iterable, Mapping, Sequence
    from datetime import datetime
    from types import TracebackType

    from asyncpg import Connection

    from grelmicro.types import BackendScope

logger = getLogger("grelmicro.task")

_JOB_ADVISORY_NAMESPACE = 0x67726C6A_6F627321
"""Advisory-lock namespace for the queue of one job name.

`hashtextextended` is the Postgres 64-bit text hash with a seed. A distinct
seed gives job names their own 64-bit lock id space, isolated from any other
advisory lock in the same database.
"""

_RECORD = (
    "id, name, status, version, done, total, result, error, "
    "cancel_requested, created_at, started_at, finished_at"
)
"""The columns a `JobRecord` is read from, in order."""


def _end(now: str) -> str:
    """Return what every move to an end state writes besides the status.

    `now` is the parameter that holds the transaction's time. `keep_us` is
    NULL for no limit, so `expires_at` is NULL then. A count of microseconds
    times a one-microsecond interval adds elapsed time only, never calendar
    days, so the session time zone plays no part. `ends` writes
    `end_order` when the table has it.
    """
    return f"""
        payload = NULL,
        context = NULL,
        version = version + 1,
        finished_at = {now}::timestamptz,
        due_at = NULL,
        run_by = NULL,
        expires_at = {now}::timestamptz
            + keep_us * INTERVAL '1 microsecond'{{ends}}
    """


_ENDS = """,
        end_order = (SELECT nextval('{table_name}__end_order_seq'))
"""
"""What a move to an end state writes in `end_order`.

The jobs one statement ends share one `end_order`, the next value of the
table's sequence.
"""


_CATCH_UP = (
    """
    UPDATE {table_name} SET
        status = 'failed',
        error = CASE
            WHEN status = 'queued' THEN $3::text
            WHEN run_by <= due_at THEN $5::text
            ELSE $2::text
        END,
        runner = NULL,
    """
    + _end("$1")
    + """
    WHERE {where}
      AND status IN ('queued', 'running')
      AND due_at <= $1::timestamptz
    {returning};
    """
)
"""End the jobs `where` selects that are past their lease, `max_wait` or
`max_run`.

`$1` is the time, `$2`, `$3` and `$5` the errors, `$4` what `where` reads. A
running job's `due_at` is the earlier of its lease end and its `run_by`, so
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

_SQL_ADD_COLUMN = (
    "ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS end_order BIGINT;"
)
"""What widens a job table created before `end_order`.

A nullable column with no default changes no row, so the lock it takes on
the whole table is short.
"""

_SQL_SEQUENCE = (
    "CREATE SEQUENCE IF NOT EXISTS {table_name}__end_order_seq;",
    """
    DO {tag} BEGIN EXECUTE format('ALTER SEQUENCE %s OWNER TO %I',
        {sequence_literal}, (SELECT pg_get_userbyid(relowner)
        FROM pg_class WHERE oid = {table_literal}::regclass)); END {tag};
    """,
    "ALTER SEQUENCE {table_name}__end_order_seq OWNED BY {table_name}.end_order;",
)
"""The sequence `end_order` takes its values from, owned by its column.

The sequence takes the owner of the table first, as `OWNED BY` needs, so a
table a group role owns works for a member of that role. This is the SQL a
warning gives. The migration runs the first and last statements, and moves
the owner only when it differs, with no `DO` block.
"""

_SQL_SEQUENCE_OWNER = """
    SELECT quote_ident(pg_get_userbyid(job.relowner))
    FROM pg_class AS job, pg_class AS sequence
    WHERE job.oid = $1::text::regclass
      AND sequence.oid = $2::text::regclass
      AND sequence.relowner <> job.relowner;
"""
"""The owner of the job table, quoted for SQL, when its sequence has another.

The migration reads it before it moves the sequence to that owner, so it
runs no `DO` block, and a role that may not run plpgsql migrates.
"""

_SQL_SEQUENCE_PAST = """
    SELECT setval({sequence_literal}, max(end_order)) FROM {table_name}
    HAVING max(end_order) >= (SELECT last_value FROM {table_name}__end_order_seq);
"""
"""What moves the sequence past the `end_order` values already stored.

A table can keep its `end_order` values and lose their sequence, for example
in a restore, so the next end still ranks after them. A sequence already
past them stays as it is.
"""

_SQL_SCHEMA = """
    SELECT
        job.oid IS NOT NULL,
        EXISTS (
            SELECT 1 FROM pg_attribute
            WHERE attrelid = job.oid
              AND attname = 'end_order'
              AND NOT attisdropped
        ),
        sequence.oid IS NOT NULL,
        coalesce(
            has_sequence_privilege(sequence.oid, 'USAGE, UPDATE')
            AND (
                SELECT has_column_privilege(job.oid, attnum, 'SELECT')
                    AND has_column_privilege(job.oid, attnum, 'UPDATE')
                FROM pg_attribute
                WHERE attrelid = job.oid
                  AND attname = 'end_order'
                  AND NOT attisdropped
            ),
            false
        ),
        quote_ident(current_user),
        named.oid IS NOT NULL AND sequence.oid IS NULL,
        (
            SELECT quote_ident(n.nspname)
            FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.oid = job.oid
        )
    FROM
        (SELECT to_regclass($1) AS oid) AS job,
        (SELECT to_regclass($2) AS oid) AS named
        LEFT JOIN LATERAL (
            SELECT c.oid FROM pg_class AS c
            WHERE c.oid = named.oid
              AND c.relkind = 'S'
              AND (
                  job.oid IS NULL
                  OR c.relnamespace = (
                      SELECT relnamespace FROM pg_class WHERE oid = job.oid
                  )
              )
              AND NOT EXISTS (
                  SELECT 1 FROM pg_depend AS d
                  WHERE d.classid = 'pg_class'::regclass
                    AND d.objid = c.oid
                    AND d.refclassid = 'pg_class'::regclass
                    AND d.deptype IN ('a', 'i')
                    AND (d.refobjid, d.refobjsubid) IS DISTINCT FROM (
                        job.oid,
                        (
                            SELECT attnum FROM pg_attribute
                            WHERE attrelid = job.oid
                              AND attname = 'end_order'
                              AND NOT attisdropped
                        )
                    )
              )
        ) AS sequence ON true;
"""
"""Whether the job table exists, has `end_order`, has its sequence, and
whether the current role may take values from that sequence and read and
write `end_order`, then that
role's name, quoted for SQL, whether a relation that is not that
sequence takes its name, and the schema of the table, quoted for SQL.

The sequence is a sequence in the schema of the table that no other column
owns. One that another column owns, such as the column of another table,
takes the name as any other relation does.
"""

_INDEXES = (
    "_queue_idx",
    "_due_at_idx",
    "_expires_at_idx",
    "_owner_idx",
    "_kept_idx",
)
"""The suffixes of the index names of a job table."""

_SQL_INDEXES = """
    SELECT bool_and(to_regclass(name) IS NOT NULL)
    FROM unnest($1::text[]) AS name;
"""
"""Whether every index of the job table exists."""

_SQL_MISSING_INDEXES = """
    SELECT name FROM unnest($1::text[]) WITH ORDINALITY AS index (name, n)
    WHERE to_regclass(name) IS NULL
    ORDER BY n;
"""
"""The indexes of the job table that do not exist, in the order given."""

_MIGRATE_LOCK_TIMEOUT = "100ms"
"""How long one try of the migration waits for a table lock.

Every read and write of the table queues behind a lock that waits, so this
also bounds how long one try holds them up.
"""

_MIGRATE_TRIES = 3
"""How many times one round of the migration tries before it gives up."""

_MIGRATE_PAUSE = 0.05
"""Seconds between the first two tries of a round, doubled after each try."""

_MIGRATE_RETRY = 5.0
"""Seconds before a job call runs a round again after the first one gave up.

The wait doubles after each round that gives up, up to `_MIGRATE_RETRY_MAX`,
and each wait is drawn between its half and itself, so replicas spread out.
"""

_MIGRATE_RETRY_MAX = 600.0
"""The longest wait between two rounds of the migration."""

_BUSY = (LockNotAvailableError, QueryCanceledError, TimeoutError)
"""What a migration step raises when the table stays busy too long.

A lock not granted in `_MIGRATE_LOCK_TIMEOUT`, a statement the server
cancels on its `statement_timeout`, or one the provider's `command_timeout`
ends.
"""

_MIGRATE_DOUBLINGS = 7
"""How many times the wait doubles at most, enough to reach the longest."""

_SQL_GRANT = (
    "GRANT SELECT (end_order), UPDATE (end_order) ON {table_name} TO {role};",
    "GRANT USAGE ON SEQUENCE {table_name}__end_order_seq TO {role};",
)
"""What lets a role read and write `end_order`, and take values from its
sequence."""

_SQL_TABLE_SCHEMA = """
    SELECT set_config('search_path', (
        SELECT quote_ident(n.nspname)
        FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE c.oid = {table_literal}::regclass
    ), true);
"""
"""What runs the rest of a transaction in the schema of the job table.

The SQL logged when the schema was never read names the table alone, so the
sequence it creates goes where the table is.
"""


class _Stored(NamedTuple):
    """A stored job, with what a reader never sees."""

    record: JobRecord
    owner: str | None
    runner: str | None
    started_at_submit: bool


_TABLE_NAME_MAX = _longest_table_name(*_INDEXES, "__end_order_seq")
"""The longest table name that keeps every name built from it whole."""


class PostgresJobAdapter(JobBackend):
    """Postgres job storage backend.

    Wraps a `PostgresProvider` and implements the `JobBackend` protocol
    across every replica that connects to the same database. Each job is
    one row of `{table_name}`, keyed by its id.

    Every call runs in one `READ COMMITTED` transaction. A call on one job
    first locks its row, then reads the Postgres clock once, so the guard
    and the write apply as one step, and every time it writes follows the
    move it waited for. Claims, `reap` and `purge` take rows with
    `FOR UPDATE SKIP LOCKED`, so they never wait on another move, and two
    concurrent claims never take the same job. A claim takes only jobs
    submitted before its clock read.
    A `submit` with `max_queued` holds a transaction advisory lock on the
    job name, so the count and the insert apply as one step. Leases,
    `max_wait`, `keep` and the creation and end times follow the Postgres
    clock, to the microsecond.

    Postgres does not expire rows on its own. A read treats a job past its
    retention as gone, and `purge` deletes it.

    A cap on ended jobs skips a job that another call holds at that moment,
    so one job of that kind can stay past the cap until the next one ends.

    The first job call creates the table, so an app that registers no job
    adds nothing to the database.

    Pass an explicit `provider=` to share a pool with other components, or
    rely on the default `env_prefix=` to build one from environment
    variables.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.postgres import PostgresProvider
    from grelmicro.task import Tasks

    tasks = Tasks()
    micro = Grelmicro(
        uses=[PostgresProvider("postgresql://localhost/app"), tasks]
    )
    ```

    Read more in the [Task](../task.md#where-jobs-live) docs.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    _SQL_CREATE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            seq BIGINT GENERATED ALWAYS AS IDENTITY,
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            owner TEXT,
            status TEXT NOT NULL,
            version BIGINT NOT NULL,
            done BIGINT NOT NULL DEFAULT 0,
            total BIGINT,
            result TEXT,
            error TEXT,
            cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
            payload TEXT,
            context TEXT,
            keep_us BIGINT,
            max_run_us BIGINT,
            max_kept_succeeded BIGINT,
            max_kept_failed BIGINT,
            runner TEXT,
            started_at_submit BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            due_at TIMESTAMPTZ,
            run_by TIMESTAMPTZ,
            expires_at TIMESTAMPTZ,
            end_order BIGINT
        );
    """
    """The table, but its indexes and the sequence of `end_order`.

    `seq` keeps submission order. `due_at` is the earlier of the lease end
    and the `run_by` of a running job, and the `max_wait` end of a queued
    one. `run_by` is when a running job passes its `max_run`. `expires_at`
    is when an ended job stops being kept, and `end_order` orders the ends.
    The owner index serves `list`, and the kept index the caps on ended
    jobs. A cap reads the few ended jobs of one name and kind from the kept
    index and sorts them by end order, so `end_order` needs no index.
    """

    _SQL_CREATE_INDEXES: ClassVar[dict[str, str]] = {
        "_queue_idx": """
            CREATE INDEX IF NOT EXISTS {index}_queue_idx
                ON {table_name} (name, seq) WHERE status = 'queued';
        """,
        "_due_at_idx": """
            CREATE INDEX IF NOT EXISTS {index}_due_at_idx
                ON {table_name} (due_at) WHERE due_at IS NOT NULL;
        """,
        "_expires_at_idx": """
            CREATE INDEX IF NOT EXISTS {index}_expires_at_idx
                ON {table_name} (expires_at) WHERE expires_at IS NOT NULL;
        """,
        "_owner_idx": """
            CREATE INDEX IF NOT EXISTS {index}_owner_idx
                ON {table_name} (name, owner, seq) WHERE owner IS NOT NULL;
        """,
        "_kept_idx": """
            CREATE INDEX IF NOT EXISTS {index}_kept_idx
                ON {table_name} (name, (status = 'succeeded'), finished_at, seq)
                WHERE finished_at IS NOT NULL AND {capped};
        """,
    }
    """Each index of the table, by the suffix of its name.

    `{index}` is the table name, and `{table_name}` that name in its schema.
    """

    _SQL: ClassVar[dict[str, str]] = {
        "lock": """
            SELECT 1 FROM {table_name}
            WHERE id = ANY($1::text[])
            ORDER BY id
            FOR UPDATE;
        """,
        "lock_name": (
            "SELECT pg_advisory_xact_lock("
            f"hashtextextended($1::text, {_JOB_ADVISORY_NAMESPACE}));"
        ),
        "now": "SELECT clock_timestamp();",
        "catch_up": _CATCH_UP.replace("{where}", "id = $4::text").replace(
            "{returning}", f"RETURNING error, {_ENDED}"
        ),
        "catch_up_ids": _CATCH_UP.replace(
            "{where}", "id = ANY($4::text[])"
        ).replace("{returning}", f"RETURNING id, error, {_ENDED}"),
        "catch_up_queue": _CATCH_UP.replace(
            "{returning}", f"RETURNING {_ENDED}"
        )
        .replace(
            "{where}",
            """id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE name = $4::text
                  AND status = 'queued'
                  AND due_at <= $1::timestamptz
                ORDER BY seq
                LIMIT {catch_up}
                FOR UPDATE SKIP LOCKED
            ))""",
        )
        .replace("{catch_up}", str(CLAIM_CATCH_UP)),
        "lock_owner": """
            SELECT 1 FROM {table_name}
            WHERE name = $1::text
              AND owner = $2::text
              AND seq >= $3::bigint
              AND seq < $4::bigint
              AND status IN ('queued', 'running')
              AND due_at <= $5::timestamptz
            ORDER BY id
            FOR UPDATE;
        """,
        "catch_up_owner": _CATCH_UP.replace(
            "{returning}", f"RETURNING {_ENDED}"
        ).replace(
            "{where}",
            """id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE name = $4::text
                  AND owner = $6::text
                  AND seq >= $7::bigint
                  AND seq < $8::bigint
                  AND status IN ('queued', 'running')
                  AND due_at <= $1::timestamptz
                FOR UPDATE SKIP LOCKED
            ))""",
        ),
        "overdue_owner": """
            SELECT EXISTS (
                SELECT 1 FROM {table_name}
                WHERE name = $1::text
                  AND owner = $2::text
                  AND seq >= $3::bigint
                  AND seq < $4::bigint
                  AND status IN ('queued', 'running')
                  AND due_at <= $5::timestamptz
            );
        """,
        "scan": """
            SELECT count(*), min(seq), max(seq) FROM (
                SELECT seq FROM {table_name}
                WHERE name = $1::text AND owner = $2::text AND seq < $3::bigint
                ORDER BY seq DESC
                LIMIT $4::bigint
            ) AS scanned;
        """,
        "list": """
            SELECT seq, {record}, {overdue} FROM {table_name}
            WHERE name = $1::text
              AND owner = $2::text
              AND seq < $3::bigint
              AND seq >= $7::bigint
              AND (expires_at IS NULL OR expires_at > $4::timestamptz)
              AND ($5::text IS NULL OR status = $5::text OR {overdue})
            ORDER BY seq DESC
            LIMIT $6::bigint;
        """.replace(
            "{overdue}",
            "(status IN ('queued', 'running') AND due_at <= clock_timestamp())",
        ),
        "reap": _CATCH_UP.replace("{returning}", f"RETURNING {_ENDED}").replace(
            "{where}",
            """id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE status IN ('queued', 'running')
                  AND due_at <= $1::timestamptz
                LIMIT $4::bigint
                FOR UPDATE SKIP LOCKED
            ))""",
        ),
        "trim": """
            DELETE FROM {table_name} WHERE id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE id = ANY(ARRAY(
                    SELECT id FROM {table_name}
                    WHERE name = $1::text
                      AND (status = 'succeeded') = $2::boolean
                      AND finished_at IS NOT NULL
                      AND {capped}
                      AND (expires_at IS NULL OR expires_at > $3::timestamptz)
                      AND (
                          end_order IS NULL
                          OR (end_order, seq) <= ($5::bigint, $6::bigint)
                      )
                    ORDER BY end_order DESC NULLS LAST, finished_at DESC,
                        seq DESC
                    OFFSET $4::bigint
                ))
                FOR UPDATE SKIP LOCKED
            ));
        """,
        "number": """
            WITH next AS (
                SELECT nextval('{table_name}__end_order_seq') AS end_order
            ), numbered AS (
                UPDATE {table_name}
                SET end_order = (SELECT end_order FROM next)
                WHERE name = $1::text
                  AND (status = 'succeeded') = $2::boolean
                  AND finished_at IS NOT NULL
                  AND {capped}
                  AND end_order = $3::bigint
            )
            SELECT end_order FROM next;
        """,
        "trim_by_end_time": """
            DELETE FROM {table_name} WHERE id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE id = ANY(ARRAY(
                    SELECT id FROM {table_name}
                    WHERE name = $1::text
                      AND (status = 'succeeded') = $2::boolean
                      AND finished_at IS NOT NULL
                      AND {capped}
                      AND (expires_at IS NULL OR expires_at > $3::timestamptz)
                      AND (
                          $5::bigint IS NULL
                          OR (finished_at, seq)
                              <= ($3::timestamptz, $5::bigint)
                      )
                    ORDER BY finished_at DESC, seq DESC
                    OFFSET $4::bigint
                ))
                FOR UPDATE SKIP LOCKED
            ));
        """,
        "forget": """
            DELETE FROM {table_name}
            WHERE id = $1::text AND expires_at <= $2::timestamptz;
        """,
        "purge": """
            DELETE FROM {table_name} WHERE id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE expires_at <= $1::timestamptz
                LIMIT $2::bigint
                FOR UPDATE SKIP LOCKED
            ));
        """,
        "find": """
            SELECT {record}, owner, runner, started_at_submit
            FROM {table_name} WHERE id = $1::text;
        """,
        "count_queued": """
            SELECT count(*) FROM {table_name}
            WHERE name = $1::text
              AND status = 'queued'
              AND (due_at IS NULL OR due_at > $2::timestamptz);
        """,
        "insert": """
            INSERT INTO {table_name} (
                id, name, owner, status, version, payload, context, keep_us,
                max_run_us, max_kept_succeeded, max_kept_failed, runner,
                started_at_submit, created_at, started_at, due_at, run_by
            )
            VALUES (
                $1::text, $2::text, $3::text, $4::text, 1, $5::text,
                $6::text, $7::bigint, $13::bigint, $15::bigint, $16::bigint,
                $8::text, $9::boolean, $10::timestamptz, $11::timestamptz,
                $12::timestamptz, $14::timestamptz
            )
            ON CONFLICT (id) DO NOTHING
            RETURNING {record};
        """,
        "claim": """
            UPDATE {table_name} SET
                status = 'running',
                runner = $3::text,
                started_at = $1::timestamptz,
                run_by = $1::timestamptz
                    + max_run_us * INTERVAL '1 microsecond',
                due_at = LEAST(
                    $4::timestamptz,
                    $1::timestamptz + max_run_us * INTERVAL '1 microsecond'
                ),
                version = version + 1
            WHERE status = 'queued' AND id = ANY(ARRAY(
                SELECT id FROM {table_name}
                WHERE name = $2::text
                  AND status = 'queued'
                  AND created_at <= $1::timestamptz
                  AND (due_at IS NULL OR due_at > $1::timestamptz)
                ORDER BY seq
                LIMIT $5::bigint
                FOR UPDATE SKIP LOCKED
            ))
            RETURNING seq, {record}, payload, context, max_run_us;
        """,
        "beat": """
            UPDATE {table_name} SET
                due_at = LEAST($2::timestamptz, run_by),
                done = $3::bigint,
                total = $4::bigint,
                version = version + $5::bigint
            WHERE id = $1::text;
        """,
        "settle": (
            """
            UPDATE {table_name} SET
                status = $2::text,
                error = $3::text,
                result = $4::text,
                done = $5::bigint,
                total = $6::bigint,
            """
            + _end("$7")
            + """
            WHERE id = $1::text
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
                cancel_requested = TRUE,
            """
            + _end("$2")
            + """
            WHERE id = $1::text
            RETURNING {record}, """
            + _ENDED
            + """;
            """
        ),
        "cancel_running": """
            UPDATE {table_name} SET
                cancel_requested = TRUE,
                version = version + 1
            WHERE id = $1::text
            RETURNING {record};
        """,
    }
    """Every statement, formatted with the table name.

    A table without `end_order` or its sequence takes them with no
    `end_order`, and its caps use `trim_by_end_time`.
    """

    def __init__(
        self,
        *,
        provider: Annotated[
            PostgresProvider | None,
            Doc(
                """
                A pre-built `PostgresProvider`. When set, the adapter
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
                Table that stores the jobs. Auto-created by the first
                job call (set `auto_migrate=False` to opt out).
                """,
            ),
        ] = "grelmicro_jobs",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                and its indexes before its first job call, so an app with
                no job adds no table. Set to False when the schema is
                managed by your own migration tool.
                """,
            ),
        ] = True,
    ) -> None:
        """Initialize the job backend."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)
        if len(table_name) > _TABLE_NAME_MAX:
            msg = (
                f"Table name '{table_name}' is longer than {_TABLE_NAME_MAX} "
                "characters, so Postgres would cut its index names"
            )
            raise SettingsValidationError(msg)

        if provider is None:
            self._provider = PostgresProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._table_name = table_name
        self._migrated = not auto_migrate
        self._site = call_site()
        self._ordered: bool | None = None
        self._sql = self._statements(ordered=False)
        self._migrate_after = 0.0
        self._schema_name: str | None = None
        self._table_seen: bool | None = None
        self._read_failed = False
        self._role: str | None = None
        self._migrate_rounds = 0
        self._schema_lock = asyncio.Lock()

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
                end_order="end_order" if ordered else "0",
            )
            for key, template in self._SQL.items()
        }

    @property
    def provider(self) -> PostgresProvider:
        """The bound `PostgresProvider`."""
        return self._provider

    def _rebind_provider(self, provider: PostgresProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the provider when owned, and read a schema the app manages.

        With `auto_migrate=False` and the provider open, the read runs now,
        so a warning comes at startup. A store entered before its provider
        reads the schema at its first job call instead.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        if (
            self._ordered is None
            and self._migrated
            and self._provider._is_open()  # noqa: SLF001
        ):
            try:
                async with (
                    self._provider.client.acquire() as conn,
                    self._schema_lock,
                ):
                    if self._ordered is None:
                        await self._check_schema(conn)
            except BaseException as error:
                if self._owns_provider:
                    await self._provider.__aexit__(
                        type(error), error, error.__traceback__
                    )
                raise
        return self

    async def _check_schema(self, conn: Connection) -> None:
        """Read a schema the app manages, at open or before the first job call.

        A job table without the `end_order` column, its sequence or the use
        of that sequence warns with `Grelmicro047Warning`, at the line that
        built the adapter, and the adapter runs without the column. A
        missing table leaves the read to the next job call, and warns
        nothing. A read that fails, whatever the error, is logged, and the
        adapter keeps the old order until a job call reads the schema again,
        after the wait a migration that gave up takes.
        """
        try:
            schema = await self._fetch_schema(conn)
        except Exception as error:  # noqa: BLE001
            self._use(ordered=False)
            self._read_failed = True
            logger.warning(
                "Postgres job table %r: its schema could not be read: %s: %s. "
                "A job call after %.0f seconds reads it again. Until then "
                "the caps keep the jobs with the latest end time. This SQL "
                "adds what the caps need:\n%s",
                self._table_name,
                type(error).__name__,
                error,
                self._next_round(),
                self._repair_sql(),
            )
            return
        self._read_failed = False
        if schema[0]:
            self._adopt("PostgresJobAdapter(auto_migrate=False)", schema)
        else:
            self._ordered = None

    def _adopt(self, adapter: str, schema: Sequence[Any]) -> None:
        """Take the order the table of `schema` allows, and warn when it is old.

        `adapter` is the call the warning names. The warning gives the SQL
        that adds what the table lacks.
        """
        _, has_column, has_sequence, may_use, role, taken, _ = schema
        self._use(ordered=bool(has_column and has_sequence and may_use))
        if self._ordered:
            return
        if taken:
            self._warn_name_taken(adapter)
            return
        table = self._table_name
        sequence = f"sequence '{table}__end_order_seq'"
        if not has_column:
            missing = "column 'end_order'"
        elif not has_sequence:
            missing = sequence
        else:
            missing = (
                f"USAGE on {sequence} or no SELECT and UPDATE on column "
                f"'end_order' for role '{role}'"
            )
        self._warn_end_order(
            adapter,
            missing,
            (_SQL_ADD_COLUMN, *_SQL_SEQUENCE, _SQL_SEQUENCE_PAST, *_SQL_GRANT),
            role,
        )

    def _warn_end_order(
        self, adapter: str, missing: str, statements: Sequence[str], role: str
    ) -> None:
        """Warn that the job table misses `missing`, with the SQL to add it."""
        from grelmicro._deprecation import job_end_order  # noqa: PLC0415

        job_end_order(
            adapter=adapter,
            table=self._table_name,
            missing=missing,
            sql=self._render(statements, role),
        ).warn_at(self._site)

    def _render(self, statements: Sequence[str], role: str) -> str:
        """Return `statements` as SQL to run by hand, one per line.

        Each template is put on one line before the names go in, so a name
        keeps its spaces. Several statements run as one transaction.
        """
        names = self._names()
        return "\n".join(
            (
                *(("BEGIN;",) if len(statements) > 1 else ()),
                *(
                    " ".join(sql.split()).format(**names, role=role)
                    for sql in statements
                ),
                *(("COMMIT;",) if len(statements) > 1 else ()),
            )
        )

    async def _fetch_schema(self, conn: Connection) -> tuple[Any, ...]:
        """Return the row of `_SQL_SCHEMA` for this table.

        It keeps the schema of the table, for the SQL that changes it.
        """
        table = self._table_name
        schema = tuple(
            await conn.fetchrow(_SQL_SCHEMA, table, f"{table}__end_order_seq")
        )
        self._schema_name = schema[6]
        self._table_seen = bool(schema[0])
        self._role = schema[4]
        return schema

    def _names(self) -> dict[str, str]:
        """Return the names the migration SQL takes, for `str.format`.

        `table_name` is the table in its schema, `index` the table name
        alone, and the `*_literal` names are SQL string literals. `tag` is
        a dollar quote that neither name holds.
        """
        table = self._qualified
        tag, count = "$m$", 0
        while tag in table:
            count += 1
            tag = f"$m{count}$"
        return {
            "table_name": table,
            "index": self._table_name,
            "capped": _CAPPED,
            "table_literal": _literal(table),
            "sequence_literal": _literal(f"{table}__end_order_seq"),
            "tag": tag,
        }

    @property
    def _qualified(self) -> str:
        """The table name in its schema, once a read found the table."""
        if self._schema_name is None:
            return self._table_name
        return f"{self._schema_name}.{self._table_name}"

    def _use(self, *, ordered: bool) -> None:
        """Take the statements with `end_order`, or those without it.

        Only the statements that differ are replaced, in place.
        """
        self._ordered = ordered
        self._sql.update(
            (key, sql)
            for key, sql in self._statements(ordered=ordered).items()
            if "{ends}" in self._SQL[key] or "{end_order}" in self._SQL[key]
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
        owner = _storable_owner(owner)
        async with self._transaction(
            ids=[job_id], name=None if max_queued is None else name
        ) as (conn, began):
            now = began
            while True:
                ended: builtins.list[tuple[Any, ...]] = []
                stored = await self._find(conn, now, job_id, ended)
                if stored is not None and ended:
                    # The job ended just now, and its cap may forget it.
                    await self._trim(conn, now, ended)
                    ended = []
                    stored = await self._find(conn, now, job_id, ended)
                if stored is not None:
                    return _retried(stored, name, owner, start_as)
                ended += await self._end(conn, "catch_up_queue", now, name)
                await self._trim(conn, now, ended)
                queued = await conn.fetchval(
                    self._sql["count_queued"], name, now
                )
                runner = None if queued else start_as
                if (
                    runner is None
                    and max_queued is not None
                    and queued >= max_queued
                ):
                    return Submitted(None, started=False)
                run_by = None
                if runner is None:
                    due_at = None if max_wait is None else now + _span(max_wait)
                else:
                    due_at = now + _span(lease)
                    if max_run is not None:
                        run_by = now + _span(max_run)
                        due_at = min(due_at, run_by)
                row = await conn.fetchrow(
                    self._sql["insert"],
                    job_id,
                    name,
                    owner,
                    (
                        JobStatus.QUEUED
                        if runner is None
                        else JobStatus.RUNNING
                    ).value,
                    payload,
                    json_dumps_str(dict(context)),
                    None if keep is None else _us(keep),
                    runner,
                    runner is not None,
                    now,
                    None if runner is None else now,
                    due_at,
                    None if max_run is None else _us(max_run),
                    run_by,
                    max_kept_succeeded,
                    max_kept_failed,
                )
                if row is not None:
                    return Submitted(_record(row), started=runner is not None)
                await conn.execute(self._sql["lock"], [job_id])
                now = await conn.fetchval(self._sql["now"])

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
        ended: builtins.list[tuple[Any, ...]] = []
        async with self._transaction() as (conn, now):
            for name in names:
                ended += await self._end(conn, "catch_up_queue", now, name)
                rows = await conn.fetch(
                    self._sql["claim"],
                    now,
                    name,
                    runner,
                    now + _span(lease),
                    slots[name],
                )
                claimed += [
                    Claimed(
                        _record(tuple(row)[1:]),
                        payload=row[13],
                        context=cast("dict[str, str]", json_loads(row[14])),
                        max_run=_duration(row[15]),
                    )
                    for row in sorted(rows, key=lambda r: r[0])
                ]
            await self._trim(conn, now, ended)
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
        ids = [b.job_id for b in beats]
        async with self._transaction(ids=ids) as (conn, now):
            rows = await conn.fetch(
                self._sql["catch_up_ids"],
                now,
                JOB_LOST,
                JOB_NOT_STARTED,
                ids,
                JOB_TIMED_OUT,
            )
            ended = [tuple(row)[2:] for row in rows]
            caught_by_id = {row[0]: (row[2], row[1]) for row in rows}
            for beat in beats:
                row, caught = await self._look_up(conn, now, beat.job_id, ended)
                caught = caught or caught_by_id.get(beat.job_id)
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
                            error=_store_error(row, beat.name, caught),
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
                await conn.execute(
                    self._sql["beat"],
                    beat.job_id,
                    now + _span(lease),
                    done,
                    total,
                    int(changed),
                )
                replies.append(
                    BeatReply(
                        beat.name,
                        beat.job_id,
                        held=True,
                        cancel_requested=row.record.cancel_requested,
                    )
                )
            await self._trim(conn, now, ended)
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
        if error is not None:
            # Postgres text cannot hold a NUL, so it reads as U+FFFD.
            error = error.replace("\x00", "\ufffd")
        async with self._transaction(ids=[job_id]) as (conn, now):
            ended: builtins.list[tuple[Any, ...]] = []
            row, caught = await self._look_up(conn, now, job_id, ended)
            await self._trim(conn, now, ended)
            if row is None or row.record.name != name or row.runner != runner:
                return Settled(
                    settled=False, error=_store_error(row, name, caught)
                )
            if row.record.status is not JobStatus.RUNNING:
                return Settled(settled=row.record.status is status, error=None)
            done, total = (
                (row.record.done, row.record.total)
                if progress is None
                else (progress.done, progress.total)
            )
            settled = await conn.fetchrow(
                self._sql["settle"],
                job_id,
                status.value,
                error,
                result,
                done,
                total,
                now,
            )
            await self._trim(conn, now, [tuple(settled)])
        return Settled(settled=True, error=None)

    async def get(
        self, *, name: str, job_id: str, owner: str | None
    ) -> JobRecord | None:
        """Return the job when `owner` owns it, else `None`."""
        job_id, owner = _storable_key(job_id), _storable_owner(owner)
        async with self._transaction(ids=[job_id]) as (conn, now):
            ended: builtins.list[tuple[Any, ...]] = []
            row = await self._owned(conn, now, name, job_id, owner, ended)
            await self._trim(conn, now, ended)
            if row is not None and ended:
                row = await self._owned(conn, now, name, job_id, owner, [])
        return None if row is None else row.record

    async def cancel(
        self, *, name: str, job_id: str, owner: str | None
    ) -> JobRecord | None:
        """Ask the job to stop when `owner` owns it, and return it."""
        job_id, owner = _storable_key(job_id), _storable_owner(owner)
        async with self._transaction(ids=[job_id]) as (conn, now):
            ended: builtins.list[tuple[Any, ...]] = []
            row = await self._owned(conn, now, name, job_id, owner, ended)
            await self._trim(conn, now, ended)
            if row is not None and ended:
                row = await self._owned(conn, now, name, job_id, owner, [])
            if row is None:
                return None
            record = row.record
            if record.status is JobStatus.QUEUED:
                cancelled = await conn.fetchrow(
                    self._sql["cancel_queued"], job_id, now
                )
                await self._trim(conn, now, [tuple(cancelled)[-5:]])
                return _record(cancelled)
            if (
                record.status is JobStatus.RUNNING
                and not record.cancel_requested
            ):
                flagged = await conn.fetchrow(
                    self._sql["cancel_running"], job_id
                )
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
        `max_wait` or `max_run` end first. When another move holds one of
        them, or leaves one past a deadline after that, the list commits
        what it ended and starts over in a new transaction, so it holds no
        lock while it waits for that move. The sweep ends the owner's other
        overdue jobs.
        """
        owner = _storable_key(owner)
        below = FIRST if after is None else read_cursor(after)
        bound = scan_limit(limit)
        page: tuple[str, str, int, int] | None = None
        rows: builtins.list[Any] | None = None
        while rows is None:
            async with self._transaction() as (conn, began):
                if page is None:
                    scanned, floor, top = await conn.fetchrow(
                        self._sql["scan"], name, owner, below, bound
                    )
                    if not scanned:
                        return Listed([], None)
                    page = (name, owner, floor, top + 1)
                    stopped = floor if scanned == bound else None
                rows = await self._list_round(
                    conn,
                    began,
                    page,
                    None if status is None else status.value,
                    limit + 1,
                )
        return page_of(
            [(row[0], _record(tuple(row)[1:])) for row in rows],
            limit,
            stopped,
        )

    async def reap(self, *, limit: int) -> int:
        """End jobs past a lease, `max_wait` or `max_run`, of any name."""
        async with self._transaction() as (conn, now):
            ended = await self._end(conn, "reap", now, limit)
            await self._trim(conn, now, ended)
        return len(ended)

    async def purge(self, *, limit: int) -> int:
        """Forget ended jobs past their retention, whatever their name.

        Postgres does not expire rows on its own, so this deletes up to
        `limit` of them and returns how many it deleted.
        """
        async with self._transaction() as (conn, now):
            return _rows_affected(
                await conn.execute(self._sql["purge"], now, limit)
            )

    @asynccontextmanager
    async def _transaction(
        self, *, ids: Sequence[str] = (), name: str | None = None
    ) -> AsyncGenerator[tuple[Connection, datetime]]:
        """Run a body in one transaction, at the Postgres time.

        The transaction first takes the row lock of each job of `ids` in id
        order, then the advisory lock of `name`, when set, and only then
        reads the clock. A cap applied at the end of a call takes the
        advisory lock of a name after the row locks too. A move that waited
        for another one therefore never writes a time before it.
        `READ COMMITTED` gives each statement a fresh snapshot, so a read
        after a lock sees what the holder wrote.

        Before its first transaction the adapter creates the table and its
        indexes, unless `auto_migrate` is off. With it off, a transaction
        reads whether the table has `end_order` until the table exists.
        The migration runs on a connection of its own, so a connection the
        server closes during it runs no job. A call that finds no table
        before the migration ran makes it due at once, so the next call
        creates the table.
        """
        if not (
            self._migrated
            and self._ordered is not None
            and not self._read_failed
        ):
            now = monotonic()
            if self._due(now):
                await self._prepare_apart(now)
        try:
            async with (
                self._provider.client.acquire() as conn,
                conn.transaction(isolation="read_committed"),
            ):
                if ids:
                    await conn.execute(self._sql["lock"], list(ids))
                if name is not None:
                    await conn.execute(self._sql["lock_name"], name)
                yield conn, await conn.fetchval(self._sql["now"])
        except UndefinedTableError:
            if not self._migrated:
                self._migrate_after = 0.0
            raise

    async def _prepare_apart(self, now: float) -> None:
        """Run `_prepare` on a connection of its own, then release it.

        A release that fails, for example a reset that times out, does not
        reach the job call. The connection is terminated, so the pool opens
        a fresh one.
        """
        prepared = False
        conn: Connection | None = None
        try:
            async with self._provider.client.acquire() as conn:
                await self._prepare(conn, now)
                prepared = True
        except Exception as error:
            if not prepared:
                raise
            logger.warning(
                "Postgres job table %r: the migration connection was not "
                "released: %s: %s. It is closed.",
                self._table_name,
                type(error).__name__,
                error,
            )
            with suppress(Exception):
                cast("Connection", conn).terminate()

    def _due(self, now: float) -> bool:
        """Return whether a migration or a read of the schema may be due.

        Once the store knows which statements to run, a call never waits
        for a migration that runs or that is not due yet. It runs with the
        statements it has.
        """
        if (
            self._migrated
            and self._ordered is not None
            and not self._read_failed
        ):
            return False
        return self._ordered is None or not (
            self._schema_lock.locked()
            or (
                (not self._migrated or self._read_failed)
                and now < self._migrate_after
            )
        )

    async def _prepare(self, conn: Connection, now: float) -> None:
        """Migrate the table, or read a schema the app manages, when due.

        Every caller holds a connection before it takes the schema lock, so
        two of them never wait on each other.
        """
        if not self._due(now):
            return
        async with self._schema_lock:
            if not self._migrated:
                if now >= self._migrate_after:
                    await self._migrate(conn)
            elif self._ordered is None or (
                self._read_failed and now >= self._migrate_after
            ):
                await self._check_schema(conn)

    async def _migrate(self, conn: Connection) -> None:
        """Create the table and indexes, guarded so replicas do not race.

        A table that has every index, the `end_order` column and its
        sequence takes no DDL, which only its owner may run. Otherwise the
        migration runs the DDL, where each statement skips what exists.

        A table created before `end_order` takes the nullable column and its
        sequence, which rewrite no row, so the lock on the table stays
        short. The caps read the index the table already has.

        A role that may not take values from a sequence it did not create
        warns with `Grelmicro047Warning`, and the adapter keeps the old
        order.

        Each try takes the advisory lock first, with no time limit, so
        replicas that start together wait for each other. On a table that
        exists, every table lock after it waits at most
        `_MIGRATE_LOCK_TIMEOUT`. Reads and writes of the table queue behind
        a lock that waits, so each try holds them up at most that long. The
        column commits first. Each missing index is then built in a step of
        its own, under a lock that holds up writes until the build ends.
        Creating a new table holds up nothing, so it waits as long as it
        takes.

        A round makes `_MIGRATE_TRIES` tries, with a short pause between
        them. When none is granted its lock, the round is logged, and a job
        call runs the next one after a wait that doubles after each round,
        from `_MIGRATE_RETRY` to `_MIGRATE_RETRY_MAX`. Until then the
        adapter writes `end_order` when another replica added the column and
        its sequence, and keeps the old order otherwise.

        A server `statement_timeout` or the provider's `command_timeout`
        counts as a lock not granted in time, for every statement of the
        migration, the reads of the schema included.

        On a table that exists, no error of the migration, of its fallback
        or of what it logs reaches the job call. The worst case is the old
        order, with a log that holds the SQL to run. With no table, the
        error is raised, since no job call can run.
        """
        try:
            await self._migrate_round(conn)
        except Warning:
            raise
        except Exception as error:
            if self._table_seen is False:
                raise
            self._survive(error)

    async def _migrate_round(self, conn: Connection) -> None:
        """Run one round of the migration: a few tries, then a fallback.

        A busy table takes another try, and gives up after the last one.
        Another error falls back to the order the table allows.
        """
        busy: BaseException | None = None
        for attempt in range(_MIGRATE_TRIES):
            try:
                await self._migrate_try(conn)
            except _BUSY as error:
                if self._migrated:
                    return
                busy = error
                if attempt + 1 < _MIGRATE_TRIES:
                    await sleep(_MIGRATE_PAUSE * 2**attempt)
            except PostgresError as error:
                await self._fall_back(conn, error)
                return
            else:
                return
        await self._give_up(conn, cast("BaseException", busy))

    async def _migrate_try(self, conn: Connection) -> None:
        """Make one try of the migration, from the first read of the schema.

        A table that has everything takes no DDL.
        """
        (
            exists,
            has_column,
            has_sequence,
            may_use,
            role,
            taken,
            _,
        ) = await self._fetch_schema(conn)
        if (
            exists
            and has_column
            and (has_sequence or taken)
            and await conn.fetchval(
                _SQL_INDEXES,
                [f"{self._qualified}{suffix}" for suffix in _INDEXES],
            )
        ):
            self._migrated = True
            self._settle_order(may_use=may_use, role=role, taken=taken)
            return
        may_use, role, taken = await self._migrate_once(conn)
        self._migrated = True
        self._settle_order(may_use=may_use, role=role, taken=taken)

    async def _fall_back(self, conn: Connection, error: PostgresError) -> None:
        """Keep running a table a migration failed on, as 0.45 did.

        The error is logged, and the adapter takes the order the table
        allows, with the same warning as `auto_migrate=False`. The SQL of
        each index the table lacks is logged too. It tries no
        migration again until it restarts. With no table, the error is
        raised, since no job call can run.
        """
        try:
            schema = await self._fetch_schema(conn)
        except _BUSY as busy:
            await self._give_up(conn, busy)
            return
        if not schema[0]:
            raise error
        logger.warning(
            "Postgres job table %r was not migrated: %s: %s",
            self._table_name,
            type(error).__name__,
            error,
        )
        self._migrated = True
        self._adopt("PostgresJobAdapter()", schema)
        await self._log_missing_indexes(conn)

    async def _log_missing_indexes(self, conn: Connection) -> None:
        """Log the name and SQL of each index the table lacks, if any."""
        try:
            missing = await self._missing_indexes(conn)
        except _BUSY:
            return
        if missing:
            logger.warning(
                "Postgres job table %r lacks indexes. Run this SQL:\n%s",
                self._table_name,
                "\n".join(missing),
            )

    def _settle_order(self, *, may_use: bool, role: str, taken: bool) -> None:
        """Take the order a migrated table allows, and warn when it is old.

        A relation that is not the sequence of `end_order` and takes its
        name, or a role that may not use that sequence, keeps the old order.
        """
        self._use(ordered=bool(may_use))
        if taken:
            self._warn_name_taken("PostgresJobAdapter()")
        elif not may_use:
            self._warn_grant(role)

    def _warn_name_taken(self, adapter: str) -> None:
        """Warn that a relation that is not the sequence takes its name."""
        from grelmicro._deprecation import (  # noqa: PLC0415
            job_end_order_name_taken,
        )

        job_end_order_name_taken(
            adapter=adapter,
            table=self._table_name,
            sequence=f"{self._table_name}__end_order_seq",
        ).warn_at(self._site)

    def _warn_grant(self, role: str) -> None:
        """Warn that `role` may not use `end_order` or its sequence."""
        self._warn_end_order(
            "PostgresJobAdapter()",
            f"USAGE on sequence '{self._table_name}__end_order_seq' or no "
            f"SELECT and UPDATE on column 'end_order' for role '{role}'",
            _SQL_GRANT,
            role,
        )

    async def _migrate_once(self, conn: Connection) -> tuple[bool, str, bool]:
        """Run one try of the migration, one committed step after another.

        Return whether the role may use the sequence of `end_order`, its
        name, and whether a relation that is not that sequence takes its
        name. Raise `LockNotAvailableError` when a table lock is not granted
        in `_MIGRATE_LOCK_TIMEOUT`, on a table that exists once the
        migration holds its lock, `QueryCanceledError` when the server's
        `statement_timeout` ends a statement, and `TimeoutError` when the
        provider's `command_timeout` does. Every statement names the
        table in its schema, so the column, the sequence and the indexes
        go where the table is. A step that gives up never undoes one
        that finished.

        The first step creates a new table with its indexes, or adds the
        column and its sequence to a table that exists. Each index that
        table lacks then takes a step of its own.
        """
        async with conn.transaction():
            exists, has_column, has_sequence, _, _, taken, _ = await self._hold(
                conn
            )
            names = self._names()
            await conn.execute(self._SQL_CREATE.format(**names))
            if not (has_column or not exists):
                await conn.execute(_SQL_ADD_COLUMN.format(**names))
            if not taken:
                await self._own_sequence(conn, names)
            for sql in (
                *(
                    (_SQL_SEQUENCE_PAST,)
                    if has_column and not has_sequence and not taken
                    else ()
                ),
                *(() if exists else self._SQL_CREATE_INDEXES.values()),
            ):
                await conn.execute(sql.format(**names))
            _, _, _, may_use, role, taken, _ = await self._fetch_schema(conn)
        for sql in await self._missing_indexes(conn):
            async with conn.transaction():
                await self._hold(conn)
                await conn.execute(sql)
        return bool(may_use), role, bool(taken)

    async def _own_sequence(
        self, conn: Connection, names: dict[str, str]
    ) -> None:
        """Create the sequence of `end_order`, owned by its column.

        The sequence takes the owner of the table first, only when it has
        another, as `OWNED BY` needs. A sequence this role creates beside
        a table it owns needs no change.
        """
        create, _, owned_by = _SQL_SEQUENCE
        await conn.execute(create.format(**names))
        table = names["table_name"]
        rows = await conn.fetch(
            _SQL_SEQUENCE_OWNER, table, f"{table}__end_order_seq"
        )
        if rows:
            await conn.execute(
                f"ALTER SEQUENCE {table}__end_order_seq OWNER TO {rows[0][0]};"
            )
        await conn.execute(owned_by.format(**names))

    async def _hold(self, conn: Connection) -> tuple[Any, ...]:
        """Take the migration lock in this transaction, and read the schema.

        The advisory lock waits with no limit, whatever `lock_timeout` the
        server sets. On a table that exists, every table lock after it waits
        at most `_MIGRATE_LOCK_TIMEOUT`.
        """
        await conn.execute("SET LOCAL lock_timeout = 0;")
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", self._table_name
        )
        schema = await self._fetch_schema(conn)
        if schema[0]:
            await conn.execute(
                f"SET LOCAL lock_timeout = '{_MIGRATE_LOCK_TIMEOUT}';"
            )
        return schema

    async def _missing_indexes(self, conn: Connection) -> builtins.list[str]:
        """Return the statement that creates each index the table lacks."""
        names = self._names()
        table = names["table_name"]
        rows = await conn.fetch(
            _SQL_MISSING_INDEXES, [f"{table}{suffix}" for suffix in _INDEXES]
        )
        missing = {row[0] for row in rows}
        return [
            " ".join(sql.split()).format(**names)
            for suffix, sql in self._SQL_CREATE_INDEXES.items()
            if f"{table}{suffix}" in missing
        ]

    async def _give_up(self, conn: Connection, error: BaseException) -> None:
        """Log a round that gave up, and set when the next one is due.

        The adapter writes `end_order` when the column, its sequence and the
        use of that sequence are in place, and keeps the old order
        otherwise. With no table, `error` is raised, since no job call can
        run. A read of the schema that times out too keeps the order the
        adapter has. Without the order, the log holds the SQL that adds the
        column, its sequence, the grants and the indexes. With it, the log
        names each index the table lacks, with its SQL.
        """
        try:
            (
                exists,
                has_column,
                has_sequence,
                may_use,
                *_,
            ) = await self._fetch_schema(conn)
        except _BUSY:
            usable = bool(self._ordered)
        else:
            if not exists:
                raise error
            usable = bool(has_column and has_sequence and may_use)
        wait = self._next_round()
        logger.warning(
            "Postgres job table %r was not migrated: a lock was not granted "
            "within %s, or a statement timed out, in %s tries. A job call "
            "after %.0f seconds "
            "tries again. Until then the caps keep %s.%s",
            self._table_name,
            _MIGRATE_LOCK_TIMEOUT,
            _MIGRATE_TRIES,
            wait,
            "the jobs that ended last"
            if usable
            else "the jobs with the latest end time",
            "" if usable else f" Run this SQL:\n{self._repair_sql()}",
        )
        self._use(ordered=usable)
        if usable:
            await self._log_missing_indexes(conn)

    def _next_round(self) -> float:
        """Set when the next round of the migration is due, and return the wait.

        The wait doubles after each round that gave up, from
        `_MIGRATE_RETRY` to `_MIGRATE_RETRY_MAX`.
        """
        doublings = min(self._migrate_rounds, _MIGRATE_DOUBLINGS)
        wait = min(_MIGRATE_RETRY * 2**doublings, _MIGRATE_RETRY_MAX)
        wait = uniform(wait / 2, wait)  # noqa: S311
        self._migrate_rounds += 1
        self._migrate_after = monotonic() + wait
        return wait

    def _survive(self, error: Exception) -> None:
        """Keep the job calls running after a migration error, as 0.45 did.

        The adapter keeps the order it has, the old one when it has none,
        and a job call runs the next round later. The log holds the error
        and the SQL of `_repair_sql`.
        """
        self._use(ordered=bool(self._ordered))
        wait = self._next_round()
        logger.warning(
            "Postgres job table %r was not migrated: %s: %s. A job call after "
            "%.0f seconds tries again. Until then the caps keep %s. This SQL "
            "adds what the caps need:\n%s",
            self._table_name,
            type(error).__name__,
            error,
            wait,
            "the jobs that ended last"
            if self._ordered
            else "the jobs with the latest end time",
            self._repair_sql(),
        )

    def _repair_sql(self) -> str:
        """Return the SQL that adds all the table may lack, from what is known.

        The column, its sequence and the grants run in one transaction, the
        grants only when the role is known. With the schema of the table
        never read, that transaction first moves to it. Each index follows
        in its own statement.
        """
        statements = (
            *(() if self._schema_name else (_SQL_TABLE_SCHEMA,)),
            _SQL_ADD_COLUMN,
            *_SQL_SEQUENCE,
            _SQL_SEQUENCE_PAST,
            *(_SQL_GRANT if self._role else ()),
        )
        names = self._names()
        return "\n".join(
            (
                self._render(statements, self._role or ""),
                *(
                    " ".join(sql.split()).format(**names)
                    for sql in self._SQL_CREATE_INDEXES.values()
                ),
            )
        )

    async def _end(
        self,
        conn: Connection,
        key: str,
        now: datetime,
        arg: Any,  # noqa: ANN401
    ) -> builtins.list[tuple[Any, ...]]:
        """Run a catch-up write at `now`, and return the jobs it ended.

        Each is the job's name, whether it succeeded, the cap of its kind
        and its submission order, for `_trim`.
        """
        rows = await conn.fetch(
            self._sql[key],
            now,
            JOB_LOST,
            JOB_NOT_STARTED,
            arg,
            JOB_TIMED_OUT,
        )
        return [tuple(row) for row in rows]

    async def _catch_up_owner(
        self,
        conn: Connection,
        began: datetime,
        window: tuple[str, str, int, int],
    ) -> tuple[builtins.list[tuple[Any, ...]], datetime, bool]:
        """End the overdue jobs of one owner's page, and return them.

        `window` is the job name, the owner, the lowest order of the entries
        the page reads, and one past the highest. A job submitted since is
        outside it. It locks the jobs of `window` past a deadline at
        `began` in id order, as `beat` does, then reads the clock again, so
        each end follows the move it waited for. It passes over a job that
        came due since and that another move holds.

        Returns the jobs it ended, for `_trim`, the time it ended them, and
        whether no job of `window` is still past a deadline at that time.
        """
        name, owner, floor, below = window
        await conn.execute(
            self._sql["lock_owner"], name, owner, floor, below, began
        )
        now = await conn.fetchval(self._sql["now"])
        ended = await conn.fetch(
            self._sql["catch_up_owner"],
            now,
            JOB_LOST,
            JOB_NOT_STARTED,
            name,
            JOB_TIMED_OUT,
            owner,
            floor,
            below,
        )
        settled = not await conn.fetchval(
            self._sql["overdue_owner"], name, owner, floor, below, now
        )
        return [tuple(row) for row in ended], now, settled

    async def _list_round(
        self,
        conn: Connection,
        began: datetime,
        window: tuple[str, str, int, int],
        status: str | None,
        limit: int,
    ) -> builtins.list[Any] | None:
        """End the overdue jobs of one owner's page, then read the page.

        `window` is as `_catch_up_owner` reads it. `status` keeps only the
        jobs in that state, `None` keeps all, and `limit` bounds the rows.
        Returns `None`, for a new round, when a job of the page is still
        past a deadline after the catch-up or at the time of the read.
        """
        name, owner, floor, below = window
        ended, now, settled = await self._catch_up_owner(conn, began, window)
        await self._trim(conn, now, ended)
        if not settled:
            return None
        rows = await conn.fetch(
            self._sql["list"], name, owner, below, now, status, limit, floor
        )
        return None if any(row[-1] for row in rows) else rows

    async def _trim(
        self,
        conn: Connection,
        now: datetime,
        ended: Iterable[tuple[Any, ...]],
    ) -> None:
        """Forget the oldest ended jobs past the cap of each job that ended.

        Each item of `ended` is a job's name, whether it succeeded, the cap
        of its kind (`None` for no cap), its end order and its submission
        order. Each cap applies in end order, to the jobs that ended up to
        its job. An end order of 0, from a table without `end_order`, keeps
        the jobs with the latest end time instead.

        Names are locked in order, with the advisory lock `max_queued`
        takes. Once it holds a name, the call numbers its ended jobs of that
        name again, in the order they ended. So the calls that end jobs of
        one name number them in the order they commit, and two of them never
        both see room under its cap. The delete skips a job another call
        holds at that moment, so it never waits on a row while it holds a
        name.
        """
        capped = sorted(
            (tuple(row) for row in ended if row[2] is not None),
            key=lambda row: (row[0], row[3], row[4]),
        )
        for name in dict.fromkeys(row[0] for row in capped):
            await conn.execute(self._sql["lock_name"], name)
            await self._trim_name(
                conn, now, [row for row in capped if row[0] == name]
            )

    async def _trim_name(
        self,
        conn: Connection,
        now: datetime,
        ended: builtins.list[tuple[Any, ...]],
    ) -> None:
        """Renumber the ended jobs of one locked name, then apply their caps.

        `ended` holds the capped jobs of the name, as `_trim` takes them,
        in end order. Without end orders, the last cap of a kind counts every
        ended job.
        """
        numbers: dict[tuple[bool, int], int] = {}
        numbered: builtins.list[tuple[Any, ...]] = []
        for name, succeeded, cap, order, seq in ended:
            if order and (succeeded, order) not in numbers:
                numbers[succeeded, order] = await conn.fetchval(
                    self._sql["number"], name, succeeded, order
                )
            numbered.append(
                (name, succeeded, cap, numbers.get((succeeded, order), 0), seq)
            )
        trims = kept_trims(numbered)
        last = {succeeded: seq for _, succeeded, _, _, seq in trims}
        for name, succeeded, cap, order, seq in trims:
            if order:
                await conn.execute(
                    self._sql["trim"], name, succeeded, now, cap, order, seq
                )
            else:
                await conn.execute(
                    self._sql["trim_by_end_time"],
                    name,
                    succeeded,
                    now,
                    cap,
                    None if seq == last[succeeded] else seq,
                )

    async def _find(
        self,
        conn: Connection,
        now: datetime,
        job_id: str,
        ended: builtins.list[tuple[Any, ...]],
    ) -> _Stored | None:
        """Return the job as it is now, or `None` when it is gone."""
        stored, _ = await self._look_up(conn, now, job_id, ended)
        return stored

    async def _look_up(
        self,
        conn: Connection,
        now: datetime,
        job_id: str,
        ended: builtins.list[tuple[Any, ...]],
    ) -> tuple[_Stored | None, tuple[str, str] | None]:
        """Return the job as it is now, and what a catch-up ended now.

        That is the name and error of the job when this call ended it, so
        they stay known when the job is gone at once, with `keep` at zero.
        A job the catch-up ended joins `ended`, for the caller's `_trim`.
        """
        caught_up = await conn.fetchrow(
            self._sql["catch_up"],
            now,
            JOB_LOST,
            JOB_NOT_STARTED,
            job_id,
            JOB_TIMED_OUT,
        )
        await conn.execute(self._sql["forget"], job_id, now)
        row = await conn.fetchrow(self._sql["find"], job_id)
        caught = None
        if caught_up is not None:
            caught = (caught_up[1], caught_up[0])
            ended.append(tuple(caught_up)[1:])
        if row is None:
            return None, caught
        return _Stored(_record(row), row[12], row[13], row[14]), caught

    async def _owned(
        self,
        conn: Connection,
        now: datetime,
        name: str,
        job_id: str,
        owner: str | None,
        ended: builtins.list[tuple[Any, ...]],
    ) -> _Stored | None:
        """Return the job when it has this name and `owner` owns it."""
        row = await self._find(conn, now, job_id, ended)
        if row is None or row.record.name != name or row.owner != owner:
            return None
        return row


def _storable_owner(owner: str | None) -> str | None:
    """Return the form of `owner` the table stores, `None` for no owner.

    No read returns the owner, so a hashed form never shows. The store only
    compares it with the stored form of the owner a call names.
    """
    return None if owner is None else _storable_key(owner)


def _retried(
    stored: _Stored, name: str, owner: str | None, start_as: str | None
) -> Submitted:
    """Answer a `submit` whose id is already stored."""
    if stored.record.name != name or stored.owner != owner:
        return Submitted(None, started=False)
    started = (
        stored.started_at_submit
        and stored.record.status is JobStatus.RUNNING
        and stored.runner == start_as
    )
    return Submitted(stored.record, started=started)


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


def _us(duration: timedelta) -> int:
    """Return `duration` in whole microseconds. Zero at the least."""
    return max(microseconds(duration), 0)


def _span(duration: timedelta) -> timedelta:
    """Return `duration`, or zero when it is negative."""
    return max(duration, timedelta(0))


def _rows_affected(status: str) -> int:
    """Parse the row count from an asyncpg command status like 'UPDATE 3'."""
    parts = status.split()
    return int(parts[-1]) if parts and parts[-1].isdigit() else 0


def _literal(text: str) -> str:
    """Return `text` as a SQL string literal."""
    return "'" + text.replace("'", "''") + "'"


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
        cancel_requested=row[8],
        created_at=row[9],
        started_at=row[10],
        finished_at=row[11],
    )


def _duration(stored: int | None) -> timedelta | None:
    """Read a stored count of microseconds as a duration, `None` for no limit."""
    return None if stored is None else timedelta(microseconds=stored)
