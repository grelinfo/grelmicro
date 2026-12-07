"""`Idempotency.within` and `run_within` on a real Postgres."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from pydantic import BaseModel

from grelmicro import Grelmicro
from grelmicro.idempotency import (
    Idempotency,
    IdempotencyConflictError,
    IdempotencyHandleError,
    IdempotencyStateError,
    IdempotencyTransactionError,
    IdempotencyWaitTimeoutError,
)
from grelmicro.outbox import Outbox
from grelmicro.providers.postgres import PostgresProvider

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from asyncpg import Connection

    from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter

pytestmark = [
    pytest.mark.integration,
    pytest.mark.timeout(60, func_only=True),
]

TABLE = "grelmicro_idempotency"

SETTLE = 0.3
"""Seconds given to a transaction that should be blocked."""


class Order(BaseModel):
    """A response to store."""

    amount: int


class OrderPlaced(BaseModel):
    """A message published with the work."""

    amount: int


@pytest.fixture(scope="module")
def url() -> Iterator[str]:
    """Start Postgres."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


class Database:
    """A provider, an open store and a table of work."""

    def __init__(
        self, provider: PostgresProvider, store: PostgresIdempotencyAdapter
    ) -> None:
        """Keep both."""
        self.provider = provider
        self.store = store

    def orders(self, name: str = "orders", **kwargs: Any) -> Idempotency[Order]:  # noqa: ANN401
        """Return an `Idempotency` on the store."""
        return Idempotency[Order](name, backend=self.store, **kwargs)

    @asynccontextmanager
    async def transaction(self, **kwargs: Any) -> AsyncGenerator[Connection]:  # noqa: ANN401
        """Open a connection in a transaction."""
        async with (
            self.provider.client.acquire() as conn,
            conn.transaction(**kwargs),
        ):
            yield conn

    async def once(
        self, orders: Idempotency[Order], amount: int, key: str = "key"
    ) -> Order:
        """Insert a row of work under `key`, in a transaction."""
        async with self.transaction() as conn:
            return await orders.run_within(
                conn, key, lambda: insert(conn, amount)
            )

    async def work(self) -> list[int]:
        """Return the rows of work that were committed."""
        rows = await self.provider.client.fetch(
            "SELECT amount FROM work ORDER BY amount"
        )
        return [row["amount"] for row in rows]

    async def records(self) -> int:
        """Return how many records were committed."""
        return await self.provider.client.fetchval(
            f"SELECT count(*) FROM {TABLE}"  # noqa: S608
        )

    async def expire(self) -> None:
        """Make every committed record expired."""
        await self.provider.client.execute(
            f"UPDATE {TABLE} SET expires_at = now() - interval '1 second'"  # noqa: S608
        )


@asynccontextmanager
async def database(url: str, **kwargs: Any) -> AsyncGenerator[Database]:  # noqa: ANN401
    """Open an empty database with a store."""
    async with PostgresProvider(url, table_names="prefixed") as provider:
        await provider.client.execute(
            f"DROP TABLE IF EXISTS work, {TABLE}, {TABLE}_guard, "
            "grelmicro_outbox;"
            "CREATE TABLE work (amount INT NOT NULL)"
        )
        async with provider.idempotency_backend(**kwargs) as store:
            yield Database(provider, store)


async def insert(conn: Connection, amount: int) -> Order:
    """Do the work."""
    await conn.execute("INSERT INTO work VALUES ($1)", amount)
    return Order(amount=amount)


async def test_runs_once_then_replays(url: str) -> None:
    """A second call returns the first response, as the model."""
    async with database(url) as db:
        orders = db.orders()
        assert await db.once(orders, 1) == Order(amount=1)
        assert await db.once(orders, 2) == Order(amount=1)
        assert await db.work() == [1]
        assert await db.records() == 1


async def test_explicit_form(url: str) -> None:
    """`within` yields the operation, and replays on the second call."""
    async with database(url) as db:
        orders = db.orders()
        for amount, replayed in ((1, False), (2, True)):
            async with (
                db.transaction() as conn,
                orders.within(conn, "key", fingerprint="body") as op,
            ):
                assert op.replayed is replayed
                if op.replayed:
                    assert op.result() == Order(amount=1)
                else:
                    op.store(await insert(conn, amount))
        assert await db.work() == [1]


