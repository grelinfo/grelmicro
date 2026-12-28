"""Test what only the Postgres job backend promises."""

import asyncio
import inspect
import logging
import secrets
import warnings
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock
from urllib.parse import quote

import asyncpg
import pytest
from testcontainers.community.postgres import PostgresContainer

from grelmicro import Grelmicro
from grelmicro.coordination import Coordination
from grelmicro.errors import (
    Grelmicro047Warning,
    GrelmicroFutureWarning,
    SettingsValidationError,
)
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.task import JobStatus
from grelmicro.task import postgres as postgres_module
from grelmicro.task._protocol import Beat, JobBackend
from grelmicro.task.postgres import (
    _MIGRATE_RETRY_MAX,
    PostgresJobAdapter,
    _rows_affected,
)
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(30, func_only=True)]

NAME = "app:job"
LEASE = timedelta(seconds=30)
URL = "postgresql://test_user:test_password@test_host:1234/test_db"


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


def test_job_postgres_adapter_with_implicit_env_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    # Arrange
    monkeypatch.setenv("JOBS_POSTGRES_URL", URL)

    # Act
    backend = PostgresJobAdapter(env_prefix="JOBS_POSTGRES_")

    # Assert
    assert backend.provider.env_prefix == "JOBS_POSTGRES_"
    assert backend._owns_provider is True


def test_job_postgres_adapter_borrows_an_external_provider() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    # Arrange
    provider = PostgresProvider(URL)

    # Act
    backend = PostgresJobAdapter(provider=provider)

    # Assert
    assert backend.provider is provider
    assert backend._owns_provider is False


def test_job_postgres_provider_factory_returns_the_adapter() -> None:
    """`PostgresProvider.job_backend()` returns a bound adapter."""
    # Arrange
    provider = PostgresProvider(URL)

    # Act
    backend = provider.job_backend(table_name="jobs")

    # Assert
    assert isinstance(backend, PostgresJobAdapter)
    assert isinstance(backend, JobBackend)
    assert backend.provider is provider
    assert backend._table_name == "jobs"
    assert PostgresJobAdapter.scope == "cluster"


def test_job_postgres_coordination_resolves_the_job_store() -> None:
    """A `Coordination` on a `PostgresProvider` holds its jobs there."""
    # Arrange
    provider = PostgresProvider(URL)

    # Act
    coordination = Coordination(provider)

    # Assert
    assert isinstance(coordination.job_backend, PostgresJobAdapter)


