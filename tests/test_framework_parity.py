"""Every pattern behaves the same on every framework, discovered, not listed.

The [Frameworks](../docs/frameworks.md) page claims that every pattern works
on every framework grelmicro supports, and that the only difference is the
wiring `micro.install(app)` does. A claim like that is worth making only
while a test holds it, so this is the test.

Two tiers:

1. **Every framework, HTTP or not.** The same pattern resolved ambiently
   inside a request handler and inside a message subscriber answers the
   same. FastStream included: the subscriber path and the request path are
   wired differently, which is what makes it worth proving.
2. **Every HTTP framework.** What reaches the wire is identical, byte for
   byte. FastStream is excluded because it serves no HTTP, not by name but
   because it carries no HTTP-facing hook to call.

The patterns are found by walking the package for ambient resolution rather
than by listing them, so one added tomorrow is covered without anyone
remembering to add it here, and the sweep refuses to pass on an empty scan
the way `tests/test_backend_contracts.py` does.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from litestar import Litestar, get, post, put
from litestar.testing import TestClient as LitestarTestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient as StarletteTestClient

import grelmicro
from grelmicro import Grelmicro
from grelmicro.cache import JsonSerializer, TTLCache, cached
from grelmicro.coordination import Lock, ReadWriteLock, Semaphore, TaskLock
from grelmicro.health import HealthChecks
from grelmicro.http import (
    PROBLEM_MEDIA_TYPE,
    ConditionalRequests,
    ErrorResponses,
    IdempotentRequests,
    check_freshness,
    check_precondition,
)
from grelmicro.http._tmf import TMF_MEDIA_TYPE
from grelmicro.idempotency import Idempotency
from grelmicro.integrations import faststream as faststream_integration
from grelmicro.outbox import Outbox
from grelmicro.outbox.memory import MemoryOutboxAdapter
from grelmicro.providers.memory import MemoryProvider
from grelmicro.resilience import Bulkhead, CircuitBreaker, RateLimiter
from tests._contract_support import called_names, module_name

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from starlette.requests import Request

    Exercise = Callable[[], Coroutine[Any, Any, dict[str, Any]]]
    Answer = tuple[int, dict[str, str], bytes]
    Answers = dict[str, Answer]

faststream = pytest.importorskip("faststream")
faststream_redis = pytest.importorskip("faststream.redis")

from faststream import FastStream  # noqa: E402
from faststream.redis import RedisBroker, TestRedisBroker  # noqa: E402

pytestmark = [pytest.mark.timeout(30)]

PACKAGE_ROOT = Path(grelmicro.__file__).parent


# --- The sweep -----------------------------------------------------------


def _resolves_ambiently(node: ast.AST) -> bool:
    """Return whether this definition looks the active app up.

    Both doors count: `resolve_ambient(...)`, which every pattern takes to
    reach its component, and `Grelmicro.current()`, which the rest use.
    """
    names = called_names(node)
    return "resolve_ambient" in names or (
        "Grelmicro" in names and "current" in names
    )


def _discover_ambient() -> list[str]:
    """Return every public class or function that resolves through the app."""
    found: set[str] = set()
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module = module_name(path)
        if module.startswith("tests"):  # pragma: no cover
            continue
        for node in tree.body:
            if not isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                continue
            if node.name.startswith("_"):
                continue
            if _resolves_ambiently(node):
                found.add(node.name)
    return sorted(found)


AMBIENT = _discover_ambient()

_MIN_AMBIENT = 13
"""Floor for the sweep, so an empty scan cannot pass silently."""


NOT_PER_REQUEST = {
    "LeaderElection": (
        "Elects across replicas over its own lease, so it belongs to the app "
        "lifecycle rather than to one request."
    ),
    "CronTask": (
        "Claims a fire against the schedule backend on the task loop, which "
        "no request handler enters."
    ),
    "report_ungated_cron": (
        "Looks for a schedule backend once as a cron task starts on the task "
        "loop, which no request handler enters."
    ),
    "Job": (
        "Takes its store once as its tasks start on the task loop, which no "
        "request handler enters. A submit from a handler reads that store."
    ),
}
"""Ambient resolvers a request handler never runs, and why.

