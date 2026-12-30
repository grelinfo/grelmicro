"""SQLite outbox adapter tests, on a real file.

The same scenarios as the Postgres adapter: publish inside the caller's
transaction, lease and retry, dead after `max_attempts`, redrive, purge and
retention. SQLite needs no container, so they all run in the unit tier.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid7

import aiosqlite
import pytest
from pydantic import BaseModel

from grelmicro.errors import SettingsValidationError
from grelmicro.outbox import Message, Outbox
from grelmicro.outbox._message import OutboxRecord
from grelmicro.outbox.errors import OutboxHandleError, OutboxTransactionError
from grelmicro.outbox.sqlite import (
    SQLiteOutboxAdapter,
    _load_object,
    _seconds_to_ms,
)
from grelmicro.providers.sqlite import SQLiteProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

pytestmark = [pytest.mark.timeout(60)]

LEASE = timedelta(milliseconds=300)
"""A lease short enough to lapse within a test."""

LONG = timedelta(seconds=30)
"""A lease that outlives the test."""


class Job(BaseModel):
    """A sample payload model."""

    n: int


def _record(**overrides: Any) -> OutboxRecord:  # noqa: ANN401
    """Return a record for topic `job`."""
    fields: dict[str, Any] = {
        "id": uuid7(),
        "topic": "job",
        "payload": {"n": 1},
    }
    fields.update(overrides)
    return OutboxRecord(**fields)


async def _wait(predicate: Callable[[], object], timeout: float = 10.0) -> None:  # noqa: ASYNC109
    """Poll until `predicate()` is truthy or the timeout elapses."""
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


@pytest.fixture
def path(tmp_path: Path) -> str:
    """Return the path of a fresh SQLite file."""
    return str(tmp_path / "app.db")


@pytest.fixture
async def backend(path: str) -> AsyncIterator[SQLiteOutboxAdapter]:
    """Yield an open adapter on its own provider."""
    async with (
        SQLiteProvider(path) as provider,
        SQLiteOutboxAdapter(provider=provider) as adapter,
    ):
        yield adapter


async def _stage(
    path: str, adapter: SQLiteOutboxAdapter, *records: OutboxRecord
) -> list[bool]:
    """Stage `records` in one transaction on a connection of the caller's."""
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        staged = [await adapter.enqueue(db, record) for record in records]
        await db.commit()
    return staged


async def _row(path: str, record: OutboxRecord) -> tuple[Any, ...] | None:
    """Return `(state, attempts, last_error)` of a stored record."""
    async with (
        aiosqlite.connect(path) as db,
        db.execute(
            "SELECT state, attempts, last_error FROM grelmicro_outbox "
            "WHERE id = ?",
            (str(record.id),),
        ) as cursor,
    ):
        row = await cursor.fetchone()
    return None if row is None else tuple(row)


# --- Pure helpers --------------------------------------------------------


def test_seconds_to_ms_rounds_up_and_never_goes_below_zero() -> None:
    """A delay rounds up to the millisecond, and a past time is due now."""
    assert _seconds_to_ms(0.1) == 100  # noqa: PLR2004
    assert _seconds_to_ms(0.0001) == 1
    assert _seconds_to_ms(-5) == 0


def test_load_object_reads_null_and_non_objects_as_empty() -> None:
    """A NULL column or a JSON value that is not an object reads as empty."""
    assert _load_object('{"a": 1}') == {"a": 1}
    assert _load_object(None) == {}
    assert _load_object("[1, 2]") == {}


@pytest.mark.parametrize("table", ["bad-name", "1table", "select"])
def test_invalid_or_reserved_table_name_is_refused(table: str) -> None:
    """A table name SQLite does not take unquoted is refused at build time."""
    with pytest.raises(SettingsValidationError, match=table):
        SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"), table=table)


def test_create_and_drop_table_sql_render_the_ddl() -> None:
    """The DDL accessors return the statements `auto_migrate` runs."""
    create = SQLiteOutboxAdapter.create_table_sql("my_outbox")
    assert len(create) == 3  # noqa: PLR2004
    assert create[0].startswith("CREATE TABLE IF NOT EXISTS my_outbox (")
    assert "my_outbox_claim_idx" in create[1]
    assert "my_outbox_dedup_idx" in create[2]
    assert all(";" in sql and sql.count(";") == 1 for sql in create)
    assert (
        SQLiteOutboxAdapter.drop_table_sql("my_outbox")
        == "DROP TABLE IF EXISTS my_outbox;"
    )


