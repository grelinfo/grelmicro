"""Public API of `Idempotency.within` and `run_within`, with no database."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest
from pydantic import BaseModel

from grelmicro import Grelmicro, idempotency
from grelmicro.clock import VirtualClock
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.http import IdempotentRequestsMiddleware
from grelmicro.idempotency import (
    Idempotency,
    IdempotencyConfig,
    IdempotencyError,
    IdempotencyHandleError,
    IdempotencyStateError,
    IdempotencyTransactionError,
    IdempotencyWaitTimeoutError,
    idempotent,
)
from grelmicro.idempotency import postgres as idempotency_postgres
from grelmicro.idempotency.postgres import (
    _ADVISORY_NAMESPACE,
    PostgresIdempotencyAdapter,
)
from grelmicro.providers._sqlalchemy import EnginePool
from grelmicro.providers.postgres import PostgresProvider
from tests._postgres import executed_statements, mock_pool

pytestmark = [pytest.mark.timeout(10)]

TABLE = "grelmicro_idempotency"


class Order(BaseModel):
    """A response to store."""

    id: int


def provider(pool: Any | None = None) -> PostgresProvider:  # noqa: ANN401
    """Return a provider that never opens a connection."""
    return PostgresProvider.from_client(
        pool or MagicMock(spec=asyncpg.Pool), table_names="prefixed"
    )


def orders(**kwargs: Any) -> Idempotency[Order]:  # noqa: ANN401
    """Return an `Idempotency` on a Postgres store that is not open."""
    backend = provider().idempotency_backend()
    return Idempotency[Order]("orders", backend=backend, **kwargs)


class FakeConnection:
    """An asyncpg connection that answers the claim from a script.

    `inserts` answers each claim insert, `rows` each read and `takeovers`
    each takeover. A read past the end of `rows` finds no record. `locks`
    answers each try of the advisory lock. `store_status` is the status of
    the store.
    """

    def __init__(
        self,
        *,
        inserts: list[int | None] | None = None,
        rows: list[dict[str, Any] | None] | None = None,
        takeovers: list[int | None] | None = None,
        locks: list[bool] | None = None,
        in_transaction: bool = True,
        store_status: str = "UPDATE 1",
    ) -> None:
        """Keep the script."""
        self.inserts = list(inserts or [1])
        self.rows = list(rows or [])
        self.takeovers = list(takeovers or [])
        self.locks = list(locks or [True])
        self.in_transaction = in_transaction
        self.store_status = store_status
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def is_in_transaction(self) -> bool:
        """Say whether a transaction is open."""
        return self.in_transaction

    async def fetchval(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        """Answer the lock, the insert or the takeover."""
        self.statements.append((sql, args))
        if "pg_try_advisory_xact_lock" in sql:
            return self.locks.pop(0) if len(self.locks) > 1 else self.locks[0]
        if sql.lstrip().startswith("INSERT"):
            return self.inserts.pop(0)
        return self.takeovers.pop(0)

    async def fetchrow(self, sql: str, *args: Any) -> Any:  # noqa: ANN401
        """Answer the read."""
        self.statements.append((sql, args))
        return self.rows.pop(0) if self.rows else None

    async def execute(self, sql: str, *args: object) -> str:
        """Record the store or the wait."""
        self.statements.append((sql, args))
        return self.store_status if "SET response" in sql else "SELECT 1"


def row(
    *,
    fingerprint: str | None = None,
    response: bytes | None = b'{"id": 1}',
    pending: int | None = None,
    expired: bool = False,
) -> dict[str, Any]:
    """Return a stored record as the read returns it."""
    return {
        "fingerprint": fingerprint,
        "response": response,
        "pending": pending,
        "expired": expired,
    }


_OPENED: list[PostgresIdempotencyAdapter] = []
"""Stores a test opened through `open_store`, closed when it ends."""


async def open_store() -> PostgresIdempotencyAdapter:
    """Return a store that is open on a fake pool, closed after the test."""
    store = provider(mock_pool()).idempotency_backend(auto_migrate=False)
    opened = await store.__aenter__()
    _OPENED.append(opened)
    return opened


@pytest.fixture(autouse=True)
async def close_opened_stores() -> AsyncIterator[None]:
    """Close every store the test opened, so no cleanup task outlives it."""
    yield
    while _OPENED:
        store = _OPENED.pop()
        if store._open:
            await store.__aexit__(None, None, None)


def test_within_signature() -> None:
    """The handle and the key come first, the rest is keyword-only."""
    parameters = inspect.signature(Idempotency.within).parameters
    assert list(parameters)[1:3] == ["handle", "key"]
    for name in ("fingerprint", "max_wait"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is None


def test_run_within_signature() -> None:
    """`run_within` is `run` with the handle first."""
    parameters = inspect.signature(Idempotency.run_within).parameters
    assert list(parameters)[1:4] == ["handle", "key", "factory"]
    for name in ("fingerprint", "max_wait"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is None


@pytest.mark.parametrize("door", ["__init__", "from_config"])
def test_backend_is_keyword_only(door: str) -> None:
    """Both doors take `backend=`."""
    parameters = inspect.signature(getattr(Idempotency, door)).parameters
    assert parameters["backend"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["backend"].default is None


def test_from_config_takes_the_backend() -> None:
    """`from_config` binds the same store as the constructor."""
    backend = provider().idempotency_backend()
    instance = Idempotency.from_config(
        "orders", IdempotencyConfig(), backend=backend
    )
    with pytest.raises(IdempotencyStateError):
        instance("key")


@pytest.mark.parametrize(
    "name", ["IdempotencyHandleError", "IdempotencyTransactionError"]
)
def test_public_names(name: str) -> None:
    """The new errors are public."""
    assert name in idempotency.__all__
    assert getattr(idempotency, name) is not None


@pytest.mark.parametrize(
    ("error", "base"),
    [
        (IdempotencyHandleError, TypeError),
        (IdempotencyTransactionError, RuntimeError),
    ],
)
def test_error_bases(error: type[Exception], base: type[Exception]) -> None:
    """The errors follow their outbox siblings."""
    assert issubclass(error, IdempotencyError)
    assert issubclass(error, base)


def test_provider_builds_the_store() -> None:
    """`idempotency_backend()` borrows the provider and reaches every process."""
    source = provider()
    store = source.idempotency_backend()
    assert isinstance(store, PostgresIdempotencyAdapter)
    assert store.provider is source
    assert store.scope == "cluster"


@pytest.fixture
def env_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the implicit provider a URL to read."""
    monkeypatch.setenv(
        "IDEM_TEST_POSTGRES_URL", "postgresql://user:pw@host:5432/db"
    )


