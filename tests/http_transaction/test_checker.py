"""A randomized concurrency checker for the request transaction over real servers.

Two uvicorn servers of one framework share one Postgres. Concurrent clients
send keys from a small set that moves on every few requests, with a body that mostly
matches the key, and a mode that makes the endpoint commit, sleep, raise,
answer a `4xx` or a `5xx`, or kill its process right after the commit. Some
clients leave mid-request, and a chaos task kills a server with `SIGKILL`
and starts a new one.

Once the run ended, every response is checked against what Postgres
committed. The run is seeded: the seed is printed on failure, and
`GREL_CHECKER_SEED` replays the same choices.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import random
import signal
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import asyncpg
import httpx
import pytest

from grelmicro.http._idempotency_transaction import (
    decode_record,
    encode_record,
)
from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter
from tests.http_transaction.apps import FRAMEWORKS, SCHEMA
from tests.http_transaction.test_servers import HOST, Server

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.xdist_group("http_transaction")]

TABLE = "grelmicro_idempotency"
"""The record table the served apps write."""

SEED_ENV = "GREL_CHECKER_SEED"
"""Environment variable that replays a seed."""

KEYS = 3
"""Keys a client picks from at a time."""

EPOCH = 12
"""Requests that settled their key, by all clients together, before the keys move on.

A count, not a time, so each key gets about as many requests on a busy
machine as on a quiet one. With a time, a server slowed by load answered
each key once before its keys moved on, and a run saw no replay at all.

An in-flight `409` does not count. It answers at once, while the commit it
waits on can take long, so on a runner with slow commits the 409s used the
count up before the first commit landed, and again a run saw no replay.
"""

MODES = (
    ("", 30),
    ("sleep0.05", 10),
    ("sleep0.3", 10),
    ("return409", 8),
    ("raise_value", 8),
    ("return503", 8),
    ("domain200", 6),
    ("raise_http", 6),
)
"""Endpoint modes and their weights.