@pytest.mark.parametrize("accessor", ["create_table_sql", "drop_table_sql"])
def test_ddl_accessors_reject_bad_table_name(accessor: str) -> None:
    """Both DDL accessors refuse a name that is not an identifier."""
    with pytest.raises(SettingsValidationError):
        getattr(SQLiteOutboxAdapter, accessor)("x; DROP TABLE y")


def test_backend_scope_is_host() -> None:
    """The processes on one host share the file, and no more."""
    assert SQLiteOutboxAdapter.scope == "host"


def test_provider_factory_binds_the_provider_and_ignores_notify() -> None:
    """`outbox_backend()` takes the component's settings, `notify` aside."""
    provider = SQLiteProvider(":memory:")

    adapter = provider.outbox_backend(
        table="my_outbox", auto_migrate=False, notify=True
    )

    assert isinstance(adapter, SQLiteOutboxAdapter)
    assert adapter.provider is provider
    assert adapter._table == "my_outbox"
    assert adapter._auto_migrate is False


def test_outbox_on_a_sqlite_provider_builds_the_sqlite_adapter() -> None:
    """`Outbox(sqlite)` builds the SQLite adapter with the config's table."""
    outbox = Outbox(SQLiteProvider(":memory:"), requires="host", table="mine")

    assert isinstance(outbox.backend, SQLiteOutboxAdapter)
    assert outbox.backend._table == "mine"


def test_rebind_provider_swaps_the_provider() -> None:
    """`Grelmicro` sharing rebinds the adapter to the shared provider."""
    adapter = SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"))
    shared = SQLiteProvider(":memory:")

    adapter._rebind_provider(shared)

    assert adapter.provider is shared
    assert adapter._owns_provider is False


# --- Lifecycle -----------------------------------------------------------