Each resolves the same `Coordination` component the locks do, and each does it
from the task the app opened rather than from a handler. The lifecycle they
run under is `async with micro:`, which `install` opens the same way on
every framework.
"""

FASTAPI_ONLY = {
    "health_router": (
        "Builds a FastAPI `APIRouter`, for the OpenAPI schema and the "
        "`Depends` gates. The endpoints themselves are on every framework "
        "through `health_asgi`."
    ),
    "metrics_router": (
        "Builds a FastAPI `APIRouter`, same as `health_router`, and the "
        "endpoint is on every framework through `metrics_asgi`."
    ),
}
"""The honest exceptions: what one framework has and the others do not."""

OWN_ENDPOINTS = {
    "OpsServer": (
        "Serves grelmicro's own endpoints on its own port, so no framework "
        "answers them and there is nothing to compare across four."
    ),
    "health_routes": (
        "Builds the handlers behind `health_asgi`, which answer on the "
        "server that serves them rather than inside a route handler."
    ),
    "metrics_routes": (
        "Builds the handler behind `metrics_asgi`, same as `health_routes`."
    ),
}
"""What grelmicro serves itself, rather than through a framework.

`health_asgi` and `metrics_asgi` mount in any ASGI framework and run
standalone under `OpsServer`, and each one renders through the same
functions the FastAPI router does. `tests/test_endpoint_parity.py` holds
that: the router and the ASGI app answer one status, one set of headers,
and one body.
"""


# --- The exercises -------------------------------------------------------


async def _lock() -> dict[str, Any]:
    async with Lock("parity") as handle:
        return {"fencing_token": handle.fencing_token}


async def _readwritelock() -> dict[str, Any]:
    lock = ReadWriteLock("parity")
    async with lock.read as reading:
        generation = reading.generation
    async with lock.write as writing:
        return {
            "generation": generation,
            "fencing_token": writing.fencing_token,
        }


async def _semaphore() -> dict[str, Any]:
    semaphore = Semaphore("parity", limit=2)
    async with semaphore as permit:
        return {"limit": permit.limit, "holders": await semaphore.holders()}


async def _tasklock() -> dict[str, Any]:
    async with TaskLock("parity"):
        return {"held": True}


async def _ttlcache() -> dict[str, Any]:
    cache = TTLCache(ttl=60, serializer=JsonSerializer())
    await cache.set("parity", {"n": 1})
    return {"value": await cache.get("parity")}


async def _cached() -> dict[str, Any]:
    calls: list[int] = []

    @cached(ttl=60)
    async def double(number: int) -> int:
        calls.append(number)
        return number * 2

    first = await double(21)
    second = await double(21)
    return {"first": first, "second": second, "calls": len(calls)}


async def _ratelimiter() -> dict[str, Any]:
    limiter = RateLimiter.sliding_window("parity", limit=5, window=60)
    result = await limiter.acquire(key="client")
    return {
        "allowed": result.allowed,
        "limit": result.limit,
        "remaining": result.remaining,
    }


async def _circuitbreaker() -> dict[str, Any]:
    breaker = CircuitBreaker("parity")
    async with breaker:
        pass
    return {"state": str(breaker.metrics().state)}


async def _bulkhead() -> dict[str, Any]:
    async with Bulkhead("parity", max_concurrent=2):
        return {"entered": True}


async def _outbox() -> dict[str, Any]:
    staged = await Outbox.current().publish(None, "parity.topic", {"n": 1})
    return {"staged": staged}


async def _healthchecks() -> dict[str, Any]:
    report = await Grelmicro.current().get("health").run()
    return {"status": str(report["status"])}


async def _idempotency() -> dict[str, Any]:
    idempotency = Idempotency("parity")
    async with idempotency("key") as operation:
        if not operation.replayed:
            operation.store({"n": 1})
    async with idempotency("key") as replay:
        return {"replayed": replay.replayed, "result": replay.result()}


EXERCISES: dict[str, Exercise] = {
    "Bulkhead": _bulkhead,
    "CircuitBreaker": _circuitbreaker,
    "HealthChecks": _healthchecks,
    "Idempotency": _idempotency,
    "Lock": _lock,
    "Outbox": _outbox,
    "RateLimiter": _ratelimiter,
    "ReadWriteLock": _readwritelock,
    "Semaphore": _semaphore,
    "TTLCache": _ttlcache,
    "TaskLock": _tasklock,
    "cached": _cached,
}
"""One call per pattern, written the way a handler would write it.