async def test_concurrent_duplicates_run_once(url: str) -> None:
    """One of many concurrent duplicates runs, every other one replays."""
    async with database(url) as db:
        orders = db.orders()

        async def call(amount: int) -> Order:
            async with db.transaction() as conn:

                async def work() -> Order:
                    await asyncio.sleep(0.05)
                    return await insert(conn, amount)

                return await orders.run_within(conn, "key", work)

        results = await asyncio.gather(*(call(n) for n in range(1, 9)))
        assert len(await db.work()) == 1
        winner = (await db.work())[0]
        assert all(result == Order(amount=winner) for result in results)


async def test_rollback_lets_the_duplicate_run(url: str) -> None:
    """A transaction that fails before its commit leaves the key free."""
    async with database(url) as db:
        orders = db.orders()
        started = asyncio.Event()
        crash = asyncio.Event()

        async def first() -> None:
            async with db.transaction() as conn:
                async with orders.within(conn, "key") as op:
                    op.store(await insert(conn, 1))
                started.set()
                await crash.wait()
                raise RuntimeError("crash")  # noqa: EM101

        task = asyncio.create_task(first())
        await started.wait()
        duplicate = asyncio.create_task(db.once(orders, 2))
        await asyncio.sleep(SETTLE)
        assert not duplicate.done()
        crash.set()
        with pytest.raises(RuntimeError, match="crash"):
            await task
        assert await duplicate == Order(amount=2)
        assert await db.work() == [2]


async def test_error_in_the_block_rolls_back(url: str) -> None:
    """An error in the block undoes the work and the claim."""
    async with database(url) as db:
        orders = db.orders()
        with pytest.raises(ValueError, match="boom"):  # noqa: PT012
            async with db.transaction() as conn, orders.within(conn, "key"):
                await insert(conn, 1)
                raise ValueError("boom")  # noqa: EM101
        assert await db.records() == 0
        assert await db.once(orders, 2) == Order(amount=2)


async def test_missing_store_commits_nothing(url: str) -> None:
    """A block that ends without `op.store(...)` raises and keeps no work."""
    async with database(url) as db:
        orders = db.orders()
        with pytest.raises(IdempotencyStateError):  # noqa: PT012
            async with (
                db.transaction() as conn,
                orders.within(conn, "key") as op,
            ):
                assert not op.replayed
                await insert(conn, 1)
        assert await db.work() == []
        assert await db.records() == 0


async def test_guard_refuses_a_commit_without_a_response(url: str) -> None:
    """A swallowed error that leaves the record pending fails the commit."""
    async with database(url) as db:
        orders = db.orders()
        with pytest.raises(asyncpg.ForeignKeyViolationError) as caught:  # noqa: PT012
            async with db.transaction() as conn:
                try:
                    async with orders.within(conn, "key"):
                        await insert(conn, 1)
                except IdempotencyStateError:
                    pass
        assert f"{TABLE}_response_not_stored" in str(caught.value)
        assert await db.work() == []
        assert await db.records() == 0


async def test_fingerprint_conflict(url: str) -> None:
    """A key reused with another payload raises."""
    async with database(url) as db:
        orders = db.orders()
        async with db.transaction() as conn:
            await orders.run_within(
                conn, "key", lambda: Order(amount=1), fingerprint="a"
            )
        async with db.transaction() as conn:
            with pytest.raises(IdempotencyConflictError):
                await orders.run_within(
                    conn, "key", lambda: Order(amount=2), fingerprint="b"
                )


async def test_max_wait_zero_answers_at_once(url: str) -> None:
    """A held key answers at once, and the caller's transaction goes on."""
    async with database(url) as db:
        orders = db.orders()
        held = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with (
                db.transaction() as conn,
                orders.within(conn, "key") as op,
            ):
                held.set()
                await release.wait()
                op.store(await insert(conn, 1))

        task = asyncio.create_task(holder())
        await held.wait()
        loop = asyncio.get_running_loop()
        async with db.transaction() as conn:
            started = loop.time()
            with pytest.raises(IdempotencyWaitTimeoutError):
                async with orders.within(conn, "key", max_wait=0):
                    pass
            assert loop.time() - started < SETTLE
            await insert(conn, 5)
        release.set()
        await task
        assert await db.work() == [1, 5]


async def test_bounded_wait_replays_when_the_holder_commits(url: str) -> None:
    """A duplicate that waits within `max_wait` replays the first response."""
    async with database(url) as db:
        orders = db.orders()
        held = asyncio.Event()

        async def holder() -> None:
            async with (
                db.transaction() as conn,
                orders.within(conn, "key") as op,
            ):
                held.set()
                await asyncio.sleep(SETTLE)
                op.store(await insert(conn, 1))

        task = asyncio.create_task(holder())
        await held.wait()
        async with db.transaction() as conn:
            result = await orders.run_within(
                conn, "key", lambda: insert(conn, 2), max_wait=10
            )
        await task
        assert result == Order(amount=1)
        assert await db.work() == [1]