@pytest.mark.usefixtures("env_url")
def test_store_owns_a_provider_of_its_own() -> None:
    """Without `provider=`, the store builds one from the environment."""
    store = PostgresIdempotencyAdapter(
        env_prefix="IDEM_TEST_POSTGRES_", auto_migrate=False
    )
    assert store._owns_provider
    assert isinstance(store.provider, PostgresProvider)
    shared = provider()
    store._rebind_provider(shared)
    assert store.provider is shared
    assert not store._owns_provider


@pytest.mark.usefixtures("env_url")
async def test_owned_provider_opens_and_closes_with_the_store() -> None:
    """A store that owns its provider opens and closes it."""
    store = PostgresIdempotencyAdapter(
        env_prefix="IDEM_TEST_POSTGRES_", auto_migrate=False
    )
    owned = MagicMock()
    owned.__aenter__ = AsyncMock()
    owned.__aexit__ = AsyncMock()
    store._provider = owned
    async with store:
        owned.__aenter__.assert_awaited_once()
    owned.__aexit__.assert_awaited_once_with(None, None, None)
    await store.__aenter__()
    try:
        raise ValueError("boom")  # noqa: EM101, TRY301
    except ValueError as error:
        await store.__aexit__(ValueError, error, error.__traceback__)
        owned.__aexit__.assert_awaited_with(
            ValueError, error, error.__traceback__
        )


async def test_borrowed_provider_is_never_opened_or_closed() -> None:
    """A store given `provider=` leaves its lifecycle to the caller."""
    borrowed = MagicMock()
    borrowed.__aenter__ = AsyncMock()
    borrowed.__aexit__ = AsyncMock()
    store = PostgresIdempotencyAdapter(provider=borrowed, auto_migrate=False)
    async with store:
        pass
    borrowed.__aenter__.assert_not_awaited()
    borrowed.__aexit__.assert_not_awaited()


async def test_store_counts_its_owners_and_opens_again() -> None:
    """Each close counts one owner off, and a closed store opens afresh."""
    store = provider(mock_pool()).idempotency_backend(auto_migrate=False)
    for _ in range(3):
        await store.__aenter__()
    for _ in range(2):
        await store.__aexit__(None, None, None)
        assert store._open
    await store.__aexit__(None, None, None)
    assert not store._open
    assert store._janitor_task is None
    _OPENED.append(await store.__aenter__())
    assert store._open
    assert store._janitor_task is not None