Each resolves its backend ambiently, with no `backend=` anywhere, so what is
under test is the binding the framework's `install` put in place. Each
returns what it observed, so a framework that resolved something else fails
on the value rather than on an exception.
"""


def test_the_sweep_finds_the_ambient_patterns() -> None:
    """An empty or shrunken scan is a failure, never a silent pass."""
    assert len(AMBIENT) >= _MIN_AMBIENT, (
        f"expected at least {_MIN_AMBIENT} ambient resolvers, found {AMBIENT}"
    )


def test_every_ambient_pattern_is_covered_or_named() -> None:
    """A pattern added tomorrow is exercised, or says why it is not.

    The three ways out are all explicit: an exercise below, a reason it
    never runs per request, or a reason one framework alone has it.
    """
    classified = (
        set(EXERCISES)
        | set(NOT_PER_REQUEST)
        | set(FASTAPI_ONLY)
        | set(OWN_ENDPOINTS)
    )
    missing = sorted(set(AMBIENT) - classified)
    assert not missing, (
        f"these resolve through the active app but no framework matrix "
        f"covers them: {missing}. Add an exercise to EXERCISES, or a reason "
        f"to NOT_PER_REQUEST, FASTAPI_ONLY, or OWN_ENDPOINTS."
    )


# --- Tier 1: every framework answers the same ----------------------------


def _micro() -> Grelmicro:
    """Build an app carrying every component the exercises resolve.

    Memory backends throughout, and a fresh app per run, so two frameworks
    that behave the same produce the same values rather than merely the
    same shape.
    """
    return Grelmicro(
        uses=[
            MemoryProvider(),
            HealthChecks(provider_checks="off"),
            Outbox(MemoryOutboxAdapter(), relay=False, requires="process"),
        ]
    )


def _on_fastapi(exercise: Exercise) -> dict[str, Any]:
    """Answer from a FastAPI route handler."""
    micro = _micro()
    app = FastAPI()

    @app.post("/parity")
    async def parity() -> dict[str, Any]:
        return await exercise()

    micro.install(app)
    with TestClient(app) as client:
        return client.post("/parity").json()


def _on_starlette(exercise: Exercise) -> dict[str, Any]:
    """Answer from a Starlette route handler."""
    micro = _micro()

    async def parity(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(await exercise())

    app = Starlette(routes=[Route("/parity", parity, methods=["POST"])])
    micro.install(app)
    with StarletteTestClient(app) as client:
        return client.post("/parity").json()


def _on_litestar(exercise: Exercise) -> dict[str, Any]:
    """Answer from a Litestar route handler."""
    micro = _micro()

    @post("/parity")
    async def parity() -> dict[str, Any]:
        return await exercise()

    app = Litestar(route_handlers=[parity])
    micro.install(app)
    with LitestarTestClient(app=app) as client:
        return client.post("/parity").json()


def _on_faststream(exercise: Exercise) -> dict[str, Any]:
    """Answer from a FastStream message subscriber."""

    async def answer() -> dict[str, Any]:
        micro = _micro()
        broker = RedisBroker()
        app = FastStream(broker)

        @broker.subscriber("parity")
        async def parity(message: str) -> dict[str, Any]:  # noqa: ARG001
            return await exercise()

        micro.install(app)
        async with TestRedisBroker(broker):
            await app.start()
            try:
                response = await broker.request("run", "parity")
            finally:
                await app.stop()
        return json.loads(response.body)

    return anyio.run(answer)


FRAMEWORKS = {
    "fastapi": _on_fastapi,
    "starlette": _on_starlette,
    "litestar": _on_litestar,
    "faststream": _on_faststream,
}
"""Every framework `micro.install(app)` knows, HTTP or not."""


@pytest.mark.parametrize("pattern", sorted(EXERCISES))
def test_every_framework_resolves_the_same_pattern(pattern: str) -> None:
    """The same call inside a handler answers the same on every framework.

    Not merely "it did not raise". The value the pattern reported has to
    match, so a framework whose binding resolved a different component, or
    none, fails here.
    """
    # Act
    answers = {
        name: run(EXERCISES[pattern]) for name, run in FRAMEWORKS.items()
    }

    # Assert
    assert len(answers) == len(FRAMEWORKS)
    reference = answers["fastapi"]
    for name, answer in answers.items():
        assert answer == reference, name


# --- Tier 2: every HTTP framework answers the same bytes ------------------


_KEY = "5f9d2c1e"
"""One idempotency key, reused by every framework so the stored key matches."""


def _charge_body(amount: int) -> dict[str, int]:
    """Return the body every framework's handler answers with."""
    return {"amount": amount}