async def test_repeatable_read_raises_a_serialization_error(url: str) -> None:
    """A concurrent duplicate under REPEATABLE READ gets Postgres's own 40001."""
    async with database(url) as db:
        orders = db.orders()
        held = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with (
                db.transaction() as conn,
                orders.within(conn, "key") as op,
            ):
                held.set()
                await release.wait()
                op.store(await insert(conn, 1))

        task = asyncio.create_task(holder())
        await held.wait()
        with pytest.raises(asyncpg.SerializationError):  # noqa: PT012
            async with db.transaction(isolation="repeatable_read") as conn:
                await conn.execute("SELECT 1")
                waiting = asyncio.create_task(
                    orders.run_within(conn, "key", lambda: insert(conn, 2))
                )
                await asyncio.sleep(SETTLE)
                release.set()
                await waiting
        await task
        assert await db.work() == [1]
        async with db.transaction(isolation="repeatable_read") as conn:
            result = await orders.run_within(
                conn, "key", lambda: insert(conn, 2)
            )
        assert result == Order(amount=1)


async def test_expired_record_is_taken_over(url: str) -> None:
    """An expired record runs the work again, with the new fingerprint."""
    async with database(url) as db:
        orders = db.orders()
        async with db.transaction() as conn:
            await orders.run_within(
                conn, "key", lambda: insert(conn, 1), fingerprint="a"
            )
        await db.expire()
        async with db.transaction() as conn:
            result = await orders.run_within(
                conn, "key", lambda: insert(conn, 2), fingerprint="b"
            )
        assert result == Order(amount=2)
        assert await db.work() == [1, 2]
        assert await db.records() == 1
        async with db.transaction() as conn:
            with pytest.raises(IdempotencyConflictError):
                await orders.run_within(
                    conn, "key", lambda: insert(conn, 3), fingerprint="a"
                )


async def test_ttl_counts_from_the_store(url: str) -> None:
    """The record lives `ttl` past the store."""
    async with database(url) as db:
        orders = db.orders(ttl=3600)
        await db.once(orders, 1)
        seconds = await db.provider.client.fetchval(
            f"SELECT extract(epoch FROM expires_at - now()) FROM {TABLE}"  # noqa: S608
        )
        assert 3590 < seconds <= 3600  # noqa: PLR2004


async def test_same_key_twice_in_one_transaction(url: str) -> None:
    """A second claim before the store is a misuse, after it a replay."""
    async with database(url) as db:
        orders = db.orders()
        async with db.transaction() as conn:
            async with orders.within(conn, "key") as op:
                with pytest.raises(IdempotencyStateError, match="twice"):
                    async with orders.within(conn, "key"):
                        pass
                op.store(await insert(conn, 1))
            assert await orders.run_within(
                conn, "key", lambda: insert(conn, 2)
            ) == Order(amount=1)
        assert await db.work() == [1]


async def test_names_keep_their_keys_apart(url: str) -> None:
    """Namespace `a:b` with key `c` never meets namespace `a` with key `b:c`."""
    async with database(url) as db:
        assert await db.once(db.orders("a:b"), 1, key="c") == Order(amount=1)
        assert await db.once(db.orders("a"), 2, key="b:c") == Order(amount=2)
        assert await db.work() == [1, 2]
        assert await db.records() == 2  # noqa: PLR2004


async def test_janitor_deletes_expired_records_only(url: str) -> None:
    """Expired stored records go, live and pending ones stay."""
    async with database(url) as db:
        orders = db.orders()
        for amount in (1, 2, 3):
            await db.once(orders, amount, key=f"old-{amount}")
        await db.expire()
        await db.once(orders, 4, key="live")
        async with db.transaction() as conn:
            await conn.execute("SET LOCAL session_replication_role = replica")
            await conn.execute(
                f"INSERT INTO {TABLE} (name, key, expires_at) "  # noqa: S608
                "VALUES ('orders', 'pending', now() - interval '1 second')"
            )
        assert await db.store._sweep() == 3  # noqa: PLR2004
        keys = await db.provider.client.fetch(
            f"SELECT key FROM {TABLE} ORDER BY key"  # noqa: S608
        )
        assert [row["key"] for row in keys] == ["live", "pending"]


