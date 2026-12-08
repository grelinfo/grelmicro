"""`Idempotency` end to end on real stores, through a cache and a lock.

Each case runs on Redis, Valkey and Postgres servers and on a SQLite file.
A replica is a `Grelmicro` app with a provider of its own, wired as the docs
show with `uses=[provider]`, so its `Cache` stores the responses and its
`Coordination` folds the duplicates. Two replicas share one store through
two providers pointed at the same server or file.
"""

from __future__ import annotations

import asyncio
import contextvars
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from grelmicro import Grelmicro
from grelmicro.http import IdempotentRequests
from grelmicro.idempotency import (
    Idempotency,
    IdempotencyConflictError,
    IdempotencyWaitTimeoutError,
    idempotent,
)
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Callable,
        Coroutine,
        Iterator,
    )
    from typing import Any

    from starlette.requests import Request

    from grelmicro.providers._base import Provider

pytestmark = [pytest.mark.timeout(30, func_only=True)]
"""Thirty seconds of test body, with container startup left to its own wait."""

SETTLE = 0.3
"""Seconds given to a duplicate that should be waiting on the first run."""

TTL = 1
"""Seconds a response lives in the expiry case."""

EXPIRED = 1.3
"""Seconds the expiry case waits, past `TTL` with a margin for the store."""

MAX_WAIT = 0.3
"""Seconds a duplicate waits before it gives up in the `max_wait` case."""

HEADER = "Idempotency-Key"
HTTP_200_OK = 200


class Charge(BaseModel):
    """A response to store."""

    id: str
    amount: int


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("redis", marks=[pytest.mark.integration]),
        pytest.param("valkey", marks=[pytest.mark.integration]),
        pytest.param("postgres", marks=[pytest.mark.integration]),
    ],
    scope="module",
)
def make_provider(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Callable[[], Provider]]:
    """Return a factory of providers that all reach one store.

    Each call builds a new provider, so each replica connects on its own.
    """
    name: str = request.param
    if name == "sqlite":
        path = str(tmp_path_factory.mktemp("idempotency") / "store.db")
        yield lambda: SQLiteProvider(path, table_names="prefixed")
    elif name == "redis":
        with RedisContainer() as redis_container:
            port = redis_container.get_exposed_port(6379)
            yield lambda: RedisProvider(f"redis://localhost:{port}/0")
    elif name == "valkey":
        with RedisContainer(image="valkey/valkey:8.1") as valkey_container:
            port = valkey_container.get_exposed_port(6379)
            yield lambda: ValkeyProvider(f"redis://localhost:{port}/0")
    else:
        with PostgresContainer() as pg_container:
            port = pg_container.get_exposed_port(5432)
            url = f"postgresql://test:test@localhost:{port}/test"
            yield lambda: PostgresProvider(url, table_names="prefixed")


@pytest.fixture
def name() -> str:
    """Return an idempotency namespace no other test uses."""
    return f"charge_{uuid4().hex[:12]}"


@asynccontextmanager
async def replicas(
    make_provider: Callable[[], Provider], count: int = 2
) -> AsyncGenerator[list[contextvars.Context]]:
    """Open `count` apps on one store and yield a context bound to each.

    A task started in one of the contexts runs as a request on that replica.
    """
    contexts: list[contextvars.Context] = []
    async with AsyncExitStack() as stack:
        for _ in range(count):
            await stack.enter_async_context(Grelmicro(uses=[make_provider()]))
            contexts.append(contextvars.copy_context())
        yield contexts


def on(
    context: contextvars.Context, coro: Coroutine[Any, Any, Any]
) -> asyncio.Task[Any]:
    """Run `coro` on the replica `context` is bound to."""
    return asyncio.create_task(coro, context=context)


class Counter:
    """Count the runs of the work and return a new charge each time."""

    def __init__(self) -> None:
        """Start at zero."""
        self.runs = 0

    async def __call__(self) -> Charge:
        """Run the work once."""
        self.runs += 1
        return Charge(id=f"ch_{self.runs}", amount=100)