def _idempotent_fastapi() -> Answers:
    """Serve one charge twice through the FastAPI integration."""
    micro = _idempotent_micro()
    app = FastAPI()

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return _charge_body(100)

    @app.put("/carts/1")
    async def replace() -> dict[str, int]:
        return _stale_write()

    @app.get("/carts/1")
    async def read() -> dict[str, int]:
        return _dated_read()

    micro.install(app)
    with TestClient(app) as client:
        return _replay_answers(client)


def _idempotent_starlette() -> Answers:
    """Serve the same charge through the Starlette integration."""
    micro = _idempotent_micro()

    async def charge(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_charge_body(100))

    async def replace(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_stale_write())

    async def read(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_dated_read())

    app = Starlette(
        routes=[
            Route("/charge", charge, methods=["POST"]),
            Route("/carts/1", replace, methods=["PUT"]),
            Route("/carts/1", read, methods=["GET"]),
        ]
    )
    micro.install(app)
    with StarletteTestClient(app) as client:
        return _replay_answers(client)


def _idempotent_litestar() -> Answers:
    """Serve the same charge through the Litestar integration."""
    micro = _idempotent_micro()

    # Litestar answers a POST with `201` by default and the other two with
    # `200`. That is the framework's choice of handler status, not anything
    # the middleware does, so it is set here rather than compared.
    @post("/charge", status_code=200)
    async def charge() -> dict[str, int]:
        return _charge_body(100)

    @put("/carts/1", status_code=200)
    async def replace() -> dict[str, int]:
        return _stale_write()

    @get("/carts/1")
    async def read() -> dict[str, int]:
        return _dated_read()

    app = Litestar(route_handlers=[charge, replace, read])
    micro.install(app)
    with LitestarTestClient(app=app) as client:
        return _replay_answers(client)


HTTP_FRAMEWORKS = {
    "fastapi": _idempotent_fastapi,
    "starlette": _idempotent_starlette,
    "litestar": _idempotent_litestar,
}
"""Every framework the middleware reaches the wire on.

FastStream is absent because it serves no HTTP. It carries no
`install_middleware`, so `micro.install(app)` skips it.
"""


def _idempotent_micro() -> Grelmicro:
    """Register the middleware the way a service would, through `uses=[...]`."""
    return Grelmicro(
        uses=[
            MemoryProvider(),
            ErrorResponses(),
            IdempotentRequests(
                ttl=60,
                require_key=True,
                fingerprint_body=True,
                max_body_size=64,
            ),
            ConditionalRequests(),
        ]
    )


_VERSION = 3
"""The version every framework's resource carries, so one tag matches all."""

