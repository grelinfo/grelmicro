"""Test what only the Postgres job backend promises."""

import asyncio
import inspect
import secrets
import warnings
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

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
from grelmicro.task._protocol import Beat, JobBackend
from grelmicro.task.postgres import PostgresJobAdapter, _rows_affected
from tests._future import DEFAULT_TABLE_NAMES

pytestmark = [pytest.mark.timeout(30, func_only=True)]

NAME = "app:job"
LEASE = timedelta(seconds=30)
URL = "postgresql://test_user:test_password@test_host:1234/test_db"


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


@DEFAULT_TABLE_NAMES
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
    return conn


@pytest.mark.parametrize(
    ("schema", "missing"),
    [
        ((True, False, False, False, "app"), "with no column 'end_order'"),
        (
            (True, True, False, False, "app"),
            "with no sequence 'my_jobs_end_order'",
        ),
        (
            (True, True, True, False, "app"),
            "with no USAGE on sequence 'my_jobs_end_order' for role 'app'",
        ),
    ],
    ids=["column", "sequence", "privilege"],
)
async def test_job_postgres_auto_migrate_off_warns_on_a_table_without_end_order(
    schema: tuple[bool, bool, bool, bool, str], missing: str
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
    assert len(caught) == 1
    assert (caught[0].filename, caught[0].lineno) == (__file__, built_at)
    message = str(caught[0].message)
    assert message.startswith(
        "`PostgresJobAdapter(auto_migrate=False)` on the job table "
        f"'my_jobs' {missing} raises `SettingsValidationError` from 0.47.0."
    )
    assert message.endswith(
        "`auto_migrate=True`:\n"
        "ALTER TABLE my_jobs ADD COLUMN IF NOT EXISTS end_order BIGINT;\n"
        "CREATE SEQUENCE IF NOT EXISTS my_jobs_end_order "
        "OWNED BY my_jobs.end_order;\n"
        "GRANT USAGE ON SEQUENCE my_jobs_end_order TO app;"
    )
    assert backend._ordered is False


@pytest.mark.parametrize(
    ("schema", "ordered"),
    [
        ((False, False, False, False, "app"), None),
        ((True, True, True, True, "app"), True),
    ],
    ids=["none", "full"],
)
async def test_job_postgres_auto_migrate_off_reads_a_table_it_can_use(
    schema: tuple[bool, bool, bool, bool, str],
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
        _schema_conn((True, False, False, False, "app"))
    )

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend.__aenter__()

    # Assert
    assert len(caught) == 1
    assert backend._ordered is False


async def test_job_postgres_auto_migrate_off_raises_at_open_under_an_error_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under an error filter the open fails, and closes the provider it opened."""
    # Arrange
    monkeypatch.setenv("POSTGRES_URL", URL)
    backend = PostgresJobAdapter(auto_migrate=False)
    provider = _open_provider(_schema_conn((True, False, False, False, "app")))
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
    conn = _schema_conn((True, False, False, True, "app"))

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [
        " ".join(str(call.args[0]).split()[:6])
        for call in conn.execute.await_args_list
    ]
    assert executed[3:] == [
        "ALTER TABLE my_jobs ADD COLUMN IF",
        "CREATE SEQUENCE IF NOT EXISTS my_jobs_end_order",
    ]
    assert not any("end_order" in sql and "INDEX" in sql for sql in executed)
    assert backend._ordered is True


async def test_job_postgres_migration_waits_for_locks_on_a_new_table() -> None:
    """With no table yet, the migration takes no short lock timeout.

    Creating a new table holds up no writer, so a first call on a new
    database never gives up.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((False, False, False, True, "app"))

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [str(call.args[0]) for call in conn.execute.await_args_list]
    assert not any("lock_timeout" in sql for sql in executed)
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
    conn = _schema_conn((True, False, False, True, "app"))
    conn.execute = AsyncMock(side_effect=asyncpg.LockNotAvailableError)

    # Act
    await backend._migrate(conn)

    # Assert
    assert backend._ordered is True
    assert backend._migrate_after == 0.0


async def test_job_postgres_migration_gives_up_on_a_busy_table(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A table lock not granted in time leaves the old order for a while.

    The migration sets a short `lock_timeout` first, so it never queues the
    writers of a busy table behind it. The call that tried runs on, and the
    migration runs again a minute later.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app"))

    async def execute(sql: str, *_: object) -> None:
        if sql.startswith("ALTER TABLE"):
            raise asyncpg.LockNotAvailableError

    conn.execute = AsyncMock(side_effect=execute)

    # Act
    await backend._migrate(conn)

    # Assert
    executed = [call.args[0] for call in conn.execute.await_args_list]
    assert executed[0].startswith("SELECT pg_advisory_xact_lock")
    assert executed[1] == "SET LOCAL lock_timeout = '5s';"
    assert backend._migrated is False
    assert backend._ordered is False
    assert backend._migrate_after > 0
    assert "my_jobs" in caplog.text


async def test_job_postgres_migration_waits_a_minute_after_a_busy_table(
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


async def test_job_postgres_migration_that_gives_up_uses_a_column_another_added() -> (
    None
):
    """A migration that gives up still numbers ends when the column is usable.

    Another replica added the column and its sequence while this one waited,
    so this one writes `end_order` at once, and its jobs never rank older
    than theirs.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    conn = _schema_conn((True, False, False, True, "app"))
    conn.fetchrow = AsyncMock(
        side_effect=[
            (True, False, False, True, "app"),
            (True, True, True, True, "app"),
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
    conn = _schema_conn((True, True, True, True, "app"))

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
    conn = _schema_conn((True, False, False, True, "app"))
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
    conn = _schema_conn((False, False, False, False, "app"))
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
    provider: PostgresProvider,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a rolling deploy, a replica on a busy migrated table numbers its ends.

    One replica migrated the table. Another one starts while a write holds
    the table. It finds the column, its sequence and their use in place, so
    it takes no table lock and writes `end_order` at once.
    """
    # Arrange
    monkeypatch.setattr(
        "grelmicro.task.postgres._MIGRATE_LOCK_TIMEOUT", "100ms"
    )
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
async def test_job_postgres_migration_retries_after_a_busy_table(
    provider: PostgresProvider,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lock held on an older table delays the migration, never a call."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro.task.postgres._MIGRATE_LOCK_TIMEOUT", "100ms"
    )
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

    The store keeps the old order, and the warning names the grant.
    """
    # Arrange
    backend = PostgresJobAdapter(
        provider=PostgresProvider(URL), table_name="my_jobs"
    )
    built_at = _line() - 3
    conn = _schema_conn((True, True, True, False, "app"))

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await backend._migrate(conn)

    # Assert
    assert (caught[0].filename, caught[0].lineno) == (__file__, built_at)
    message = str(caught[0].message)
    assert message.startswith(
        "`PostgresJobAdapter()` on the job table 'my_jobs' with no USAGE on "
        "sequence 'my_jobs_end_order' for role 'app' raises "
        "`SettingsValidationError` from 0.47.0."
    )
    assert message.endswith(
        "`auto_migrate=True`:\n"
        "GRANT USAGE ON SEQUENCE my_jobs_end_order TO app;"
    )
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
        for warning in caught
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