@pytest.mark.usefixtures("env_url")
async def test_failed_migration_closes_an_owned_provider() -> None:
    """A schema that cannot be created leaves no pool open."""
    store = PostgresIdempotencyAdapter(env_prefix="IDEM_TEST_POSTGRES_")
    owned = MagicMock()
    owned.__aenter__ = AsyncMock()
    owned.__aexit__ = AsyncMock()
    owned.client.acquire.side_effect = OSError("down")
    store._provider = owned
    with pytest.raises(OSError, match="down") as caught:
        await store.__aenter__()
    owned.__aexit__.assert_awaited_once()
    call = owned.__aexit__.await_args
    assert call is not None
    exc_type, exc_value, traceback = call.args
    assert exc_type is OSError
    assert exc_value is caught.value
    chain = caught.value.__traceback__
    while chain is not None and chain is not traceback:
        chain = chain.tb_next
    assert chain is not None


async def test_failed_migration_leaves_a_borrowed_provider_open() -> None:
    """A borrowed provider is the caller's to close."""
    pool = MagicMock()
    pool.acquire.side_effect = OSError("down")
    source = provider(pool)
    store = source.idempotency_backend()
    with pytest.raises(OSError, match="down"):
        await store.__aenter__()


async def test_auto_migrate_creates_both_tables() -> None:
    """Opening the store creates the record table and its guard."""
    pool = mock_pool()
    async with provider(pool).idempotency_backend():
        pass
    statements = "\n".join(executed_statements(pool))
    lock = pool.connection.execute.await_args_list[0].args
    assert lock == ("SELECT pg_advisory_xact_lock(hashtext($1))", TABLE)
    assert f"CREATE TABLE IF NOT EXISTS {TABLE}_guard" in statements
    assert f"CREATE TABLE IF NOT EXISTS {TABLE} (" in statements


async def test_auto_migrate_off_creates_nothing() -> None:
    """`auto_migrate=False` leaves the table to the caller."""
    pool = mock_pool()
    async with provider(pool).idempotency_backend(auto_migrate=False):
        pass
    assert executed_statements(pool) == []


def test_create_and_drop_sql_name_both_tables() -> None:
    """The DDL is available to a migration tool."""
    create = PostgresIdempotencyAdapter.create_table_sql()
    assert "id smallint PRIMARY KEY CHECK (false)" in create
    assert f"CONSTRAINT {TABLE}_response_not_stored" in create
    assert "DEFERRABLE INITIALLY DEFERRED" in create
    assert "PRIMARY KEY (name, key)" in create
    drop = PostgresIdempotencyAdapter.drop_table_sql()
    assert drop == f"DROP TABLE IF EXISTS {TABLE}, {TABLE}_guard;"
    assert "keys (" in PostgresIdempotencyAdapter.create_table_sql("keys")


@pytest.mark.parametrize("table_name", ["bad name", "1st", "x;drop"])
def test_table_name_must_be_an_identifier(table_name: str) -> None:
    """A table name that is not a SQL identifier is refused everywhere."""
    with pytest.raises(SettingsValidationError):
        provider().idempotency_backend(table_name=table_name)
    with pytest.raises(SettingsValidationError):
        PostgresIdempotencyAdapter.create_table_sql(table_name)
    with pytest.raises(SettingsValidationError):
        PostgresIdempotencyAdapter.drop_table_sql(table_name)


def test_long_table_name_is_refused() -> None:
    """A name Postgres would cut is refused, as the job store does."""
    provider().idempotency_backend(table_name="t" * 43)
    with pytest.raises(SettingsValidationError, match="longer than 43"):
        provider().idempotency_backend(table_name="t" * 44)
    with pytest.raises(SettingsValidationError):
        PostgresIdempotencyAdapter.create_table_sql("t" * 44)


def test_lock_text_follows_the_table() -> None:
    """One name and key in two tables hash two different lock texts."""
    lock_key = PostgresIdempotencyAdapter._lock_key
    assert lock_key("one", "orders", "k") != lock_key("two", "orders", "k")
    # Two names whose CRC-32 is equal still lock apart.
    assert lock_key("t_vvekwlpxlsfh", "orders", "k") != lock_key(
        "t_duxbdagnvvkn", "orders", "k"
    )


def test_table_name_folds_to_lower_case() -> None:
    """`Orders` and `orders` are one Postgres table, so they share one lock space."""
    upper = provider().idempotency_backend(table_name="Orders")
    lower = provider().idempotency_backend(table_name="orders")
    assert upper._table_name == lower._table_name == "orders"
    assert "Orders" not in upper._claim_sql
    for sql in (
        upper._claim_sql,
        upper._read_sql,
        upper._takeover_sql,
        upper._store_sql,
        upper._sweep_sql,
    ):
        assert " orders " in sql
    create = PostgresIdempotencyAdapter.create_table_sql("Orders")
    assert create == PostgresIdempotencyAdapter.create_table_sql("orders")
    drop = PostgresIdempotencyAdapter.drop_table_sql("Orders")
    assert drop == "DROP TABLE IF EXISTS orders, orders_guard;"