HTTP_412_PRECONDITION_FAILED = 412
"""What a stale `If-Match` is answered with."""


_MODIFIED = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
"""When every framework's resource last changed."""

_MODIFIED_HTTP = "Thu, 20 Aug 2026 10:00:00 GMT"
"""`_MODIFIED` as an HTTP-date."""

_BEFORE_HTTP = "Thu, 20 Aug 2026 09:59:59 GMT"
"""One second before the resource last changed."""


def _stale_write() -> dict[str, int]:
    """Refuse a write whose precondition is not the current version."""
    check_precondition(_VERSION, last_modified=_MODIFIED)
    return {"version": _VERSION}


def _dated_read() -> dict[str, int]:
    """Answer a read with the version and the date it last changed."""
    check_freshness(_VERSION, last_modified=_MODIFIED)
    return {"version": _VERSION}


def _answer(response: Any) -> Answer:  # noqa: ANN401
    """Reduce a response to what a client can observe."""
    return response.status_code, dict(response.headers), response.content


def _replay_answers(client: Any) -> Answers:  # noqa: ANN401
    """Run the three cases every framework has to answer the same way."""
    headers = {"Idempotency-Key": _KEY}
    return {
        "fresh": _answer(
            client.post("/charge", headers=headers, json={"n": 1})
        ),
        "replay": _answer(
            client.post("/charge", headers=headers, json={"n": 1})
        ),
        # Every way a client can get this wrong, and what each is answered
        # with. The status is the standard's, and the bytes are the same
        # whichever framework served them.
        "no_key": _answer(client.post("/charge", json={"n": 1})),
        "long_key": _answer(
            client.post(
                "/charge",
                headers={"Idempotency-Key": "x" * 256},
                json={"n": 1},
            )
        ),
        "body_too_large": _answer(
            client.post(
                "/charge",
                headers={"Idempotency-Key": "big"},
                json={"n": "x" * 128},
            )
        ),
        "reused_key": _answer(
            client.post("/charge", headers=headers, json={"n": 2})
        ),
        "stale": _answer(client.put("/carts/1", headers={"If-Match": '"2"'})),
        "unconditional": _answer(client.put("/carts/1")),
        # The date half. A date is compared only when no entity tag was
        # sent, so a stale tag beside a current date still reads afresh.
        "changed_since": _answer(
            client.get("/carts/1", headers={"If-Modified-Since": _BEFORE_HTTP})
        ),
        "unchanged_since": _answer(
            client.get(
                "/carts/1", headers={"If-Modified-Since": _MODIFIED_HTTP}
            )
        ),
        "tag_over_date": _answer(
            client.get(
                "/carts/1",
                headers={
                    "If-None-Match": '"2"',
                    "If-Modified-Since": _MODIFIED_HTTP,
                },
            )
        ),
        "stale_since": _answer(
            client.put(
                "/carts/1", headers={"If-Unmodified-Since": _BEFORE_HTTP}
            )
        ),
    }


EXPECTED_STATUS = {
    "fresh": 200,
    "replay": 200,
    "no_key": 400,
    "long_key": 400,
    "body_too_large": 413,
    "reused_key": 422,
    "stale": 412,
    "unconditional": 428,
    "changed_since": 200,
    "unchanged_since": 304,
    "tag_over_date": 200,
    "stale_since": 412,
}
"""What each case is answered with, by the standard rather than by us.

`400` for a key that is missing or malformed, `413` for a body larger than
the service reads, `422` for a key reused with a different payload, `412`
for a precondition that no longer holds, and `428` for a write that had to
be conditional and was not. A date answers `304` and `412` the way an
entity tag does, and never decides when an entity tag was sent.
"""


def test_every_case_answers_the_status_the_standard_gives_it() -> None:
    """A client error is a `4xx`, on every framework, never a `500`."""
    # Act
    answers = {name: serve() for name, serve in HTTP_FRAMEWORKS.items()}

    # Assert
    for name, answer in answers.items():
        for case, expected in EXPECTED_STATUS.items():
            assert answer[case][0] == expected, f"{name}: {case}"


