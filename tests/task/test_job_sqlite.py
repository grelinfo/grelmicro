"""Test what only the SQLite job backend promises."""

import asyncio
import inspect
import logging
import sqlite3
import warnings
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import closing, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from grelmicro import Grelmicro
from grelmicro.coordination import Coordination
from grelmicro.errors import (
    Grelmicro047Warning,
    GrelmicroFutureWarning,
    SettingsValidationError,
)
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.task import JobStatus
from grelmicro.task._protocol import Beat, JobBackend
from grelmicro.task.sqlite import SQLiteJobAdapter
from tests._warnings import without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

NAME = "app:job"
LEASE = timedelta(seconds=30)


async def _set_authorizer(
    provider: SQLiteProvider, authorize: Callable[..., int] | None
) -> None:
    """Set the SQLite authorizer on the provider's connection.

    Goes through the underlying `sqlite3` connection, as aiosqlite 0.20,
    the lowest version grelmicro supports, has no `set_authorizer`.
    """
    client = provider.client
    await client._execute(client._conn.set_authorizer, authorize)


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    """Return the messages `grelmicro.task` logged, one per line.

    It reads the records, so a formatter another test left on the capture
    handler changes nothing.
    """
    return "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "grelmicro.task"
    )


@pytest.fixture(autouse=True)
def _task_warnings(caplog: pytest.LogCaptureFixture) -> None:
    """Capture the warnings of `grelmicro.task`, whatever level it was left at."""
    caplog.set_level(logging.WARNING, logger="grelmicro.task")


def _submit_args(job_id: str, **overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return the arguments of a `submit` that stores a plain queued job."""
    return {
        "name": NAME,
        "job_id": job_id,
        "owner": None,
        "payload": '{"a": 1}',
        "context": {"trace": "t"},
        "max_queued": None,
        "max_wait": None,
        "max_run": None,
        "keep": timedelta(hours=1),
        "max_kept_succeeded": None,
        "max_kept_failed": None,
        "start_as": None,
        "lease": LEASE,
        **overrides,
    }


@pytest.fixture
async def provider(tmp_path: Path) -> AsyncGenerator[SQLiteProvider]:
    """Provide an open provider on a file."""
    async with SQLiteProvider(tmp_path / "jobs.db") as sqlite:
        yield sqlite


async def _tables(provider: SQLiteProvider) -> set[str]:
    """Return the tables of the provider's file."""
    rows = await provider.client.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type = 'table';"
    )
    return {row[0] for row in rows}


def test_job_sqlite_adapter_with_implicit_env_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    # Arrange
    path = str(tmp_path / "env.db")
    monkeypatch.setenv("JOBS_SQLITE_PATH", path)

    # Act
    backend = SQLiteJobAdapter(env_prefix="JOBS_SQLITE_")

    # Assert
    assert backend.provider.path == path
    assert backend.provider.env_prefix == "JOBS_SQLITE_"
    assert backend._owns_provider is True


def test_job_sqlite_adapter_borrows_an_external_provider() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    # Arrange
    provider = SQLiteProvider(":memory:")

    # Act
    backend = SQLiteJobAdapter(provider=provider)

    # Assert
    assert backend.provider is provider
    assert backend._owns_provider is False


def test_job_sqlite_provider_factory_returns_the_adapter() -> None:
    """`SQLiteProvider.job_backend()` returns a bound adapter."""
    # Arrange
    provider = SQLiteProvider(":memory:")

    # Act
    backend = provider.job_backend(table_name="jobs")

    # Assert
    assert isinstance(backend, SQLiteJobAdapter)
    assert isinstance(backend, JobBackend)
    assert backend.provider is provider
    assert backend._table_name == "jobs"
    assert SQLiteJobAdapter.scope == "host"