A request chaos armed takes the `kill` mode instead of the plain one: it
kills its server right after the commit.
"""

COMMITTING = frozenset({"", "sleep0.05", "sleep0.3", "return409", "kill"})
"""Modes whose response commits, unless the commit itself fails."""

SLACK = 1.5
"""Seconds a server may keep a request running after its client left."""

TRANSPORT = frozenset(
    {"content-length", "date", "server", "idempotent-replayed"}
)
"""Headers the server or the replay adds, left out of the byte comparison."""


@dataclass
class Event:
    """One request as its client saw it.

    `outcome` is `executed`, `replayed`, `in-flight`, `reused`,
    `unavailable` or `lost` (the client left, or the server died: outcome
    unknown).
    """

    client: int
    key: str
    amount: int
    mode: str
    start: float
    end: float = 0.0
    outcome: str = "lost"
    status: int = 0
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""


def body_of(key: str, amount: int) -> bytes:
    """Return the exact bytes sent for `key` and `amount`."""
    return json.dumps({"ref": key, "amount": amount}).encode()


def fingerprint_of(key: str, amount: int) -> str:
    """Return the fingerprint the server computes for that body."""
    return hashlib.sha256(body_of(key, amount)).hexdigest()


def _weighted(rng: random.Random, choices: tuple[tuple[str, int], ...]) -> str:
    return rng.choices([n for n, _ in choices], [w for _, w in choices])[0]


def _kept(headers: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [(n, v) for n, v in headers if n not in TRANSPORT]


def _problem(event: Event, slug: str) -> bool:
    content_type = dict(event.headers).get("content-type", "")
    return "problem+json" in content_type and slug.encode() in event.body


@dataclass
class Settled:
    """Counts the requests that settled their key, by all clients together."""

    count: int = 0

    def epoch(self) -> int:
        """Return the epoch the next request picks its key in."""
        return self.count // EPOCH


class Cluster:
    """The live servers, replaced as they die."""

    def __init__(self, framework: str, dsn: str, log: Path) -> None:
        """Start two servers."""
        self.framework = framework
        self.dsn = dsn
        self.log = log
        self.servers = [Server(framework, dsn, log) for _ in range(2)]
        self.kills = 0
        self.restarts = 0
        self.armed = False
        """Whether the next plain request kills its server after the commit."""

    def alive(self) -> list[Server]:
        """Return the servers whose process still runs."""
        return [s for s in self.servers if s.process.poll() is None]

    async def heal(self) -> None:
        """Replace every dead server with a fresh one."""
        for server in list(self.servers):
            if server.process.poll() is not None:
                server.stop()
                self.servers.remove(server)
                fresh = await asyncio.to_thread(
                    Server, self.framework, self.dsn, self.log
                )
                self.servers.append(fresh)
                self.restarts += 1

    async def chaos(self, rng: random.Random, end: float) -> None:
        """Kill a server now and then, and restart the dead ones."""
        while time.monotonic() < end:
            await asyncio.sleep(rng.uniform(0.5, 1.5))
            alive = self.alive()
            if len(alive) > 1:
                if rng.random() < 0.5:  # noqa: PLR2004
                    rng.choice(alive).process.send_signal(signal.SIGKILL)
                else:
                    self.armed = True
                self.kills += 1
            await self.heal()

    def stop(self) -> None:
        """Stop every server."""
        for server in self.servers:
            server.stop()


async def _client(
    index: int,
    seed: int,
    cluster: Cluster,
    run: str,
    settled: Settled,
    end: float,
) -> list[Event]:
    rng = random.Random(f"{seed}:{index}")  # noqa: S311
    history: list[Event] = []
    async with httpx.AsyncClient(timeout=30) as http:
        while time.monotonic() < end:
            alive = cluster.alive()
            if not alive:
                await asyncio.sleep(0.05)
                continue
            server = rng.choice(alive)
            epoch = settled.epoch()
            key = f"{run}-{epoch}-{rng.randrange(KEYS)}"
            amount = 0 if rng.random() < 0.85 else 1  # noqa: PLR2004
            mode = _weighted(rng, MODES)
            if cluster.armed and not mode:
                cluster.armed = False
                mode = "kill"
            leave = rng.uniform(0.0, 0.4) if rng.random() < 0.1 else None  # noqa: PLR2004
            headers = {"Idempotency-Key": key, "Host": HOST}
            if mode == "kill":
                headers["x-test-kill"] = "after-commit"
            elif mode:
                headers["x-mode"] = mode
            event = Event(index, key, amount, mode, time.monotonic())
            history.append(event)
            try:
                async with asyncio.timeout(leave):
                    response = await http.post(
                        f"{server.url}/orders",
                        content=body_of(key, amount),
                        headers={**headers, "content-type": "application/json"},
                    )
            except httpx.ConnectError:
                # Refused before anything was sent: the server is down.
                history.pop()
                await asyncio.sleep(0.02)
                continue
            except httpx.HTTPError, TimeoutError:
                event.end = time.monotonic()
                settled.count += 1
                continue
            event.end = time.monotonic()
            event.status = response.status_code
            event.headers = [
                (n.decode("latin-1").lower(), v.decode("latin-1"))
                for n, v in response.headers.raw
            ]
            event.body = response.content
            event.outcome = _classify(event, response)
            if event.outcome != "in-flight":
                settled.count += 1
    return history


def _classify(event: Event, response: httpx.Response) -> str:
    if response.headers.get("idempotent-replayed") == "true":
        return "replayed"
    if event.status == 409 and _problem(event, "idempotency-in-flight"):  # noqa: PLR2004
        return "in-flight"
    if event.status == 422 and _problem(event, "idempotency-key-reused"):  # noqa: PLR2004
        return "reused"
    if event.status == 503 and _problem(event, "transaction-unavailable"):  # noqa: PLR2004
        return "unavailable"
    return "executed"


@dataclass
class Record:
    """One stored response, decoded."""

    fingerprint: str
    amount: int
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    pending: int | None


@dataclass
class Committed:
    """What Postgres holds for one key."""

    records: list[Record]
    orders: list[tuple[int, int]]


async def _committed(
    dsn: str, run: str, keys: set[str]
) -> tuple[dict[str, Committed], int]:
    """Return what Postgres committed for `keys`, and the advisory locks held.

    Everything is read in one snapshot, taken when the locks are counted, so
    a request still running on a server is seen whole or not at all.
    """
    prints = {
        fingerprint_of(key, amount): (key, amount)
        for key in keys
        for amount in (0, 1)
    }
    found = {key: Committed([], []) for key in keys}
    conn = await asyncpg.connect(dsn)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            locks = await conn.fetchval(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'"
            )
            records = await conn.fetch(
                f"SELECT fingerprint, response, pending FROM {TABLE} "  # noqa: S608
                "WHERE fingerprint = ANY($1::text[])",
                list(prints),
            )
            orders = await conn.fetch(
                "SELECT id, ref, amount FROM orders WHERE ref LIKE $1",
                f"{run}-%",
            )
    finally:
        await conn.close()
    for row in records:
        key, amount = prints[row["fingerprint"]]
        status, headers, body = decode_record(row["response"] or b"\x01")
        kept = [
            (n.decode("latin-1").lower(), v.decode("latin-1"))
            for n, v in headers
        ]
        found[key].records.append(
            Record(
                row["fingerprint"],
                amount,
                status,
                _kept(kept),
                body,
                row["pending"],
            )
        )
    for row in orders:
        found[row["ref"]].orders.append((row["id"], row["amount"]))
    return found, locks


def check(  # noqa: C901, PLR0912
    history: list[Event], committed: dict[str, Committed]
) -> list[str]:
    """Return every invariant the history and the database break."""
    violations: list[str] = []
    stored: dict[str, Record] = {}
    for key, found in committed.items():
        if len(found.records) > 1:
            violations.append(f"{key}: {len(found.records)} records")
        for record in found.records:
            stored[key] = record
            if record.pending is not None:
                violations.append(f"{key}: record left pending")
            if record.status >= 500:  # noqa: PLR2004
                violations.append(f"{key}: stored a {record.status}")
            if len(found.orders) != 1:
                violations.append(f"{key}: record with orders {found.orders}")
                continue
            order_id, order_amount = found.orders[0]
            if order_amount != record.amount:
                violations.append(
                    f"{key}: order amount {order_amount}, "
                    f"record body {record.amount}"
                )
            expected = {201: {"id": order_id, "ref": key}, 409: {"taken": True}}
            if json.loads(record.body) != expected.get(record.status):
                violations.append(
                    f"{key}: stored {record.status} {record.body!r}"
                )
        if not found.records and found.orders:
            violations.append(f"{key}: orders {found.orders} with no record")
    for event in history:
        where = f"{event.key} {event.mode or 'commit'} -> {event.status}"
        record = stored.get(event.key)
        if event.outcome == "replayed" or (
            event.outcome == "executed"
            and event.mode in COMMITTING
            and event.status < 500  # noqa: PLR2004
        ):
            if record is None:
                violations.append(f"{where}: {event.outcome}, nothing stored")
                continue
            seen = (event.status, _kept(event.headers), event.body)
            kept = (record.status, record.headers, record.body)
            if seen != kept:
                violations.append(
                    f"{where}: {event.outcome} {seen}, stored {kept}"
                )
        elif event.outcome == "reused":
            if record is None or record.fingerprint == fingerprint_of(
                event.key, event.amount
            ):
                violations.append(f"{where}: 422 on the stored body")
        elif event.outcome == "in-flight" and not _overlapped(event, history):
            violations.append(f"{where}: 409 with nothing in flight")
    return violations


def _overlapped(event: Event, history: list[Event]) -> bool:
    """Return whether another request on the key may have been running."""
    for other in history:
        if other is event or other.key != event.key:
            continue
        last = other.end + (SLACK if other.outcome == "lost" else 0.0)
        if other.start <= event.end and last >= event.start:
            return True
    return False


def _seed() -> int:
    value = os.environ.get(SEED_ENV)
    return int(value) if value else random.SystemRandom().randrange(2**32)


async def run_checker(
    framework: str,
    dsn: str,
    log: Path,
    *,
    seed: int,
    clients: int,
    duration: float,
) -> tuple[list[Event], list[str], dict[str, int]]:
    """Run the clients and the chaos, and return the history and violations."""
    run = uuid.uuid4().hex[:12]
    cluster = await asyncio.to_thread(Cluster, framework, dsn, log)
    try:
        settled = Settled()
        end = time.monotonic() + duration
        chaos = asyncio.create_task(
            cluster.chaos(random.Random(f"{seed}:chaos"), end)  # noqa: S311
        )
        parts = await asyncio.gather(
            *(
                _client(i, seed, cluster, run, settled, end)
                for i in range(clients)
            )
        )
        await chaos
        await cluster.heal()
        history = [event for part in parts for event in part]
        keys = {event.key for event in history}
        deadline = time.monotonic() + 10
        while True:
            committed, locks = await _committed(dsn, run, keys)
            if not locks or time.monotonic() > deadline:
                break
            await asyncio.sleep(0.1)
    finally:
        await asyncio.to_thread(cluster.stop)
    violations = check(history, committed)
    if locks:
        violations.append(f"{locks} advisory locks still held after the run")
    counts: dict[str, int] = {
        "kills": cluster.kills,
        "restarts": cluster.restarts,
    }
    for event in history:
        counts[event.outcome] = counts.get(event.outcome, 0) + 1
    return history, violations, counts


async def _assert_holds(
    framework: str, dsn: str, log: Path, *, clients: int, duration: float
) -> None:
    seed = _seed()
    history, violations, counts = await run_checker(
        framework, dsn, log, seed=seed, clients=clients, duration=duration
    )
    print(  # noqa: T201
        f"{framework} seed={seed} requests={len(history)} outcomes={counts}"
    )
    assert not violations, (
        f"{framework} seed {seed} ({SEED_ENV}={seed} replays it): "
        f"{len(violations)} violations, first ones:\n"
        + "\n".join(violations[:20])
    )
    for outcome in ("executed", "replayed", "in-flight", "reused"):
        assert counts.get(outcome), f"seed {seed}: no {outcome!r} outcome"


@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.timeout(180, func_only=True)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_requests_hold_under_random_concurrency(
    framework: str, dsn: str, tmp_path: Path
) -> None:
    """Two replicas, a few seconds of random clients, faults and kills."""
    with contextlib.suppress(FileNotFoundError):
        (tmp_path / "servers.log").unlink()
    await _assert_holds(
        framework, dsn, tmp_path / "servers.log", clients=10, duration=8.0
    )


@pytest.mark.integration
@pytest.mark.stress
@pytest.mark.timeout(600, func_only=True)
@pytest.mark.parametrize("framework", FRAMEWORKS)
async def test_requests_hold_under_a_long_random_run(
    framework: str, dsn: str, tmp_path: Path
) -> None:
    """Two replicas for a minute."""
    await _assert_holds(
        framework, dsn, tmp_path / "servers.log", clients=16, duration=60.0
    )


JSON = [("content-type", "application/json")]
"""The headers the apps answer with."""

STORED = Record(
    fingerprint_of("k", 0), 0, 201, JSON, b'{"id":1,"ref":"k"}', None
)
"""The record a good history committed for key `k`."""


def _sent(outcome: str, status: int, body: bytes, **kwargs: Any) -> Event:  # noqa: ANN401
    return Event(
        client=0,
        key="k",
        amount=kwargs.pop("amount", 0),
        mode=kwargs.pop("mode", ""),
        start=kwargs.pop("start", 0.0),
        end=kwargs.pop("end", 1.0),
        outcome=outcome,
        status=status,
        headers=kwargs.pop("headers", JSON),
        body=body,
    )


IN_FLIGHT = [("content-type", "application/problem+json")]

GOOD = [
    _sent("executed", 201, STORED.body),
    _sent("replayed", 201, STORED.body, start=2.0, end=3.0),
    _sent("in-flight", 409, b"idempotency-in-flight", headers=IN_FLIGHT),
    _sent("reused", 422, b"", amount=1, start=4.0, end=5.0),
    _sent("executed", 500, b"boom", mode="raise_value", start=6.0, end=7.0),
    _sent("lost", 0, b"", mode="kill", start=8.0, end=8.5),
]
"""A history that keeps every invariant, with `STORED` committed."""


def _db(
    *records: Record, orders: list[tuple[int, int]] | None = None
) -> dict[str, Committed]:
    return {
        "k": Committed(list(records), [(1, 0)] if orders is None else orders)
    }


def test_checker_accepts_a_good_history() -> None:
    """The invariants hold on a history that keeps them."""
    assert check(GOOD, _db(STORED)) == []


@pytest.mark.parametrize(
    ("history", "committed", "broken"),
    [
        pytest.param(GOOD, _db(STORED, STORED), "2 records", id="records"),
        pytest.param(
            GOOD,
            _db(STORED, orders=[(1, 0), (2, 0)]),
            "with orders",
            id="orders",
        ),
        pytest.param([], _db(orders=[(1, 0)]), "no record", id="effect"),
        pytest.param(
            [],
            _db(Record("f", 0, 503, JSON, b"{}", None)),
            "stored a 503",
            id="5xx",
        ),
        pytest.param(
            [],
            _db(Record("f", 0, 200, JSON, b'{"handled":true}', None)),
            "stored 200",
            id="raise",
        ),
        pytest.param(
            [],
            _db(Record("f", 1, 201, JSON, STORED.body, None)),
            "amount",
            id="body",
        ),
        pytest.param(
            [],
            _db(Record("f", 0, 201, JSON, STORED.body, 1)),
            "pending",
            id="pending",
        ),
        pytest.param(
            [_sent("replayed", 201, b'{"id":2,"ref":"k"}')],
            _db(STORED),
            "stored",
            id="replay",
        ),
        pytest.param(
            [_sent("replayed", 201, STORED.body, headers=[*JSON, ("x", "1")])],
            _db(STORED),
            "stored",
            id="headers",
        ),
        pytest.param(
            [_sent("executed", 201, b'{"id":2,"ref":"k"}')],
            _db(STORED),
            "stored",
            id="twice",
        ),
        pytest.param(
            [_sent("reused", 422, b"")], _db(STORED), "422", id="reused"
        ),
        pytest.param(
            [_sent("in-flight", 409, b"", headers=IN_FLIGHT)],
            _db(STORED),
            "409",
            id="in-flight",
        ),
    ],
)
def test_checker_catches_a_broken_invariant(
    history: list[Event], committed: dict[str, Committed], broken: str
) -> None:
    """Each broken invariant is reported."""
    assert any(broken in violation for violation in check(history, committed))


async def _create_tables(dsn: str) -> None:
    """Create the orders and idempotency tables the checker reads."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(SCHEMA)
        await conn.execute(PostgresIdempotencyAdapter.create_table_sql(TABLE))
    finally:
        await conn.close()