def test_job_postgres_rebind_provider_borrows_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_rebind_provider` swaps the provider and marks it as not owned."""
    # Arrange
    monkeypatch.setenv("POSTGRES_URL", URL)
    backend = PostgresJobAdapter()
    other = PostgresProvider(URL)

    # Act
    backend._rebind_provider(other)

    # Assert
    assert backend.provider is other
    assert backend._owns_provider is False


@pytest.mark.parametrize("table_name", ["1jobs", "jobs; DROP", "jobs-x", ""])
def test_job_postgres_table_name_must_be_an_identifier(table_name: str) -> None:
    """A table name that is not a SQL identifier is refused."""
    # Act and assert
    with pytest.raises(SettingsValidationError, match="not a valid SQL"):
        PostgresJobAdapter(
            provider=PostgresProvider(URL), table_name=table_name
        )


def test_job_postgres_statements_name_the_table() -> None:
    """Every statement reads and writes the table the adapter was given."""
    # Act
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )

    # Assert
    for key, sql in backend._sql.items():
        assert "{" not in sql, key
        if key not in {"now", "lock_name"}:
            assert "my_jobs" in sql, key
    assert "grelmicro_jobs" not in " ".join(backend._sql.values())


def test_job_postgres_claim_skips_rows_another_move_holds() -> None:
    """Claims, reaps and purges pass over rows another transaction locked."""
    # Act
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))

    # Assert
    for key in ("claim", "catch_up_queue", "reap", "purge"):
        assert "FOR UPDATE SKIP LOCKED" in backend._sql[key], key


def test_job_postgres_rows_affected_parses_the_command_status() -> None:
    """The count comes from the last word of the command status."""
    # Act and assert
    assert _rows_affected("UPDATE 3") == 3  # noqa: PLR2004
    assert _rows_affected("DELETE 0") == 0
    assert _rows_affected("") == 0


async def test_job_postgres_owned_provider_is_opened_and_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When owned, the adapter opens and closes its provider."""
    # Arrange
    monkeypatch.setenv("POSTGRES_URL", URL)
    backend = PostgresJobAdapter()
    provider = MagicMock()
    provider.__aenter__ = AsyncMock()
    provider.__aexit__ = AsyncMock()
    backend._provider = provider

    # Act
    async with backend:
        pass

    # Assert
    provider.__aenter__.assert_awaited_once()
    provider.__aexit__.assert_awaited_once()


async def test_job_postgres_borrowed_provider_is_left_alone() -> None:
    """An external provider is neither opened nor closed by the adapter."""
    # Arrange
    provider = MagicMock(spec=PostgresProvider)
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    backend._provider = provider

    # Act
    async with backend:
        pass

    # Assert
    provider.__aenter__.assert_not_called()
    provider.__aexit__.assert_not_called()


async def test_job_postgres_calls_with_nothing_to_do_open_nothing() -> None:
    """A claim with no free slot and an empty beat need no connection."""
    # Arrange
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))

    # Act
    claimed = await backend.claim(slots={NAME: 0}, runner="r", lease=LEASE)
    replies = await backend.beat(runner="r", beats=[], lease=LEASE)

    # Assert
    assert (claimed, replies) == ([], [])


@pytest.fixture(scope="module")
def postgres_url() -> Generator[str]:
    """Start one Postgres for the module, and return its URL."""
    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


@pytest.fixture
async def provider(postgres_url: str) -> AsyncGenerator[PostgresProvider]:
    """Provide an open provider."""
    async with PostgresProvider(postgres_url) as postgres:
        yield postgres


@pytest.fixture
async def table_name(provider: PostgresProvider) -> AsyncGenerator[str]:
    """Return a table name of its own, and drop that table afterwards."""
    name = f"jobs_{secrets.token_hex(6)}"
    yield name
    await provider.client.execute(f"DROP TABLE IF EXISTS {name}")


async def _tables(provider: PostgresProvider) -> set[str]:
    """Return the tables of the current schema."""
    rows = await provider.client.fetch(
        "SELECT tablename FROM pg_tables WHERE schemaname = current_schema();"
    )
    return {row[0] for row in rows}


@pytest.mark.integration
async def test_job_postgres_app_with_no_job_creates_no_table(
    postgres_url: str, provider: PostgresProvider
) -> None:
    """A Postgres `Coordination` with no job adds no job table."""
    # Arrange
    before = await _tables(provider)
    micro = Grelmicro(
        uses=[
            Coordination(PostgresProvider(postgres_url, table_names="legacy"))
        ]
    )

    # Act
    async with micro:
        pass

    # Assert
    created = await _tables(provider) - before
    assert not any("jobs" in table for table in created)
    assert "grelmicro_jobs" not in created


@pytest.mark.integration
@pytest.mark.parametrize(
    "first_call",
    ["submit", "claim", "beat", "settle", "get", "cancel", "reap", "purge"],
)
async def test_job_postgres_first_job_call_creates_the_table(
    provider: PostgresProvider, table_name: str, first_call: str
) -> None:
    """Opening the adapter creates nothing, and its first job call does."""
    async with provider.job_backend(table_name=table_name) as backend:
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
        assert table_name not in opened
        assert table_name in await _tables(provider)


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_creates_no_table(
    provider: PostgresProvider, table_name: str
) -> None:
    """With `auto_migrate=False`, the schema is left to the app."""
    async with provider.job_backend(
        table_name=table_name, auto_migrate=False
    ) as backend:
        # Act and assert
        with pytest.raises(asyncpg.UndefinedTableError):
            await backend.submit(**_submit_args("j"))

    # Assert
    assert table_name not in await _tables(provider)


_SQL_SEQUENCE_COLUMN = """
    SELECT d.refobjid::regclass::text, a.attname
    FROM pg_depend AS d
    JOIN pg_attribute AS a
      ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
    WHERE d.objid = $1::text::regclass AND d.deptype = 'a';
"""
"""The table and column that own a sequence."""


@pytest.mark.integration
async def test_job_postgres_leaves_a_sequence_another_column_owns(
    provider: PostgresProvider, table_name: str
) -> None:
    """A sequence of its name that another table owns stays that table's.

    The store keeps the old order and warns, as when another relation
    takes the name.
    """
    # Arrange
    other = f"{table_name}_other"
    sequence = f"{table_name}__end_order_seq"
    client = provider.client
    await client.execute(f"CREATE TABLE {other} (id bigint)")
    await client.execute(f"CREATE SEQUENCE {sequence} OWNED BY {other}.id")
    try:
        # Act
        async with provider.job_backend(table_name=table_name) as backend:
            with pytest.warns(Grelmicro047Warning, match="another relation"):
                await backend.submit(**_submit_args("j"))
            ordered = backend._ordered

        # Assert
        owner = await client.fetch(_SQL_SEQUENCE_COLUMN, sequence)
        assert [tuple(row) for row in owner] == [(other, "id")]
        assert ordered is False
    finally:
        await client.execute(f"DROP TABLE IF EXISTS {table_name}, {other}")


@pytest.mark.integration
async def test_job_postgres_purge_deletes_up_to_its_limit(
    provider: PostgresProvider, table_name: str
) -> None:
    """With no expiry of its own, `purge` deletes ended jobs and counts them."""
    async with provider.job_backend(table_name=table_name) as backend:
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
        left = await provider.client.fetchval(
            f"SELECT count(*) FROM {table_name};"  # noqa: S608
        )
    assert (first, second, third) == (2, 1, 0)
    assert left == 0


@pytest.mark.integration
async def test_job_postgres_end_state_drops_payload_and_context(
    provider: PostgresProvider, table_name: str
) -> None:
    """An ended job keeps neither its arguments nor its context."""
    async with provider.job_backend(table_name=table_name) as backend:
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
        rows = await provider.client.fetch(
            f"SELECT payload, context FROM {table_name};"  # noqa: S608
        )
    assert [tuple(row) for row in rows] == [(None, None), (None, None)]


@pytest.mark.integration
async def test_job_postgres_payload_is_kept_byte_for_byte(
    provider: PostgresProvider, table_name: str
) -> None:
    """The payload is opaque text, so its spacing and key order survive."""
    # Arrange
    payload = '{"b":  1, "a": [ 2 ]}'
    async with provider.job_backend(table_name=table_name) as backend:
        await backend.submit(**_submit_args("j", payload=payload))

        # Act
        [claimed] = await backend.claim(
            slots={NAME: 1}, runner="r", lease=LEASE
        )

    # Assert
    assert claimed.payload == payload
    assert claimed.context == {"trace": "t"}


@pytest.mark.integration
async def test_job_postgres_tables_keep_their_jobs_apart(
    provider: PostgresProvider, table_name: str
) -> None:
    """Two adapters on one database with their own tables share no job."""
    other = f"{table_name}_b"
    try:
        async with (
            provider.job_backend(table_name=table_name) as first,
            provider.job_backend(table_name=other) as second,
        ):
            # Arrange
            await first.submit(**_submit_args("j"))

            # Act
            read = await second.get(name=NAME, job_id="j", owner=None)
            claimed = await second.claim(
                slots={NAME: 1}, runner="r", lease=LEASE
            )
    finally:
        await provider.client.execute(f"DROP TABLE IF EXISTS {other}")

    # Assert
    assert read is None
    assert claimed == []


@pytest.mark.integration
async def test_job_postgres_replicas_share_the_queue(
    postgres_url: str, provider: PostgresProvider, table_name: str
) -> None:
    """Replicas with their own pools never pass `max_queued` or share a job."""
    # Arrange
    replicas = [PostgresProvider(postgres_url) for _ in range(3)]
    async with (
        replicas[0] as a,
        replicas[1] as b,
        replicas[2] as c,
    ):
        backends = [
            p.job_backend(table_name=table_name) for p in (a, b, c, provider)
        ]

        # Act
        submitted = await asyncio.gather(
            *(
                backends[index % 4].submit(
                    **_submit_args(f"j{index}", max_queued=5)
                )
                for index in range(20)
            )
        )
        claimed = await asyncio.gather(
            *(
                backend.claim(slots={NAME: 2}, runner=f"r{index}", lease=LEASE)
                for index, backend in enumerate(backends)
            )
        )

    # Assert
    assert sum(s.record is not None for s in submitted) == 5  # noqa: PLR2004
    ids = [job.record.id for batch in claimed for job in batch]
    assert len(ids) == len(set(ids)) == 5  # noqa: PLR2004


@pytest.mark.integration
async def test_job_postgres_submit_racing_the_same_id_returns_the_stored_job(
    provider: PostgresProvider, table_name: str
) -> None:
    """A submit that loses the insert to another one reads back that job."""
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        await backend.submit(**_submit_args("warm"))
        async with provider.client.acquire() as conn:
            insert = conn.transaction()
            await insert.start()
            await conn.execute(
                f"INSERT INTO {table_name} "  # noqa: S608
                "(id, name, owner, status, version, payload, context, "
                "keep_us, created_at) VALUES ('j', $1, NULL, 'queued', 1, "
                "'{}', '{}', 3600000000, clock_timestamp());",
                NAME,
            )
            submit = asyncio.create_task(backend.submit(**_submit_args("j")))
            await asyncio.sleep(0.5)

            # Act
            await insert.commit()
            submitted = await submit

        # Assert
        read = await backend.get(name=NAME, job_id="j", owner=None)
    assert submitted.record is not None
    assert submitted.record == read
    assert submitted.started is False
    count = await provider.client.fetchval(
        f"SELECT count(*) FROM {table_name} WHERE id = 'j';"  # noqa: S608
    )
    assert count == 1


@pytest.mark.integration
async def test_job_postgres_submit_after_a_lock_wait_reads_the_clock_again(
    provider: PostgresProvider, table_name: str
) -> None:
    """A job that expired while a retried submit waited reads as gone."""
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        await backend.submit(**_submit_args("warm"))
        async with provider.client.acquire() as conn:
            insert = conn.transaction()
            await insert.start()
            await conn.execute(
                f"INSERT INTO {table_name} "  # noqa: S608
                "(id, name, owner, status, version, keep_us, created_at, "
                "started_at, finished_at, expires_at) VALUES ('j', $1, NULL, "
                "'succeeded', 2, 100000, clock_timestamp(), clock_timestamp(), "
                "clock_timestamp(), clock_timestamp() + interval '100 ms');",
                NAME,
            )
            submit = asyncio.create_task(backend.submit(**_submit_args("j")))
            await asyncio.sleep(0.5)

            # Act
            await insert.commit()
            submitted = await submit

    # Assert
    assert submitted.record is not None
    assert submitted.record.status is JobStatus.QUEUED


@pytest.mark.integration
async def test_job_postgres_list_never_shows_a_held_overdue_job_as_running(
    provider: PostgresProvider, table_name: str
) -> None:
    """A job that came due while another move held it lists `failed`.

    The list waits for that move, then ends the job.
    """
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        owned = {"owner": "alice", "start_as": "r"}
        await backend.submit(
            **_submit_args("early", lease=timedelta(milliseconds=50), **owned)
        )
        await backend.submit(
            **_submit_args("late", lease=timedelta(seconds=1), **owned)
        )
        await asyncio.sleep(0.2)
        async with (
            provider.client.acquire() as first,
            provider.client.acquire() as second,
        ):
            holds = []
            for conn, job_id in ((first, "early"), (second, "late")):
                hold = conn.transaction()
                await hold.start()
                await conn.execute(
                    f"SELECT 1 FROM {table_name} WHERE id = $1 FOR UPDATE;",  # noqa: S608
                    job_id,
                )
                holds.append(hold)
            listing = asyncio.create_task(
                backend.list(
                    name=NAME, owner="alice", status=None, limit=10, after=None
                )
            )
            await asyncio.sleep(1.2)

            # Act
            await holds[0].commit()
            await asyncio.sleep(0.3)
            await holds[1].commit()
            listed = await listing

    # Assert
    statuses = {record.id: record.status for record in listed.records}
    assert statuses == {"early": JobStatus.FAILED, "late": JobStatus.FAILED}


@pytest.mark.integration
@pytest.mark.parametrize("status", [None, JobStatus.FAILED])
async def test_job_postgres_list_ends_a_job_that_came_due_after_its_catch_up(
    provider: PostgresProvider,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
    status: JobStatus | None,
) -> None:
    """A job another move left past its lease after the catch-up lists `failed`.

    The list ends it in a second catch-up, as the other stores do.
    """
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        await backend.submit(**_submit_args("j", owner="alice"))
        catch_up_owner = backend._catch_up_owner
        moved = False

        async def catch_up_then_move(*args: Any) -> Any:  # noqa: ANN401
            nonlocal moved
            caught_up = await catch_up_owner(*args)
            if not moved:
                moved = True
                await provider.client.execute(
                    f"UPDATE {table_name} SET status = 'running', "  # noqa: S608
                    "runner = 'r', started_at = clock_timestamp(), "
                    "due_at = clock_timestamp() - interval '1 second', "
                    "run_by = clock_timestamp() + interval '1 hour' "
                    "WHERE id = 'j';"
                )
            return caught_up

        monkeypatch.setattr(backend, "_catch_up_owner", catch_up_then_move)

        # Act
        listed = await backend.list(
            name=NAME, owner="alice", status=status, limit=10, after=None
        )

    # Assert
    assert [record.status for record in listed.records] == [JobStatus.FAILED]
    assert listed.records[0].error == "Job lost"


@pytest.mark.integration
@pytest.mark.parametrize("status", [None, JobStatus.FAILED])
async def test_job_postgres_list_ends_a_job_that_came_due_during_its_read(
    provider: PostgresProvider,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
    status: JobStatus | None,
) -> None:
    """A job claimed after the catch-up and past `max_run` at the read lists `failed`."""
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        await backend.submit(**_submit_args("j", owner="alice"))
        catch_up_owner = backend._catch_up_owner
        moved = False

        async def catch_up_then_claim(*args: Any) -> Any:  # noqa: ANN401
            nonlocal moved
            caught_up = await catch_up_owner(*args)
            if not moved:
                moved = True
                await provider.client.execute(
                    f"UPDATE {table_name} SET status = 'running', "  # noqa: S608
                    "runner = 'r', started_at = clock_timestamp(), "
                    "due_at = run.at, run_by = run.at "
                    "FROM (SELECT clock_timestamp() + interval '50 ms' AS at) "
                    "AS run WHERE id = 'j';"
                )
                await asyncio.sleep(0.2)
            return caught_up

        monkeypatch.setattr(backend, "_catch_up_owner", catch_up_then_claim)

        # Act
        listed = await backend.list(
            name=NAME, owner="alice", status=status, limit=10, after=None
        )

    # Assert
    assert [record.status for record in listed.records] == [JobStatus.FAILED]
    assert listed.records[0].error == "Job not finished in time"


@pytest.mark.integration
async def test_job_postgres_list_retry_frees_its_locks_for_a_held_job(
    provider: PostgresProvider,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A list that reads its page again first lets go of the name it trimmed.

    A move that holds a job of the page and waits for that name goes on,
    and neither call fails.
    """
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        owned = {"owner": "alice", "max_kept_failed": 10}
        await backend.submit(
            **_submit_args(
                "ended", lease=timedelta(milliseconds=50), start_as="r", **owned
            )
        )
        await backend.submit(**_submit_args("held", **owned))
        await asyncio.sleep(0.2)
        trim = backend._trim
        moves: list[asyncio.Task[None]] = []

        async def hold_and_wait_for_the_name() -> None:
            async with provider.client.acquire() as conn, conn.transaction():
                await conn.execute(
                    f"SELECT 1 FROM {table_name} WHERE id = 'held' FOR UPDATE;"  # noqa: S608
                )
                held.set()
                await conn.execute(backend._sql["lock_name"], NAME)

        async def trim_then_hold(*args: Any) -> None:  # noqa: ANN401
            await trim(*args)
            if not moves:
                await provider.client.execute(
                    f"UPDATE {table_name} SET status = 'running', "  # noqa: S608
                    "runner = 'r', started_at = clock_timestamp(), "
                    "due_at = clock_timestamp() - interval '1 second', "
                    "run_by = clock_timestamp() + interval '1 hour' "
                    "WHERE id = 'held';"
                )
                moves.append(asyncio.create_task(hold_and_wait_for_the_name()))
                await held.wait()
                await asyncio.sleep(0.2)

        held = asyncio.Event()
        monkeypatch.setattr(backend, "_trim", trim_then_hold)

        # Act
        listed = await backend.list(
            name=NAME, owner="alice", status=None, limit=10, after=None
        )
        await moves[0]

    # Assert
    assert {record.id: record.status for record in listed.records} == {
        "ended": JobStatus.FAILED,
        "held": JobStatus.FAILED,
    }


@pytest.mark.integration
async def test_job_postgres_list_reads_only_the_jobs_it_scanned(
    provider: PostgresProvider, table_name: str
) -> None:
    """A job submitted while a list waits is neither ended nor shown by it.

    A later list shows it, past its `max_wait`, as `failed`.
    """
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        owned = {"owner": "alice", "start_as": "r"}
        await backend.submit(
            **_submit_args("held", lease=timedelta(milliseconds=50), **owned)
        )
        await asyncio.sleep(0.2)
        async with provider.client.acquire() as conn:
            hold = conn.transaction()
            await hold.start()
            await conn.execute(
                f"SELECT 1 FROM {table_name} WHERE id = $1 FOR UPDATE;",  # noqa: S608
                "held",
            )
            listing = asyncio.create_task(
                backend.list(
                    name=NAME, owner="alice", status=None, limit=10, after=None
                )
            )
            await asyncio.sleep(0.3)
            await backend.submit(
                **_submit_args(
                    "newer",
                    owner="alice",
                    max_wait=timedelta(milliseconds=50),
                )
            )
            await asyncio.sleep(0.2)

            # Act
            await hold.commit()
            listed = await listing
        later = await backend.list(
            name=NAME, owner="alice", status=None, limit=10, after=None
        )

    # Assert
    assert [record.id for record in listed.records] == ["held"]
    assert {record.id: record.status for record in later.records} == {
        "newer": JobStatus.FAILED,
        "held": JobStatus.FAILED,
    }


def test_job_postgres_refuses_a_table_name_that_cuts_an_index_name() -> None:
    """Postgres cuts names at 63 bytes, so a longer index name would collide."""
    # Arrange
    provider = PostgresProvider("postgresql://test:test@localhost:5432/test")

    # Act and assert
    PostgresJobAdapter(provider=provider, table_name="j" * 48)
    with pytest.raises(SettingsValidationError, match="48 characters"):
        PostgresJobAdapter(provider=provider, table_name="j" * 49)


def _schema_conn(schema: tuple[Any, ...]) -> MagicMock:
    """Return a connection whose schema read returns `schema`."""
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(return_value=schema)
    conn.fetchval = AsyncMock(return_value=True)
    conn.fetch = AsyncMock(return_value=[])
    return conn


def _logged_conn(
    schema: tuple[Any, ...], missing: list[str]
) -> tuple[MagicMock, list[str]]:
    """Return a connection whose schema read returns `schema`, and its log.

    The log holds each transaction's begin and end, and the first words of
    each statement. `missing` names the indexes the table lacks.
    """
    conn = _schema_conn(schema)

    async def fetch(sql: str, *_: object) -> list[tuple[str]]:
        if "relowner" in sql:
            return []
        return [(f"public.{name}",) for name in missing]

    conn.fetch = AsyncMock(side_effect=fetch)
    log: list[str] = []

    @asynccontextmanager
    async def transaction(**_: object) -> AsyncGenerator[None]:
        log.append("BEGIN")
        try:
            yield
        except BaseException:
            log.append("ROLLBACK")
            raise
        log.append("COMMIT")

    async def execute(sql: str, *_: object) -> None:
        log.append(" ".join(sql.split()[:6]))

    conn.transaction = transaction
    conn.execute = AsyncMock(side_effect=execute)
    return conn, log


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the pauses of a migration instead of sleeping."""
    taken: list[float] = []

    async def sleep(delay: float) -> None:
        taken.append(delay)

    monkeypatch.setattr("grelmicro.task.postgres.sleep", sleep)
    monkeypatch.setattr("grelmicro.task.postgres.uniform", lambda _, b: b)
    return taken


@pytest.mark.parametrize(
    ("schema", "missing"),
    [
        (
            (True, False, False, False, "app", False, "public"),
            "with no column 'end_order'",
        ),
        (
            (True, True, False, False, "app", False, "public"),
            "with no sequence 'my_jobs__end_order_seq'",
        ),
        (
            (True, True, True, False, "app", False, "public"),
            (
                "with no USAGE on sequence 'my_jobs__end_order_seq' or no "
                "SELECT and UPDATE on column 'end_order' for role 'app'"
            ),
        ),
    ],
    ids=["column", "sequence", "privilege"],
)
async def test_job_postgres_auto_migrate_off_warns_on_a_table_without_end_order(
    schema: tuple[bool, bool, bool, bool, str, bool, str | None], missing: str
) -> None:
    """With `auto_migrate=False`, the first job call warns at the build line.

    The warning names what is missing and the SQL that adds it.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    built_at = _line() - 3

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._check_schema(_schema_conn(schema))

    # Assert
    assert len(without_resource_warnings(caught)) == 1
    assert (
        first_warning(caught, Grelmicro047Warning).filename,
        first_warning(caught, Grelmicro047Warning).lineno,
    ) == (__file__, built_at)
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert message.startswith(
        "`PostgresJobAdapter(auto_migrate=False)` on the job table "
        f"'my_jobs' {missing} raises `SettingsValidationError` from 0.47.0."
    )
    assert message.endswith(
        "`auto_migrate=True`:\n"
        "BEGIN;\n"
        "ALTER TABLE public.my_jobs ADD COLUMN IF NOT EXISTS end_order BIGINT;\n"
        "CREATE SEQUENCE IF NOT EXISTS public.my_jobs__end_order_seq;\n"
        "DO $m$ BEGIN EXECUTE format('ALTER SEQUENCE %s OWNER TO %I', "
        "'public.my_jobs__end_order_seq', (SELECT pg_get_userbyid(relowner) "
        "FROM pg_class WHERE oid = 'public.my_jobs'::regclass)); END $m$;\n"
        "ALTER SEQUENCE public.my_jobs__end_order_seq "
        "OWNED BY public.my_jobs.end_order;\n"
        "SELECT setval('public.my_jobs__end_order_seq', max(end_order)) "
        "FROM public.my_jobs "
        "HAVING max(end_order) >= "
        "(SELECT last_value FROM public.my_jobs__end_order_seq);\n"
        "GRANT SELECT (end_order), UPDATE (end_order) ON public.my_jobs "
        "TO app;\n"
        "GRANT USAGE ON SEQUENCE public.my_jobs__end_order_seq TO app;\n"
        "COMMIT;"
    )
    assert backend._ordered is False


@pytest.mark.parametrize(
    ("schema", "ordered"),
    [
        ((False, False, False, False, "app", False, None), None),
        ((True, True, True, True, "app", False, "public"), True),
    ],
    ids=["none", "full"],
)
async def test_job_postgres_auto_migrate_off_reads_a_table_it_can_use(
    schema: tuple[bool, bool, bool, bool, str, bool, str | None],
    ordered: bool | None,  # noqa: FBT001
) -> None:
    """With no job table yet, or one with `end_order`, the read warns nothing."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), auto_migrate=False
    )

    # Act
    await backend._check_schema(_schema_conn(schema))

    # Assert
    assert backend._ordered is ordered


def _open_provider(conn: MagicMock) -> MagicMock:
    """Return an open provider whose pool hands out `conn`."""
    provider = MagicMock()
    provider._is_open.return_value = True
    provider.__aenter__ = AsyncMock()
    provider.__aexit__ = AsyncMock()
    provider.client.acquire.return_value.__aenter__.return_value = conn
    return provider


async def test_job_postgres_auto_migrate_off_warns_at_open_with_an_open_provider() -> (
    None
):
    """A store on an open provider reads the schema when it opens."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    backend._provider = _open_provider(
        _schema_conn((True, False, False, False, "app", False, "public"))
    )

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend.__aenter__()

    # Assert
    assert len(without_resource_warnings(caught)) == 1
    assert backend._ordered is False


async def test_job_postgres_auto_migrate_off_raises_at_open_under_an_error_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under an error filter the open fails, and closes the provider it opened."""
    # Arrange
    monkeypatch.setenv("POSTGRES_URL", URL)
    backend = PostgresJobAdapter(auto_migrate=False)
    provider = _open_provider(
        _schema_conn((True, False, False, False, "app", False, "public"))
    )
    backend._provider = provider

    # Act
    with pytest.raises(Grelmicro047Warning):
        await backend.__aenter__()

    # Assert
    provider.__aexit__.assert_awaited_once()


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_raises_once_when_entered_first(
    postgres_url: str, provider: PostgresProvider, table_name: str
) -> None:
    """Entered before its provider, the store reads the table at its first call.

    Under an error filter that call raises, and the next ones run in the
    old order.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    late = PostgresProvider(postgres_url)
    backend = late.job_backend(table_name=table_name, auto_migrate=False)

    async with backend, late:
        # Act
        with pytest.raises(Grelmicro047Warning):
            await backend.purge(limit=1)
        purged = await backend.purge(limit=1)

    # Assert
    assert purged == 0
    assert backend._ordered is False


@pytest.mark.parametrize("auto_migrate", [True, False])
async def test_job_postgres_enters_before_its_provider(
    auto_migrate: bool,  # noqa: FBT001
) -> None:
    """A store that borrows its provider opens before the provider does."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), auto_migrate=auto_migrate
    )

    # Act
    async with backend:
        pass

    # Assert
    assert backend._ordered is None


async def test_job_postgres_migration_adds_the_column_and_its_sequence() -> (
    None
):
    """Widening an older table builds no index, so its lock stays short.

    The caps read the index the table already has.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [
        " ".join(str(call.args[0]).split()[:6])
        for call in conn.execute.await_args_list
    ]
    assert executed[4:] == [
        "ALTER TABLE public.my_jobs ADD COLUMN IF",
        "CREATE SEQUENCE IF NOT EXISTS public.my_jobs__end_order_seq;",
        "ALTER SEQUENCE public.my_jobs__end_order_seq OWNED BY public.my_jobs.end_order;",
    ]
    assert not any("end_order" in sql and "INDEX" in sql for sql in executed)
    assert backend._ordered is True


async def test_job_postgres_migration_moves_the_sequence_to_the_table_owner() -> (
    None
):
    """A sequence with another owner than its table takes that owner first."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))
    conn.fetch = AsyncMock(
        side_effect=lambda sql, *_: [('"owners"',)] if "relowner" in sql else []
    )

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert executed[6:8] == [
        'ALTER SEQUENCE public.my_jobs__end_order_seq OWNER TO "owners";',
        (
            "ALTER SEQUENCE public.my_jobs__end_order_seq "
            "OWNED BY public.my_jobs.end_order;"
        ),
    ]
    assert not any(sql.startswith("DO ") for sql in executed)


async def test_job_postgres_migration_warns_when_the_sequence_name_is_taken() -> (
    None
):
    """A relation that is not the sequence holds its name, so the store warns.

    It runs no statement on that relation and keeps the old order.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, True, False, False, "app", True, "public"))

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert not any("SEQUENCE" in sql or "setval" in sql for sql in executed)
    assert str(first_warning(caught, Grelmicro047Warning).message).startswith(
        "`PostgresJobAdapter()` on the job table 'my_jobs' whose sequence "
        "name 'my_jobs__end_order_seq' another relation takes raises "
        "`SettingsValidationError` from 0.47.0."
    )
    assert "Rename the job table or that relation." in str(
        first_warning(caught, Grelmicro047Warning).message
    )
    assert backend._migrated is True
    assert backend._ordered is False


async def test_job_postgres_auto_migrate_off_warns_when_the_sequence_name_is_taken() -> (
    None
):
    """With `auto_migrate=False`, the same name taken warns the same way."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._check_schema(
            _schema_conn((True, True, False, False, "app", True, "public"))
        )

    # Assert
    assert str(first_warning(caught, Grelmicro047Warning).message).startswith(
        "`PostgresJobAdapter(auto_migrate=False)` on the job table 'my_jobs' "
        "whose sequence name 'my_jobs__end_order_seq' another relation takes"
    )
    assert backend._ordered is False


async def test_job_postgres_migration_waits_for_locks_on_a_new_table() -> None:
    """With no table yet, the migration waits for its locks with no limit.

    Creating a new table holds up no writer, so a first call on a new
    database never gives up, even under a `lock_timeout` the server sets.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((False, False, False, True, "app", False, None))

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert executed[:2] == [
        "SET LOCAL lock_timeout = 0;",
        "SELECT pg_advisory_xact_lock(hashtext($1))",
    ]
    assert not any("100ms" in sql for sql in executed)
    assert backend._migrated is True


async def test_job_postgres_migration_checks_the_table_under_its_lock() -> None:
    """A table another replica created during the wait for the lock is busy.

    The migration reads the schema again once it holds the lock, so it
    takes the short lock timeout on the table that now exists.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    created = (True, True, True, True, "app", False, "public")
    conn = _schema_conn(created)
    conn.fetchrow = AsyncMock(
        side_effect=[
            (False, False, False, True, "app", False, None),
            created,
            created,
        ]
    )

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert executed[2] == "SET LOCAL lock_timeout = '100ms';"
    assert backend._migrated is True


async def test_job_postgres_one_migration_runs_at_a_time() -> None:
    """Two first calls migrate once, and a slow one never undoes the other.

    The second call waits for the first, then finds the store migrated.
    """
    # Arrange
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    entered = asyncio.Event()
    release = asyncio.Event()
    runs = 0

    async def migrate(conn: object) -> None:  # noqa: ARG001
        nonlocal runs
        runs += 1
        entered.set()
        await release.wait()
        backend._migrated = True
        backend._use(ordered=True)

    backend._migrate = migrate  # type: ignore[method-assign]
    provider = MagicMock()
    provider.client.acquire.return_value.__aenter__.return_value = MagicMock(
        fetchval=AsyncMock(), execute=AsyncMock()
    )
    backend._provider = provider

    async def call() -> None:
        async with backend._transaction():
            pass

    # Act
    async with asyncio.TaskGroup() as group:
        group.create_task(call())
        await entered.wait()
        group.create_task(call())
        await asyncio.sleep(0)
        release.set()

    # Assert
    assert runs == 1
    assert backend._ordered is True


async def test_job_postgres_first_calls_queued_on_a_round_that_gives_up_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calls queued behind a first round that gives up wait for the retry.

    They never start a round of their own before it is due.
    """
    # Arrange
    monkeypatch.setattr("grelmicro.task.postgres.monotonic", lambda: 100.0)
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    entered = asyncio.Event()
    release = asyncio.Event()
    runs = 0

    async def migrate(conn: object) -> None:  # noqa: ARG001
        nonlocal runs
        runs += 1
        entered.set()
        await release.wait()
        backend._use(ordered=False)
        backend._migrate_after = 105.0

    backend._migrate = migrate  # type: ignore[method-assign]
    provider = MagicMock()
    provider.client.acquire.return_value.__aenter__.return_value = MagicMock(
        fetchval=AsyncMock(), execute=AsyncMock()
    )
    backend._provider = provider

    async def call() -> None:
        async with backend._transaction():
            pass

    # Act
    async with asyncio.TaskGroup() as group:
        group.create_task(call())
        await entered.wait()
        group.create_task(call())
        group.create_task(call())
        await asyncio.sleep(0)
        release.set()

    # Assert
    assert runs == 1


async def test_job_postgres_migration_that_gives_up_keeps_a_migrated_store() -> (
    None
):
    """A migration that gives up never turns a migrated store back."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    backend._migrated = True
    backend._use(ordered=True)
    conn = _schema_conn((True, False, False, True, "app", False, "public"))
    conn.execute = AsyncMock(side_effect=asyncpg.LockNotAvailableError)

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._ordered is True
    assert backend._migrate_after == 0.0


async def test_job_postgres_migration_gives_up_on_a_busy_table(
    caplog: pytest.LogCaptureFixture, pauses: list[float]
) -> None:
    """A table lock not granted in a few quick tries leaves the old order.

    Each try sets a short `lock_timeout` first, so the calls queued behind
    it wait at most that long. The call that tried runs on, and the
    migration runs again later.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [call.args[0] for call in conn.execute.await_args_list]
    assert executed[1].startswith("SELECT pg_advisory_xact_lock")
    assert executed[2] == "SET LOCAL lock_timeout = '100ms';"
    assert [sql for sql in executed if sql.startswith("ALTER TABLE")] == [
        executed[4]
    ] * 3
    assert pauses == [0.05, 0.1]
    assert backend._migrated is False
    assert backend._ordered is False
    assert backend._migrate_after > 0
    assert "my_jobs" in _logged(caplog)


async def test_job_postgres_migration_tries_again_quickly(
    pauses: list[float],
) -> None:
    """A lock not granted at once is tried again after a short pause."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))
    busy = iter([True, False])

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE") and next(busy):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    assert pauses == [0.05]
    assert backend._migrated is True
    assert backend._ordered is True


async def test_job_postgres_migration_backs_off_after_each_busy_round(
    monkeypatch: pytest.MonkeyPatch, pauses: list[float]
) -> None:
    """Each round that gives up doubles the wait before the next one.

    The wait starts at 5 seconds and stops growing at 10 minutes.
    """
    # Arrange
    monkeypatch.setattr("grelmicro.task.postgres.monotonic", lambda: 0.0)
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    waits = []
    for _ in range(10):
        await backend._migrate(conn)
        waits.append(backend._migrate_after)

    # Assert
    assert waits == [5, 10, 20, 40, 80, 160, 320, 600, 600, 600]
    assert pauses == [0.05, 0.1] * 10


@pytest.mark.usefixtures("pauses")
async def test_job_postgres_missing_table_lets_the_next_call_migrate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A job call that finds no table runs the migration on the next call.

    A round whose schema reads all timed out gave up without knowing that
    the table is missing, so its wait would fail every job call until the
    next round.
    """
    # Arrange
    monkeypatch.setattr("grelmicro.task.postgres.monotonic", lambda: 100.0)
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn(())
    conn.fetchrow = AsyncMock(side_effect=TimeoutError)

    async def execute(sql: str, *_: object) -> None:
        if "FOR UPDATE" in sql:
            raise asyncpg.UndefinedTableError

    conn.execute = AsyncMock(side_effect=execute)
    backend._provider = _pool_of_one(conn)

    # Act
    with pytest.raises(asyncpg.UndefinedTableError):
        async with backend._transaction(ids=["j"]):
            pass

    # Assert
    assert backend._due(100.0)


async def test_job_postgres_migration_backoff_never_overflows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A round after a great many that gave up still waits 10 minutes."""
    # Arrange
    monkeypatch.setattr("grelmicro.task.postgres.monotonic", lambda: 0.0)
    monkeypatch.setattr("grelmicro.task.postgres.uniform", lambda _, b: b)
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    backend._migrate_rounds = 5000
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    # Act
    await backend._give_up(conn, TimeoutError())

    # Assert
    assert backend._migrate_after == _MIGRATE_RETRY_MAX


async def test_job_postgres_migration_ensures_a_missing_index() -> None:
    """A migrated table without one of its indexes takes the DDL again.

    The index is created under the same short `lock_timeout`.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, True, True, True, "app", False, "public"))
    conn.fetchval = AsyncMock(return_value=False)
    conn.fetch = AsyncMock(return_value=[("public.my_jobs_kept_idx",)])

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [call.args[0] for call in conn.execute.await_args_list]
    assert executed[-2] == "SET LOCAL lock_timeout = '100ms';"
    assert "my_jobs_kept_idx" in executed[-1]
    conn.fetchval.assert_awaited_once_with(
        ANY,
        [
            "public.my_jobs_queue_idx",
            "public.my_jobs_due_at_idx",
            "public.my_jobs_expires_at_idx",
            "public.my_jobs_owner_idx",
            "public.my_jobs_kept_idx",
        ],
    )
    assert backend._migrated is True
    assert backend._ordered is True


async def test_job_postgres_migration_adds_the_column_before_any_index() -> (
    None
):
    """The column commits first, then each missing index in its own step.

    So a busy table never holds up writes behind an index build that a
    lock wait later rolls back.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn, log = _logged_conn(
        (True, False, False, True, "app", False, "public"),
        ["my_jobs_owner_idx", "my_jobs_kept_idx"],
    )

    # Act
    await backend._migrate(conn)

    # Assert
    column = log.index("ALTER TABLE public.my_jobs ADD COLUMN IF")
    first = log.index("CREATE INDEX IF NOT EXISTS my_jobs_owner_idx")
    assert not any(line.startswith("CREATE INDEX") for line in log[:column])
    assert log[column:first].count("COMMIT") == 1
    assert log[first - 4 : first + 2] == [
        "BEGIN",
        "SET LOCAL lock_timeout = 0;",
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        "SET LOCAL lock_timeout = '100ms';",
        "CREATE INDEX IF NOT EXISTS my_jobs_owner_idx",
        "COMMIT",
    ]
    assert log[first + 2 :] == [
        "BEGIN",
        "SET LOCAL lock_timeout = 0;",
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        "SET LOCAL lock_timeout = '100ms';",
        "CREATE INDEX IF NOT EXISTS my_jobs_kept_idx",
        "COMMIT",
    ]
    assert backend._migrated is True


async def test_job_postgres_index_that_waits_too_long_keeps_the_column(
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A lock wait on an index build never rolls back the column."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn, log = _logged_conn(
        (True, False, False, True, "app", False, "public"), ["my_jobs_kept_idx"]
    )
    run = conn.execute.side_effect

    async def execute(sql: str, *args: object) -> None:
        await run(sql, *args)
        if sql.lstrip().startswith("CREATE INDEX"):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    column = log.index("ALTER TABLE public.my_jobs ADD COLUMN IF")
    index = log.index("CREATE INDEX IF NOT EXISTS my_jobs_kept_idx")
    assert "ROLLBACK" not in log[column:index]
    assert log[index + 1] == "ROLLBACK"
    assert backend._migrated is False


async def test_job_postgres_migration_error_keeps_the_old_order(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A migration that fails on a table that exists keeps the store running.

    It logs the error, warns with the SQL that adds what is missing, and the
    store keeps the jobs with the latest end time, as 0.45 did.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            message = "must be owner of table my_jobs"
            raise asyncpg.InsufficientPrivilegeError(message)

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._migrate(conn)

    # Assert
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert message.startswith(
        "`PostgresJobAdapter()` on the job table 'my_jobs' with no column "
        "'end_order' raises `SettingsValidationError` from 0.47.0."
    )
    assert "ALTER TABLE public.my_jobs ADD COLUMN" in message
    assert "my_jobs" in _logged(caplog)
    assert backend._migrated is True
    assert backend._ordered is False


async def test_job_postgres_migration_error_on_a_new_table_raises() -> None:
    """A table that cannot be created fails the call, as in 0.45."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((False, False, False, False, "app", False, None))
    conn.execute = AsyncMock(side_effect=asyncpg.InsufficientPrivilegeError)

    # Act / Assert
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        await backend._migrate(conn)


async def test_job_postgres_migration_that_times_out_gives_up_for_a_while(
    pauses: list[float],
) -> None:
    """A command timeout on a busy table is a lock not granted in time.

    The migration tries again after a short pause, then gives up for a
    while, and the call runs with the old order.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            raise TimeoutError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    assert pauses == [0.05, 0.1]
    assert backend._migrated is False
    assert backend._ordered is False
    assert backend._migrate_after > 0


async def test_job_postgres_migration_that_times_out_with_no_table_raises(
    pauses: list[float],  # noqa: ARG001
) -> None:
    """With no table, a command timeout fails the call, as in 0.45."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((False, False, False, False, "app", False, None))
    conn.execute = AsyncMock(side_effect=TimeoutError)

    # Act / Assert
    with pytest.raises(TimeoutError):
        await backend._migrate(conn)


async def test_job_postgres_index_that_fails_keeps_the_order_and_logs_its_sql(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An index that fails to build after the column keeps the new order.

    The store logs the error and the SQL that builds the index.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    old = (True, False, False, True, "app", False, "public")
    done = (True, True, True, True, "app", False, "public")
    conn, _ = _logged_conn(old, ["my_jobs_kept_idx"])
    reads = iter([old, old])
    conn.fetchrow = AsyncMock(side_effect=lambda *_: next(reads, done))
    run = conn.execute.side_effect

    async def execute(sql: str, *args: object) -> None:
        await run(sql, *args)
        if sql.lstrip().startswith("CREATE INDEX"):
            message = "must be owner of table my_jobs"
            raise asyncpg.InsufficientPrivilegeError(message)

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await backend._migrate(conn)

    # Assert
    assert "must be owner of table my_jobs" in _logged(caplog)
    assert "CREATE INDEX IF NOT EXISTS my_jobs_kept_idx" in _logged(caplog)
    assert backend._migrated is True
    assert backend._ordered is True


@pytest.mark.parametrize(
    "busy",
    [
        pytest.param(TimeoutError, id="command_timeout"),
        pytest.param(
            lambda: asyncpg.QueryCanceledError("statement timeout"),
            id="statement_timeout",
        ),
    ],
)
async def test_job_postgres_migration_retries_a_probe_that_times_out(
    pauses: list[float],
    busy: Any,  # noqa: ANN401
) -> None:
    """A schema read that times out is tried again, and fails no call."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    old = (True, False, False, True, "app", False, "public")
    done = (True, True, True, True, "app", False, "public")
    conn = _schema_conn(old)
    reads = iter([busy(), old, old])

    async def fetchrow(*_: object) -> object:
        read = next(reads, done)
        if isinstance(read, Exception):
            raise read
        return read

    conn.fetchrow = AsyncMock(side_effect=fetchrow)

    # Act
    await backend._migrate(conn)

    # Assert
    assert pauses == [0.05]
    assert backend._migrated is True
    assert backend._ordered is True


async def test_job_postgres_migration_whose_probes_always_time_out_fails_no_call(
    pauses: list[float],  # noqa: ARG001
) -> None:
    """Schema reads that keep timing out leave the old order for a while."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))
    conn.fetchrow = AsyncMock(side_effect=TimeoutError)

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._migrated is False
    assert backend._ordered is False
    assert backend._migrate_after > 0


async def test_job_postgres_migration_gives_up_on_a_statement_timeout(
    pauses: list[float],
) -> None:
    """A statement the server cancels on its timeout is a busy table."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app", False, "public"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            message = "canceling statement due to statement timeout"
            raise asyncpg.QueryCanceledError(message)

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    assert pauses == [0.05, 0.1]
    assert backend._migrated is False
    assert backend._migrate_after > 0


async def test_job_postgres_index_that_stays_busy_logs_its_name_and_sql(
    caplog: pytest.LogCaptureFixture,
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A round that gives up on an index names it and logs its SQL."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    old = (True, False, False, True, "app", False, "public")
    done = (True, True, True, True, "app", False, "public")
    conn, _ = _logged_conn(old, ["my_jobs_kept_idx"])
    conn.fetchval = AsyncMock(return_value=False)
    reads = iter([old, old])
    conn.fetchrow = AsyncMock(side_effect=lambda *_: next(reads, done))
    run = conn.execute.side_effect

    async def execute(sql: str, *args: object) -> None:
        await run(sql, *args)
        if sql.lstrip().startswith("CREATE INDEX"):
            message = "canceling statement due to lock timeout"
            raise asyncpg.LockNotAvailableError(message)

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    assert "my_jobs_kept_idx" in _logged(caplog)
    assert "CREATE INDEX IF NOT EXISTS my_jobs_kept_idx" in _logged(caplog)
    assert backend._ordered is True


async def test_job_postgres_warning_sql_quotes_a_schema_with_a_quote() -> None:
    """A schema with a quote in its name stays one literal in the SQL."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    conn = _schema_conn((True, False, False, False, "app", False, '"O\'Brien"'))

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._check_schema(conn)

    # Assert
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert "'\"O''Brien\".my_jobs'::regclass" in message
    assert "setval('\"O''Brien\".my_jobs__end_order_seq'" in message


@pytest.mark.parametrize(
    "schema",
    ['"tenant$$east"', '"tenant$$east$m$"', '"tenant  east"'],
    ids=["dollars", "tag", "spaces"],
)
async def test_job_postgres_warning_sql_keeps_an_odd_schema_name_whole(
    schema: str,
) -> None:
    """The SQL keeps a schema name with `$$` or two spaces as it is.

    The `DO` block takes a dollar quote that the names never hold.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    conn = _schema_conn((True, False, False, False, "app", False, schema))

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._check_schema(conn)

    # Assert
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"ALTER TABLE {schema}.my_jobs ADD COLUMN" in message
    [block] = [line for line in message.splitlines() if line.startswith("DO ")]
    tag = block.split()[1]
    assert block.endswith(f"END {tag};")
    assert tag not in schema
    assert block.startswith(f"DO {tag} BEGIN")


async def test_job_postgres_index_log_keeps_a_schema_name_with_two_spaces(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SQL logged for a missing index keeps the spaces of a schema name."""
    # Arrange
    schema = '"tenant  east"'
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    backend._schema_name = schema
    conn = MagicMock()
    conn.fetch = AsyncMock(return_value=[(f"{schema}.my_jobs_kept_idx",)])

    # Act
    await backend._log_missing_indexes(conn)

    # Assert
    assert f"ON {schema}.my_jobs" in _logged(caplog)


class _FlakyConn:
    """A connection to an old job table that fails one or more of its calls.

    Calls are counted from 0. The call `fail_at`, and every later one when
    `persist` is set, raises `error`. The table lacks `end_order` and the
    kept index until the migration adds them.
    """

    def __init__(
        self, error: BaseException | None, fail_at: int, *, persist: bool
    ) -> None:
        self.error, self.fail_at, self.persist = error, fail_at, persist
        self.calls = 0
        self.column = self.index = False
        self.terminated = 0

    def terminate(self) -> None:
        self.terminated += 1

    def _call(self) -> None:
        index, self.calls = self.calls, self.calls + 1
        if self.error is not None and (
            index == self.fail_at or (self.persist and index > self.fail_at)
        ):
            raise self.error

    @asynccontextmanager
    async def transaction(self, **_: object) -> AsyncGenerator[None]:
        self._call()
        yield

    async def execute(self, sql: str, *_: object) -> str:
        self._call()
        if "OWNED BY" in sql and sql.startswith("ALTER SEQUENCE"):
            self.column = True
        if "_kept_idx" in sql:
            self.index = True
        return ""

    async def fetchrow(self, *_: object) -> tuple[Any, ...]:
        self._call()
        done = self.column
        return (True, done, done, True, "app", False, "public")

    async def fetchval(self, *_: object) -> bool:
        self._call()
        return self.index

    async def fetch(self, sql: str, *_: object) -> list[tuple[str]]:
        self._call()
        if "relowner" in sql or self.index:
            return []
        return [("public.my_jobs_kept_idx",)]


_ERRORS = [
    pytest.param(lambda: asyncpg.LockNotAvailableError("lock"), id="lock"),
    pytest.param(lambda: asyncpg.QueryCanceledError("cancel"), id="cancel"),
    pytest.param(TimeoutError, id="timeout"),
    pytest.param(
        lambda: asyncpg.InsufficientPrivilegeError("denied"), id="privilege"
    ),
    pytest.param(
        lambda: asyncpg.UndefinedFunctionError("no function"), id="function"
    ),
    pytest.param(lambda: asyncpg.InterfaceError("closed"), id="interface"),
    pytest.param(lambda: OSError("reset"), id="os"),
    pytest.param(lambda: RuntimeError("anything"), id="other"),
]
"""Every kind of error a migration step can raise."""


@pytest.mark.parametrize("persist", [False, True], ids=["once", "from-then-on"])
@pytest.mark.parametrize("error", _ERRORS)
async def test_job_postgres_migration_error_at_any_step_fails_no_call(
    caplog: pytest.LogCaptureFixture,
    pauses: list[float],  # noqa: ARG001
    error: Any,  # noqa: ANN401
    *,
    persist: bool,
) -> None:
    """No error at any step of the migration reaches the job call.

    The table exists, so the worst case is the old order, and a log.
    """
    # Arrange
    clean: Any = _FlakyConn(None, 0, persist=False)
    await PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )._migrate(clean)
    assert clean.column
    assert clean.index

    for fail_at in range(clean.calls):
        backend = PostgresJobAdapter(
            provider=PostgresProvider(URL), table_name="my_jobs"
        )
        conn: Any = _FlakyConn(error(), fail_at, persist=persist)
        caplog.clear()

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Grelmicro047Warning)
            await backend._migrate(conn)

        # Assert
        assert backend._ordered in (True, False), fail_at
        assert backend._ordered is False or conn.column, fail_at
        if persist:
            assert backend._ordered is False, fail_at
            assert "my_jobs" in _logged(caplog), fail_at


@pytest.mark.parametrize("error", _ERRORS)
async def test_job_postgres_schema_read_error_fails_no_call(
    caplog: pytest.LogCaptureFixture,
    error: Any,  # noqa: ANN401
) -> None:
    """With `auto_migrate=False`, a schema read that fails keeps the old order."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )

    # Act
    conn: Any = _FlakyConn(error(), 0, persist=True)
    await backend._check_schema(conn)

    # Assert
    assert backend._ordered is False
    assert "ALTER TABLE my_jobs ADD COLUMN IF NOT EXISTS end_order" in (
        _logged(caplog)
    )
    assert "CREATE INDEX IF NOT EXISTS my_jobs_kept_idx" in _logged(caplog)


async def test_job_postgres_give_up_logs_the_sql_of_the_column(
    caplog: pytest.LogCaptureFixture,
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A round that gives up on a table without `end_order` logs its SQL."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn: Any = _FlakyConn(
        asyncpg.LockNotAvailableError("lock"), 1, persist=True
    )

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._ordered is False
    sql = _logged(caplog).split("Run this SQL:\n")[1]
    assert sql.startswith(
        "BEGIN;\n"
        "ALTER TABLE public.my_jobs ADD COLUMN IF NOT EXISTS end_order BIGINT;"
    )
    assert (
        "GRANT USAGE ON SEQUENCE public.my_jobs__end_order_seq TO app;" in sql
    )
    assert "CREATE INDEX IF NOT EXISTS my_jobs_kept_idx" in sql


class _Pool:
    """A pool that holds one connection, and replaces it once closed."""

    def __init__(self, *conns: Any) -> None:  # noqa: ANN401
        self.conns = list(conns)

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[Any]:
        conn = self.conns[0]
        try:
            yield conn
        finally:
            if getattr(conn, "closed", False):
                self.conns.pop(0)


class _ClosingConn(_FlakyConn):
    """A connection that the server closes at its call `fail_at`."""

    def __init__(self, fail_at: int) -> None:
        super().__init__(
            asyncpg.ConnectionDoesNotExistError("closed"), fail_at, persist=True
        )
        self.closed = False

    def _call(self) -> None:
        try:
            super()._call()
        except asyncpg.ConnectionDoesNotExistError:
            self.closed = True
            raise


class _ReleaseFails:
    """A pool whose first release fails, as a reset that times out does."""

    def __init__(self, first: Any, fresh: Any) -> None:  # noqa: ANN401
        self.conns = [first, fresh]
        self.terminated: list[Any] = []

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[Any]:
        conn = self.conns[0]
        yield conn
        if conn is not self.conns[-1]:
            self.conns.pop(0)
            msg = "reset timed out"
            raise TimeoutError(msg)


async def test_job_postgres_release_that_fails_after_the_migration_fails_no_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A migration connection the pool fails to release runs no job.

    It is terminated, and the job call takes a fresh connection.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    first = _FlakyConn(None, 0, persist=False)
    fresh = _FlakyConn(None, 0, persist=False)
    provider = MagicMock()
    provider._is_open.return_value = True
    provider.client = _ReleaseFails(first, fresh)
    backend._provider = provider

    # Act
    async with backend._transaction() as (conn, _):
        pass

    # Assert
    assert conn is fresh
    assert first.terminated == 1
    assert backend._ordered is True
    assert "reset timed out" in _logged(caplog)


async def test_job_postgres_job_call_runs_on_a_fresh_connection_after_a_close(
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A connection the server closes during the migration runs no job.

    The job call takes another connection from the pool.
    """
    # Arrange
    clean: Any = _FlakyConn(None, 0, persist=False)
    await PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )._migrate(clean)

    for fail_at in range(1, clean.calls):
        backend = PostgresJobAdapter(
            provider=PostgresProvider(URL), table_name="my_jobs"
        )
        dead = _ClosingConn(fail_at)
        fresh = _FlakyConn(None, 0, persist=False)
        provider = MagicMock()
        provider._is_open.return_value = True
        provider.client = _Pool(dead, fresh)
        backend._provider = provider

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Grelmicro047Warning)
            async with backend._transaction() as (conn, _):
                pass

        # Assert
        assert dead.closed, fail_at
        assert conn is fresh, fail_at


async def test_job_postgres_auto_migrate_off_reads_again_after_a_failed_read(
    monkeypatch: pytest.MonkeyPatch,
    pauses: list[float],  # noqa: ARG001
) -> None:
    """With `auto_migrate=False`, a failed read is tried again once due.

    Until then the store keeps the old order. The wait doubles as the
    migration's does.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    migrated = (True, True, True, True, "app", False, "public")
    conn = _schema_conn(migrated)
    conn.fetchrow = AsyncMock(
        side_effect=[TimeoutError(), TimeoutError(), migrated]
    )
    backend._provider = _pool_of_one(conn)
    times = [100.0, 104.0, 105.0, 114.0, 115.0]
    now = [0.0]
    monkeypatch.setattr("grelmicro.task.postgres.monotonic", lambda: now[0])
    orders: list[bool | None] = []

    # Act
    for time in times:
        now[0] = time
        async with backend._transaction():
            orders.append(backend._ordered)

    # Assert
    assert orders == [False, False, False, False, True]


async def test_job_postgres_migration_waits_after_a_busy_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a busy table, job calls skip the migration until it is due."""
    # Arrange
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    backend._migrate = AsyncMock()  # type: ignore[method-assign]
    backend._ordered = False
    provider = MagicMock()
    provider.client.acquire.return_value.__aenter__.return_value = MagicMock(
        fetchval=AsyncMock(), execute=AsyncMock()
    )
    backend._provider = provider
    clock = iter([100.0, 159.0, 160.0])
    monkeypatch.setattr(
        "grelmicro.task.postgres.monotonic", lambda: next(clock)
    )
    backend._migrate_after = 160.0

    # Act
    for _ in range(3):
        async with backend._transaction():
            pass

    # Assert
    backend._migrate.assert_awaited_once()


async def test_job_postgres_migration_that_gives_up_uses_a_column_another_added(
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A migration that gives up still numbers ends when the column is usable.

    Another replica added the column and its sequence while this one waited,
    so this one writes `end_order` at once, and its jobs never rank older
    than theirs.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    old = (True, False, False, True, "app", False, "public")
    conn = _schema_conn(old)
    conn.fetchrow = AsyncMock(
        side_effect=[
            *[old] * 6,
            (True, True, True, True, "app", False, "public"),
        ]
    )

    async def execute(sql: str, *_: object) -> None:
        if sql.lstrip().startswith("CREATE TABLE"):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._migrated is False
    assert backend._ordered is True


async def test_job_postgres_migration_skips_a_migrated_table() -> None:
    """A table with the column, its sequence and their use takes no DDL.

    So a busy table that is already migrated never makes a call wait on a
    table lock.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, True, True, True, "app", False, "public"))

    # Act
    await backend._migrate(conn)

    # Assert
    conn.execute.assert_not_awaited()
    assert backend._migrated is True
    assert backend._ordered is True


def _pool_of_one(conn: MagicMock) -> MagicMock:
    """Return an open provider whose pool holds one connection, `conn`."""
    slot = asyncio.Semaphore(1)

    @asynccontextmanager
    async def acquire() -> AsyncGenerator[MagicMock]:
        await asyncio.sleep(0)
        async with slot:
            yield conn

    provider = MagicMock()
    provider._is_open.return_value = True
    provider.client.acquire = acquire
    return provider


async def test_job_postgres_call_never_waits_for_a_migration_retry() -> None:
    """While a retry runs, a job call runs with the statements it has."""
    # Arrange
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    backend._migrate = AsyncMock()  # type: ignore[method-assign]
    backend._use(ordered=False)
    conn = _schema_conn((True, False, False, True, "app", False, "public"))
    conn.fetchval = AsyncMock()
    backend._provider = _pool_of_one(conn)

    # Act
    async with backend._schema_lock, asyncio.timeout(1), backend._transaction():
        pass

    # Assert
    backend._migrate.assert_not_awaited()


async def test_job_postgres_open_and_first_call_share_a_pool_of_one() -> None:
    """Opening and a first job call take a connection, then the schema lock.

    So they never wait on each other, even with one connection.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), auto_migrate=False
    )
    conn = _schema_conn((False, False, False, False, "app", False, None))
    conn.fetchval = AsyncMock()
    backend._provider = _pool_of_one(conn)

    async def call() -> None:
        async with backend._transaction():
            pass

    # Act
    async with asyncio.timeout(1), asyncio.TaskGroup() as group:
        group.create_task(call())
        group.create_task(backend.__aenter__())

    # Assert
    conn.fetchrow.assert_awaited()


@pytest.mark.integration
async def test_job_postgres_replica_that_gives_up_numbers_its_ends(
    provider: PostgresProvider, table_name: str
) -> None:
    """In a rolling deploy, a replica on a busy migrated table numbers its ends.

    One replica migrated the table. Another one starts while a write holds
    the table. It finds the column, its sequence and their use in place, so
    it takes no table lock and writes `end_order` at once.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    await _end(provider.job_backend(table_name=table_name), "first")
    late = provider.job_backend(table_name=table_name)
    async with provider.client.acquire() as other:
        holder = other.transaction()
        await holder.start()
        await other.execute(
            f"UPDATE {table_name} SET version = version WHERE id = 'none';"  # noqa: S608
        )

        # Act
        await _end(late, "late", max_kept_succeeded=5)
        await holder.rollback()

    # Assert
    rows = await provider.client.fetch(
        f"SELECT id, end_order IS NULL FROM {table_name} ORDER BY seq;"  # noqa: S608
    )
    assert late._migrated is True
    assert [tuple(row) for row in rows] == [
        ("before", True),
        ("first", False),
        ("late", False),
    ]


@pytest.mark.integration
async def test_job_postgres_role_without_use_of_the_sequence_runs_the_old_order(
    provider: PostgresProvider, postgres_url: str, table_name: str
) -> None:
    """A role that does not own a migrated table runs its jobs, and warns.

    It may not use the sequence, so it keeps the old order, and runs no DDL,
    which only the owner may.
    """
    # Arrange
    await _end(provider.job_backend(table_name=table_name), "first")
    role = f"app_{secrets.token_hex(4)}"
    await provider.client.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table_name} TO {role};"
    )
    try:
        url = postgres_url.replace("test:test@", f"{role}:app@")
        async with PostgresProvider(url) as app:
            backend = app.job_backend(table_name=table_name)

            # Act
            with pytest.warns(Grelmicro047Warning) as caught:
                await _end(backend, "late", max_kept_succeeded=5)

        # Assert
        assert "with no USAGE on sequence" in str(
            first_warning(caught, Grelmicro047Warning).message
        )
        assert backend._migrated is True
        assert backend._ordered is False
        assert await _ids(provider, table_name) == ["first", "late"]
    finally:
        await provider.client.execute(
            f"DROP OWNED BY {role}; DROP ROLE {role};"
        )


@pytest.mark.integration
@pytest.mark.parametrize("privilege", ["SELECT", "UPDATE"])
async def test_job_postgres_role_without_use_of_the_column_runs_the_old_order(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    privilege: str,
) -> None:
    """A role granted the old columns only runs its jobs, and warns.

    It may use the sequence but lacks SELECT or UPDATE on `end_order`, so it
    keeps the old order. The SQL of the warning gives it the order.
    """
    # Arrange
    await _end(provider.job_backend(table_name=table_name), "first")
    columns = ", ".join(
        row[0]
        for row in await provider.client.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name <> 'end_order';",
            table_name,
        )
    )
    other = "UPDATE" if privilege == "SELECT" else "SELECT"
    role = f"app_{secrets.token_hex(4)}"
    await provider.client.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
        f"GRANT SELECT ({columns}), INSERT ({columns}), UPDATE ({columns}), "
        f"DELETE ON {table_name} TO {role};"
        f"GRANT {other} (end_order) ON {table_name} TO {role};"
        f"GRANT USAGE ON SEQUENCE {table_name}__end_order_seq TO {role};"
    )
    try:
        url = postgres_url.replace("test:test@", f"{role}:app@")
        async with PostgresProvider(url) as app:
            backend = app.job_backend(table_name=table_name)

            # Act
            with pytest.warns(Grelmicro047Warning) as caught:
                await _end(backend, "late", max_kept_succeeded=5)
            late = await backend.get(name=NAME, job_id="late", owner=None)
            message = str(first_warning(caught, Grelmicro047Warning).message)
            await provider.client.execute(
                message.split("`auto_migrate=True`:\n")[1]
            )
        async with PostgresProvider(url) as app:
            granted = app.job_backend(table_name=table_name)
            await _end(granted, "later", max_kept_succeeded=5)

        # Assert
        assert "or no SELECT and UPDATE on column 'end_order'" in message
        assert backend._ordered is False
        assert late is not None
        assert granted._ordered is True
        assert await _ids(provider, table_name) == ["first", "late", "later"]
    finally:
        await provider.client.execute(
            f"DROP OWNED BY {role}; DROP ROLE {role};"
        )


@pytest.mark.integration
async def test_job_postgres_member_of_the_owner_group_migrates_the_table(
    provider: PostgresProvider, postgres_url: str, table_name: str
) -> None:
    """A table a group role owns migrates when the app is a member of it.

    The sequence takes the table's owner, as `OWNED BY` needs.
    """
    # Arrange
    group, role = (
        f"owners_{secrets.token_hex(4)}",
        f"app_{secrets.token_hex(4)}",
    )
    await provider.client.execute(
        f"CREATE ROLE {group} NOLOGIN;"
        f"CREATE ROLE {role} LOGIN PASSWORD 'app' IN ROLE {group};"
        f"GRANT CREATE ON SCHEMA public TO {group};"
    )
    await provider.client.execute(_table_before_end_order(table_name))
    await provider.client.execute(f"ALTER TABLE {table_name} OWNER TO {group};")
    try:
        url = postgres_url.replace("test:test@", f"{role}:app@")
        async with PostgresProvider(url) as app:
            backend = app.job_backend(table_name=table_name)

            # Act
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                await _end(backend, "late", max_kept_succeeded=5)

        # Assert
        owner = await provider.client.fetchval(
            "SELECT pg_get_userbyid(relowner) FROM pg_class "
            "WHERE oid = to_regclass($1);",
            f"{table_name}__end_order_seq",
        )
        assert owner == group
        assert backend._ordered is True
        assert await _ids(provider, table_name) == ["before", "late"]
    finally:
        await provider.client.execute(
            f"DROP TABLE IF EXISTS {table_name};"
            f"DROP OWNED BY {role}, {group};"
            f"DROP ROLE {role}; DROP ROLE {group};"
        )


@pytest.mark.integration
async def test_job_postgres_role_that_may_not_migrate_runs_as_before(
    provider: PostgresProvider, postgres_url: str, table_name: str
) -> None:
    """A role that may not add the column runs its jobs as in 0.45, and warns."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    role = f"app_{secrets.token_hex(4)}"
    await provider.client.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table_name} TO {role};"
    )
    try:
        url = postgres_url.replace("test:test@", f"{role}:app@")
        async with PostgresProvider(url) as app:
            backend = app.job_backend(table_name=table_name)

            # Act
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                await _end(backend, "late", max_kept_succeeded=5)
                await _end(backend, "later", max_kept_succeeded=5)

        # Assert
        assert [
            warning.category for warning in without_resource_warnings(caught)
        ] == [Grelmicro047Warning]
        assert "with no column 'end_order'" in str(
            first_warning(caught, Grelmicro047Warning).message
        )
        assert backend._ordered is False
        assert await _ids(provider, table_name) == ["before", "late", "later"]
    finally:
        await provider.client.execute(
            f"DROP OWNED BY {role}; DROP ROLE {role};"
        )


_PAST_EVERY_STATEMENT = 2.0
"""Seconds a timeout leaves each statement in the migration timeout tests.

Far past what any statement of a job call takes on a slow runner, so only
the migration's lock wait, which never ends by itself there, reaches it.
"""

_PAST_EVERY_STATEMENT_MS = int(_PAST_EVERY_STATEMENT * 1000)
"""`_PAST_EVERY_STATEMENT` as the server's `statement_timeout` takes it."""


def _migration_ends_only_at_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> list[BaseException]:
    """Make the migration wait for its table lock until a timeout ends it.

    Its own lock wait outlasts any test, and a round makes one try. Return
    the list of errors a round gives up on, which the migration fills.
    """
    monkeypatch.setattr(postgres_module, "_MIGRATE_LOCK_TIMEOUT", "1h")
    monkeypatch.setattr(postgres_module, "_MIGRATE_TRIES", 1)
    gave_up_on: list[BaseException] = []
    give_up = PostgresJobAdapter._give_up

    async def record(
        self: PostgresJobAdapter,
        conn: asyncpg.Connection,
        error: BaseException,
    ) -> None:
        gave_up_on.append(error)
        await give_up(self, conn, error)

    monkeypatch.setattr(PostgresJobAdapter, "_give_up", record)
    return gave_up_on


@pytest.mark.integration
async def test_job_postgres_first_call_runs_under_a_short_command_timeout(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that holds up the migration past `command_timeout` fails no call."""
    # Arrange
    gave_up_on = _migration_ends_only_at_a_timeout(monkeypatch)
    await provider.client.execute(_table_before_end_order(table_name))
    async with (
        PostgresProvider(
            postgres_url, command_timeout=_PAST_EVERY_STATEMENT
        ) as app,
        provider.client.acquire() as other,
    ):
        backend = app.job_backend(table_name=table_name)
        holder = other.transaction()
        await holder.start()
        await other.execute(f"LOCK TABLE {table_name} IN ACCESS SHARE MODE;")

        # Act
        await _end(backend, "during", max_kept_succeeded=5)
        await holder.rollback()

    # Assert
    assert backend._migrated is False
    assert backend._ordered is False
    assert await _ids(provider, table_name) == ["before", "during"]
    assert [type(error) for error in gave_up_on] == [TimeoutError]


@pytest.mark.integration
async def test_job_postgres_first_call_runs_under_a_short_statement_timeout(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server `statement_timeout` that ends the migration fails no call."""
    # Arrange
    gave_up_on = _migration_ends_only_at_a_timeout(monkeypatch)
    await provider.client.execute(_table_before_end_order(table_name))
    async with (
        PostgresProvider(
            f"{postgres_url}?statement_timeout={_PAST_EVERY_STATEMENT_MS}"
        ) as app,
        provider.client.acquire() as other,
    ):
        backend = app.job_backend(table_name=table_name)
        holder = other.transaction()
        await holder.start()
        await other.execute(f"LOCK TABLE {table_name} IN ACCESS SHARE MODE;")

        # Act
        await _end(backend, "during", max_kept_succeeded=5)
        await holder.rollback()

    # Assert
    assert backend._migrated is False
    assert backend._ordered is False
    assert await _ids(provider, table_name) == ["before", "during"]
    assert [type(error) for error in gave_up_on] == [asyncpg.QueryCanceledError]


@pytest.mark.integration
@pytest.mark.parametrize("auto_migrate", [True, False])
@pytest.mark.parametrize(
    "base",
    ["O'Brien", "tenant$$east", "tenant  east"],
    ids=["quote", "dollars", "spaces"],
)
async def test_job_postgres_table_in_a_schema_with_an_odd_name_migrates(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    base: str,
    *,
    auto_migrate: bool,
) -> None:
    """A table in a schema with a quote, `$$` or two spaces in its name migrates.

    So does the SQL of the warning, run by hand.
    """
    # Arrange
    schema = f"{base}_{secrets.token_hex(4)}"
    quoted = '"' + schema + '"'
    await provider.client.execute(f"CREATE SCHEMA {quoted};")
    try:
        await provider.client.execute(
            f"SET search_path TO {quoted};"
            + _table_before_end_order(table_name)
            + "RESET search_path;"
        )
        url = f"{postgres_url}?search_path={quote(quoted)}"
        async with PostgresProvider(url) as app:
            backend = app.job_backend(
                table_name=table_name, auto_migrate=auto_migrate
            )

            # Act
            if auto_migrate:
                await _end(backend, "late", max_kept_succeeded=5)
            else:
                with pytest.warns(Grelmicro047Warning) as caught:
                    await backend.purge(limit=1)
                sql = str(
                    first_warning(caught, Grelmicro047Warning).message
                ).split("`auto_migrate=True`:\n")[1]
                await app.client.execute(sql)

        # Assert
        placed = await provider.client.fetchval(
            "SELECT n.nspname FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE c.relname = $1;",
            f"{table_name}__end_order_seq",
        )
        assert placed == schema
    finally:
        await provider.client.execute(f"DROP SCHEMA {quoted} CASCADE;")


@pytest.mark.integration
async def test_job_postgres_transaction_timeout_in_the_migration_fails_no_call(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
) -> None:
    """A `transaction_timeout` that ends the session while it migrates fails no call.

    The job runs on another connection, in the old order.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    async with (
        provider.client.acquire() as holder,
        holder.transaction(),
        PostgresProvider(f"{postgres_url}?transaction_timeout=300") as app,
    ):
        await holder.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))", table_name
        )
        backend = app.job_backend(table_name=table_name)

        # Act
        await _end(backend, "late", max_kept_succeeded=5)

    # Assert
    assert backend._ordered is False
    assert await _ids(provider, table_name) == ["before", "late"]


@pytest.mark.integration
@pytest.mark.parametrize("source", ["warning", "survive"])
async def test_job_postgres_logged_sql_runs_twice(
    provider: PostgresProvider,
    table_name: str,
    caplog: pytest.LogCaptureFixture,
    source: str,
) -> None:
    """The SQL a warning or a failed migration gives runs, and runs again."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    backend = provider.job_backend(table_name=table_name, auto_migrate=False)
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend.purge(limit=1)
    if source == "warning":
        sql = str(first_warning(caught, Grelmicro047Warning).message).split(
            "`auto_migrate=True`:\n"
        )[1]
    else:
        backend._survive(RuntimeError("failed"))
        sql = _logged(caplog).split("adds what the caps need:\n")[1].strip()

    # Act
    await provider.client.execute(sql)
    await provider.client.execute(sql)

    # Assert
    async with provider.job_backend(table_name=table_name) as again:
        await _end(again, "late", max_kept_succeeded=5)
    assert again._ordered is True


@pytest.mark.integration
@pytest.mark.parametrize("table", ["new", "before_end_order"])
async def test_job_postgres_role_without_plpgsql_migrates(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    table: str,
) -> None:
    """A role that may not run plpgsql creates or widens its own table.

    The sequence takes the table's owner only when they differ, so a role
    that owns both runs no `DO` block, and its store keeps the jobs that
    ended last.
    """
    # Arrange
    suffix = secrets.token_hex(4)
    role, database = f"app_{suffix}", f"db_{suffix}"
    await provider.client.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'app';")
    await provider.client.execute(f"CREATE DATABASE {database} OWNER {role};")
    base = postgres_url.rsplit("/", 1)[0]
    try:
        async with PostgresProvider(f"{base}/{database}") as admin:
            await admin.client.execute(
                "REVOKE USAGE ON LANGUAGE plpgsql FROM PUBLIC;"
            )
        url = base.replace("test:test@", f"{role}:app@") + f"/{database}"
        async with PostgresProvider(url) as app:
            if table == "before_end_order":
                await app.client.execute(_table_before_end_order(table_name))
            backend = app.job_backend(table_name=table_name)

            # Act
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                await _end(backend, "late", max_kept_succeeded=5)

            # Assert
            ordered = await app.client.fetchval(
                f"SELECT end_order FROM {table_name} WHERE id = 'late';"  # noqa: S608
            )
        assert backend._ordered is True
        assert ordered is not None
    finally:
        await provider.client.execute(f"DROP DATABASE {database} WITH (FORCE);")
        await provider.client.execute(f"DROP ROLE {role};")


@pytest.mark.integration
async def test_job_postgres_role_that_may_not_read_the_catalog_runs_as_before(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A role that may not read the schema runs its jobs as in 0.45.

    It may not call `has_sequence_privilege` nor read `pg_attribute`.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    role = f"app_{secrets.token_hex(4)}"
    revoke = (
        "REVOKE EXECUTE ON FUNCTION has_sequence_privilege(oid, text) "
        "FROM PUBLIC; REVOKE SELECT ON pg_catalog.pg_attribute FROM PUBLIC;"
    )
    await provider.client.execute(
        f"CREATE ROLE {role} LOGIN PASSWORD 'app';"
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table_name} TO {role};"
        + revoke
    )
    try:
        url = postgres_url.replace("test:test@", f"{role}:app@")
        async with PostgresProvider(url) as app:
            backend = app.job_backend(table_name=table_name)

            # Act
            await _end(backend, "late", max_kept_succeeded=5)
            await _end(backend, "later", max_kept_succeeded=5)

        # Assert
        assert backend._ordered is False
        assert "permission denied" in _logged(caplog)
        assert await _ids(provider, table_name) == ["before", "late", "later"]
    finally:
        await provider.client.execute(
            "GRANT EXECUTE ON FUNCTION has_sequence_privilege(oid, text) "
            "TO PUBLIC; GRANT SELECT ON pg_catalog.pg_attribute TO PUBLIC;"
            f"DROP OWNED BY {role}; DROP ROLE {role};"
        )


@pytest.fixture
async def search_path(provider: PostgresProvider) -> AsyncGenerator[str]:
    """Create a schema of its own, and return a search path that starts with it.

    The schema is dropped afterwards.
    """
    schema = f"app_{secrets.token_hex(4)}"
    await provider.client.execute(f"CREATE SCHEMA {schema};")
    yield f"{schema},public"
    await provider.client.execute(f"DROP SCHEMA {schema} CASCADE;")


def test_job_postgres_survive_sql_finds_the_schema_of_an_unread_table(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With the schema never read, the logged SQL first moves to the table's.

    So the sequence goes where the table is, whatever the `search_path`.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )

    # Act
    backend._survive(RuntimeError("no schema read"))

    # Assert
    sql = _logged(caplog).split("adds what the caps need:\n")[1]
    lines = sql.splitlines()
    assert lines[0] == "BEGIN;"
    assert lines[1].startswith("SELECT set_config('search_path', ")
    assert "'my_jobs'::regclass" in lines[1]
    assert "CREATE SEQUENCE IF NOT EXISTS my_jobs__end_order_seq;" in sql


@pytest.mark.integration
async def test_job_postgres_survive_sql_runs_in_the_schema_of_the_table(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    search_path: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SQL logged with the schema unknown adds the sequence by the table.

    The table is in a later schema of `search_path`, and the SQL runs there.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    backend = PostgresJobAdapter(provider=provider, table_name=table_name)
    backend._survive(RuntimeError("no schema read"))
    sql = _logged(caplog).split("adds what the caps need:\n")[1].strip()
    url = f"{postgres_url}?search_path={quote(search_path)}"

    # Act
    async with PostgresProvider(url) as app:
        await app.client.execute(sql)

    # Assert
    placed = await provider.client.fetchval(
        "SELECT n.nspname FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE c.relname = $1;",
        f"{table_name}__end_order_seq",
    )
    assert placed == "public"


@pytest.mark.integration
async def test_job_postgres_migration_works_in_the_schema_of_the_table(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    search_path: str,
) -> None:
    """A table in a later schema of `search_path` migrates where it is.

    The column and the sequence go to the schema of the table, never to the
    first one of the path.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    first, _ = search_path.split(",")

    # Act
    async with PostgresProvider(
        f"{postgres_url}?search_path={search_path}"
    ) as app:
        backend = app.job_backend(table_name=table_name)
        await _end(backend, "late", max_kept_succeeded=5)

    # Assert
    placed = await provider.client.fetch(
        "SELECT n.nspname, c.relname FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE c.relname IN ($1, $2) ORDER BY c.relname;",
        table_name,
        f"{table_name}__end_order_seq",
    )
    assert [tuple(row) for row in placed] == [
        ("public", table_name),
        ("public", f"{table_name}__end_order_seq"),
    ]
    assert first != "public"
    assert backend._ordered is True
    assert await _ids(provider, table_name) == ["before", "late"]


@pytest.mark.integration
async def test_job_postgres_warning_sql_works_in_the_schema_of_the_table(
    provider: PostgresProvider,
    postgres_url: str,
    table_name: str,
    search_path: str,
) -> None:
    """The SQL of the warning adds the column and sequence where the table is."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    async with PostgresProvider(
        f"{postgres_url}?search_path={search_path}"
    ) as app:
        backend = app.job_backend(table_name=table_name, auto_migrate=False)
        with pytest.warns(Grelmicro047Warning) as caught:
            await backend.purge(limit=1)
        sql = str(first_warning(caught, Grelmicro047Warning).message).split(
            "`auto_migrate=True`:\n"
        )[1]

        # Act
        await app.client.execute(sql)

    # Assert
    schema = await provider.client.fetchval(
        "SELECT n.nspname FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE c.relname = $1;",
        f"{table_name}__end_order_seq",
    )
    assert schema == "public"


@pytest.mark.integration
async def test_job_postgres_warning_sql_moves_a_new_sequence_past_the_ends(
    provider: PostgresProvider, table_name: str
) -> None:
    """The SQL of the warning numbers the next end past the stored ones.

    The table kept its `end_order` values and lost their sequence.
    """
    # Arrange
    migrated = provider.job_backend(table_name=table_name)
    await _end(migrated, "first")
    await _end(migrated, "second")
    await provider.client.execute(f"DROP SEQUENCE {table_name}__end_order_seq;")
    backend = provider.job_backend(table_name=table_name, auto_migrate=False)
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend.purge(limit=1)
    sql = str(first_warning(caught, Grelmicro047Warning).message).split(
        "`auto_migrate=True`:\n"
    )[1]

    # Act
    await provider.client.execute(sql)
    await _end(provider.job_backend(table_name=table_name), "third")

    # Assert
    rows = await provider.client.fetch(
        f"SELECT id FROM {table_name} ORDER BY end_order;"  # noqa: S608
    )
    assert [row[0] for row in rows] == ["first", "second", "third"]


@pytest.mark.integration
async def test_job_postgres_first_call_waits_for_a_replica_under_a_server_lock_timeout(
    provider: PostgresProvider, postgres_url: str, table_name: str
) -> None:
    """A server `lock_timeout` never makes a first call on a new table fail.

    Another replica holds the migration lock longer than that timeout. The
    first call waits for it, then creates the table.
    """
    # Arrange
    async with (
        PostgresProvider(f"{postgres_url}?lock_timeout=50ms") as app,
        provider.client.acquire() as other,
    ):
        await other.execute("SELECT pg_advisory_lock(hashtext($1))", table_name)
        backend = app.job_backend(table_name=table_name)

        # Act
        call = asyncio.create_task(_end(backend, "first"))
        await asyncio.sleep(1)
        await other.execute(
            "SELECT pg_advisory_unlock(hashtext($1))", table_name
        )
        await call

    # Assert
    assert await _ids(provider, table_name) == ["first"]
    assert backend._ordered is True


@pytest.mark.integration
@pytest.mark.parametrize("first", ["base", "suffixed"])
async def test_job_postgres_stores_named_after_each_other_both_run(
    provider: PostgresProvider, table_name: str, first: str
) -> None:
    """Stores on `jobs` and `jobs_end_order` both keep the jobs that ended last.

    No name one of them derives is the other's table, in either order.
    """
    # Arrange
    stores = {
        "base": provider.job_backend(table_name=table_name),
        "suffixed": provider.job_backend(table_name=f"{table_name}_end_order"),
    }
    second = "suffixed" if first == "base" else "base"

    # Act
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            await _end(stores[first], "one", max_kept_succeeded=5)
            await _end(stores[second], "two", max_kept_succeeded=5)
            await _end(stores[first], "three", max_kept_succeeded=5)
        rows = await provider.client.fetch(
            f"SELECT id FROM {table_name}_end_order ORDER BY end_order;"  # noqa: S608
        )
    finally:
        await provider.client.execute(
            f"DROP TABLE IF EXISTS {table_name}_end_order;"
        )

    # Assert
    assert all(store._ordered is True for store in stores.values())
    assert await _ids(provider, table_name) == (
        ["one", "three"] if first == "base" else ["two"]
    )
    assert [row[0] for row in rows] == (
        ["two"] if first == "base" else ["one", "three"]
    )


@pytest.mark.integration
async def test_job_postgres_migration_keeps_the_column_when_an_index_waits(
    provider: PostgresProvider, table_name: str
) -> None:
    """A busy table keeps the column, though its index build gives up.

    Another transaction locks the table once the column is in, so the
    index waits too long. The column stays, and the next round builds the
    index.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    await provider.client.execute(f"DROP INDEX {table_name}_kept_idx;")
    backend = provider.job_backend(table_name=table_name)
    find = backend._missing_indexes
    async with provider.client.acquire() as other:
        holder = other.transaction()
        await holder.start()

        async def missing(conn: Any) -> list[str]:  # noqa: ANN401
            await other.execute(
                f"LOCK TABLE {table_name} IN SHARE UPDATE EXCLUSIVE MODE;"
            )
            return await find(conn)

        backend._missing_indexes = missing  # type: ignore[method-assign]

        # Act
        await _end(backend, "during", max_kept_succeeded=5)
        await holder.rollback()
    given_up = backend._migrated
    backend._missing_indexes = find  # type: ignore[method-assign]
    backend._migrate_after = 0.0
    await _end(backend, "after", max_kept_succeeded=5)

    # Assert
    rows = await provider.client.fetch(
        f"SELECT id, end_order IS NULL FROM {table_name} ORDER BY seq;"  # noqa: S608
    )
    assert given_up is False
    assert [tuple(row) for row in rows] == [
        ("before", True),
        ("during", False),
        ("after", False),
    ]
    assert await provider.client.fetchval(
        "SELECT to_regclass($1) IS NOT NULL;", f"{table_name}_kept_idx"
    )
    assert backend._migrated is True


@pytest.mark.integration
async def test_job_postgres_migration_restores_a_dropped_kept_index(
    provider: PostgresProvider, table_name: str
) -> None:
    """A migrated table that lost its kept index gets it back."""
    # Arrange
    await _end(provider.job_backend(table_name=table_name), "first")
    await provider.client.execute(f"DROP INDEX {table_name}_kept_idx;")
    late = provider.job_backend(table_name=table_name)

    # Act
    await _end(late, "late", max_kept_succeeded=5)

    # Assert
    restored = await provider.client.fetchval(
        "SELECT to_regclass($1) IS NOT NULL;", f"{table_name}_kept_idx"
    )
    assert restored is True
    assert late._migrated is True
    assert late._ordered is True


@pytest.mark.integration
async def test_job_postgres_migration_numbers_past_a_dropped_sequence(
    provider: PostgresProvider, table_name: str
) -> None:
    """A sequence that the migration creates again goes past the stored ends.

    So a job that ends after it still ranks after the jobs kept before.
    """
    # Arrange
    await _end(
        provider.job_backend(table_name=table_name),
        "first",
        max_kept_succeeded=1,
    )
    await provider.client.execute(
        f"UPDATE {table_name} SET end_order = 100;"  # noqa: S608
    )
    await provider.client.execute(f"DROP SEQUENCE {table_name}__end_order_seq;")
    late = provider.job_backend(table_name=table_name)

    # Act
    await _end(late, "late", max_kept_succeeded=1)

    # Assert
    assert await _ids(provider, table_name) == ["late"]


@pytest.mark.integration
async def test_job_postgres_migration_retries_after_a_busy_table(
    provider: PostgresProvider, table_name: str
) -> None:
    """A lock held on an older table delays the migration, never a call."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    backend = provider.job_backend(table_name=table_name)
    async with provider.client.acquire() as other:
        holder = other.transaction()
        await holder.start()
        await other.execute(f"LOCK TABLE {table_name} IN ACCESS SHARE MODE;")

        # Act
        await _end(backend, "during", max_kept_succeeded=5)
        await holder.rollback()
    migrated = backend._migrated
    backend._migrate_after = 0.0
    await _end(backend, "after", max_kept_succeeded=5)

    # Assert
    rows = await provider.client.fetch(
        f"SELECT id, end_order IS NULL FROM {table_name} ORDER BY seq;"  # noqa: S608
    )
    assert migrated is False
    assert [tuple(row) for row in rows] == [
        ("before", True),
        ("during", True),
        ("after", False),
    ]
    assert backend._ordered is True


async def test_job_postgres_migration_without_use_of_the_sequence_warns() -> (
    None
):
    """With `auto_migrate=True`, a role that may not use the sequence warns.

    The store keeps the old order, and the warning names the grant. The
    table has the rest, so the store runs no DDL, which only its owner may.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    built_at = _line() - 3
    conn = _schema_conn((True, True, True, False, "app", False, "public"))

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._migrate(conn)

    # Assert
    assert (
        first_warning(caught, Grelmicro047Warning).filename,
        first_warning(caught, Grelmicro047Warning).lineno,
    ) == (__file__, built_at)
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert message.startswith(
        "`PostgresJobAdapter()` on the job table 'my_jobs' with no USAGE on "
        "sequence 'my_jobs__end_order_seq' or no SELECT and UPDATE on column "
        "'end_order' for role 'app' raises `SettingsValidationError` from "
        "0.47.0."
    )
    assert message.endswith(
        "`auto_migrate=True`:\n"
        "BEGIN;\n"
        "GRANT SELECT (end_order), UPDATE (end_order) ON public.my_jobs "
        "TO app;\n"
        "GRANT USAGE ON SEQUENCE public.my_jobs__end_order_seq TO app;\n"
        "COMMIT;"
    )
    conn.execute.assert_not_awaited()
    assert backend._ordered is False
    assert backend._migrated is True


async def test_job_postgres_numbers_an_end_once_it_holds_the_name() -> None:
    """A job's end order comes after the name's lock, and its cap uses it.

    So two calls that end jobs of one name number them in the order they
    take the name, and the later one sees the earlier one's job.
    """
    # Arrange
    backend = PostgresJobAdapter(provider=PostgresProvider(URL))
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(return_value=9)
    now = datetime(2026, 1, 1, tzinfo=UTC)

    # Act
    await backend._trim(conn, now, [(NAME, True, 1, 5, 10)])

    # Assert
    sql = backend._sql
    assert [call.args for call in conn.mock_calls] == [
        (sql["lock_name"], NAME),
        (sql["number"], NAME, True, 5),
        (sql["trim"], NAME, True, now, 1, 9, 10),
    ]


@pytest.mark.integration
async def test_job_postgres_cap_holds_when_ends_commit_out_of_number_order(
    provider: PostgresProvider, table_name: str
) -> None:
    """Two ends of one name never both stay past a cap of one.

    The first end takes its number first but holds the name last.
    """
    # Arrange
    async with provider.job_backend(table_name=table_name) as backend:
        for job_id in ("first", "second"):
            await backend.submit(
                **_submit_args(job_id, start_as="r", max_kept_succeeded=1)
            )
    async with (
        provider.client.acquire() as one,
        provider.client.acquire() as two,
    ):
        first, second = one.transaction(), two.transaction()
        await first.start()
        await second.start()
        now = await one.fetchval(backend._sql["now"])
        ended = {}
        for conn, job_id in ((one, "first"), (two, "second")):
            ended[job_id] = await conn.fetchrow(
                backend._sql["settle"],
                job_id,
                JobStatus.SUCCEEDED.value,
                None,
                None,
                0,
                None,
                now,
            )

        # Act
        await backend._trim(two, now, [tuple(ended["second"])])
        await second.commit()
        await backend._trim(one, now, [tuple(ended["first"])])
        await first.commit()

    # Assert
    assert await _ids(provider, table_name) == ["first"]


def _table_before_end_order(table_name: str) -> str:
    """Return the SQL that creates a job table as it was before `end_order`.

    It holds one capped job that succeeded.
    """
    return f"""
        CREATE TABLE {table_name} (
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
            expires_at TIMESTAMPTZ
        );
        CREATE INDEX {table_name}_kept_idx
            ON {table_name} (name, (status = 'succeeded'), finished_at, seq)
            WHERE finished_at IS NOT NULL
              AND CASE WHEN status = 'succeeded' THEN max_kept_succeeded
                  ELSE max_kept_failed END IS NOT NULL;
        INSERT INTO {table_name} (
            id, name, status, version, max_kept_succeeded, created_at,
            finished_at
        )
        VALUES ('before', '{NAME}', 'succeeded', 2, 5, now(), now());
    """  # noqa: S608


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


async def _ids(provider: PostgresProvider, table_name: str) -> list[str]:
    """Return the ids of the stored jobs, oldest submitted first."""
    rows = await provider.client.fetch(
        f"SELECT id FROM {table_name} ORDER BY seq;"  # noqa: S608
    )
    return [row[0] for row in rows]


@pytest.mark.integration
async def test_job_postgres_first_job_call_adds_end_order_to_an_older_table(
    provider: PostgresProvider, table_name: str
) -> None:
    """The first job call widens a table created before `end_order`."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))

    async with provider.job_backend(table_name=table_name) as backend:
        # Act
        await _end(backend, "after", max_kept_succeeded=5)
        before = await backend.get(name=NAME, job_id="before", owner=None)

    # Assert
    rows = await provider.client.fetch(
        f"SELECT id, end_order IS NULL FROM {table_name} ORDER BY seq;"  # noqa: S608
    )
    indexes = {
        row[0]
        for row in await provider.client.fetch(
            "SELECT indexname FROM pg_indexes WHERE tablename = $1;",
            table_name,
        )
    }
    assert before is not None
    assert [tuple(row) for row in rows] == [("before", True), ("after", False)]
    assert f"{table_name}_kept_idx" in indexes
    assert not any("end_order" in index for index in indexes)


def _future(table_name: str) -> str:
    """Return the SQL that stores a job that ended last by its end time.

    It has no `end_order`, and a cap of one.
    """
    return f"""
        INSERT INTO {table_name} (
            id, name, status, version, max_kept_succeeded, created_at,
            finished_at
        )
        VALUES (
            'future', '{NAME}', 'succeeded', 2, 1, now(),
            now() + INTERVAL '1 day'
        );
    """  # noqa: S608


_SQL_FROM = "`auto_migrate=True`:\n"
"""What precedes the SQL in the warning on a table without `end_order`."""


def _line() -> int:
    """Return the line of the caller that calls this."""
    return inspect.stack()[1].lineno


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


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_warns_once_on_a_table_without_end_order(
    provider: PostgresProvider, table_name: str
) -> None:
    """With `auto_migrate=False`, the first job call warns once at the build line."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    backends = [
        provider.job_backend(table_name=table_name, auto_migrate=False)
        for _ in range(2)
    ]
    built_at = _line() - 3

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


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_keeps_the_old_order_without_end_order(
    provider: PostgresProvider, table_name: str
) -> None:
    """Without `end_order`, a cap keeps the jobs that ended last by end time.

    Only the first job call warns, so no later one raises under an error
    filter.
    """
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    await provider.client.execute(_future(table_name))
    backend = provider.job_backend(table_name=table_name, auto_migrate=False)
    with _future_warnings():
        await backend.purge(limit=1)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await _every_call(backend)
        await _end(backend, "newest", max_kept_succeeded=1)

    # Assert
    assert await _ids(provider, table_name) == ["future", "lost"]


@pytest.mark.integration
@pytest.mark.parametrize("move", ["reap", "beat"])
async def test_job_postgres_without_end_order_applies_each_cap_in_turn(
    provider: PostgresProvider, table_name: str, move: str
) -> None:
    """Without `end_order`, the cap of an older job never forgets a newer one."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    backend = provider.job_backend(table_name=table_name, auto_migrate=False)
    with _future_warnings():
        await backend.purge(limit=1)
    await backend.submit(
        **_submit_args("older", start_as="r", max_kept_failed=0)
    )
    await backend.submit(
        **_submit_args("newer", start_as="r", max_kept_failed=1)
    )
    await provider.client.execute(
        f"UPDATE {table_name} SET due_at = now() - interval '1 hour' "  # noqa: S608
        "WHERE status = 'running';"
    )

    # Act
    if move == "reap":
        await backend.reap(limit=10)
    else:
        await backend.beat(
            runner="r",
            beats=[Beat(NAME, "newer"), Beat(NAME, "older")],
            lease=LEASE,
        )

    # Assert
    assert await _ids(provider, table_name) == ["before", "newer"]


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_orders_ends_once_the_sql_ran(
    provider: PostgresProvider, table_name: str
) -> None:
    """The SQL the warning names is all a table without `end_order` needs."""
    # Arrange
    await provider.client.execute(_table_before_end_order(table_name))
    await provider.client.execute(_future(table_name))
    with _future_warnings() as caught:
        async with provider.job_backend(
            table_name=table_name, auto_migrate=False
        ) as first:
            await first.purge(limit=1)
    for sql in str(caught[0].message).partition(_SQL_FROM)[2].splitlines():
        await provider.client.execute(sql)

    async with provider.job_backend(
        table_name=table_name, auto_migrate=False
    ) as backend:
        # Act
        await _every_call(backend)
        await _end(backend, "newest", max_kept_succeeded=1)

    # Assert
    assert await _ids(provider, table_name) == ["lost", "newest"]


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_reads_a_table_made_after_it_opened(
    provider: PostgresProvider, table_name: str
) -> None:
    """A table made after the store opened is read at the next job call.

    One with `end_order` orders the ends. It warns nothing.
    """
    # Arrange
    async with provider.job_backend(
        table_name=table_name, auto_migrate=False
    ) as backend:
        async with provider.job_backend(table_name=table_name) as creator:
            await creator.purge(limit=1)
        await provider.client.execute(_future(table_name))

        # Act
        await _end(backend, "newest", max_kept_succeeded=1)

    # Assert
    assert await _ids(provider, table_name) == ["newest"]


@pytest.mark.integration
async def test_job_postgres_auto_migrate_off_keeps_the_old_order_on_a_table_made_after(
    provider: PostgresProvider, table_name: str
) -> None:
    """A table made without `end_order` after the store opened warns once.

    The first job call that finds it warns, and the store keeps the old
    order.
    """
    # Arrange
    async with provider.job_backend(
        table_name=table_name, auto_migrate=False
    ) as backend:
        await provider.client.execute(_table_before_end_order(table_name))
        await provider.client.execute(_future(table_name))

        # Act
        with _future_warnings() as caught:
            await _end(backend, "newest", max_kept_succeeded=1)

    # Assert
    assert len(caught) == 1
    assert await _ids(provider, table_name) == ["future"]


@pytest.mark.integration
async def test_job_postgres_cap_ranks_ends_without_end_order_oldest(
    provider: PostgresProvider, table_name: str
) -> None:
    """A job ended with no `end_order`, by an older replica, ranks oldest.

    Among such jobs, the one that finished last ranks newest, then the one
    submitted last.
    """
    async with provider.job_backend(table_name=table_name) as backend:
        # Arrange
        for job_id in ("numbered", "finished_last", "finished_first"):
            await _end(backend, job_id, max_kept_succeeded=10)
        await provider.client.execute(
            f"UPDATE {table_name} SET end_order = NULL, finished_at = "  # noqa: S608
            "CASE id WHEN 'finished_last' THEN finished_at + INTERVAL '1 day' "
            "ELSE finished_at END "
            "WHERE id IN ('finished_last', 'finished_first');"
        )

        # Act
        await _end(backend, "newest", max_kept_succeeded=3)

    # Assert
    assert await _ids(provider, table_name) == [
        "numbered",
        "finished_last",
        "newest",
    ]


async def test_job_postgres_prepare_returns_at_once_once_migrated() -> None:
    """A call on a migrated table with known statements never takes the lock."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    backend._migrated = True
    backend._use(ordered=True)
    conn = _schema_conn((True, True, True, True, "app", False, "public"))
    await backend._schema_lock.acquire()

    # Act
    await asyncio.wait_for(backend._prepare(conn, 0.0), 1)

    # Assert
    conn.fetchrow.assert_not_awaited()
    conn.execute.assert_not_awaited()
    backend._schema_lock.release()


async def _until_waiting(lock: asyncio.Lock) -> None:
    """Return once a task waits to take `lock`."""
    while not lock._waiters:  # noqa: ASYNC110
        await asyncio.sleep(0)


async def test_job_postgres_open_skips_a_schema_read_another_call_made() -> (
    None
):
    """An open that waited for the schema lock reads nothing once it is known."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    conn = _schema_conn((True, True, True, True, "app", False, "public"))
    backend._provider = _pool_of_one(conn)

    # Act
    async with backend._schema_lock:
        opening = asyncio.create_task(backend.__aenter__())
        await _until_waiting(backend._schema_lock)
        backend._use(ordered=True)
    await opening

    # Assert
    conn.fetchrow.assert_not_awaited()


async def test_job_postgres_open_with_a_borrowed_provider_raises_its_error() -> (
    None
):
    """An open that fails on a borrowed provider raises, and leaves it open."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs", auto_migrate=False
    )
    provider = MagicMock()
    provider._is_open.return_value = True
    provider.client.acquire.side_effect = RuntimeError("pool closed")
    provider.__aexit__ = AsyncMock()
    backend._provider = provider

    # Act
    with pytest.raises(RuntimeError, match="pool closed"):
        await backend.__aenter__()

    # Assert
    provider.__aexit__.assert_not_awaited()


async def test_job_postgres_prepare_skips_a_migration_another_call_ran() -> (
    None
):
    """A call that waited for the schema lock while another migrated runs nothing."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, True, True, True, "app", False, "public"))

    # Act
    async with backend._schema_lock:
        preparing = asyncio.create_task(backend._prepare(conn, 0.0))
        await _until_waiting(backend._schema_lock)
        backend._migrated = True
        backend._use(ordered=True)
    await preparing

    # Assert
    conn.fetchrow.assert_not_awaited()
    conn.execute.assert_not_awaited()


def _refusing_conn(schema: tuple[Any, ...], *reads: Any) -> MagicMock:  # noqa: ANN401
    """Return a connection on `schema` that may not add the column.

    The schema reads return `schema` twice, then each of `reads` in turn.
    """
    conn = _schema_conn(schema)

    async def execute(sql: str, *_: object) -> None:
        if "ADD COLUMN" in sql:
            msg = "must be owner of table my_jobs"
            raise asyncpg.InsufficientPrivilegeError(msg)

    conn.execute = AsyncMock(side_effect=execute)
    conn.fetchrow = AsyncMock(side_effect=[schema, schema, *reads])
    return conn


async def test_job_postgres_fallback_warning_raises_under_an_error_filter() -> (
    None
):
    """Under an error filter, the fallback's warning reaches the job call."""
    # Arrange
    old = (True, False, False, True, "app", False, "public")
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _refusing_conn(old, old)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(Grelmicro047Warning):
            await backend._migrate(conn)

    # Assert
    assert backend._migrated is True
    assert backend._ordered is False


async def test_job_postgres_fallback_on_a_busy_schema_read_gives_up(
    caplog: pytest.LogCaptureFixture,
    pauses: list[float],  # noqa: ARG001
) -> None:
    """A fallback whose schema read stays busy gives up, and tries later."""
    # Arrange
    old = (True, False, False, True, "app", False, "public")
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _refusing_conn(
        old,
        asyncpg.LockNotAvailableError("lock"),
        asyncpg.LockNotAvailableError("lock"),
    )

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._migrated is False
    assert backend._ordered is False
    assert "a lock was not granted" in _logged(caplog)
    assert "ADD COLUMN IF NOT EXISTS end_order" in _logged(caplog)


async def test_job_postgres_index_log_skips_a_busy_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A read of the missing indexes that stays busy logs nothing."""
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = MagicMock()
    conn.fetch = AsyncMock(side_effect=asyncpg.LockNotAvailableError("lock"))

    # Act
    await backend._log_missing_indexes(conn)

    # Assert
    assert _logged(caplog) == ""


async def test_job_postgres_migration_adds_no_sequence_where_its_name_is_taken() -> (
    None
):
    """A table without `end_order` whose sequence name is taken gets the column.

    The migration creates no sequence, and the store keeps the old order.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, False, "app", True, "public"))

    # Act
    with pytest.warns(Grelmicro047Warning):
        await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert any("ADD COLUMN" in sql for sql in executed)
    assert not any("SEQUENCE" in sql for sql in executed)
    assert backend._ordered is False
