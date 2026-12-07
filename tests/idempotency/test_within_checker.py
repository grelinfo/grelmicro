"""A randomized concurrency checker for `Idempotency.within` on a real Postgres.

Two OS processes stand for two replicas. Each runs concurrent clients that
pick a key from a small set that moves on over time, a fingerprint that
mostly matches the key, a work duration, a `max_wait`, and a fault: raise
in the block, terminate its own backend before or after the commit, or be
cancelled. Every execution writes a business row tagged with its key and
attempt in the same transaction. Each client records what it saw.

Once both processes ended, the history is checked against what Postgres
committed. The run is seeded: the seed is printed on failure, and
`GREL_CHECKER_SEED` replays the same choices.
"""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import os
import random
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
from pydantic import BaseModel

from grelmicro.idempotency import (
    Idempotency,
    IdempotencyConflictError,
    IdempotencyWaitTimeoutError,
)
from grelmicro.providers.postgres import PostgresProvider

if TYPE_CHECKING:
    from collections.abc import Iterator

TABLE = "checker_idempotency"
"""The record table the checker writes, apart from the other tests."""

SCHEMA = f"""
DROP TABLE IF EXISTS business, {TABLE}, {TABLE}_guard;
CREATE TABLE business (key text NOT NULL, attempt text NOT NULL);
"""
"""The business table every execution writes one row to."""

SEED_ENV = "GREL_CHECKER_SEED"
"""Environment variable that replays a seed."""

KEYS = 3
"""Keys a client picks from at a time."""

EPOCH = 0.05
"""Seconds before the set of keys moves on, so new keys keep being claimed."""

MAX_WAITS = (None, None, 0.0, 0.0, 0.05, 0.5)
"""The `max_wait` a client passes, `None` (unbounded) most often."""

FAULTS = (
    ("none", 50),
    ("raise", 10),
    ("terminate_before", 8),
    ("terminate_after", 8),
    ("cancel", 10),
)
"""Faults and their weights."""


class Answer(BaseModel):
    """The response an execution stores, naming its key and attempt."""

    key: str
    attempt: str


class BoomError(Exception):
    """Raised inside the block on purpose."""


@dataclass
class Event:
    """One operation as its client saw it.

    `outcome` is one of `ran`, `replayed`, `conflict`, `in-progress`,
    `error` (raised in the block, rolled back), `aborted` (backend
    terminated before the commit), `cancelled` (outcome unknown) or
    `unexpected` (anything else, a failure).
    """

    process: int
    client: int
    key: str
    fingerprint: str | None
    max_wait: float | None
    fault: str
    attempt: str
    outcome: str
    response: dict[str, str] | None = None
    replayed: bool = False
    detail: str = ""


@dataclass(frozen=True)
class Plan:
    """What one replica runs."""

    dsn: str
    seed: int
    process: int
    clients: int
    duration: float
    start: float


def _weighted(rng: random.Random, choices: tuple[tuple[str, int], ...]) -> str:
    names = [name for name, _ in choices]
    weights = [weight for _, weight in choices]
    return rng.choices(names, weights)[0]


async def _terminate_self(conn: asyncpg.Connection) -> None:
    """Terminate the backend of `conn`, which errors the statement itself."""
    with contextlib.suppress(
        asyncpg.PostgresError, asyncpg.InterfaceError, OSError
    ):
        await conn.execute("SELECT pg_terminate_backend(pg_backend_pid())")