async def _commit_order(dsn: str, key: str, *, record: bool) -> int:
    """Commit an order for `key`, and its record when `record` is set."""
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(PostgresIdempotencyAdapter.create_table_sql(TABLE))
        async with conn.transaction():
            order = await conn.fetchval(
                "INSERT INTO orders (ref, amount) VALUES ($1, 0) RETURNING id",
                key,
            )
            if record:
                await conn.execute(
                    f"INSERT INTO {TABLE} "  # noqa: S608
                    "(name, key, fingerprint, response, expires_at, pending) "
                    "VALUES ('http', $1, $2, $3, now() + interval '1 day', "
                    "NULL)",
                    key,
                    fingerprint_of(key, 0),
                    encode_record(
                        201, [(b"content-type", b"application/json")], b"{}"
                    ),
                )
    finally:
        await conn.close()
    return order


class _CommitMidRead:
    """An asyncpg connection that lets a request commit after its first fetch."""

    def __init__(self, conn: asyncpg.Connection, commit: Any) -> None:  # noqa: ANN401
        """Wrap `conn`, running `commit` once, right after its first fetch."""
        self._conn = conn
        self._commit = commit

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        """Pass everything else to the connection."""
        return getattr(self._conn, name)

    async def fetch(self, *args: Any) -> Any:  # noqa: ANN401
        """Fetch, then let the request commit once."""
        rows = await self._conn.fetch(*args)
        commit, self._commit = self._commit, None
        if commit is not None:
            await commit()
        return rows


@pytest.mark.integration
async def test_checker_reads_a_commit_whole_or_not_at_all(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request that commits while the checker reads breaks no invariant."""
    run = uuid.uuid4().hex[:12]
    key = f"{run}-0-0"
    await _create_tables(dsn)
    connect = asyncpg.connect

    async def connecting(dsn: str) -> _CommitMidRead:
        return _CommitMidRead(
            await connect(dsn),
            lambda: _commit_order(dsn, key, record=True),
        )

    monkeypatch.setattr(asyncpg, "connect", connecting)
    committed, _ = await _committed(dsn, run, {key})
    assert check([], committed) == []


@pytest.mark.integration
async def test_checker_reads_an_order_committed_without_its_record(
    dsn: str,
) -> None:
    """An order committed without its record is reported."""
    run = uuid.uuid4().hex[:12]
    key = f"{run}-0-0"
    await _create_tables(dsn)
    order = await _commit_order(dsn, key, record=False)
    committed, _ = await _committed(dsn, run, {key})
    assert check([], committed) == [
        f"{key}: orders [({order}, 0)] with no record"
    ]