async def test_adapter_owns_env_built_provider(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no provider, the adapter builds one from the env and closes it."""
    monkeypatch.setenv("SQLITE_PATH", path)
    adapter = SQLiteOutboxAdapter()

    async with adapter:
        assert adapter.provider._is_open()
        await _stage(path, adapter, _record())
        assert (
            len(await adapter.claim(topics=["job"], limit=10, lease=LONG)) == 1
        )

    assert not adapter.provider._is_open()


async def test_auto_migrate_false_creates_no_table(path: str) -> None:
    """With `auto_migrate=False` the app's migration owns the table."""
    async with (
        SQLiteProvider(path) as provider,
        SQLiteOutboxAdapter(provider=provider, auto_migrate=False),
        provider.client.execute(
            "SELECT count(*) FROM sqlite_master WHERE name = 'grelmicro_outbox'"
        ) as cursor,
    ):
        assert await cursor.fetchone() == (0,)


async def test_the_ddl_from_create_table_sql_serves_the_adapter(
    path: str,
) -> None:
    """A table made from `create_table_sql()` is the one the adapter uses."""
    async with aiosqlite.connect(path) as db:
        for sql in SQLiteOutboxAdapter.create_table_sql():
            await db.execute(sql)
        await db.commit()
    async with (
        SQLiteProvider(path) as provider,
        SQLiteOutboxAdapter(provider=provider, auto_migrate=False) as adapter,
    ):
        await _stage(path, adapter, _record())
        assert (
            len(await adapter.claim(topics=["job"], limit=1, lease=LONG)) == 1
        )


async def test_migrate_runs_twice_without_error(path: str) -> None:
    """Opening the file again keeps the table: the DDL is idempotent."""
    for _ in range(2):
        async with (
            SQLiteProvider(path) as provider,
            SQLiteOutboxAdapter(provider=provider),
        ):
            pass


async def test_aenter_closes_owned_provider_on_migrate_failure(
    path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed migration closes the provider the adapter opened."""
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE grelmicro_outbox (id TEXT)")
        await db.commit()
    monkeypatch.setenv("SQLITE_PATH", path)
    adapter = SQLiteOutboxAdapter()

    with pytest.raises(Exception, match="available_at"):
        await adapter.__aenter__()

    assert not adapter.provider._is_open()


async def test_wait_notify_sleeps_for_the_timeout(
    backend: SQLiteOutboxAdapter,
) -> None:
    """With no commit signal, a wait lasts its whole timeout."""
    loop = asyncio.get_running_loop()
    start = loop.time()

    await backend.wait_notify(timeout=0.05)

    assert loop.time() - start >= 0.04  # noqa: PLR2004


# --- Publish inside the caller's transaction -----------------------------


async def test_enqueue_joins_the_callers_transaction(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A rolled back transaction takes its message with it."""
    kept, dropped = _record(), _record()
    async with aiosqlite.connect(path) as db:
        await db.execute("BEGIN IMMEDIATE")
        assert await backend.enqueue(db, dropped) is True
        await db.rollback()
        await db.execute("BEGIN")
        assert await backend.enqueue(db, kept) is True
        # Not committed yet, so the relay cannot see it.
        assert await backend.claim(topics=["job"], limit=10, lease=LONG) == []
        await db.commit()

    claimed = await backend.claim(topics=["job"], limit=10, lease=LONG)
    assert [record.id for record in claimed] == [kept.id]


async def test_enqueue_requires_an_open_transaction(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A connection outside a transaction would commit the message alone."""
    async with aiosqlite.connect(path) as db:
        with pytest.raises(OutboxTransactionError, match="BEGIN IMMEDIATE"):
            await backend.enqueue(db, _record())


async def test_enqueue_refuses_the_provider_and_its_connection(
    backend: SQLiteOutboxAdapter,
) -> None:
    """The provider's connection runs the relay's own transactions."""
    for handle in (backend.provider, backend.provider.client):
        with pytest.raises(OutboxHandleError, match="your own connection"):
            await backend.enqueue(handle, _record())


async def test_enqueue_refuses_an_unknown_handle() -> None:
    """A handle that is no connection or async session is refused."""
    adapter = SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"))

    with pytest.raises(OutboxHandleError, match="got object"):
        await adapter.enqueue(object(), _record())


async def test_enqueue_refuses_a_sync_sqlalchemy_session() -> None:
    """A sync `Session` cannot be awaited, so it is refused."""
    from sqlalchemy.orm import Session  # noqa: PLC0415

    adapter = SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"))

    with pytest.raises(OutboxHandleError, match="got Session"):
        await adapter.enqueue(Session(), _record())


async def test_enqueue_refuses_a_session_on_another_database() -> None:
    """A session on Postgres would stage where the relay never reads."""
    from sqlalchemy.ext.asyncio import (  # noqa: PLC0415
        AsyncSession,
        create_async_engine,
    )

    adapter = SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"))
    engine = create_async_engine("postgresql+asyncpg://u:p@localhost/db")
    try:
        with pytest.raises(OutboxHandleError, match="session on postgresql"):
            await adapter.enqueue(AsyncSession(engine), _record())
    finally:
        await engine.dispose()


async def test_enqueue_sqlalchemy_requires_a_transaction() -> None:
    """A session with no transaction open is refused."""
    from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

    adapter = SQLiteOutboxAdapter(provider=SQLiteProvider(":memory:"))

    with pytest.raises(OutboxTransactionError):
        await adapter.enqueue(AsyncSession(), _record())


async def test_enqueue_via_sqlalchemy_session_and_connection(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """An `AsyncSession` and an `AsyncConnection` both join their transaction."""
    from sqlalchemy.ext.asyncio import (  # noqa: PLC0415
        AsyncSession,
        create_async_engine,
    )

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    on_session, on_connection, rolled_back = _record(), _record(), _record()
    try:
        async with AsyncSession(engine) as session, session.begin():
            assert await backend.enqueue(session, on_session) is True
        async with engine.begin() as connection:
            assert await backend.enqueue(connection, on_connection) is True
        async with AsyncSession(engine) as session, session.begin():
            await backend.enqueue(session, rolled_back)
            await session.rollback()
    finally:
        await engine.dispose()

    claimed = await backend.claim(topics=["job"], limit=10, lease=LONG)
    assert {record.id for record in claimed} == {
        on_session.id,
        on_connection.id,
    }


async def test_enqueue_via_sqlmodel_session(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A SQLModel `AsyncSession` stages with the row it adds."""
    pytest.importorskip("sqlmodel")
    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415
    from sqlmodel import Field, SQLModel  # noqa: PLC0415
    from sqlmodel.ext.asyncio.session import AsyncSession  # noqa: PLC0415

    class Hero(SQLModel, table=True):
        __tablename__ = "outbox_sqlite_hero"
        id: int | None = Field(default=None, primary_key=True)
        name: str

    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                SQLModel.metadata.create_all,
                tables=[SQLModel.metadata.tables["outbox_sqlite_hero"]],
            )
        async with AsyncSession(engine) as session, session.begin():
            session.add(Hero(name="Deadpond"))
            assert await backend.enqueue(session, _record()) is True
    finally:
        await engine.dispose()

    assert len(await backend.claim(topics=["job"], limit=10, lease=LONG)) == 1


async def test_dedup_key_skips_a_second_publish(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A colliding `dedup_key` is skipped and reported False."""
    first, second = _record(dedup_key="order-1"), _record(dedup_key="order-1")

    assert await _stage(path, backend, first, second) == [True, False]
    assert await _row(path, second) is None


async def test_payload_headers_and_key_round_trip(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """What `publish` stores is what the relay hands the handler."""
    record = _record(
        key="cart-7", payload={"n": 1, "tags": ["a"]}, headers={"trace": "x"}
    )
    await _stage(path, backend, record)

    (claimed,) = await backend.claim(topics=["job"], limit=1, lease=LONG)

    assert claimed.key == "cart-7"
    assert claimed.payload == {"n": 1, "tags": ["a"]}
    assert claimed.headers == {"trace": "x"}
    assert claimed.attempts == 1


# --- Claim, lease and retry ----------------------------------------------


async def test_claim_takes_only_due_messages_of_handled_topics(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A message of another topic or held back by a delay is left alone."""
    now = _record()
    later = _record(available_at=datetime.now(UTC) + timedelta(seconds=0.4))
    other = _record(topic="other")
    await _stage(path, backend, now, later, other)

    assert await backend.claim(topics=[], limit=10, lease=LONG) == []
    first = await backend.claim(topics=["job"], limit=10, lease=LONG)
    await asyncio.sleep(0.5)
    second = await backend.claim(topics=["job"], limit=10, lease=LONG)

    assert [record.id for record in first] == [now.id]
    assert [record.id for record in second] == [later.id]


async def test_claim_returns_at_most_limit_in_id_order(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A claim takes the oldest `limit` due messages."""
    records = [_record(payload={"n": n}) for n in range(5)]
    await _stage(path, backend, *records)

    claimed = await backend.claim(topics=["job"], limit=3, lease=LONG)

    assert [record.id for record in claimed] == [r.id for r in records[:3]]


async def test_lease_hides_a_claim_and_lapses_to_a_reclaim(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A claimed message is invisible until its lease ends, then comes back."""
    record = _record()
    await _stage(path, backend, record)

    (first,) = await backend.claim(topics=["job"], limit=10, lease=LEASE)
    hidden = await backend.claim(topics=["job"], limit=10, lease=LEASE)
    await asyncio.sleep(0.4)
    (second,) = await backend.claim(topics=["job"], limit=10, lease=LONG)

    assert first.attempts == 1
    assert hidden == []
    assert second.id == record.id
    assert second.attempts == 2  # noqa: PLR2004


async def test_a_stale_relay_cannot_settle_a_reclaimed_message(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """The attempt count fences a relay whose lease lapsed."""
    record = _record()
    await _stage(path, backend, record)
    (stale,) = await backend.claim(topics=["job"], limit=1, lease=LEASE)
    await asyncio.sleep(0.4)
    (fresh,) = await backend.claim(topics=["job"], limit=1, lease=LONG)

    await backend.complete(
        message_id=stale.id, attempts=stale.attempts, keep=False
    )
    await backend.reschedule(
        message_id=stale.id,
        attempts=stale.attempts,
        delay=0,
        error="x",
        dead=True,
    )

    assert await _row(path, record) == ("processing", 2, None)
    await backend.complete(
        message_id=fresh.id, attempts=fresh.attempts, keep=False
    )
    assert await _row(path, record) is None


async def test_reschedule_retries_after_the_delay(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A retried message waits out its delay and keeps its error."""
    record = _record()
    await _stage(path, backend, record)
    (claimed,) = await backend.claim(topics=["job"], limit=1, lease=LONG)

    await backend.reschedule(
        message_id=claimed.id,
        attempts=claimed.attempts,
        delay=0.3,
        error="boom",
        dead=False,
    )

    assert await _row(path, record) == ("pending", 1, "boom")
    assert await backend.claim(topics=["job"], limit=1, lease=LONG) == []
    await asyncio.sleep(0.4)
    (again,) = await backend.claim(topics=["job"], limit=1, lease=LONG)
    assert again.attempts == 2  # noqa: PLR2004


async def test_concurrent_claims_stay_within_their_limit(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """Concurrent claims never return more than their limit or a message twice."""
    await _stage(
        path, backend, *(_record(payload={"n": n}) for n in range(200))
    )

    batches = await asyncio.gather(
        *(backend.claim(topics=["job"], limit=2, lease=LONG) for _ in range(40))
    )

    assert all(len(batch) <= 2 for batch in batches)  # noqa: PLR2004
    ids = [record.id for batch in batches for record in batch]
    assert len(ids) == len(set(ids)) == 80  # noqa: PLR2004


async def test_two_providers_on_one_file_claim_disjoint_sets(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """Two connections to the file never claim the same message."""
    await _stage(path, backend, *(_record(payload={"n": n}) for n in range(50)))
    async with (
        SQLiteProvider(path) as other_provider,
        SQLiteOutboxAdapter(provider=other_provider) as other,
    ):
        batches = await asyncio.gather(
            *(
                adapter.claim(topics=["job"], limit=5, lease=LONG)
                for _ in range(10)
                for adapter in (backend, other)
            )
        )

    ids = [record.id for batch in batches for record in batch]
    assert len(ids) == len(set(ids)) == 50  # noqa: PLR2004


# --- Settle, dead-letter, redrive, purge ---------------------------------


async def test_complete_deletes_or_keeps_the_row(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """`keep=False` deletes a delivered row, `keep=True` flags it delivered."""
    deleted, kept = _record(), _record()
    await _stage(path, backend, deleted, kept)
    claimed = await backend.claim(topics=["job"], limit=2, lease=LONG)
    by_id = {record.id: record for record in claimed}

    await backend.complete(
        message_id=deleted.id, attempts=by_id[deleted.id].attempts, keep=False
    )
    await backend.complete(
        message_id=kept.id, attempts=by_id[kept.id].attempts, keep=True
    )

    assert await _row(path, deleted) is None
    assert await _row(path, kept) == ("delivered", 1, None)
    assert await backend.claim(topics=["job"], limit=2, lease=LONG) == []


async def test_dead_rows_redrive_by_topic_or_all(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """Redrive moves dead rows back to pending, for one topic or every one."""
    job, other = _record(), _record(topic="other")
    await _stage(path, backend, job, other)
    for record in await backend.claim(
        topics=["job", "other"], limit=2, lease=LONG
    ):
        await backend.reschedule(
            message_id=record.id,
            attempts=record.attempts,
            delay=0,
            error="boom",
            dead=True,
        )
    assert (
        await backend.claim(topics=["job", "other"], limit=2, lease=LONG) == []
    )

    assert await backend.redrive(topic="job") == 1
    assert await _row(path, job) == ("pending", 0, None)
    assert await _row(path, other) == ("dead", 1, "boom")
    assert await backend.redrive() == 1
    assert await backend.redrive() == 0


async def test_purge_filters_states_and_age(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """Purge removes terminal rows of the given states older than the window."""
    delivered, dead, pending = _record(), _record(), _record()
    await _stage(path, backend, delivered, dead)
    claimed = {
        r.id: r
        for r in await backend.claim(topics=["job"], limit=2, lease=LONG)
    }
    await backend.complete(
        message_id=delivered.id,
        attempts=claimed[delivered.id].attempts,
        keep=True,
    )
    await backend.reschedule(
        message_id=dead.id,
        attempts=claimed[dead.id].attempts,
        delay=0,
        error="x",
        dead=True,
    )
    await _stage(path, backend, pending)

    assert await backend.purge(older_than=timedelta(hours=1)) == 0
    await asyncio.sleep(0.05)
    assert (
        await backend.purge(
            older_than=timedelta(milliseconds=10), states=("delivered",)
        )
        == 1
    )
    assert await backend.purge(states=("dead",)) == 1
    assert await backend.purge() == 0
    assert await _row(path, pending) == ("pending", 0, None)


async def test_a_dead_row_ages_from_its_death(
    path: str, backend: SQLiteOutboxAdapter
) -> None:
    """A row staged long ago is kept by a window that started at its death."""
    record = _record()
    await _stage(path, backend, record)
    async with aiosqlite.connect(path) as db:
        await db.execute(
            "UPDATE grelmicro_outbox SET created_at = created_at - 172800000"
        )
        await db.commit()
    (claimed,) = await backend.claim(topics=["job"], limit=1, lease=LONG)
    await backend.reschedule(
        message_id=claimed.id,
        attempts=claimed.attempts,
        delay=0,
        error="x",
        dead=True,
    )

    assert await backend.purge(older_than=timedelta(days=1)) == 0


# --- Through the Outbox component ----------------------------------------


async def test_outbox_delivers_a_committed_message(path: str) -> None:
    """Publish in a transaction, commit, and the relay delivers it."""
    sqlite = SQLiteProvider(path)
    outbox = Outbox(sqlite, requires="host", poll_interval=0.05, retry_jitter=0)
    seen: list[Message[Job]] = []

    @outbox.handler(Job)
    async def handle(message: Message[Job]) -> None:
        seen.append(message)

    async with sqlite, outbox:
        async with aiosqlite.connect(path) as db:
            await db.execute("BEGIN IMMEDIATE")
            assert await outbox.publish(db, Job(n=1)) is True
            await db.commit()
        await _wait(lambda: seen)

    assert seen[0].data == Job(n=1)
    assert seen[0].attempts == 1


async def test_outbox_dead_letters_after_max_attempts_and_redrives(
    path: str,
) -> None:
    """A failing handler runs `max_attempts` times, then redrive replays it."""
    sqlite = SQLiteProvider(path)
    outbox = Outbox(
        sqlite,
        requires="host",
        poll_interval=0.05,
        retry_base=0.02,
        retry_jitter=0,
        max_attempts=2,
    )
    calls = 0

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:  # noqa: ARG001
        nonlocal calls
        calls += 1
        msg = "boom"
        raise RuntimeError(msg)

    async with sqlite, outbox:
        async with aiosqlite.connect(path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await outbox.publish(db, "job", {"n": 1})
            await db.commit()
        await _wait(lambda: calls >= 2)  # noqa: PLR2004
        await asyncio.sleep(0.3)
        assert calls == 2  # noqa: PLR2004
        assert await outbox.redrive(topic="job") == 1
        await _wait(lambda: calls >= 3)  # noqa: PLR2004


async def test_outbox_keeps_delivered_rows_when_asked(path: str) -> None:
    """`keep_delivered=None` keeps the delivered row for good."""
    sqlite = SQLiteProvider(path)
    outbox = Outbox(
        sqlite, requires="host", poll_interval=0.05, keep_delivered=None
    )
    seen: list[Message[object]] = []

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        seen.append(message)

    async with sqlite, outbox:
        async with aiosqlite.connect(path) as db:
            await db.execute("BEGIN IMMEDIATE")
            await outbox.publish(db, "job", {"n": 1}, dedup_key="once")
            await db.commit()
        await _wait(lambda: seen)
        await asyncio.sleep(0.1)
        async with aiosqlite.connect(path) as db:
            await db.execute("BEGIN IMMEDIATE")
            # The kept row still holds its dedup key.
            assert (
                await outbox.publish(db, "job", {"n": 1}, dedup_key="once")
                is False
            )
            await db.commit()

    async with (
        aiosqlite.connect(path) as db,
        db.execute("SELECT state FROM grelmicro_outbox") as cursor,
    ):
        assert await cursor.fetchall() == [("delivered",)]