def test_lock_key_keeps_name_and_key_apart() -> None:
    """Namespace `a:b` with key `c` never meets namespace `a` with key `b:c`."""
    lock_key = PostgresIdempotencyAdapter._lock_key
    assert lock_key("t", "a:b", "c") != lock_key("t", "a", "b:c")
    assert lock_key("t:1", "a", "c") != lock_key("t", "1:a", "c")


async def test_unopened_store_raises() -> None:
    """A store that is not open never runs the factory."""
    instance = orders()
    factory = MagicMock()
    with pytest.raises(OutOfContextError, match="not open"):
        await instance.run_within(FakeConnection(), "key", factory)
    factory.assert_not_called()


async def test_closed_store_raises() -> None:
    """A store that closed again refuses too."""
    store = await open_store()
    await store.__aexit__(None, None, None)
    instance = Idempotency[Order]("orders", backend=store)
    with pytest.raises(OutOfContextError):
        await instance.run_within(FakeConnection(), "key", MagicMock())


async def test_within_needs_a_backend() -> None:
    """`within` never falls back to the cache."""
    plain = Idempotency[Order]("orders")
    with pytest.raises(IdempotencyStateError, match="backend="):
        plain.within(FakeConnection(), "key")
    factory = MagicMock()
    with pytest.raises(IdempotencyStateError, match="backend="):
        await plain.run_within(FakeConnection(), "key", factory)
    factory.assert_not_called()


def test_backend_refuses_requires() -> None:
    """The store reaches every process, so `requires=` has nothing to check."""
    backend = provider().idempotency_backend()
    with pytest.raises(TypeError, match="requires="):
        Idempotency("orders", backend=backend, requires="process")
    with pytest.raises(TypeError, match="requires="):
        Idempotency.from_config(
            "orders", IdempotencyConfig(), backend=backend, requires="cluster"
        )


def test_backend_refuses_a_cache() -> None:
    """One `Idempotency` has one store."""
    backend = provider().idempotency_backend()
    with pytest.raises(TypeError, match="cache="):
        Idempotency("orders", backend=backend, cache=MagicMock())
    with pytest.raises(TypeError, match="cache="):
        Idempotency.from_config(
            "orders", IdempotencyConfig(), backend=backend, cache=MagicMock()
        )


def test_block_form_is_refused_at_once() -> None:
    """`idem(key)` raises before any `async with`."""
    with pytest.raises(IdempotencyStateError, match="within"):
        orders()("key")


async def test_run_is_refused() -> None:
    """`run` never reaches the cache."""
    factory = MagicMock()
    with pytest.raises(IdempotencyStateError, match="within"):
        await orders().run("key", factory)
    factory.assert_not_called()


def test_decorator_is_refused_when_built() -> None:
    """`@idempotent` refuses before the function is ever called."""
    with pytest.raises(IdempotencyStateError, match="within"):
        idempotent(orders(), key=lambda: "key")


def test_middleware_is_refused_when_built() -> None:
    """The HTTP middleware stores in the cache, so it refuses the table."""
    with pytest.raises(IdempotencyStateError, match="within"):
        IdempotentRequestsMiddleware(MagicMock(), idempotency=orders())


async def test_store_opens_with_the_app() -> None:
    """`Grelmicro(uses=[store])` opens the provider found inside, then the store."""
    pool = mock_pool()
    source = provider(pool)
    store = source.idempotency_backend()
    async with Grelmicro(uses=[store]):
        assert store._open
    assert not store._open
    assert any(TABLE in sql for sql in executed_statements(pool))