def test_every_http_framework_replays_identically() -> None:
    """One registration, one wire behaviour, whichever framework serves it.

    The bar is the one `test_every_http_framework_answers_identically` set
    for a rejection: the status line, every header, and the body byte for
    byte, so a client cannot tell which framework answered and a service can
    move between them without its callers noticing.
    """
    # Act
    answers = {name: serve() for name, serve in HTTP_FRAMEWORKS.items()}

    # Assert
    assert len(answers) == len(HTTP_FRAMEWORKS)
    reference = answers["fastapi"]
    for name, answer in answers.items():
        for case, observed in answer.items():
            assert observed == reference[case], f"{name}: {case}"


def test_the_replay_repeats_the_first_response() -> None:
    """A retry gets the first answer back, marked as a replay."""
    # Act
    answers = _idempotent_fastapi()

    # Assert
    fresh_status, fresh_headers, fresh_body = answers["fresh"]
    replay_status, replay_headers, replay_body = answers["replay"]
    assert replay_status == fresh_status
    assert replay_body == fresh_body
    assert replay_headers.pop("idempotent-replayed") == "true"
    assert replay_headers == fresh_headers


def test_a_recorded_date_reaches_the_wire_as_an_http_date() -> None:
    """The read carries `Last-Modified`, and the `304` keeps the entity tag."""
    # Act
    answers = _idempotent_fastapi()

    # Assert
    _, changed, _ = answers["changed_since"]
    status, unchanged, body = answers["unchanged_since"]
    assert changed["last-modified"] == _MODIFIED_HTTP
    assert changed["etag"] == f'"{_VERSION}"'
    assert status == 304  # noqa: PLR2004
    assert body == b""
    assert unchanged["etag"] == f'"{_VERSION}"'
    assert "last-modified" not in unchanged
    assert "content-type" not in unchanged


def test_a_framework_without_http_takes_no_middleware() -> None:
    """A framework that serves no HTTP is skipped, not special-cased by name."""
    # Assert
    assert not hasattr(faststream_integration, "install_middleware")


def _tmf_micro() -> Grelmicro:
    """Register the TM Forum format, which the middleware must answer in."""
    return Grelmicro(
        uses=[
            MemoryProvider(),
            ErrorResponses.tmf(),
            IdempotentRequests(
                fingerprint_body=False, ttl=60, require_key=True
            ),
            ConditionalRequests(require_precondition=("PUT",)),
        ]
    )


def _tmf_fastapi() -> Answers:
    """Refuse through the FastAPI integration, in the registered format."""
    app = FastAPI()

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return _charge_body(100)

    @app.put("/carts/1")
    async def replace() -> dict[str, int]:
        return _stale_write()

    _tmf_micro().install(app)
    with TestClient(app) as client:
        return _refusal_answers(client)


def _tmf_starlette() -> Answers:
    """Refuse the same two through the Starlette integration."""

    async def charge(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_charge_body(100))

    async def replace(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_stale_write())

    app = Starlette(
        routes=[
            Route("/charge", charge, methods=["POST"]),
            Route("/carts/1", replace, methods=["PUT"]),
        ]
    )
    _tmf_micro().install(app)
    with StarletteTestClient(app) as client:
        return _refusal_answers(client)


def _tmf_litestar() -> Answers:
    """Refuse the same two through the Litestar integration."""

    @post("/charge", status_code=200)
    async def charge() -> dict[str, int]:
        return _charge_body(100)

    @put("/carts/1", status_code=200)
    async def replace() -> dict[str, int]:
        return _stale_write()

    app = Litestar(route_handlers=[charge, replace])
    _tmf_micro().install(app)
    with LitestarTestClient(app=app) as client:
        return _refusal_answers(client)


