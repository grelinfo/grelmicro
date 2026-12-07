"""Property tests for the names, keys and locks of the Postgres idempotency store.

Hypothesis draws table names, idempotency names and keys. A table name is
refused or folded the same way by every entry point. No two distinct
pairs of a name and a key share the text their lock hashes, nor, on a real
Postgres, a lock: distinct pairs claimed at once never wait on each other,
each runs once and replays only its own response. A key Postgres cannot
hold is refused the same way every time, and leaves nothing behind.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel

from grelmicro.errors import SettingsValidationError
from grelmicro.idempotency import Idempotency
from grelmicro.idempotency.postgres import (
    _ADVISORY_NAMESPACE,
    _TABLE_NAME_MAX,
    PostgresIdempotencyAdapter,
)
from grelmicro.providers.postgres import PostgresProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
"""What a table name may be, as the documentation states it."""

TABLES = ("prop_idempotency", "prop_idempotency_b")
"""Two stores on one database."""

NAMES = ("a", "a:1", "ab", "b", "x y", "orders", "a_b")
"""Idempotency names, some of which read like a name and a key joined."""

KEYS = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs",), blacklist_characters="\x00"
    ),
    max_size=24,
)
"""Keys Postgres can hold: any text without NUL or a lone surrogate."""

TABLE_NAMES = st.one_of(
    st.from_regex(r"[a-zA-Z_][a-zA-Z0-9_]{0,70}", fullmatch=True),
    st.text(max_size=70),
)
"""Table names around the rule: identifiers of any length, and anything."""


def _provider() -> PostgresProvider:
    return PostgresProvider(
        "postgresql://localhost:5432/unused", table_names="prefixed"
    )


def _outcome(call: Any) -> str | type[BaseException]:  # noqa: ANN401
    try:
        return call()
    except SettingsValidationError as error:
        return type(error)


@settings(max_examples=400, deadline=None)
@given(name=TABLE_NAMES)
def test_a_table_name_is_refused_exactly_when_the_rule_says(name: str) -> None:
    """Every entry point refuses the same names, and folds the others alike."""
    valid = bool(IDENTIFIER.fullmatch(name)) and len(name) <= _TABLE_NAME_MAX

    built = _outcome(
        lambda: (
            PostgresIdempotencyAdapter(
                provider=_provider(), table_name=name
            )._table_name
        )
    )
    create = _outcome(lambda: PostgresIdempotencyAdapter.create_table_sql(name))
    drop = _outcome(lambda: PostgresIdempotencyAdapter.drop_table_sql(name))

    if not valid:
        assert built is create is drop is SettingsValidationError
        return
    folded = name.lower()
    assert built == folded
    assert isinstance(create, str)
    assert isinstance(drop, str)
    assert f"CREATE TABLE IF NOT EXISTS {folded} (" in create
    assert f"{folded}_guard" in create
    assert drop == f"DROP TABLE IF EXISTS {folded}, {folded}_guard;"


@settings(max_examples=200, deadline=None)
@given(
    name=st.from_regex(r"[a-zA-Z_][a-zA-Z0-9_]{0,40}", fullmatch=True),
    data=st.data(),
)
def test_names_that_fold_alike_share_one_lock_space(
    name: str, data: st.DataObject
) -> None:
    """Two spellings Postgres reads as one table get one lock space."""
    other = "".join(
        char.swapcase() if data.draw(st.booleans()) else char for char in name
    )
    one = PostgresIdempotencyAdapter(provider=_provider(), table_name=name)
    two = PostgresIdempotencyAdapter(provider=_provider(), table_name=other)

    assert one._table_name == two._table_name


_LOCK_PART = st.text(max_size=12)
"""One table, name or key a lock text holds."""


@settings(max_examples=1000, deadline=None)
@given(
    first=st.tuples(_LOCK_PART, _LOCK_PART, _LOCK_PART),
    second=st.tuples(_LOCK_PART, _LOCK_PART, _LOCK_PART),
)
def test_distinct_triples_never_share_lock_text(
    first: tuple[str, str, str], second: tuple[str, str, str]
) -> None:
    """The text a lock hashes tells every table, name and key apart."""
    assume(first != second)
    lock_key = PostgresIdempotencyAdapter._lock_key

    assert lock_key(*first) != lock_key(*second)


def _split(text: str) -> tuple[str, str]:
    """Split a length-prefixed part off the front of `text`."""
    length, rest = text.split(":", 1)
    assert rest[int(length)] == ":"
    return rest[: int(length)], rest[int(length) + 1 :]


@settings(max_examples=500, deadline=None)
@given(table=_LOCK_PART, name=_LOCK_PART, key=_LOCK_PART)
def test_lock_text_reads_back_as_its_triple(
    table: str, name: str, key: str
) -> None:
    """The length prefixes split the lock text back into its table, name and key."""
    text = PostgresIdempotencyAdapter._lock_key(table, name, key)
    read_table, rest = _split(text)
    read_name, read_key = _split(rest)

    assert (read_table, read_name, read_key) == (table, name, key)


class Answer(BaseModel):
    """The response an execution stores, naming its pair."""

    table: str
    name: str
    key: str


COLLIDING = ("t_vvekwlpxlsfh", "t_duxbdagnvvkn")
"""Two valid table names with the same CRC-32, which seeds their lock space."""


class Database:
    """A provider and two open stores, driven from one event loop."""

    colliding: Database
    """Two more stores, on the tables of `COLLIDING`."""

    def __init__(
        self, runner: asyncio.Runner, url: str, tables: tuple[str, ...] = TABLES
    ) -> None:
        """Open the provider and the stores."""
        self.runner = runner
        self.tables = tables
        self.provider = PostgresProvider(url, table_names="prefixed")
        self.stores = [
            self.provider.idempotency_backend(table_name=table)
            for table in tables
        ]
        runner.run(self.provider.__aenter__())
        for store in self.stores:
            runner.run(store.__aenter__())

    def close(self) -> None:
        """Close the stores and the provider."""
        for store in self.stores:
            self.runner.run(store.__aexit__(None, None, None))
        self.runner.run(self.provider.__aexit__(None, None, None))

    async def empty(self) -> None:
        """Delete every record."""
        for table in self.tables:
            await self.provider.client.execute(f"TRUNCATE {table}")

    async def records(self) -> int:
        """Return how many records both stores hold."""
        total = 0
        for table in self.tables:
            total += await self.provider.client.fetchval(
                f"SELECT count(*) FROM {table}"  # noqa: S608
            )
        return total


@pytest.fixture(scope="module")
def database() -> Iterator[Database]:
    """Start Postgres and open two stores on it."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container, asyncio.Runner() as runner:
        port = container.get_exposed_port(5432)
        url = f"postgresql://test:test@localhost:{port}/test"
        db = Database(runner, url)
        colliding = Database(runner, url, COLLIDING)
        db.colliding = colliding
        try:
            yield db
        finally:
            colliding.close()
            db.close()