async def test_no_cache_and_no_lock_needed_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store replaces the cache and the lock in the backend check."""
    monkeypatch.setenv("GREL_ENVIRONMENT", "production")
    backend = provider(mock_pool()).idempotency_backend()
    instance = Idempotency[Order]("orders", backend=backend)
    async with Grelmicro(uses=[backend]):
        assert instance.requires == "cluster"


class TestHandles:
    """Only an asyncpg connection inside a transaction is taken."""

    async def test_connection_outside_a_transaction_is_refused(self) -> None:
        """The record must join the caller's transaction."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        factory = MagicMock()
        with pytest.raises(IdempotencyTransactionError):
            await instance.run_within(
                FakeConnection(in_transaction=False), "key", factory
            )
        factory.assert_not_called()

    @pytest.mark.parametrize(
        "handle", ["pool", "engine_pool", "object", "no_transaction_check"]
    )
    async def test_other_handles_are_refused(self, handle: str) -> None:
        """A pool, an engine pool or anything else raises the handle error."""
        handles: dict[str, Any] = {
            "pool": MagicMock(spec=asyncpg.Pool),
            "engine_pool": MagicMock(spec=EnginePool),
            "object": object(),
            "no_transaction_check": SimpleNamespace(fetchval=AsyncMock()),
        }
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        factory = MagicMock()
        with pytest.raises(IdempotencyHandleError):
            await instance.run_within(handles[handle], "key", factory)
        factory.assert_not_called()

    async def test_session_is_not_taken_yet(self) -> None:
        """A SQLAlchemy session names what is taken."""
        from sqlalchemy.ext.asyncio import AsyncSession  # noqa: PLC0415

        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        with pytest.raises(IdempotencyHandleError, match="asyncpg"):
            await instance.run_within(
                MagicMock(spec=AsyncSession), "key", MagicMock()
            )

    async def test_store_checks_the_transaction_again(self) -> None:
        """A transaction ended inside the block refuses `op.store(...)`."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection()
        async with instance.within(conn, "key") as op:
            conn.in_transaction = False
            with pytest.raises(IdempotencyTransactionError):
                op.store(Order(id=1))
            conn.in_transaction = True
            op.store(Order(id=1))

    async def test_exit_checks_the_transaction_again(self) -> None:
        """A transaction ended inside the block refuses the write at exit."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection()
        with pytest.raises(IdempotencyTransactionError):  # noqa: PT012
            async with instance.within(conn, "key") as op:
                op.store(Order(id=1))
                conn.in_transaction = False
        assert not any("SET response" in sql for sql, _ in conn.statements)