class Client:
    """One client of one replica, running random operations until the end."""

    def __init__(
        self,
        plan: Plan,
        client: int,
        provider: PostgresProvider,
        idem: Idempotency[Answer],
    ) -> None:
        """Seed the client from the run seed, its process and its index."""
        self.plan = plan
        self.client = client
        self.provider = provider
        self.idem = idem
        self.rng = random.Random(f"{plan.seed}:{plan.process}:{client}")  # noqa: S311
        self.history: list[Event] = []

    def _key(self) -> str:
        epoch = int((time.time() - self.plan.start) / EPOCH)
        return f"k{epoch}-{self.rng.randrange(KEYS)}"

    async def run(self) -> list[Event]:
        """Run operations until the duration is spent."""
        end = self.plan.start + self.plan.duration
        count = 0
        while time.time() < end:
            count += 1
            self.history.append(await self._one(count))
        return self.history

    async def _one(self, count: int) -> Event:
        rng = self.rng
        key = self._key()
        roll = rng.random()
        if roll < 0.85:  # noqa: PLR2004
            fingerprint: str | None = f"fp-{key}"
        elif roll < 0.95:  # noqa: PLR2004
            fingerprint = f"fp-{key}-other"
        else:
            fingerprint = None
        work = rng.choice((0.0, 0.002, 0.01, 0.03, 0.08, 0.2))
        fault = _weighted(rng, FAULTS)
        cancel_after = rng.uniform(0.0, work * 2 + 0.01)
        event = Event(
            process=self.plan.process,
            client=self.client,
            key=key,
            fingerprint=fingerprint,
            max_wait=rng.choice(MAX_WAITS),
            fault=fault,
            attempt=f"{self.plan.process}.{self.client}.{count}",
            outcome="unexpected",
        )
        try:
            if fault == "cancel":
                async with asyncio.timeout(cancel_after):
                    await self._execute(event, work)
            else:
                await self._execute(event, work)
        except IdempotencyWaitTimeoutError:
            event.outcome = "in-progress"
        except TimeoutError:
            event.outcome = "cancelled"
        except IdempotencyConflictError:
            event.outcome = "conflict"
        except BoomError:
            event.outcome = "error"
        except Exception as error:  # noqa: BLE001
            if event.outcome != "aborted":
                event.outcome = "unexpected"
                event.detail = f"{type(error).__name__}: {error}"
        return event

    async def _execute(self, event: Event, work: float) -> None:
        async with self.provider.client.acquire() as conn:
            try:
                await self._transaction(conn, event, work)
            except IdempotencyWaitTimeoutError:
                # The doc promises the transaction stays usable: prove it.
                await conn.fetchval("SELECT 1")
                raise
            if event.fault == "terminate_after":
                await _terminate_self(conn)

    async def _transaction(
        self, conn: asyncpg.Connection, event: Event, work: float
    ) -> None:
        async with conn.transaction():
            try:
                async with self.idem.within(
                    conn,
                    event.key,
                    fingerprint=event.fingerprint,
                    max_wait=event.max_wait,
                ) as op:
                    if op.replayed:
                        event.response = op.result().model_dump()
                        event.replayed = True
                        outcome = "replayed"
                    else:
                        await conn.execute(
                            "INSERT INTO business VALUES ($1, $2)",
                            event.key,
                            event.attempt,
                        )
                        if work:
                            await asyncio.sleep(work)
                        if event.fault == "raise":
                            raise BoomError
                        answer = Answer(key=event.key, attempt=event.attempt)
                        op.store(answer)
                        event.response = answer.model_dump()
                        outcome = "ran"
            except IdempotencyWaitTimeoutError:
                await conn.fetchval("SELECT 1")
                raise
            if event.fault == "terminate_before":
                event.outcome = "aborted"
                await _terminate_self(conn)
                # Leaving the block rolls back on a dead connection, which
                # raises: the outcome is already known to be no commit.
        event.outcome = outcome


async def _replica(plan: Plan) -> list[dict[str, Any]]:
    async with PostgresProvider(plan.dsn, table_names="prefixed") as provider:
        store = provider.idempotency_backend(table_name=TABLE)
        async with store:
            idem = Idempotency[Answer]("checker", backend=store, ttl=3600)
            clients = [
                Client(plan, index, provider, idem)
                for index in range(plan.clients)
            ]
            histories = await asyncio.gather(*(c.run() for c in clients))
    return [asdict(event) for history in histories for event in history]


def replica(plan: Plan) -> list[dict[str, Any]]:
    """Run one replica in this process, and return its history."""
    return asyncio.run(_replica(plan))


async def _committed(
    dsn: str,
) -> tuple[
    dict[str, tuple[str | None, bytes | None, int | None]], dict[str, list[str]]
]:
    conn = await asyncpg.connect(dsn)
    try:
        records = {
            row["key"]: (row["fingerprint"], row["response"], row["pending"])
            for row in await conn.fetch(
                f"SELECT key, fingerprint, response, pending FROM {TABLE}"  # noqa: S608
            )
        }
        rows: dict[str, list[str]] = {}
        for row in await conn.fetch("SELECT key, attempt FROM business"):
            rows.setdefault(row["key"], []).append(row["attempt"])
    finally:
        await conn.close()
    return records, rows