def _refusal_answers(client: Any) -> Answers:  # noqa: ANN401
    """Run the two refusals a middleware writes without reaching a handler."""
    return {
        # `IdempotentRequestsMiddleware` refuses a missing key.
        "no_key": _answer(client.post("/charge")),
        # `ConditionalRequestsMiddleware` refuses an unconditional write.
        "no_precondition": _answer(client.put("/carts/1")),
    }


TMF_FRAMEWORKS = {
    "fastapi": _tmf_fastapi,
    "starlette": _tmf_starlette,
    "litestar": _tmf_litestar,
}
"""Every framework the middleware refusals reach the wire on."""


def test_a_middleware_refusal_follows_the_registered_format() -> None:
    """A middleware answers in the format the app registered, not its own.

    A middleware runs outside the routing layer, so no exception handler
    sees what it decides and nothing else can reshape it. It has to read
    the registered `ErrorResponses` itself, on every framework, or a
    service that publishes TMF answers RFC 9457 from its edge and two
    shapes reach one client.
    """
    # Act
    answers = {name: serve() for name, serve in TMF_FRAMEWORKS.items()}

    # Assert
    assert len(answers) == len(TMF_FRAMEWORKS)
    reference = answers["fastapi"]
    for name, answer in answers.items():
        for case, (status, headers, body) in answer.items():
            assert headers["content-type"] == TMF_MEDIA_TYPE, f"{name}: {case}"
            assert b'"code"' in body, f"{name}: {case}"
            assert b'"reason"' in body, f"{name}: {case}"
            assert (status, headers, body) == reference[case], f"{name}: {case}"


def _bare_micro() -> Grelmicro:
    """Register the component alone, with nothing to choose a format."""
    return Grelmicro(uses=[ConditionalRequests()])


def _bare_fastapi() -> Answer:
    """Refuse a stale write on FastAPI, with no `ErrorResponses`."""
    app = FastAPI()

    @app.put("/carts/1")
    async def replace() -> dict[str, int]:
        return _stale_write()

    _bare_micro().install(app)
    with TestClient(app) as client:
        return _answer(client.put("/carts/1", headers={"If-Match": '"2"'}))