async def test_outbox_commits_with_the_record(url: str) -> None:
    """A message published in the block commits or rolls back with it."""
    async with database(url) as db:
        orders = db.orders()
        outbox = Outbox(db.provider)
        async with outbox:

            async def place(amount: int, *, fail: bool) -> None:
                async with (
                    db.transaction() as conn,
                    orders.within(conn, "key") as op,
                ):
                    if op.replayed:
                        return
                    order = await insert(conn, amount)
                    await outbox.publish(conn, OrderPlaced(amount=amount))
                    if fail:
                        raise RuntimeError("fail")  # noqa: EM101
                    op.store(order)

            with pytest.raises(RuntimeError, match="fail"):
                await place(1, fail=True)
            assert (
                await db.provider.client.fetchval(
                    "SELECT count(*) FROM grelmicro_outbox"
                )
                == 0
            )
            assert await db.records() == 0
            await place(2, fail=False)
            await place(3, fail=False)
            assert (
                await db.provider.client.fetchval(
                    "SELECT count(*) FROM grelmicro_outbox"
                )
                == 1
            )
            assert await db.work() == [2]


async def test_connection_outside_a_transaction(url: str) -> None:
    """A connection with no open transaction is refused."""
    async with database(url) as db, db.provider.client.acquire() as conn:
        with pytest.raises(IdempotencyTransactionError):
            await db.orders().run_within(conn, "key", lambda: insert(conn, 1))
        assert await db.work() == []


async def test_pool_is_refused(url: str) -> None:
    """A pool would write the record in a transaction of its own."""
    async with database(url) as db:
        with pytest.raises(IdempotencyHandleError):
            await db.orders().run_within(
                db.provider.client, "key", lambda: Order(amount=1)
            )


async def test_store_opens_with_the_app(url: str) -> None:
    """`Grelmicro(uses=[store])` opens the provider inside, then the store."""
    async with PostgresProvider(url, table_names="prefixed") as setup:
        await setup.client.execute(
            f"DROP TABLE IF EXISTS {TABLE}, {TABLE}_guard"
        )
    postgres = PostgresProvider(url, table_names="prefixed")
    store = postgres.idempotency_backend()
    orders = Idempotency[Order]("orders", backend=store)
    async with Grelmicro(uses=[store]):
        async with postgres.client.acquire() as conn, conn.transaction():
            result = await orders.run_within(
                conn, "key", lambda: Order(amount=1)
            )
        assert result == Order(amount=1)


async def _claim_both_in_opposite_orders(
    db: Database, max_wait: float | None
) -> list[BaseException | None]:
    """Claim k1 then k2 in one transaction, k2 then k1 in another."""
    orders = db.orders()
    first_held = asyncio.Event()
    second_held = asyncio.Event()

    async def claim(
        mine: str, other: str, held: asyncio.Event, peer: asyncio.Event
    ) -> None:
        async with (
            db.transaction() as conn,
            orders.within(conn, mine) as outer,
        ):
            held.set()
            await peer.wait()
            async with orders.within(conn, other, max_wait=max_wait) as inner:
                inner.store(await insert(conn, 2))
            outer.store(await insert(conn, 1))

    results = await asyncio.wait_for(
        asyncio.gather(
            claim("k1", "k2", first_held, second_held),
            claim("k2", "k1", second_held, first_held),
            return_exceptions=True,
        ),
        timeout=20,
    )
    return list(results)


async def test_unbounded_opposite_claims_end_in_a_deadlock_error(
    url: str,
) -> None:
    """Postgres sees the unbounded wait, finds the cycle and cancels one side."""
    async with database(url) as db:
        results = await _claim_both_in_opposite_orders(db, None)
        errors = [r for r in results if r is not None]
        assert len(errors) == 1
        assert isinstance(errors[0], asyncpg.DeadlockDetectedError)
        assert await db.work() == [1, 2]


async def test_bounded_opposite_claims_end_in_a_wait_timeout(url: str) -> None:
    """A bounded wait breaks the cycle with its own timeout."""
    async with database(url) as db:
        results = await _claim_both_in_opposite_orders(db, 0.3)
        errors = [r for r in results if r is not None]
        assert errors
        assert all(isinstance(e, IdempotencyWaitTimeoutError) for e in errors)