def check(  # noqa: C901, PLR0912
    history: list[Event],
    records: dict[str, tuple[str | None, bytes | None, int | None]],
    rows: dict[str, list[str]],
) -> list[str]:
    """Return every invariant the history and the database break."""
    violations: list[str] = []
    committed: dict[str, Answer] = {}
    for key, (_fingerprint, response, pending) in records.items():
        if pending is not None or response is None:
            violations.append(f"{key}: record left pending")
            continue
        committed[key] = Answer.model_validate_json(response)
    for key, attempts in rows.items():
        if key not in committed:
            violations.append(f"{key}: business rows {attempts} with no record")
        elif attempts != [committed[key].attempt]:
            violations.append(
                f"{key}: business rows {attempts}, the record names "
                f"{committed[key].attempt}"
            )
    for key, answer in committed.items():
        if key not in rows:
            violations.append(f"{key}: record {answer} with no business row")
        if answer.key != key:
            violations.append(
                f"{key}: record stores the answer of {answer.key}"
            )
    for event in history:
        record = records.get(event.key)
        stored_fp = record[0] if record else None
        answer = committed.get(event.key)
        response = None if event.response is None else Answer(**event.response)
        where = f"{event.attempt} on {event.key}"
        if event.outcome == "unexpected":
            violations.append(f"{where}: unexpected {event.detail}")
        elif event.outcome == "ran":
            if answer is None or answer.attempt != event.attempt:
                violations.append(
                    f"{where}: ran and committed, record {answer}"
                )
        elif event.replayed:
            if response != answer:
                violations.append(
                    f"{where}: replayed {response}, committed {answer}"
                )
            if (
                event.fingerprint is not None
                and stored_fp is not None
                and stored_fp != event.fingerprint
            ):
                violations.append(f"{where}: replayed across a fingerprint")
        elif event.outcome == "conflict":
            if (
                event.fingerprint is None
                or stored_fp is None
                or stored_fp == event.fingerprint
            ):
                violations.append(
                    f"{where}: conflict with {event.fingerprint}, "
                    f"stored {stored_fp}"
                )
        elif event.outcome == "in-progress" and event.max_wait is None:
            violations.append(f"{where}: unbounded wait timed out")
        if (
            event.outcome in {"error", "aborted", "conflict", "in-progress"}
            and answer is not None
            and answer.attempt == event.attempt
        ):
            violations.append(f"{where}: {event.outcome} yet committed")
    return violations


def run_checker(
    dsn: str, *, seed: int, processes: int, clients: int, duration: float
) -> tuple[list[Event], list[str]]:
    """Run the replicas on a fresh schema, and return the history and violations."""
    asyncio.run(_reset(dsn))
    start = time.time() + 1.0
    plans = [
        Plan(dsn, seed, process, clients, duration, start)
        for process in range(processes)
    ]
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(processes, mp_context=context) as pool:
        parts = list(pool.map(replica, plans))
    history = [Event(**event) for part in parts for event in part]
    records, rows = asyncio.run(_committed(dsn))
    return history, check(history, records, rows)