Pair = tuple[int, str, str]
"""A store index, an idempotency name and a key."""

PAIRS = st.lists(
    st.tuples(st.integers(0, len(TABLES) - 1), st.sampled_from(NAMES), KEYS),
    min_size=1,
    max_size=8,
    unique=True,
)
"""Distinct pairs, in either store, claimed in one example."""


async def _claim_all_at_once(db: Database, pairs: list[Pair]) -> list[Answer]:
    """Hold every claim open together, with no wait allowed, then commit them."""
    claimed = 0
    together = asyncio.Event()

    async def one(index: int, name: str, key: str) -> Answer:
        nonlocal claimed
        idem = Idempotency[Answer](name, backend=db.stores[index])
        async with db.provider.client.acquire() as conn, conn.transaction():
            try:
                async with idem.within(conn, key, max_wait=0) as op:
                    assert not op.replayed
                    claimed += 1
                    if claimed == len(pairs):
                        together.set()
                    await asyncio.wait_for(together.wait(), 10)
                    answer = Answer(table=db.tables[index], name=name, key=key)
                    op.store(answer)
            except BaseException:
                together.set()
                raise
        return answer

    return await asyncio.gather(*(one(*pair) for pair in pairs))


async def _replay_all(db: Database, pairs: list[Pair]) -> list[Answer]:
    async def one(index: int, name: str, key: str) -> Answer:
        idem = Idempotency[Answer](name, backend=db.stores[index])
        async with db.provider.client.acquire() as conn, conn.transaction():
            return await idem.run_within(
                conn, key, lambda: pytest.fail("ran twice"), max_wait=0
            )

    return await asyncio.gather(*(one(*pair) for pair in pairs))