def _bare_starlette() -> Answer:
    """Refuse the same stale write on Starlette."""

    async def replace(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(_stale_write())

    app = Starlette(routes=[Route("/carts/1", replace, methods=["PUT"])])
    _bare_micro().install(app)
    with StarletteTestClient(app) as client:
        return _answer(client.put("/carts/1", headers={"If-Match": '"2"'}))


def _bare_litestar() -> Answer:
    """Refuse the same stale write on Litestar."""

    @put("/carts/1", status_code=200)
    async def replace() -> dict[str, int]:
        return _stale_write()

    app = Litestar(route_handlers=[replace])
    _bare_micro().install(app)
    with LitestarTestClient(app=app) as client:
        return _answer(client.put("/carts/1", headers={"If-Match": '"2"'}))


BARE_FRAMEWORKS = {
    "fastapi": _bare_fastapi,
    "starlette": _bare_starlette,
    "litestar": _bare_litestar,
}
"""Every HTTP framework, carrying the component and nothing else."""


def test_a_component_answers_without_error_responses() -> None:
    """Registering the component is the whole opt-in, on every framework.

    `ErrorResponses` chooses the format for the app. A service that never
    registered one still gets the status its component decided, in RFC 9457,
    rather than a `500` that says nothing.
    """
    # Act
    answers = {name: refuse() for name, refuse in BARE_FRAMEWORKS.items()}

    # Assert
    assert len(answers) == len(BARE_FRAMEWORKS)
    reference = answers["fastapi"]
    for name, answer in answers.items():
        status, headers, body = answer
        assert status == HTTP_412_PRECONDITION_FAILED, name
        assert headers["content-type"] == PROBLEM_MEDIA_TYPE, name
        assert (status, headers, body) == reference, name


# --- Tier 2: an authenticated route admits the same callers ---------------


class _Caller:
    """A caller an outer authentication layer set, of any shape."""

    def __init__(
        self, *, is_authenticated: object, scopes: frozenset[str]
    ) -> None:
        self.is_authenticated = is_authenticated
        self.subject = "user-1"
        self.scopes = scopes


_CALLERS = {
    "anonymous": None,
    "truthy": _Caller(is_authenticated=1, scopes=frozenset({"orders:read"})),
    "unscoped": _Caller(is_authenticated=True, scopes=frozenset()),
    "scoped": _Caller(is_authenticated=True, scopes=frozenset({"orders:read"})),
}
"""Each caller the case names in its `X-Caller` header."""


class _SetsCaller:
    """Put the caller a request names on its scope, as an auth layer would."""

    def __init__(self, app: Any) -> None:  # noqa: ANN401
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        if scope["type"] == "http":
            name = dict(scope["headers"]).get(b"x-caller", b"").decode()
            caller = _CALLERS.get(name)
            if caller is not None:
                scope["user"] = caller
        await self.app(scope, receive, send)


def _requirement_answers(client: Any) -> Answers:  # noqa: ANN401
    """Ask the protected route as each caller."""
    return {
        name: _answer(client.get("/orders", headers={"X-Caller": name}))
        for name in _CALLERS
    }


def _requirement_fastapi() -> Answers:
    """Protect a FastAPI route with `Authenticated`."""
    from grelmicro.integrations.fastapi import Authenticated  # noqa: PLC0415

    app = FastAPI(
        dependencies=[Authenticated(scopes=["orders:read"])], openapi_url=None
    )

    @app.get("/orders")
    async def orders() -> dict[str, bool]:
        return {"served": True}

    Grelmicro(uses=[ErrorResponses()]).install(app)
    app.add_middleware(_SetsCaller)
    with TestClient(app) as client:
        return _requirement_answers(client)


def _requirement_starlette() -> Answers:
    """Protect the same route with the Starlette decorator."""
    from grelmicro.integrations.starlette import Authenticated  # noqa: PLC0415

    @Authenticated(scopes=["orders:read"])
    async def orders(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"served": True})

    app = Starlette(routes=[Route("/orders", orders)])
    Grelmicro(uses=[ErrorResponses()]).install(app)
    app.add_middleware(_SetsCaller)
    with StarletteTestClient(app) as client:
        return _requirement_answers(client)


def _requirement_litestar() -> Answers:
    """Protect the same route with the Litestar guard."""
    from litestar import get  # noqa: PLC0415

    from grelmicro.integrations.litestar import Authenticated  # noqa: PLC0415

    @get("/orders", guards=[Authenticated(scopes=["orders:read"])])
    async def orders() -> dict[str, bool]:
        return {"served": True}

    app = Litestar(route_handlers=[orders], middleware=[_SetsCaller])
    Grelmicro(uses=[ErrorResponses()]).install(app)
    with LitestarTestClient(app=app) as client:
        return _requirement_answers(client)


REQUIREMENT_FRAMEWORKS = {
    "fastapi": _requirement_fastapi,
    "starlette": _requirement_starlette,
    "litestar": _requirement_litestar,
}
"""Every HTTP framework, protecting one route with its `Authenticated`."""

REQUIREMENT_STATUS = {
    "anonymous": 401,
    "truthy": 401,
    "unscoped": 403,
    "scoped": 200,
}
"""What each caller is answered with.

A caller is authenticated only when its `is_authenticated` is `True`. One
that is merely truthy is refused, the same way the security events and the
access log name nobody for it.
"""


def test_every_http_framework_admits_the_same_callers() -> None:
    """One `Authenticated`, one answer per caller, whichever framework serves it."""
    # Act
    answers = {name: serve() for name, serve in REQUIREMENT_FRAMEWORKS.items()}

    # Assert
    assert len(answers) == len(REQUIREMENT_FRAMEWORKS)
    reference = answers["fastapi"]
    for name, answer in answers.items():
        for case, expected in REQUIREMENT_STATUS.items():
            assert answer[case][0] == expected, f"{name}: {case}"
            assert answer[case] == reference[case], f"{name}: {case}"