async def test_first_run_stores_and_a_repeat_replays(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A first run executes, and a repeat of its key replays the response."""
    # Arrange
    idem = Idempotency[Charge](name, ttl=60)
    work = Counter()

    # Act
    async with Grelmicro(uses=[make_provider()]):
        async with idem("key-1") as op:
            first_replayed = op.replayed
            first = await work()
            op.store(first)
        async with idem("key-1") as op:
            second_replayed = op.replayed
            second = op.result()

    # Assert
    assert first_replayed is False
    assert second_replayed is True
    assert second == first
    assert isinstance(second, Charge)
    assert work.runs == 1


async def test_a_replay_reaches_another_replica(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A response stored by one replica replays on the other."""
    # Arrange
    work = Counter()

    # Act
    async with replicas(make_provider) as (a, b):
        first = await on(a, Idempotency[Charge](name).run("key-1", work))
        second = await on(b, Idempotency[Charge](name).run("key-1", work))

    # Assert
    assert second == first
    assert work.runs == 1


async def test_an_in_flight_duplicate_on_another_replica_waits_and_replays(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A duplicate arriving mid-flight on another replica replays the first run."""
    # Arrange
    started = asyncio.Event()
    release = asyncio.Event()
    duplicate = Counter()

    async def first_run(idem: Idempotency[Charge]) -> Charge:
        async with idem("key-1") as op:
            started.set()
            await release.wait()
            response = Charge(id="ch_first", amount=100)
            op.store(response)
            return response

    # Act
    async with replicas(make_provider) as (a, b):
        task_a = on(a, first_run(Idempotency[Charge](name)))
        await started.wait()
        task_b = on(b, Idempotency[Charge](name).run("key-1", duplicate))
        await asyncio.sleep(SETTLE)
        waited = not task_b.done()
        release.set()
        first, second = await asyncio.gather(task_a, task_b)

    # Assert
    assert waited
    assert second == first
    assert duplicate.runs == 0


async def test_a_failed_run_stores_nothing_and_a_retry_runs_again(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """An exception in the block stores nothing, so the retry runs the work."""
    # Arrange
    idem = Idempotency[Charge](name)
    work = Counter()

    async def failing() -> Charge:
        await work()
        msg = "card declined"
        raise RuntimeError(msg)

    # Act
    async with Grelmicro(uses=[make_provider()]):
        with pytest.raises(RuntimeError, match="card declined"):
            await idem.run("key-1", failing)
        async with idem("key-1") as op:
            retry_replayed = op.replayed
            response = await work()
            op.store(response)

    # Assert
    assert retry_replayed is False
    assert response == Charge(id="ch_2", amount=100)
    assert work.runs == 2  # noqa: PLR2004


async def test_a_duplicate_waiting_on_a_failed_run_runs_the_work(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A duplicate on another replica runs the work when the first run fails."""
    # Arrange
    started = asyncio.Event()
    release = asyncio.Event()
    duplicate = Counter()

    async def failing_run(idem: Idempotency[Charge]) -> None:
        async with idem("key-1"):
            started.set()
            await release.wait()
            msg = "card declined"
            raise RuntimeError(msg)

    # Act
    async with replicas(make_provider) as (a, b):
        task_a = on(a, failing_run(Idempotency[Charge](name)))
        await started.wait()
        task_b = on(b, Idempotency[Charge](name).run("key-1", duplicate))
        await asyncio.sleep(SETTLE)
        release.set()
        with pytest.raises(RuntimeError, match="card declined"):
            await task_a
        second = await task_b

    # Assert
    assert second == Charge(id="ch_1", amount=100)
    assert duplicate.runs == 1


async def test_a_key_reused_with_another_fingerprint_conflicts(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A repeat with another fingerprint raises, the same one replays."""
    # Arrange
    work = Counter()

    # Act
    async with replicas(make_provider) as (a, b):
        first = await on(
            a, Idempotency[Charge](name).run("key-1", work, fingerprint="100")
        )
        with pytest.raises(IdempotencyConflictError):
            await on(
                b,
                Idempotency[Charge](name).run("key-1", work, fingerprint="200"),
            )
        same = await on(
            b, Idempotency[Charge](name).run("key-1", work, fingerprint="100")
        )

    # Assert
    assert same == first
    assert work.runs == 1


async def test_a_key_runs_again_after_its_ttl(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """Once `ttl` elapses, the same key runs the work again."""
    # Arrange
    idem = Idempotency[Charge](name, ttl=TTL)
    work = Counter()

    # Act
    async with Grelmicro(uses=[make_provider()]):
        first = await idem.run("key-1", work)
        replayed = await idem.run("key-1", work)
        await asyncio.sleep(EXPIRED)
        after = await idem.run("key-1", work)

    # Assert
    assert replayed == first
    assert after == Charge(id="ch_2", amount=100)
    assert work.runs == 2  # noqa: PLR2004


async def test_max_wait_times_out_while_another_replica_holds_the_key(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """A duplicate bounded by `max_wait` gives up, then replays once stored."""
    # Arrange
    started = asyncio.Event()
    release = asyncio.Event()
    duplicate = Counter()

    async def first_run(idem: Idempotency[Charge]) -> Charge:
        async with idem("key-1") as op:
            started.set()
            await release.wait()
            response = Charge(id="ch_first", amount=100)
            op.store(response)
            return response

    # Act
    async with replicas(make_provider) as (a, b):
        task_a = on(a, first_run(Idempotency[Charge](name)))
        await started.wait()
        idem_b = Idempotency[Charge](name)
        with pytest.raises(IdempotencyWaitTimeoutError):
            await on(b, idem_b.run("key-1", duplicate, max_wait=MAX_WAIT))
        release.set()
        first = await task_a
        later = await on(b, idem_b.run("key-1", duplicate, max_wait=MAX_WAIT))

    # Assert
    assert later == first
    assert duplicate.runs == 0


async def test_the_decorator_runs_once_per_key(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """`@idempotent` runs the function once and replays a repeated key."""
    # Arrange
    idem = Idempotency[Charge](name)
    work = Counter()

    @idempotent(idem, key=lambda **kw: kw["idempotency_key"])
    async def charge(*, amount: int, idempotency_key: str) -> Charge:
        await work()
        return Charge(id=idempotency_key, amount=amount)

    # Act
    async with Grelmicro(uses=[make_provider()]):
        first = await charge(amount=100, idempotency_key="key-1")
        second = await charge(amount=100, idempotency_key="key-1")
        other = await charge(amount=200, idempotency_key="key-2")

    # Assert
    assert second == first == Charge(id="key-1", amount=100)
    assert other == Charge(id="key-2", amount=200)
    assert work.runs == 2  # noqa: PLR2004


def test_an_http_request_with_a_repeated_key_replays(
    make_provider: Callable[[], Provider], name: str
) -> None:
    """`IdempotentRequests` replays a repeated `Idempotency-Key` from the store."""
    # Arrange
    work = Counter()

    async def charge(_request: Request) -> JSONResponse:
        response = await work()
        return JSONResponse(response.model_dump())

    app = Starlette(routes=[Route("/charge", charge, methods=["POST"])])
    micro = Grelmicro(
        uses=[
            make_provider(),
            IdempotentRequests(namespace=name, fingerprint_body=True),
        ]
    )
    micro.install(app)

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers={HEADER: "key-1"}, json={})
        second = client.post("/charge", headers={HEADER: "key-1"}, json={})

    # Assert
    assert first.status_code == second.status_code == HTTP_200_OK
    assert second.json() == first.json() == {"id": "ch_1", "amount": 100}
    assert second.headers["idempotent-replayed"] == "true"
    assert work.runs == 1