@pytest.mark.parametrize("max_wait", [None, 10])
async def test_replays_do_not_queue_on_a_committed_key(
    url: str, max_wait: float | None
) -> None:
    """Duplicates of a committed key replay at once, whatever they do next."""
    async with database(url) as db:
        orders = db.orders()
        await db.once(orders, 1)
        loop = asyncio.get_running_loop()
        started = loop.time()

        async def replay() -> Order:
            async with db.transaction() as conn:
                result = await orders.run_within(
                    conn, "key", lambda: insert(conn, 9), max_wait=max_wait
                )
                await asyncio.sleep(SETTLE)
                return result

        results = await asyncio.gather(*(replay() for _ in range(8)))
        assert loop.time() - started < 4 * SETTLE
        assert all(result == Order(amount=1) for result in results)
        assert await db.work() == [1]


@pytest.mark.parametrize("max_wait", [None, 10])
async def test_waiting_duplicates_replay_together(
    url: str, max_wait: float | None
) -> None:
    """Duplicates waiting on the first transaction all replay once it commits."""
    async with database(url) as db:
        orders = db.orders()
        held = asyncio.Event()
        release = asyncio.Event()

        async def holder() -> None:
            async with (
                db.transaction() as conn,
                orders.within(conn, "key") as op,
            ):
                held.set()
                await release.wait()
                op.store(await insert(conn, 1))

        async def replay() -> Order:
            async with db.transaction() as conn:
                result = await orders.run_within(
                    conn, "key", lambda: insert(conn, 9), max_wait=max_wait
                )
                await asyncio.sleep(SETTLE)
                return result

        task = asyncio.create_task(holder())
        await held.wait()
        waiting = [asyncio.create_task(replay()) for _ in range(8)]
        await asyncio.sleep(SETTLE)
        loop = asyncio.get_running_loop()
        started = loop.time()
        release.set()
        await task
        results = await asyncio.gather(*waiting)
        if max_wait is not None:
            # A bounded wait polls with no lock held, so the replays overlap.
            # An unbounded one holds the key lock until its transaction ends.
            assert loop.time() - started < 4 * SETTLE
        assert all(result == Order(amount=1) for result in results)
        assert await db.work() == [1]


async def test_store_after_an_undone_claim_raises(url: str) -> None:
    """A claim rolled back with a savepoint refuses the store."""
    async with database(url) as db:
        orders = db.orders()
        async with db.transaction() as conn:
            savepoint = conn.transaction()
            await savepoint.start()
            with pytest.raises(IdempotencyStateError, match="undone"):  # noqa: PT012
                async with orders.within(conn, "key") as op:
                    await savepoint.rollback()
                    op.store(Order(amount=1))
        assert await db.records() == 0


async def test_expiry_reads_the_clock_not_the_transaction_start(
    url: str,
) -> None:
    """A transaction begun before a record expired runs fresh after it."""
    async with database(url) as db:
        orders = db.orders(ttl=timedelta(milliseconds=300))
        await db.once(orders, 1)
        async with db.transaction() as conn:
            await conn.execute("SELECT 1")
            await asyncio.sleep(2 * SETTLE)
            result = await orders.run_within(
                conn, "key", lambda: insert(conn, 2)
            )
        assert result == Order(amount=2)
        assert await db.work() == [1, 2]


async def _kill(db: Database, conn: Connection) -> None:
    """Terminate the backend of `conn` from another connection.

    Returns once the client has seen its connection close.
    """
    await db.provider.client.execute(
        "SELECT pg_terminate_backend($1)", conn.get_server_pid()
    )
    for _ in range(100):
        if conn.is_closed():
            return
        await asyncio.sleep(0.01)


async def test_crash_before_commit_lets_the_retry_run(url: str) -> None:
    """A backend killed after the store and before COMMIT keeps nothing."""
    async with database(url) as db:
        orders = db.orders()
        conn = await asyncpg.connect(url)
        try:
            transaction = conn.transaction()
            await transaction.start()
            async with orders.within(conn, "key") as op:
                op.store(await insert(conn, 1))
            await _kill(db, conn)
            assert conn.is_closed()
            with pytest.raises(asyncpg.InterfaceError):
                await transaction.commit()
        finally:
            conn.terminate()
        assert await db.work() == []
        assert await db.once(orders, 2) == Order(amount=2)
        assert await db.work() == [2]


async def test_crash_after_commit_lets_the_retry_replay(url: str) -> None:
    """A backend killed right after COMMIT keeps both, and the retry replays."""
    async with database(url) as db:
        orders = db.orders()
        conn = await asyncpg.connect(url)
        try:
            async with conn.transaction():
                await orders.run_within(conn, "key", lambda: insert(conn, 1))
            await _kill(db, conn)
        finally:
            conn.terminate()
        assert await db.once(orders, 2) == Order(amount=1)
        assert await db.work() == [1]