async def _reset(dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(SCHEMA)
    finally:
        await conn.close()


def _seed() -> int:
    value = os.environ.get(SEED_ENV)
    return int(value) if value else random.SystemRandom().randrange(2**32)


def _summary(history: list[Event]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in history:
        counts[event.outcome] = counts.get(event.outcome, 0) + 1
    return counts


def _assert_holds(
    dsn: str, *, processes: int, clients: int, duration: float
) -> None:
    seed = _seed()
    history, violations = run_checker(
        dsn,
        seed=seed,
        processes=processes,
        clients=clients,
        duration=duration,
    )
    counts = _summary(history)
    print(f"seed={seed} operations={len(history)} outcomes={counts}")  # noqa: T201
    assert not violations, (
        f"seed {seed} ({SEED_ENV}={seed} replays it): "
        f"{len(violations)} violations, first ones:\n"
        + "\n".join(violations[:20])
    )
    for outcome in ("ran", "replayed", "conflict", "in-progress"):
        assert counts.get(outcome), f"seed {seed}: no {outcome!r} outcome"


@pytest.fixture(scope="module")
def dsn() -> Iterator[str]:
    """Start Postgres."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


@pytest.mark.integration
@pytest.mark.timeout(120, func_only=True)
def test_within_holds_under_random_concurrency(dsn: str) -> None:
    """Two replicas, a few seconds of random clients and faults."""
    _assert_holds(dsn, processes=2, clients=6, duration=5.0)


@pytest.mark.integration
@pytest.mark.stress
@pytest.mark.timeout(600, func_only=True)
def test_within_holds_under_a_long_random_run(dsn: str) -> None:
    """Three replicas for a minute."""
    _assert_holds(dsn, processes=3, clients=8, duration=60.0)


def _event(attempt: str, outcome: str, **kwargs: Any) -> Event:  # noqa: ANN401
    return Event(
        process=0,
        client=0,
        key=kwargs.pop("key", "k"),
        fingerprint=kwargs.pop("fingerprint", "fp-k"),
        max_wait=kwargs.pop("max_wait", None),
        fault="none",
        attempt=attempt,
        outcome=outcome,
        **kwargs,
    )


def _record(
    attempt: str, fingerprint: str | None = "fp-k"
) -> tuple[str | None, bytes | None, int | None]:
    answer = Answer(key="k", attempt=attempt).model_dump_json().encode()
    return fingerprint, answer, None


GOOD = [
    _event("a", "ran", response={"key": "k", "attempt": "a"}),
    _event(
        "b", "replayed", response={"key": "k", "attempt": "a"}, replayed=True
    ),
    _event("c", "conflict", fingerprint="fp-k-other"),
    _event("d", "in-progress", max_wait=0.0),
    _event("e", "error"),
    _event("f", "aborted", response={"key": "k", "attempt": "f"}),
    _event("g", "cancelled"),
]
"""A history that keeps every invariant, with record `a` committed."""


def test_checker_accepts_a_good_history() -> None:
    """The invariants hold on a history that keeps them."""
    assert check(GOOD, {"k": _record("a")}, {"k": ["a"]}) == []


@pytest.mark.parametrize(
    ("history", "records", "rows", "broken"),
    [
        pytest.param(
            GOOD, {"k": _record("a")}, {}, "no business row", id="row"
        ),
        pytest.param(GOOD, {}, {"k": ["a"]}, "with no record", id="record"),
        pytest.param(
            GOOD,
            {"k": _record("a")},
            {"k": ["a", "e"]},
            "business rows",
            id="two",
        ),
        pytest.param(
            GOOD,
            {"k": ("fp-k", None, 1)},
            {"k": ["a"]},
            "pending",
            id="pending",
        ),
        pytest.param(
            [
                _event(
                    "b",
                    "replayed",
                    response={"key": "k", "attempt": "x"},
                    replayed=True,
                )
            ],
            {"k": _record("a")},
            {"k": ["a"]},
            "replayed",
            id="replay",
        ),
        pytest.param(
            [_event("c", "conflict")],
            {"k": _record("a")},
            {"k": ["a"]},
            "conflict",
            id="conflict",
        ),
        pytest.param(
            [_event("a", "error")],
            {"k": _record("a")},
            {"k": ["a"]},
            "yet committed",
            id="rollback",
        ),
        pytest.param(
            [_event("d", "in-progress")],
            {"k": _record("a")},
            {"k": ["a"]},
            "unbounded",
            id="wait",
        ),
        pytest.param(
            [
                _event(
                    "b",
                    "replayed",
                    response={"key": "k", "attempt": "a"},
                    replayed=True,
                    fingerprint="fp-x",
                )
            ],
            {"k": _record("a")},
            {"k": ["a"]},
            "across a fingerprint",
            id="fingerprint",
        ),
    ],
)
def test_checker_catches_a_broken_invariant(
    history: list[Event],
    records: dict[str, tuple[str | None, bytes | None, int | None]],
    rows: dict[str, list[str]],
    broken: str,
) -> None:
    """Each broken invariant is reported."""
    assert any(
        broken in violation for violation in check(history, records, rows)
    )