def test_job_sqlite_rebind_provider_borrows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_rebind_provider` swaps the provider and marks it as not owned."""
    # Arrange
    monkeypatch.setenv("SQLITE_PATH", ":memory:")
    backend = SQLiteJobAdapter()
    other = SQLiteProvider(":memory:")

    # Act
    backend._rebind_provider(other)

    # Assert
    assert backend.provider is other
    assert backend._owns_provider is False


@pytest.mark.parametrize("table_name", ["1jobs", "jobs; DROP", "jobs-x", ""])
def test_job_sqlite_table_name_must_be_an_identifier(table_name: str) -> None:
    """A table name that is not a SQL identifier is refused."""
    # Act and assert
    with pytest.raises(SettingsValidationError, match="not a valid SQL"):
        SQLiteJobAdapter(
            provider=SQLiteProvider(":memory:"), table_name=table_name
        )


@pytest.mark.parametrize("table_name", ["select", "ORDER", "group"])
def test_job_sqlite_table_name_must_not_be_a_reserved_word(
    table_name: str,
) -> None:
    """A table name SQLite reserves is refused when the adapter is built."""
    # Act and assert
    with pytest.raises(SettingsValidationError, match="reserved word"):
        SQLiteJobAdapter(
            provider=SQLiteProvider(":memory:"), table_name=table_name
        )


@pytest.mark.parametrize("table_name", ["key", "action", "jobs"])
def test_job_sqlite_table_name_may_be_a_word_sqlite_takes_as_a_name(
    table_name: str,
) -> None:
    """A keyword SQLite still takes as a table name is accepted."""
    SQLiteJobAdapter(provider=SQLiteProvider(":memory:"), table_name=table_name)


async def test_job_sqlite_owned_provider_is_opened_and_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When owned, the adapter opens and closes its provider."""
    # Arrange
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    backend = SQLiteJobAdapter()

    # Act
    async with backend:
        submitted = await backend.submit(**_submit_args("j"))

    # Assert
    assert submitted.record is not None
    assert backend.provider._conn is None


async def test_job_sqlite_borrowed_provider_is_left_open(
    provider: SQLiteProvider,
) -> None:
    """An external provider stays open after the adapter exits."""
    # Act
    async with provider.job_backend():
        pass

    # Assert
    await provider.check()


async def test_job_sqlite_app_with_no_job_creates_no_table(
    tmp_path: Path,
) -> None:
    """A SQLite `Coordination` with no job leaves the file without a job table."""
    # Arrange
    path = tmp_path / "app.db"
    micro = Grelmicro(
        uses=[Coordination(SQLiteProvider(path), requires="host")]
    )

    # Act
    async with micro:
        pass

    # Assert
    with closing(sqlite3.connect(path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table';"
            )
        }
    assert "grelmicro_locks" in tables
    assert "grelmicro_jobs" not in tables


@pytest.mark.parametrize(
    "first_call",
    ["submit", "claim", "beat", "settle", "get", "cancel", "reap", "purge"],
)
async def test_job_sqlite_first_job_call_creates_the_table(
    provider: SQLiteProvider, first_call: str
) -> None:
    """Opening the adapter creates nothing, and its first job call does."""
    async with provider.job_backend() as backend:
        # Arrange
        opened = await _tables(provider)
        calls = {
            "submit": lambda: backend.submit(**_submit_args("j")),
            "claim": lambda: backend.claim(
                slots={NAME: 1}, runner="r", lease=LEASE
            ),
            "beat": lambda: backend.beat(
                runner="r", beats=[Beat(NAME, "j")], lease=LEASE
            ),
            "settle": lambda: backend.settle(
                name=NAME,
                job_id="j",
                runner="r",
                status=JobStatus.SUCCEEDED,
                error=None,
                result=None,
                progress=None,
            ),
            "get": lambda: backend.get(name=NAME, job_id="j", owner=None),
            "cancel": lambda: backend.cancel(name=NAME, job_id="j", owner=None),
            "reap": lambda: backend.reap(limit=10),
            "purge": lambda: backend.purge(limit=10),
        }

        # Act
        await calls[first_call]()
        await backend.submit(**_submit_args("after"))

        # Assert
        assert "grelmicro_jobs" not in opened
        assert "grelmicro_jobs" in await _tables(provider)


async def test_job_sqlite_auto_migrate_off_creates_no_table(
    provider: SQLiteProvider,
) -> None:
    """With `auto_migrate=False`, the schema is left to the app."""
    async with provider.job_backend(auto_migrate=False) as backend:
        # Act and assert
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            await backend.submit(**_submit_args("j"))

    # Assert
    assert "grelmicro_jobs" not in await _tables(provider)


async def test_job_sqlite_calls_with_nothing_to_do_open_nothing() -> None:
    """A claim with no free slot and an empty beat need no connection."""
    # Arrange
    backend = SQLiteJobAdapter(provider=SQLiteProvider(":memory:"))

    # Act
    claimed = await backend.claim(slots={NAME: 0}, runner="r", lease=LEASE)
    replies = await backend.beat(runner="r", beats=[], lease=LEASE)

    # Assert
    assert (claimed, replies) == ([], [])


async def test_job_sqlite_purge_deletes_up_to_its_limit(
    provider: SQLiteProvider,
) -> None:
    """With no expiry of its own, `purge` deletes ended jobs and counts them."""
    async with provider.job_backend() as backend:
        # Arrange
        for index in range(3):
            await backend.submit(
                **_submit_args(f"j{index}", start_as="r", keep=timedelta(0))
            )
            await backend.settle(
                name=NAME,
                job_id=f"j{index}",
                runner="r",
                status=JobStatus.SUCCEEDED,
                error=None,
                result=None,
                progress=None,
            )

        # Act
        first = await backend.purge(limit=2)
        second = await backend.purge(limit=10)
        third = await backend.purge(limit=10)

        # Assert
        [[left]] = await provider.client.execute_fetchall(
            "SELECT count(*) FROM grelmicro_jobs;"
        )
    assert (first, second, third) == (2, 1, 0)
    assert left == 0


async def test_job_sqlite_end_state_drops_payload_and_context(
    provider: SQLiteProvider,
) -> None:
    """An ended job keeps neither its arguments nor its context."""
    async with provider.job_backend() as backend:
        # Arrange
        await backend.submit(**_submit_args("running", start_as="r"))
        await backend.submit(**_submit_args("queued"))

        # Act
        await backend.settle(
            name=NAME,
            job_id="running",
            runner="r",
            status=JobStatus.SUCCEEDED,
            error=None,
            result='"ok"',
            progress=None,
        )
        await backend.cancel(name=NAME, job_id="queued", owner=None)

        # Assert
        rows = await provider.client.execute_fetchall(
            "SELECT payload, context FROM grelmicro_jobs;"
        )
    assert [tuple(row) for row in rows] == [(None, None), (None, None)]


async def test_job_sqlite_jobs_survive_a_reopen(tmp_path: Path) -> None:
    """A job stored in the file is there for the next provider to open it."""
    # Arrange
    path = tmp_path / "jobs.db"
    async with (
        SQLiteProvider(path) as first,
        first.job_backend() as backend,
    ):
        await backend.submit(**_submit_args("kept"))

    # Act
    async with (
        SQLiteProvider(path) as second,
        second.job_backend() as backend,
    ):
        read = await backend.get(name=NAME, job_id="kept", owner=None)

    # Assert
    assert read is not None
    assert read.status is JobStatus.QUEUED


async def test_job_sqlite_tables_keep_their_jobs_apart(
    provider: SQLiteProvider,
) -> None:
    """Two adapters on one file with their own tables share no job."""
    async with (
        provider.job_backend(table_name="jobs_a") as first,
        provider.job_backend(table_name="jobs_b") as second,
    ):
        # Arrange
        await first.submit(**_submit_args("j"))

        # Act
        read = await second.get(name=NAME, job_id="j", owner=None)
        claimed = await second.claim(slots={NAME: 1}, runner="r", lease=LEASE)

    # Assert
    assert read is None
    assert claimed == []


_TABLE_BEFORE_END_ORDER = (
    """
    CREATE TABLE grelmicro_jobs (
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
        expires_at INTEGER
    );
    """,
    """
    CREATE INDEX grelmicro_jobs_kept_idx
        ON grelmicro_jobs (name, (status = 'succeeded'), finished_at, seq)
        WHERE finished_at IS NOT NULL
          AND CASE WHEN status = 'succeeded' THEN max_kept_succeeded
              ELSE max_kept_failed END IS NOT NULL;
    """,
    """
    INSERT INTO grelmicro_jobs (
        id, name, status, version, max_kept_succeeded, created_at,
        finished_at
    )
    VALUES ('before', 'app:job', 'succeeded', 2, 5, 1, 2);
    """,
)
"""A job table as releases before `end_order` created it, with one job."""


async def _table_before_end_order(provider: SQLiteProvider) -> None:
    """Create the job table as it was before `end_order`."""
    for sql in _TABLE_BEFORE_END_ORDER:
        await provider.client.execute(sql)
    await provider.client.commit()


async def _indexes(provider: SQLiteProvider) -> set[str]:
    """Return the indexes of the job table."""
    rows = await provider.client.execute_fetchall(
        "SELECT name FROM sqlite_master "
        "WHERE type = 'index' AND tbl_name = 'grelmicro_jobs';"
    )
    return {row[0] for row in rows}


async def _end(backend: JobBackend, job_id: str, **overrides: Any) -> None:  # noqa: ANN401
    """Store a job and end it `succeeded`."""
    await backend.submit(**_submit_args(job_id, start_as="r", **overrides))
    await backend.settle(
        name=NAME,
        job_id=job_id,
        runner="r",
        status=JobStatus.SUCCEEDED,
        error=None,
        result=None,
        progress=None,
    )


async def _ids(provider: SQLiteProvider) -> list[str]:
    """Return the ids of the stored jobs, oldest submitted first."""
    rows = await provider.client.execute_fetchall(
        "SELECT id FROM grelmicro_jobs ORDER BY seq;"
    )
    return [row[0] for row in rows]


async def test_job_sqlite_end_order_reads_its_index(
    provider: SQLiteProvider,
) -> None:
    """An end reads the last end order from its index, not the whole table."""
    async with provider.job_backend() as backend:
        # Arrange
        await _end(backend, "first")

        # Act
        plan = await provider.client.execute_fetchall(
            f"EXPLAIN QUERY PLAN {backend._sql['settle']}",
            {
                "id": "first",
                "status": "succeeded",
                "error": None,
                "result": None,
                "done": 0,
                "total": None,
                "now": 0,
            },
        )

    # Assert
    details = [row[-1] for row in plan]
    assert any("grelmicro_jobs_end_order_idx" in line for line in details)
    assert not any(line.startswith("SCAN grelmicro_jobs") for line in details)


@pytest.mark.parametrize(
    "taken",
    [
        "CREATE TABLE grelmicro_jobs_end_order_idx (x);",
        (
            "CREATE TABLE other (x);"
            " CREATE INDEX grelmicro_jobs_end_order_idx ON other (x);"
        ),
    ],
    ids=["table", "index-of-another-table"],
)
async def test_job_sqlite_runs_where_the_end_order_index_name_is_taken(
    provider: SQLiteProvider, caplog: pytest.LogCaptureFixture, taken: str
) -> None:
    """Another object named as the `end_order` index leaves the store running.

    The store keeps `end_order` without that index, and logs the name to
    free.
    """
    # Arrange
    await provider.client.executescript(taken)

    async with provider.job_backend() as backend:
        # Act
        await _end(backend, "first", max_kept_succeeded=5)
        found = await backend.get(name=NAME, job_id="first", owner=None)

        # Assert
        rows = await provider.client.execute_fetchall(
            "SELECT end_order FROM grelmicro_jobs;"
        )
    assert found is not None
    assert [tuple(row) for row in rows] == [(1,)]
    assert "grelmicro_jobs_end_order_idx" in _logged(caplog)


async def test_job_sqlite_first_job_call_adds_end_order_to_an_older_table(
    provider: SQLiteProvider,
) -> None:
    """The first job call widens a table created before `end_order`."""
    # Arrange
    await _table_before_end_order(provider)

    async with provider.job_backend() as backend:
        # Act
        await _end(backend, "after", max_kept_succeeded=5)
        before = await backend.get(name=NAME, job_id="before", owner=None)

        # Assert
        indexes = await _indexes(provider)
        rows = await provider.client.execute_fetchall(
            "SELECT id, end_order FROM grelmicro_jobs ORDER BY seq;"
        )
    assert before is not None
    assert [tuple(row) for row in rows] == [("before", None), ("after", 1)]
    assert {"grelmicro_jobs_kept_idx", "grelmicro_jobs_end_order_idx"} <= (
        indexes
    )
    assert "grelmicro_jobs_kept_order_idx" not in indexes


_FUTURE = """
    INSERT INTO grelmicro_jobs (
        id, name, status, version, max_kept_succeeded, created_at,
        finished_at
    )
    VALUES ('future', 'app:job', 'succeeded', 2, 1, 1, 99999999999999);
"""
"""A job that ended last by its end time, though it has no `end_order`."""

_SQL_FROM = "`auto_migrate=True`:\n"
"""What precedes the SQL in the warning on a table without `end_order`."""


@contextmanager
def _future_warnings() -> Generator[list[warnings.WarningMessage]]:
    """Record the future warnings the body emits, each once per line."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default", GrelmicroFutureWarning)
        found: list[warnings.WarningMessage] = []
        yield found
    found.extend(
        warning
        for warning in without_resource_warnings(caught)
        if issubclass(warning.category, GrelmicroFutureWarning)
    )


def _line() -> int:
    """Return the line of the caller that calls this."""
    return inspect.stack()[1].lineno


async def _every_call(backend: JobBackend) -> None:
    """Make every job call that ends a job or reads the table."""
    await _end(backend, "settled", max_kept_succeeded=1, max_kept_failed=1)
    await backend.submit(**_submit_args("queued", max_kept_failed=1))
    await backend.cancel(name=NAME, job_id="queued", owner=None)
    await backend.submit(**_submit_args("lost", max_kept_failed=1))
    await backend.claim(
        slots={NAME: 1}, runner="r", lease=timedelta(milliseconds=1)
    )
    await asyncio.sleep(0.01)
    assert await backend.reap(limit=10) == 1
    await backend.get(name=NAME, job_id="settled", owner=None)
    await backend.purge(limit=10)


async def test_job_sqlite_auto_migrate_off_warns_once_on_a_table_without_end_order(
    provider: SQLiteProvider,
) -> None:
    """With `auto_migrate=False`, the first job call warns once.

    It warns at the line that built the store, and names the column and the
    SQL that adds it.
    """
    # Arrange
    await _table_before_end_order(provider)

    backends = [provider.job_backend(auto_migrate=False) for _ in range(2)]
    built_at = _line() - 1

    # Act
    with _future_warnings() as caught:
        for backend in backends:
            async with backend:
                await backend.purge(limit=1)
                await backend.purge(limit=1)

    # Assert
    assert len(caught) == 1
    assert caught[0].category is Grelmicro047Warning
    assert (caught[0].filename, caught[0].lineno) == (__file__, built_at)
    message = str(caught[0].message)
    assert message.startswith(
        "`SQLiteJobAdapter(auto_migrate=False)` on the job table "
        "'grelmicro_jobs' with no column 'end_order' raises "
        "`SettingsValidationError` from 0.47.0."
    )
    assert message.endswith(
        "`auto_migrate=True`:\n"
        "ALTER TABLE grelmicro_jobs ADD COLUMN end_order INTEGER;\n"
        "CREATE INDEX IF NOT EXISTS grelmicro_jobs_end_order_idx "
        "ON grelmicro_jobs (end_order) WHERE end_order IS NOT NULL;"
    )


async def test_job_sqlite_auto_migrate_off_keeps_the_old_order_without_end_order(
    provider: SQLiteProvider,
) -> None:
    """Without `end_order`, a cap keeps the jobs that ended last by end time.

    Only the first job call warns, so no later one raises under an error
    filter.
    """
    # Arrange
    await _table_before_end_order(provider)
    await provider.client.execute(_FUTURE)
    await provider.client.commit()
    backend = provider.job_backend(auto_migrate=False)
    with _future_warnings():
        await backend.purge(limit=1)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await _every_call(backend)
        await _end(backend, "newest", max_kept_succeeded=1)

    # Assert
    assert await _ids(provider) == ["future", "lost"]


async def test_job_sqlite_auto_migrate_off_raises_at_open_under_an_error_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the provider open at start, an error filter fails the open.

    The open closes the provider it opened.
    """
    # Arrange
    path = tmp_path / "jobs.db"
    async with SQLiteProvider(path) as setup:
        await _table_before_end_order(setup)
    monkeypatch.setenv("JOBS_SQLITE_PATH", str(path))
    backend = SQLiteJobAdapter(env_prefix="JOBS_SQLITE_", auto_migrate=False)

    # Act
    with pytest.raises(Grelmicro047Warning):
        await backend.__aenter__()

    # Assert
    assert backend.provider._is_open() is False


async def test_job_sqlite_auto_migrate_off_opens_while_another_process_writes(
    tmp_path: Path,
) -> None:
    """Reading the schema at open takes no write lock.

    So a store opens while another connection holds a write transaction.
    """
    # Arrange
    path = tmp_path / "jobs.db"
    async with SQLiteProvider(path) as provider:
        await _table_before_end_order(provider)
        backend = provider.job_backend(auto_migrate=False)
        with closing(sqlite3.connect(path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE;")
            writer.execute("DELETE FROM grelmicro_jobs WHERE id = 'none';")

            # Act
            async with asyncio.timeout(2):
                with _future_warnings() as caught:
                    await backend.__aenter__()
            writer.execute("ROLLBACK;")

    # Assert
    assert len(caught) == 1
    assert backend._ordered is False


async def test_job_sqlite_auto_migrate_off_warns_at_open_with_an_open_provider(
    provider: SQLiteProvider,
) -> None:
    """A store on an open provider warns when it opens, not at a job call."""
    # Arrange
    await _table_before_end_order(provider)
    backend = provider.job_backend(auto_migrate=False)

    # Act
    with _future_warnings() as opened:
        await backend.__aenter__()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        purged = await backend.purge(limit=1)

    # Assert
    assert len(opened) == 1
    assert purged == 0


async def test_job_sqlite_auto_migrate_off_raises_once_when_entered_first(
    tmp_path: Path,
) -> None:
    """Entered before its provider, the store reads the table at its first call.

    Under an error filter that call raises, and the next ones run in the
    old order.
    """
    # Arrange
    path = tmp_path / "jobs.db"
    async with SQLiteProvider(path) as setup:
        await _table_before_end_order(setup)
    provider = SQLiteProvider(path)
    backend = provider.job_backend(auto_migrate=False)

    async with backend, provider:
        # Act
        with pytest.raises(Grelmicro047Warning):
            await backend.purge(limit=1)
        purged = await backend.purge(limit=1)

    # Assert
    assert purged == 0
    assert backend._ordered is False


@pytest.mark.parametrize("auto_migrate", [True, False])
async def test_job_sqlite_enters_before_its_provider(
    tmp_path: Path,
    auto_migrate: bool,  # noqa: FBT001
) -> None:
    """A store that borrows its provider opens before the provider does."""
    # Arrange
    provider = SQLiteProvider(tmp_path / "jobs.db")
    backend = provider.job_backend(auto_migrate=auto_migrate)

    # Act
    async with backend, provider:
        tables = await _tables(provider)

    # Assert
    assert tables == set()


async def test_job_sqlite_auto_migrate_off_orders_ends_once_the_sql_ran(
    provider: SQLiteProvider,
) -> None:
    """The SQL the warning names is all a table without `end_order` needs."""
    # Arrange
    await _table_before_end_order(provider)
    await provider.client.execute(_FUTURE)
    await provider.client.commit()
    with _future_warnings() as caught:
        async with provider.job_backend(auto_migrate=False) as first:
            await first.purge(limit=1)
    for sql in str(caught[0].message).partition(_SQL_FROM)[2].splitlines():
        await provider.client.execute(sql)
    await provider.client.commit()

    async with provider.job_backend(auto_migrate=False) as backend:
        # Act
        await _every_call(backend)
        await _end(backend, "newest", max_kept_succeeded=1)

        # Assert
        ids = await _ids(provider)
    assert ids == ["lost", "newest"]


async def test_job_sqlite_auto_migrate_off_opens_with_no_table(
    provider: SQLiteProvider,
) -> None:
    """With `auto_migrate=False` and no job table yet, opening warns nothing."""
    # Act
    async with provider.job_backend(auto_migrate=False):
        pass

    # Assert
    assert "grelmicro_jobs" not in await _tables(provider)


async def test_job_sqlite_auto_migrate_off_reads_a_table_made_after_it_opened(
    provider: SQLiteProvider,
) -> None:
    """A table made after the store opened is read at the next job call.

    One with `end_order` orders the ends, and one without keeps the old
    order. Neither warns.
    """
    # Arrange
    async with provider.job_backend(auto_migrate=False) as backend:
        async with provider.job_backend() as creator:
            await creator.purge(limit=1)
        await provider.client.execute(_FUTURE)
        await provider.client.commit()

        # Act
        await _end(backend, "newest", max_kept_succeeded=1)

        # Assert
        ids = await _ids(provider)
    assert ids == ["newest"]


async def test_job_sqlite_auto_migrate_off_keeps_the_old_order_on_a_table_made_after(
    provider: SQLiteProvider,
) -> None:
    """A table made without `end_order` after the store opened warns once.

    The first job call that finds it warns, and the store keeps the old
    order.
    """
    # Arrange
    async with provider.job_backend(auto_migrate=False) as backend:
        await _table_before_end_order(provider)
        await provider.client.execute(_FUTURE)
        await provider.client.commit()

        # Act
        with _future_warnings() as caught:
            await _end(backend, "newest", max_kept_succeeded=1)

        # Assert
        ids = await _ids(provider)
    assert len(caught) == 1
    assert ids == ["future"]


async def test_job_sqlite_beat_without_end_order_ends_jobs_one_at_a_time(
    provider: SQLiteProvider,
) -> None:
    """Without `end_order`, a beat ends its overdue jobs as 0.45 did.

    It ends and caps one job at a time, in submission order, so the cap of
    an older job never forgets a newer one.
    """
    # Arrange
    await _table_before_end_order(provider)
    backend = provider.job_backend(auto_migrate=False)
    with _future_warnings():
        await backend.purge(limit=1)
    await backend.submit(
        **_submit_args("older", start_as="r", max_kept_failed=0)
    )
    await backend.submit(
        **_submit_args("newer", start_as="r", max_kept_failed=1)
    )
    await provider.client.execute(
        "UPDATE grelmicro_jobs SET due_at = 0 WHERE status = 'running';"
    )
    await provider.client.commit()

    # Act
    replies = await backend.beat(
        runner="r",
        beats=[Beat(NAME, "newer"), Beat(NAME, "older")],
        lease=LEASE,
    )

    # Assert
    assert [reply.held for reply in replies] == [False, False]
    assert await _ids(provider) == ["before", "newer"]


async def test_job_sqlite_reap_without_end_order_applies_each_cap_in_turn(
    provider: SQLiteProvider,
) -> None:
    """Without `end_order`, the cap of an older job never forgets a newer one."""
    # Arrange
    await _table_before_end_order(provider)
    backend = provider.job_backend(auto_migrate=False)
    with _future_warnings():
        await backend.purge(limit=1)
    await backend.submit(
        **_submit_args("older", start_as="r", max_kept_failed=0)
    )
    await backend.submit(
        **_submit_args("newer", start_as="r", max_kept_failed=1)
    )
    await provider.client.execute(
        "UPDATE grelmicro_jobs SET due_at = 0 WHERE status = 'running';"
    )
    await provider.client.commit()

    # Act
    await backend.reap(limit=10)

    # Assert
    assert await _ids(provider) == ["before", "newer"]


@pytest.mark.parametrize("auto_migrate", [True, False])
async def test_job_sqlite_reads_end_order_in_any_case(
    provider: SQLiteProvider, *, auto_migrate: bool
) -> None:
    """A column added as `END_ORDER` is `end_order`, as SQLite reads names."""
    # Arrange
    await _table_before_end_order(provider)
    await provider.client.execute(
        "ALTER TABLE grelmicro_jobs ADD COLUMN END_ORDER INTEGER;"
    )
    await provider.client.commit()
    backend = provider.job_backend(auto_migrate=auto_migrate)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await _end(backend, "first", max_kept_succeeded=5)

    # Assert
    rows = await provider.client.execute_fetchall(
        "SELECT id, end_order IS NULL FROM grelmicro_jobs ORDER BY seq;"
    )
    assert [tuple(row) for row in rows] == [("before", 1), ("first", 0)]


async def test_job_sqlite_cap_ranks_ends_without_end_order_oldest(
    provider: SQLiteProvider,
) -> None:
    """A job ended with no `end_order`, by an older replica, ranks oldest.

    Among such jobs, the one that finished last ranks newest, then the one
    submitted last.
    """
    async with provider.job_backend() as backend:
        # Arrange
        for job_id in ("numbered", "finished_last", "finished_first"):
            await _end(backend, job_id, max_kept_succeeded=10)
        await provider.client.execute(
            "UPDATE grelmicro_jobs SET end_order = NULL, finished_at = "
            "CASE id WHEN 'finished_last' THEN 2 ELSE 1 END "
            "WHERE id IN ('finished_last', 'finished_first');"
        )
        await provider.client.commit()

        # Act
        await _end(backend, "newest", max_kept_succeeded=3)

        # Assert
        ids = await _ids(provider)
    assert ids == ["numbered", "finished_last", "newest"]


async def test_job_sqlite_table_it_may_not_alter_runs_the_old_order(
    provider: SQLiteProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """A job call on an older table the app may not alter runs, and warns.

    The store keeps the old order, and the warning gives the SQL to run.
    """
    # Arrange
    await _table_before_end_order(provider)

    def authorize(action: int, *_: object) -> int:
        if action == sqlite3.SQLITE_ALTER_TABLE:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    await _set_authorizer(provider, authorize)
    async with provider.job_backend() as backend:
        # Act
        with _future_warnings() as caught:
            await _end(backend, "after", max_kept_succeeded=5)
            await _end(backend, "later", max_kept_succeeded=5)

    # Assert
    assert backend._ordered is False
    assert await _ids(provider) == ["before", "after", "later"]
    assert len(caught) == 1
    message = str(caught[0].message)
    assert message.startswith(
        "`SQLiteJobAdapter()` on the job table 'grelmicro_jobs' with no "
        "column 'end_order' raises `SettingsValidationError` from 0.47.0."
    )
    assert message.endswith(
        _SQL_FROM + "ALTER TABLE grelmicro_jobs ADD COLUMN end_order INTEGER;\n"
        "CREATE INDEX IF NOT EXISTS grelmicro_jobs_end_order_idx ON "
        "grelmicro_jobs (end_order) WHERE end_order IS NOT NULL;"
    )
    assert "not authorized" in _logged(caplog)


class _FlakyConn:
    """A connection whose statements fail while the store migrates.

    Statements of the migration, but its `BEGIN` and `ROLLBACK`, are counted
    from 0. The statement
    `fail_at`, and every later one when `persist` is set, raises `error`.
    """

    def __init__(
        self,
        conn: Any,  # noqa: ANN401
        error: BaseException | None,
        fail_at: int,
        *,
        persist: bool,
    ) -> None:
        self._conn = conn
        self.error, self.fail_at, self.persist = error, fail_at, persist
        self.armed = False
        self.calls = 0
        self.seen: list[str] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._conn, name)

    def execute(self, sql: str, *args: object) -> Any:  # noqa: ANN401
        if self.armed and sql not in {"BEGIN IMMEDIATE;", "ROLLBACK;"}:
            index, self.calls = self.calls, self.calls + 1
            self.seen.append(sql)
            if self.error is not None and (
                index == self.fail_at or (self.persist and index > self.fail_at)
            ):
                raise self.error
        return self._conn.execute(sql, *args)


async def _flaky_end(
    path: Path,
    error: BaseException | None,
    fail_at: int,
    *,
    persist: bool,
) -> tuple[SQLiteJobAdapter, _FlakyConn, list[str]]:
    """End a job on an older table, its migration failing as set.

    Return the store, the connection and the ids stored.
    """
    async with SQLiteProvider(path) as provider:
        await _table_before_end_order(provider)
        real = provider._conn
        flaky = _FlakyConn(real, error, fail_at, persist=persist)
        provider._conn = flaky  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
        backend = provider.job_backend()
        migrate = backend._migrate

        async def armed() -> None:
            flaky.armed = True
            try:
                await migrate()
            finally:
                flaky.armed = False

        backend._migrate = armed  # type: ignore[method-assign]
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", Grelmicro047Warning)
                await _end(backend, "after", max_kept_succeeded=5)
        finally:
            provider._conn = real
        ids = await _ids(provider)
    return backend, flaky, ids


_ERRORS = [
    pytest.param(
        lambda: sqlite3.OperationalError("not authorized"), id="operational"
    ),
    pytest.param(lambda: sqlite3.DatabaseError("malformed"), id="database"),
    pytest.param(lambda: sqlite3.IntegrityError("constraint"), id="integrity"),
    pytest.param(lambda: OSError("disk"), id="os"),
    pytest.param(TimeoutError, id="timeout"),
    pytest.param(lambda: RuntimeError("anything"), id="other"),
]
"""Every kind of error a migration statement can raise."""


@pytest.mark.parametrize("persist", [False, True], ids=["once", "from-then-on"])
@pytest.mark.parametrize("error", _ERRORS)
async def test_job_sqlite_migration_error_at_any_statement_fails_no_call(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    error: Any,  # noqa: ANN401
    *,
    persist: bool,
) -> None:
    """No error at any statement of the migration reaches the job call.

    The table exists, so the worst case is the old order, and a log.
    """
    # Arrange
    _, clean, _ = await _flaky_end(
        tmp_path / "clean.db", None, 0, persist=False
    )
    assert clean.calls > 0

    for fail_at in range(clean.calls):
        caplog.clear()

        # Act
        backend, _, ids = await _flaky_end(
            tmp_path / f"{fail_at}.db", error(), fail_at, persist=persist
        )

        # Assert
        assert ids == ["before", "after"], fail_at
        if persist:
            assert backend._ordered is False, fail_at
            assert "grelmicro_jobs" in _logged(caplog), fail_at


class _FailingConn:
    """A connection whose every statement raises `error`."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    def execute(self, *_: object) -> Any:  # noqa: ANN401
        raise self.error


@pytest.mark.parametrize("error", _ERRORS)
async def test_job_sqlite_auto_migrate_off_read_error_keeps_the_old_order(
    provider: SQLiteProvider,
    caplog: pytest.LogCaptureFixture,
    error: Any,  # noqa: ANN401
) -> None:
    """With `auto_migrate=False`, a schema read that fails keeps the old order.

    The log gives the SQL that adds the column and its index.
    """
    # Arrange
    backend = provider.job_backend(auto_migrate=False)
    conn: Any = _FailingConn(error())

    # Act
    await backend._check_schema(conn)

    # Assert
    assert backend._ordered is False
    assert "ALTER TABLE grelmicro_jobs ADD COLUMN end_order INTEGER;" in (
        _logged(caplog)
    )
    assert "CREATE INDEX IF NOT EXISTS grelmicro_jobs_end_order_idx" in (
        _logged(caplog)
    )


async def test_job_sqlite_migration_whose_commit_fails_fails_no_call(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A migration whose commit fails rolls back, and the job call runs.

    The migration commits apart from the job call, so the job's own
    transaction holds none of its writes.
    """
    # Arrange
    _, clean, _ = await _flaky_end(
        tmp_path / "clean.db", None, 0, persist=False
    )
    commit = clean.seen.index("COMMIT;")

    # Act
    backend, _, ids = await _flaky_end(
        tmp_path / "jobs.db",
        sqlite3.OperationalError("database is locked"),
        commit,
        persist=False,
    )

    # Assert
    assert ids == ["before", "after"]
    assert backend._ordered is False
    assert "database is locked" in _logged(caplog)


@pytest.mark.parametrize("missing", ["column", "index"])
async def test_job_sqlite_logged_sql_runs_twice(
    provider: SQLiteProvider,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    """The SQL a failed migration logs runs, and runs again.

    It adds the column only when the table lacks it.
    """
    # Arrange
    await _table_before_end_order(provider)
    if missing == "index":
        await provider.client.execute(
            "ALTER TABLE grelmicro_jobs ADD COLUMN end_order INTEGER;"
        )
        await provider.client.commit()
    denied = (
        sqlite3.SQLITE_ALTER_TABLE
        if missing == "column"
        else sqlite3.SQLITE_CREATE_INDEX
    )

    def authorize(action: int, *_: object) -> int:
        return sqlite3.SQLITE_DENY if action == denied else sqlite3.SQLITE_OK

    await _set_authorizer(provider, authorize)
    async with provider.job_backend() as backend:
        with _future_warnings():
            await _end(backend, "after", max_kept_succeeded=5)
    await _set_authorizer(provider, None)
    sql = _logged(caplog).split("adds what the caps need:\n")[1].strip()
    caplog.clear()

    # Act
    await provider.client.executescript(sql)
    async with provider.job_backend() as again:
        await _end(again, "later", max_kept_succeeded=5)
    if missing == "index":
        await provider.client.executescript(sql)

    # Assert
    assert ("ADD COLUMN" in sql) is (missing == "column")
    assert again._ordered is True
    assert "end_order" in str(await _indexes(provider))


async def test_job_sqlite_migration_cancelled_in_its_begin_leaves_no_transaction(
    tmp_path: Path,
) -> None:
    """A first job call cancelled while its migration waits to begin.

    The migration's transaction is rolled back once it begins, so the file
    is free and later job calls run.
    """
    # Arrange
    path = tmp_path / "jobs.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as other:
        async with SQLiteProvider(path) as provider:
            backend = provider.job_backend()
            other.execute("BEGIN IMMEDIATE;")
            call = asyncio.create_task(
                backend.submit(**_submit_args("cancelled"))
            )
            await asyncio.sleep(0.2)

            # Act
            call.cancel()
            await asyncio.sleep(0.05)
            other.execute("COMMIT;")
            with pytest.raises(asyncio.CancelledError):
                await call
            await backend.submit(**_submit_args("after"))

            # Assert
            assert provider.client.in_transaction is False
        other.execute("BEGIN IMMEDIATE;")
        other.execute("COMMIT;")


async def test_job_sqlite_auto_migrate_off_reads_again_after_a_failed_read(
    provider: SQLiteProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `auto_migrate=False`, a failed read is tried again once due.

    Until then the store keeps the old order. The wait doubles after each
    read that fails.
    """
    # Arrange
    async with provider.job_backend() as migrating:
        await migrating.purge(limit=1)
    backend = provider.job_backend(auto_migrate=False)
    fetch = backend._fetch
    failures = [sqlite3.OperationalError("busy")] * 2

    async def flaky(conn: Any, key: str, **params: Any) -> Any:  # noqa: ANN401
        if key == "has_end_order" and failures:
            raise failures.pop()
        return await fetch(conn, key, **params)

    backend._fetch = flaky  # type: ignore[method-assign]
    times = [100.0, 104.0, 105.0, 114.0, 115.0]
    now = [0.0]
    monkeypatch.setattr("grelmicro.task.sqlite.monotonic", lambda: now[0])
    monkeypatch.setattr("grelmicro.task.sqlite.uniform", lambda _, b: b)
    orders: list[bool | None] = []

    # Act
    for time in times:
        now[0] = time
        await backend.purge(limit=1)
        orders.append(backend._ordered)

    # Assert
    assert orders == [False, False, False, False, True]


async def test_job_sqlite_open_on_a_borrowed_provider_raises_under_an_error_filter(
    provider: SQLiteProvider,
) -> None:
    """Under an error filter, an open on a borrowed provider raises.

    The provider stays open.
    """
    # Arrange
    await _table_before_end_order(provider)
    backend = provider.job_backend(auto_migrate=False)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(Grelmicro047Warning):
            await backend.__aenter__()

    # Assert
    assert provider._is_open() is True


async def test_job_sqlite_migration_cancelled_in_its_body_rolls_back(
    provider: SQLiteProvider,
) -> None:
    """A first job call cancelled while it migrates leaves no transaction."""
    # Arrange
    backend = provider.job_backend()
    started = asyncio.Event()

    async def hang(conn: object) -> None:  # noqa: ARG001
        started.set()
        await asyncio.Event().wait()

    backend._migrate_once = hang  # type: ignore[method-assign]
    call = asyncio.create_task(backend.purge(limit=1))
    await started.wait()

    # Act
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    # Assert
    assert provider.client.in_transaction is False
    assert backend._migrated is False


async def test_job_sqlite_migration_error_with_no_table_raises(
    provider: SQLiteProvider,
) -> None:
    """A migration that fails before the table exists fails the job call."""
    # Arrange
    backend = provider.job_backend()

    async def refuse(conn: object) -> None:  # noqa: ARG001
        msg = "not authorized"
        raise sqlite3.OperationalError(msg)

    backend._migrate_once = refuse  # type: ignore[method-assign]

    # Act
    with pytest.raises(sqlite3.OperationalError, match="not authorized"):
        await backend.purge(limit=1)

    # Assert
    assert backend._migrated is False


async def test_job_sqlite_stores_the_context_in_ascii(
    provider: SQLiteProvider,
) -> None:
    """Text outside ASCII is stored as an escape, as 0.45.7 stored it."""
    async with provider.job_backend() as backend:
        # Act
        await backend.submit(**_submit_args("j", context={"trace": "Zoë"}))

        # Assert
        rows = await provider.client.execute_fetchall(
            "SELECT context FROM grelmicro_jobs;"
        )
    assert [row[0] for row in rows] == ['{"trace":"Zo\\u00eb"}']