class TestClaim:
    """How the claim answers each state of the record, on a scripted connection."""

    async def test_first_execution_stores_at_exit(self) -> None:
        """A claimed key runs the work and writes the response at exit."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store, ttl=60)
        conn = FakeConnection()
        result = await instance.run_within(conn, "key", lambda: Order(id=7))
        assert result == Order(id=7)
        sql, args = conn.statements[-1]
        assert "SET response" in sql
        assert args == ("orders", "key", b'{"id":7}', 60_000_000)

    async def test_replay_reads_without_the_lock(self) -> None:
        """A stored response replays from the first read, with no lock."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(rows=[row()])
        factory = MagicMock()
        assert await instance.run_within(conn, "key", factory) == Order(id=1)
        factory.assert_not_called()
        assert len(conn.statements) == 1
        assert "advisory" not in conn.statements[0][0]

    async def test_replay_writes_nothing_at_exit(self) -> None:
        """A replay leaves the record alone."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(rows=[row()])
        async with instance.within(conn, "key") as op:
            assert op.replayed
            op.store(Order(id=2))
        assert not any("SET response" in sql for sql, _ in conn.statements)

    async def test_replay_after_the_lock(self) -> None:
        """A record committed between the first read and the claim replays."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(inserts=[None], rows=[None, row()])
        assert await instance.run_within(conn, "key", MagicMock()) == Order(
            id=1
        )

    async def test_missing_store_raises(self) -> None:
        """A first execution that stores nothing raises before the commit."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection()
        with pytest.raises(IdempotencyStateError, match=r"op\.store"):
            async with instance.within(conn, "key") as op:
                assert not op.replayed

    async def test_undone_claim_refuses_the_store(self) -> None:
        """A store that updates no record raises."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(store_status="UPDATE 0")
        with pytest.raises(IdempotencyStateError, match="undone"):
            await instance.run_within(conn, "key", lambda: Order(id=1))

    async def test_error_in_the_block_propagates(self) -> None:
        """An exception in the block writes nothing and goes through."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection()
        with pytest.raises(ValueError, match="boom"):
            async with instance.within(conn, "key"):
                raise ValueError("boom")  # noqa: EM101
        assert not any("SET response" in sql for sql, _ in conn.statements)

    @pytest.mark.parametrize(
        ("stored", "given", "conflict"),
        [
            ("a", "b", True),
            ("a", "a", False),
            ("a", None, False),
            (None, "b", False),
        ],
    )
    @pytest.mark.parametrize(
        "stage", ["first read", "after the wait", "after a poll", "claim"]
    )
    async def test_fingerprint_compares_only_when_both_are_given(
        self,
        stored: str | None,
        given: str | None,
        *,
        conflict: bool,
        stage: str,
    ) -> None:
        """A stored fingerprint and a given one must match, on every read."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        found = row(fingerprint=stored)
        conn = {
            "first read": FakeConnection(rows=[found]),
            "after the wait": FakeConnection(locks=[False], rows=[None, found]),
            "after a poll": FakeConnection(locks=[False], rows=[None, found]),
            "claim": FakeConnection(inserts=[None], rows=[None, found]),
        }[stage]
        max_wait = 5 if stage == "after a poll" else None
        call = instance.run_within(
            conn, "key", MagicMock(), fingerprint=given, max_wait=max_wait
        )
        if conflict:
            with pytest.raises(idempotency.IdempotencyConflictError) as caught:
                await call
            assert (caught.value.name, caught.value.key) == ("orders", "key")
        else:
            assert await call == Order(id=1)

    async def test_unbounded_claim_sends_each_statement_its_arguments(
        self,
    ) -> None:
        """The wait, the reads, the claim, the takeover and the store name the key."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store, ttl=60)
        conn = FakeConnection(
            locks=[False, True],
            inserts=[None],
            rows=[None, None, row(expired=True)],
            takeovers=[1],
        )
        await instance.run_within(
            conn, "key", lambda: Order(id=2), fingerprint="fp"
        )
        lock = (store._lock_key(TABLE, "orders", "key"), _ADVISORY_NAMESPACE)
        whole = 60_000_000
        assert conn.statements == [
            (store._read_sql, ("orders", "key")),
            (store._SQL_TRY_LOCK, lock),
            (store._SQL_LOCK, lock),
            (store._read_sql, ("orders", "key")),
            (store._claim_sql, ("orders", "key", "fp", whole)),
            (store._read_sql, ("orders", "key")),
            (store._takeover_sql, ("orders", "key", "fp", whole)),
            (store._store_sql, ("orders", "key", b'{"id":2}', whole)),
        ]

    async def test_bounded_claim_sends_each_statement_its_arguments(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each poll reads the key and tries its lock again."""
        store = await open_store()
        await asyncio.sleep(0)  # The cleanup task enters its own sleep first.
        monkeypatch.setattr(idempotency_postgres, "sleep", AsyncMock())
        instance = Idempotency[Order]("orders", backend=store, ttl=60)
        conn = FakeConnection(locks=[False, True])
        await instance.run_within(
            conn, "key", lambda: Order(id=2), fingerprint="fp", max_wait=5
        )
        lock = (store._lock_key(TABLE, "orders", "key"), _ADVISORY_NAMESPACE)
        assert conn.statements[:5] == [
            (store._read_sql, ("orders", "key")),
            (store._SQL_TRY_LOCK, lock),
            (store._read_sql, ("orders", "key")),
            (store._SQL_TRY_LOCK, lock),
            (store._claim_sql, ("orders", "key", "fp", 60_000_000)),
        ]

    async def test_instance_fingerprint_applies(self) -> None:
        """The instance default fingerprint is the claim's fingerprint."""
        store = await open_store()
        instance = Idempotency[Order](
            "orders", backend=store, fingerprint="body"
        )
        conn = FakeConnection()
        await instance.run_within(conn, "key", lambda: Order(id=1))
        insert = next(a for s, a in conn.statements if "INSERT" in s)
        assert insert[2] == "body"

    async def test_same_key_claimed_twice_raises(self) -> None:
        """A key this transaction claimed and did not store yet is a misuse."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        pending = row(pending=1, response=None)
        conn = FakeConnection(inserts=[None], rows=[pending, pending])
        with pytest.raises(IdempotencyStateError, match="twice"):
            await instance.run_within(conn, "key", MagicMock())

    async def test_own_claim_stays_a_misuse_after_its_ttl(self) -> None:
        """A pending record is never taken over, even once it looks expired."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        pending = row(pending=1, response=None, expired=True)
        conn = FakeConnection(inserts=[None], rows=[pending, pending])
        with pytest.raises(IdempotencyStateError, match="twice"):
            await instance.run_within(conn, "key", MagicMock())

    async def test_expired_record_is_taken_over(self) -> None:
        """An expired record runs the work again."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        expired = row(expired=True)
        conn = FakeConnection(
            inserts=[None], rows=[expired, expired], takeovers=[1]
        )
        result = await instance.run_within(conn, "key", lambda: Order(id=9))
        assert result == Order(id=9)

    async def test_lost_takeover_claims_again(self) -> None:
        """A record deleted before the takeover is claimed afresh."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        expired = row(expired=True)
        conn = FakeConnection(
            inserts=[None, 1], rows=[expired, expired], takeovers=[None]
        )
        result = await instance.run_within(conn, "key", lambda: Order(id=9))
        assert result == Order(id=9)
        assert [s for s, _ in conn.statements].count(store._claim_sql) == 2  # noqa: PLR2004

    async def test_vanished_record_claims_again(self) -> None:
        """A record deleted between the insert and the read is claimed afresh."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(inserts=[None, 1])
        result = await instance.run_within(conn, "key", lambda: Order(id=3))
        assert result == Order(id=3)
        assert [s for s, _ in conn.statements].count(store._claim_sql) == 2  # noqa: PLR2004


class TestPeek:
    """The read that replays a live record before any transaction."""

    @pytest.mark.parametrize(
        ("found", "expected"),
        [
            (None, None),
            (row(pending=1, response=None), None),
            (row(expired=True), None),
            (row(pending=1, response=None, expired=True), None),
            (row(fingerprint="fp"), ("fp", b'{"id": 1}')),
        ],
    )
    async def test_returns_only_a_live_stored_record(
        self,
        found: dict[str, Any] | None,
        expected: tuple[str | None, bytes] | None,
    ) -> None:
        """A missing, pending or expired record reads as nothing."""
        store = provider().idempotency_backend()
        conn = FakeConnection(rows=[found])
        found_now = await store._peek(conn, "orders", "key")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        assert found_now == expected
        assert conn.statements == [(store._read_sql, ("orders", "key"))]


class TestWait:
    """How a claim waits for a key another transaction holds."""

    async def test_zero_answers_at_once(self, clock: VirtualClock) -> None:
        """`max_wait=0` reads and tries the lock once, even if no time passed."""
        assert clock.monotonic() == clock.monotonic()
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False, False, True])
        factory = MagicMock()
        with pytest.raises(IdempotencyWaitTimeoutError) as caught:
            await instance.run_within(conn, "key", factory, max_wait=0)
        factory.assert_not_called()
        assert caught.value.timeout == 0
        assert len(conn.statements) == 2  # noqa: PLR2004

    async def test_bounded_wait_polls_until_the_lock_frees(self) -> None:
        """A bounded wait reads and tries again until the holder is gone."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False, False, False, True])
        result = await instance.run_within(
            conn, "key", lambda: Order(id=1), max_wait=5
        )
        assert result == Order(id=1)
        tries = [s for s, _ in conn.statements if "try_advisory" in s]
        assert len(tries) == 4  # noqa: PLR2004
        assert not any(
            "pg_advisory_xact_lock(" in s for s, _ in conn.statements
        )

    async def test_bounded_wait_replays_once_the_holder_commits(self) -> None:
        """Each poll reads again, so a committed response replays at once."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False], rows=[None, None, row()])
        factory = MagicMock()
        result = await instance.run_within(conn, "key", factory, max_wait=5)
        assert result == Order(id=1)
        factory.assert_not_called()

    async def test_bounded_wait_gives_up(self) -> None:
        """A bounded wait raises once it elapses, without sleeping past it."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False])
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(IdempotencyWaitTimeoutError) as caught:
            await instance.run_within(conn, "key", MagicMock(), max_wait=0.05)
        assert loop.time() - started < 0.5  # noqa: PLR2004
        error = caught.value
        assert (error.name, error.key, error.timeout) == ("orders", "key", 0.05)

    async def test_short_bounded_wait_still_polls(self) -> None:
        """A wait under a second polls until the holder is gone."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False, False, True])
        result = await instance.run_within(
            conn, "key", lambda: Order(id=1), max_wait=0.5
        )
        assert result == Order(id=1)

    async def test_polls_back_off_up_to_the_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each pause doubles from the first, up to the longest."""
        store = await open_store()
        await asyncio.sleep(0)  # The cleanup task enters its own sleep first.
        pauses = AsyncMock()
        monkeypatch.setattr(idempotency_postgres, "sleep", pauses)
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False] * 6 + [True])
        await instance.run_within(conn, "key", lambda: Order(id=1), max_wait=60)
        slept = [call.args[0] for call in pauses.await_args_list]
        assert slept == pytest.approx([0.01, 0.02, 0.04, 0.08, 0.1, 0.1])

    async def test_unbounded_wait_blocks_on_the_holder(self) -> None:
        """An unbounded wait blocks in Postgres, then reads and tries again."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False, True])
        result = await instance.run_within(conn, "key", lambda: Order(id=1))
        assert result == Order(id=1)
        waits = [s for s, _ in conn.statements if "pg_advisory_xact_lock(" in s]
        assert len(waits) == 1

    async def test_unbounded_wait_replays_once_the_holder_commits(
        self,
    ) -> None:
        """After the blocking wait, a committed response replays."""
        store = await open_store()
        instance = Idempotency[Order]("orders", backend=store)
        conn = FakeConnection(locks=[False], rows=[None, row()])
        factory = MagicMock()
        assert await instance.run_within(conn, "key", factory) == Order(id=1)
        factory.assert_not_called()


class TestJanitor:
    """The janitor deletes expired records in batches."""

    async def test_sweep_loops_until_a_short_batch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A full batch runs another one."""
        monkeypatch.setattr(idempotency_postgres, "_JANITOR_BATCH", 2)
        pool = mock_pool()
        pool.execute = AsyncMock(
            side_effect=["DELETE 2", "DELETE 2", "DELETE 1"]
        )
        store = provider(pool).idempotency_backend(auto_migrate=False)
        assert await store._sweep() == 5  # noqa: PLR2004
        assert pool.execute.await_count == 3  # noqa: PLR2004
        assert pool.execute.await_args_list[-1].args[1] == 2  # noqa: PLR2004
        sql = pool.execute.await_args_list[-1].args[0]
        assert "pending IS NULL" in sql
        assert "SKIP LOCKED" in sql

    async def test_janitor_interval_is_jittered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Replicas sharing a database do not sweep at the same instant."""
        monkeypatch.setattr("grelmicro.coordination._base._random", lambda: 1.0)
        pauses = AsyncMock(side_effect=[None, asyncio.CancelledError])
        monkeypatch.setattr(idempotency_postgres, "sleep", pauses)
        pool = mock_pool()
        pool.execute = AsyncMock(return_value="DELETE 0")
        store = provider(pool).idempotency_backend(auto_migrate=False)
        with pytest.raises(asyncio.CancelledError):
            await store._janitor_loop()
        assert pauses.await_args_list[0].args == (pytest.approx(72.0),)

    async def test_cleanup_interval_sets_the_period(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`cleanup_interval` is the jittered period between two sweeps."""
        monkeypatch.setattr("grelmicro.coordination._base._random", lambda: 1.0)
        pauses = AsyncMock(side_effect=[None, asyncio.CancelledError])
        monkeypatch.setattr(idempotency_postgres, "sleep", pauses)
        pool = mock_pool()
        pool.execute = AsyncMock(return_value="DELETE 0")
        store = provider(pool).idempotency_backend(
            auto_migrate=False, cleanup_interval=10
        )
        with pytest.raises(asyncio.CancelledError):
            await store._janitor_loop()
        assert [call.args for call in pauses.await_args_list] == [
            (pytest.approx(12.0),),
            (pytest.approx(12.0),),
        ]

    async def test_cleanup_interval_none_starts_no_sweep(self) -> None:
        """`cleanup_interval=None` opens the store with no sweep running."""
        pool = mock_pool()
        store = provider(pool).idempotency_backend(
            auto_migrate=False, cleanup_interval=None
        )
        async with store:
            assert store._open
            assert store._janitor_task is None
        pool.execute.assert_not_awaited()

    @pytest.mark.parametrize("interval", [0, -1.0])
    def test_cleanup_interval_must_be_positive(self, interval: float) -> None:
        """A period that is not positive is refused."""
        with pytest.raises(
            SettingsValidationError, match="cleanup_interval must be positive"
        ):
            provider().idempotency_backend(cleanup_interval=interval)

    async def test_janitor_runs_every_interval(self) -> None:
        """The open store sweeps on its own and stops when it closes."""
        pool = mock_pool()
        pool.execute = AsyncMock(return_value="DELETE 0")
        async with provider(pool).idempotency_backend(
            auto_migrate=False, cleanup_interval=0.01
        ):
            for _ in range(100):
                if pool.execute.await_count >= 2:  # noqa: PLR2004
                    break
                await asyncio.sleep(0.01)
        assert pool.execute.await_count >= 2  # noqa: PLR2004

    async def test_failed_sweep_logs_and_goes_on(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A sweep that fails is logged, and the next one still runs."""
        pool = mock_pool()
        pool.execute = AsyncMock(side_effect=[OSError("down"), "DELETE 0"])
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            async with provider(pool).idempotency_backend(
                auto_migrate=False, cleanup_interval=0.01
            ):
                for _ in range(100):
                    if pool.execute.await_count >= 2:  # noqa: PLR2004
                        break
                    await asyncio.sleep(0.01)
        assert "Idempotency cleanup sweep failed" in caplog.text