@pytest.mark.integration
@pytest.mark.timeout(300, func_only=True)
@settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(pairs=PAIRS)
def test_distinct_pairs_never_wait_and_replay_only_their_own(
    database: Database, pairs: list[Pair]
) -> None:
    """Distinct pairs claimed at once never wait, then each replays its own answer."""
    database.runner.run(database.empty())

    first = database.runner.run(_claim_all_at_once(database, pairs))
    again = database.runner.run(_replay_all(database, pairs))

    expected = [
        Answer(table=TABLES[index], name=name, key=key)
        for index, name, key in pairs
    ]
    assert first == expected
    assert again == expected
    assert database.runner.run(database.records()) == len(pairs)


async def _lock_ids(db: Database, texts: list[str], seed: int) -> list[int]:
    rows = await db.provider.client.fetch(
        "SELECT hashtextextended(t, $2) AS id FROM unnest($1::text[]) AS t",
        texts,
        seed,
    )
    return [row["id"] for row in rows]


@pytest.mark.integration
@pytest.mark.timeout(300, func_only=True)
@settings(
    max_examples=30,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    pairs=st.lists(
        st.tuples(st.sampled_from(NAMES), KEYS),
        min_size=2,
        max_size=400,
        unique=True,
    )
)
def test_distinct_pairs_get_distinct_lock_ids(
    database: Database, pairs: list[tuple[str, str]]
) -> None:
    """The lock ids Postgres derives for distinct pairs, in both stores, never collide."""
    ids: list[int] = []
    for store in database.stores:
        texts = [
            PostgresIdempotencyAdapter._lock_key(store._table_name, *pair)
            for pair in pairs
        ]
        ids += database.runner.run(
            _lock_ids(database, texts, _ADVISORY_NAMESPACE)
        )

    assert len(set(ids)) == len(ids)


async def _refusal(db: Database, key: str) -> str:
    """Return how `within` refuses `key`, and check nothing ran or stayed."""
    idem = Idempotency[Answer]("a", backend=db.stores[0])
    ran = False

    async def work() -> Answer:
        nonlocal ran
        ran = True
        return Answer(table="", name="a", key=key)

    async with db.provider.client.acquire() as conn:
        try:
            async with conn.transaction():
                await idem.run_within(conn, key, work)
        except Exception as error:  # noqa: BLE001
            refused = type(error).__name__
        else:
            refused = "accepted"
        assert await conn.fetchval("SELECT 1") == 1
    assert not ran
    return refused


@pytest.mark.integration
@pytest.mark.timeout(300, func_only=True)
@settings(
    max_examples=40,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    prefix=KEYS,
    suffix=KEYS,
    bad=st.sampled_from(["\x00", "\ud800", "\udfff"]),
)
def test_a_key_postgres_cannot_hold_is_refused_alike(
    database: Database, prefix: str, suffix: str, bad: str
) -> None:
    """A key with NUL or a lone surrogate is refused, the same way twice, and stores nothing."""
    database.runner.run(database.empty())
    key = prefix + bad + suffix

    first = database.runner.run(_refusal(database, key))
    second = database.runner.run(_refusal(database, key))

    assert first == second
    assert first != "accepted"
    assert database.runner.run(database.records()) == 0


@pytest.mark.integration
@pytest.mark.timeout(60, func_only=True)
def test_two_stores_never_wait_on_each_others_keys(database: Database) -> None:
    """One name and key, claimed at once in two tables, never wait on each other.

    The adapter promises it: each lock hashes its table's name. The two
    tables here have names whose CRC-32 is equal, so a lock space seeded
    by that checksum would make the second claim wait.
    """
    db = database.colliding
    db.runner.run(db.empty())
    pairs: list[Pair] = [(0, "orders", "k"), (1, "orders", "k")]

    answers = db.runner.run(_claim_all_at_once(db, pairs))

    assert [answer.table for answer in answers] == list(COLLIDING)
