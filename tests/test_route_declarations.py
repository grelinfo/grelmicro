"""Every framework declares a cache, a rate limit, a key and a precondition per route.

Each concern has a per-route form on FastAPI, Starlette and Litestar. The
spelling follows the framework: a dependency, a decorator, a handler
`opt`, guard or middleware. What reaches the wire is compared byte for
byte, the status line, every header and the body, and so is what the
OpenAPI schema says about each route.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from litestar import (
    Controller,
    Litestar,
    Router,
    WebSocket,
    get,
    patch,
    post,
    put,
    websocket,
)
from litestar.testing import TestClient as LitestarClient
from starlette.applications import Starlette
from starlette.endpoints import HTTPEndpoint
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient as StarletteClient

from grelmicro import Grelmicro
from grelmicro.cache import Cache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.clock import VirtualClock
from grelmicro.clock._seam import install_clock, restore_clock
from grelmicro.errors import Grelmicro047Warning
from grelmicro.http import (
    AuthenticatedRequests,
    CachedResponses,
    ConditionalRequests,
    ErrorResponses,
    IdempotentRequests,
    RouteDeclaration,
    by_caller,
)
from grelmicro.http._routes import refuse_impossible
from grelmicro.http._transaction_checks import Reach, covering
from grelmicro.integrations import fastapi as on_fastapi
from grelmicro.integrations import litestar as on_litestar
from grelmicro.integrations import starlette as on_starlette
from grelmicro.providers.memory import MemoryProvider
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.security import TrustedProxies
from tests._warnings import without_resource_warnings
from tests.test_authentication import bearer, token, verifier

if TYPE_CHECKING:
    from collections.abc import Iterator

    from starlette.requests import Request

pytestmark = [pytest.mark.timeout(15)]

Framework = Literal["fastapi", "starlette", "litestar"]
FRAMEWORKS: tuple[Framework, ...] = ("fastapi", "starlette", "litestar")
Answer = tuple[int, dict[str, str], bytes]

OK = 200
BAD_REQUEST = 400
UNAUTHORIZED = 401
PRECONDITION_REQUIRED = 428
TOO_MANY_REQUESTS = 429

TRUSTED = TrustedProxies(["10.0.0.0/8"])


def _limiter(name: str = "search", limit: int = 1) -> RateLimiter:
    """Return a limiter over a backend of its own."""
    return RateLimiter.sliding_window(
        name, limit=limit, window=60, backend=MemoryRateLimiterAdapter()
    )


def _one_bucket(scope: Any) -> str:  # noqa: ANN401, ARG001
    """Meter every call under one bucket, so no address is needed."""
    return "everyone"


def _answer(response: Any) -> Answer:  # noqa: ANN401
    """Reduce a response to what a client can observe."""
    return response.status_code, dict(response.headers), response.content


@pytest.fixture
def stopped_clock() -> Iterator[VirtualClock]:
    """Stop the clock the rate limiter reads while the test runs.

    A refusal names the time left in its window, to the millisecond, so
    each framework answers with the same bytes only when its two calls
    happen at the same instant.
    """
    clock = VirtualClock()
    install_clock(clock)
    try:
        yield clock
    finally:
        restore_clock()


def _client(framework: Framework, app: Any) -> Any:  # noqa: ANN401
    """Return the test client of `framework` for `app`."""
    if framework == "fastapi":
        return TestClient(app)
    if framework == "starlette":
        return StarletteClient(app)
    return LitestarClient(app)


class Counter:
    """Counts the calls a handler served."""

    def __init__(self) -> None:
        """Start at zero."""
        self.calls = 0

    def serve(self) -> dict[str, int]:
        """Count one call, and return what the handler answers."""
        self.calls += 1
        return {"calls": self.calls}


# --- Rate limit ----------------------------------------------------------


def _rate_limited(framework: Framework, limiter: RateLimiter) -> Any:  # noqa: ANN401
    """Return an app whose `GET /search` spends `limiter` once per call."""
    counter = Counter()
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.get(
            "/search",
            dependencies=[on_fastapi.RateLimited(limiter, key=_one_bucket)],
        )
        async def fastapi_search() -> dict[str, int]:
            return counter.serve()

        return app
    if framework == "starlette":

        @on_starlette.RateLimited(limiter, key=_one_bucket)
        async def starlette_search(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse(counter.serve())

        return Starlette(routes=[Route("/search", starlette_search)])

    @get(
        "/search",
        middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
    )
    async def litestar_search() -> dict[str, int]:
        return counter.serve()

    return Litestar([litestar_search], openapi_config=None)


def _rate_limit_answers(framework: Framework) -> dict[str, Answer]:
    """Call the rate limited route twice, with a budget of one."""
    app = _rate_limited(framework, _limiter())
    Grelmicro(uses=[ErrorResponses()]).install(app)
    with _client(framework, app) as client:
        return {
            "allowed": _answer(client.get("/search")),
            "refused": _answer(client.get("/search")),
        }


@pytest.mark.usefixtures("stopped_clock")
def test_route_rate_limit_answers_the_same_on_every_framework() -> None:
    """One budget spent, then a `429`, byte for byte on all three."""
    # Act
    answers = {name: _rate_limit_answers(name) for name in FRAMEWORKS}

    # Assert
    reference = answers["fastapi"]
    assert reference["allowed"][0] == OK
    assert reference["refused"][0] == TOO_MANY_REQUESTS
    assert '"search";r=0' in reference["allowed"][1]["ratelimit"]
    assert reference["refused"][1]["retry-after"] == "60"
    assert json.loads(reference["refused"][2])["retry_after"] == 60.0  # noqa: PLR2004
    for name, answer in answers.items():
        for case, observed in answer.items():
            assert observed == reference[case], f"{name}: {case}"


def _guarded_rate_limited(framework: Framework, limiter: RateLimiter) -> Any:  # noqa: ANN401
    """Return an app whose `GET /search` requires a caller, then spends `limiter`."""
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.get(
            "/search",
            dependencies=[
                on_fastapi.Authenticated(),
                on_fastapi.RateLimited(limiter, key=_one_bucket),
            ],
        )
        async def fastapi_search() -> dict[str, bool]:
            return {"served": True}

        return app
    if framework == "starlette":

        @on_starlette.RateLimited(limiter, key=_one_bucket)
        @on_starlette.Authenticated()
        async def starlette_search(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({"served": True})

        return Starlette(routes=[Route("/search", starlette_search)])

    @get(
        "/search",
        guards=[on_litestar.Authenticated()],
        middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
    )
    async def litestar_search() -> dict[str, bool]:
        return {"served": True}

    return Litestar([litestar_search], openapi_config=None)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_rate_limit_spends_nothing_for_a_refused_caller(
    framework: Framework,
) -> None:
    """A caller the route refuses never spends the budget of the one it admits."""
    # Arrange
    app = _guarded_rate_limited(framework, _limiter())
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    with _client(framework, app) as client:
        refused = [client.get("/search").status_code for _ in range(3)]
        admitted = client.get("/search", headers=bearer(token()))

    # Assert
    assert refused == [UNAUTHORIZED] * 3
    assert admitted.status_code == OK


def test_starlette_rate_limit_checks_the_caller_it_wraps_first() -> None:
    """Without a gate, `@RateLimited` over `@Authenticated` refuses before it spends."""
    # Arrange
    limiter = _limiter()
    app = _guarded_rate_limited("starlette", limiter)
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    with StarletteClient(app) as client:
        first = client.get("/search")
        second = client.get("/search")

    # Assert
    assert first.status_code == UNAUTHORIZED
    assert second.status_code == UNAUTHORIZED
    assert "ratelimit" not in second.headers


@pytest.mark.parametrize("framework", ["starlette", "litestar"])
def test_route_rate_limit_by_caller_needs_authentication(
    framework: Framework,
) -> None:
    """`key=by_caller` with nothing verifying a caller is refused at install."""
    # Arrange
    limiter = _limiter()
    if framework == "starlette":

        @on_starlette.RateLimited(limiter, key=by_caller, trusted=TRUSTED)
        async def search(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({})

        app: Any = Starlette(routes=[Route("/search", search)])
    else:

        @get(
            "/search",
            middleware=[
                on_litestar.RateLimited(limiter, key=by_caller, trusted=TRUSTED)
            ],
        )
        async def litestar_search() -> None: ...

        app = Litestar([litestar_search])

    # Act / Assert
    with pytest.raises(RuntimeError, match="by_caller"):
        Grelmicro(uses=[ErrorResponses()]).install(app)


@pytest.mark.parametrize("framework", ["starlette", "litestar"])
def test_route_rate_limit_without_a_limiter_is_refused(
    framework: Framework,
) -> None:
    """A rate limit naming no limiter would meter nothing, so it is refused."""
    # Arrange
    module: Any = on_starlette if framework == "starlette" else on_litestar

    # Act / Assert
    with pytest.raises(TypeError, match="at least one limiter"):
        module.RateLimited()


@pytest.mark.parametrize("framework", ["starlette", "litestar"])
@pytest.mark.parametrize(
    ("key", "match"),
    [
        pytest.param(None, r"RateLimited\(\) needs trusted=", id="no-key"),
        pytest.param(
            by_caller,
            r"RateLimited\(key=by_caller\) needs trusted=",
            id="by-caller",
        ),
    ],
)
def test_route_rate_limit_with_no_caller_to_resolve_is_refused(
    framework: Framework,
    key: Any,  # noqa: ANN401
    match: str,
) -> None:
    """Without trusted=, a route limit could only meter the socket peer."""
    # Arrange
    module: Any = on_starlette if framework == "starlette" else on_litestar

    # Act / Assert
    with pytest.raises(TypeError, match=match):
        module.RateLimited(_limiter(), key=key)


@pytest.mark.parametrize(
    ("key", "match"),
    [
        pytest.param(None, "neither `trusted=` nor `key=`", id="no-key"),
        pytest.param(
            by_caller, r"`RateLimited\(key=by_caller\)` without", id="by-caller"
        ),
    ],
)
def test_fastapi_route_rate_limit_with_no_caller_to_resolve_warns(
    key: Any,  # noqa: ANN401
    match: str,
) -> None:
    """FastAPI shipped this form, so it warns until 0.47.0, at the caller's line."""
    with pytest.warns(Grelmicro047Warning, match=match) as caught:
        on_fastapi.RateLimited(_limiter(), key=key)

    assert [
        warning.filename for warning in without_resource_warnings(caught)
    ] == [__file__]


# --- Response cache ------------------------------------------------------


def _cached(framework: Framework, counter: Counter) -> Any:  # noqa: ANN401
    """Return an app whose `GET /feed` is cached for a minute."""
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.get("/feed", dependencies=[on_fastapi.CachedResponse(ttl=60)])
        async def fastapi_feed() -> dict[str, int]:
            return counter.serve()

        return app
    if framework == "starlette":

        @on_starlette.CachedResponse(ttl=60)
        async def starlette_feed(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse(counter.serve())

        return Starlette(routes=[Route("/feed", starlette_feed)])

    @get("/feed", opt=on_litestar.CachedResponse(ttl=60))
    async def litestar_feed() -> dict[str, int]:
        return counter.serve()

    return Litestar([litestar_feed], openapi_config=None)


def _cache_answers(framework: Framework) -> dict[str, Answer]:
    """Read the cached route twice."""
    counter = Counter()
    app = _cached(framework, counter)
    Grelmicro(
        uses=[ErrorResponses(), Cache(MemoryCacheAdapter()), CachedResponses()]
    ).install(app)
    with _client(framework, app) as client:
        return {
            "miss": _answer(client.get("/feed")),
            "hit": _answer(client.get("/feed")),
        }


def test_route_cache_answers_the_same_on_every_framework() -> None:
    """The second read is the stored one, byte for byte on all three."""
    # Act
    answers = {name: _cache_answers(name) for name in FRAMEWORKS}

    # Assert
    reference = answers["fastapi"]
    assert reference["miss"][2] == b'{"calls":1}'
    assert reference["hit"][2] == b'{"calls":1}'
    assert "age" in reference["hit"][1]
    for name, answer in answers.items():
        for case, observed in answer.items():
            assert observed == reference[case], f"{name}: {case}"


def _private_feed(
    framework: Framework, counter: Counter, *, shared: bool = False
) -> Any:  # noqa: ANN401
    """Return an app whose authenticated `GET /feed` declares a cache."""
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.get(
            "/feed",
            dependencies=[on_fastapi.CachedResponse(ttl=60, shared=shared)],
        )
        async def fastapi_feed() -> dict[str, int]:
            return counter.serve()

        return app
    if framework == "starlette":

        @on_starlette.CachedResponse(ttl=60, shared=shared)
        async def starlette_feed(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse(counter.serve())

        return Starlette(routes=[Route("/feed", starlette_feed)])

    @get("/feed", opt=on_litestar.CachedResponse(ttl=60, shared=shared))
    async def litestar_feed() -> dict[str, int]:
        return counter.serve()

    return Litestar([litestar_feed], openapi_config=None)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_cache_on_a_private_route_is_refused(
    framework: Framework,
) -> None:
    """A protected route's own cache, not `shared`, could never answer, so it is refused."""
    # Arrange
    app = _private_feed(framework, Counter())

    # Act / Assert
    with pytest.raises(ValueError, match="requires a caller"):
        Grelmicro(
            uses=[
                ErrorResponses(),
                AuthenticatedRequests(verifier()),
                Cache(MemoryCacheAdapter()),
                CachedResponses(),
            ]
        ).install(app)


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_cache_shared_serves_every_caller_one_response(
    framework: Framework,
) -> None:
    """A protected route declaring `shared` serves the stored response to the next caller."""
    # Arrange
    counter = Counter()
    app = _private_feed(framework, counter, shared=True)
    Grelmicro(
        uses=[
            ErrorResponses(),
            AuthenticatedRequests(verifier()),
            Cache(MemoryCacheAdapter()),
            CachedResponses(),
        ]
    ).install(app)

    # Act
    with _client(framework, app) as client:
        anonymous = client.get("/feed")
        alice = client.get("/feed", headers=bearer(token(sub="alice")))
        bob = client.get("/feed", headers=bearer(token(sub="bob")))

    # Assert
    assert anonymous.status_code == UNAUTHORIZED
    assert alice.json() == {"calls": 1}
    assert bob.json() == {"calls": 1}


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_cache_beside_a_rate_limit_is_refused(
    framework: Framework,
) -> None:
    """A cached answer would skip the rate limit, so the pair is refused."""
    # Arrange
    limiter = _limiter()
    if framework == "fastapi":
        app: Any = FastAPI(openapi_url=None)

        @app.get(
            "/feed",
            dependencies=[
                on_fastapi.CachedResponse(ttl=60),
                on_fastapi.RateLimited(limiter, key=_one_bucket),
            ],
        )
        async def fastapi_feed() -> None: ...

    elif framework == "starlette":

        @on_starlette.CachedResponse(ttl=60)
        @on_starlette.RateLimited(limiter, key=_one_bucket)
        async def starlette_feed(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({})

        app = Starlette(routes=[Route("/feed", starlette_feed)])
    else:

        @get(
            "/feed",
            opt=on_litestar.CachedResponse(ttl=60),
            middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
        )
        async def litestar_feed() -> None: ...

        app = Litestar([litestar_feed])

    # Act / Assert
    with pytest.raises((TypeError, ValueError), match="/feed declares"):
        Grelmicro(
            uses=[Cache(MemoryCacheAdapter()), CachedResponses()]
        ).install(app)


@pytest.mark.parametrize("framework", ["starlette", "litestar"])
def test_route_cache_on_a_write_is_refused(framework: Framework) -> None:
    """Only a read is cached, so a cache declared on a write is refused."""
    # Arrange
    if framework == "starlette":

        @on_starlette.CachedResponse()
        async def create(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({})

        app: Any = Starlette(routes=[Route("/feed", create, methods=["POST"])])
    else:

        @post("/feed", opt=on_litestar.CachedResponse())
        async def litestar_create() -> None: ...

        app = Litestar([litestar_create])

    # Act / Assert
    with pytest.raises((TypeError, ValueError), match="POST /feed declares"):
        Grelmicro(
            uses=[Cache(MemoryCacheAdapter()), CachedResponses()]
        ).install(app)


@pytest.mark.parametrize("framework", ["starlette", "litestar"])
def test_route_cache_refuses_a_ttl_it_cannot_keep(framework: Framework) -> None:
    """A TTL that is not whole seconds is refused where it is written."""
    # Arrange
    module: Any = on_starlette if framework == "starlette" else on_litestar

    # Act / Assert
    with pytest.raises(ValueError, match="ttl"):
        module.CachedResponse(ttl=0)


def test_litestar_cache_above_a_handler_caches_its_reads_alone() -> None:
    """A router's `CachedResponse()` caches each read under it, and leaves the writes."""
    # Arrange
    reads = Counter()
    writes = Counter()

    class Feed(Controller):
        path = "/feed"
        opt = on_litestar.CachedResponse(ttl=60)

        @get()
        async def read(self) -> dict[str, int]:
            return reads.serve()

        @post(status_code=200)
        async def write(self) -> dict[str, int]:
            return writes.serve()

    app = Litestar([Feed], openapi_config=None)
    Grelmicro(
        uses=[ErrorResponses(), Cache(MemoryCacheAdapter()), CachedResponses()]
    ).install(app)

    # Act
    with LitestarClient(app) as client:
        client.get("/feed")
        read = client.get("/feed")
        client.post("/feed")
        written = client.post("/feed")

    # Assert
    assert read.json() == {"calls": 1}
    assert written.json() == {"calls": 2}


def test_litestar_shared_cache_above_a_handler_is_refused() -> None:
    """Only a handler may say its own response is the same for every caller."""
    # Arrange

    @get("/feed")
    async def read() -> None: ...

    app = Litestar(
        [
            Router(
                "/",
                route_handlers=[read],
                opt=on_litestar.CachedResponse(shared=True),
            )
        ]
    )

    # Act / Assert
    with pytest.raises(
        ValueError, match="CachedResponse\\(shared=True\\) over"
    ):
        Grelmicro(
            uses=[
                AuthenticatedRequests(verifier()),
                Cache(MemoryCacheAdapter()),
                CachedResponses(),
            ]
        ).install(app)


# --- Idempotency key -----------------------------------------------------


def _idempotent(
    framework: Framework, counter: Counter, *, required: bool
) -> Any:  # noqa: ANN401
    """Return an app whose `PATCH /orders/1` declares an idempotency key."""
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.patch(
            "/orders/1",
            dependencies=[on_fastapi.Idempotent(required=required)],
        )
        async def fastapi_update() -> dict[str, int]:
            return counter.serve()

        return app
    if framework == "starlette":

        @on_starlette.Idempotent(required=required)
        async def starlette_update(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse(counter.serve())

        return Starlette(
            routes=[Route("/orders/1", starlette_update, methods=["PATCH"])]
        )

    @patch("/orders/1", opt=on_litestar.Idempotent(required=required))
    async def litestar_update() -> dict[str, int]:
        return counter.serve()

    return Litestar([litestar_update], openapi_config=None)


def _idempotent_answers(framework: Framework) -> dict[str, Answer]:
    """Patch the order without a key, then twice with the same one."""
    counter = Counter()
    app = _idempotent(framework, counter, required=True)
    # The component covers `POST` alone, so `PATCH` is the route's doing.
    Grelmicro(
        uses=[MemoryProvider(), ErrorResponses(), IdempotentRequests(ttl=60)]
    ).install(app)
    key = {"Idempotency-Key": "k-1"}
    with _client(framework, app) as client:
        return {
            "no_key": _answer(client.patch("/orders/1", json={})),
            "fresh": _answer(client.patch("/orders/1", headers=key, json={})),
            "replay": _answer(client.patch("/orders/1", headers=key, json={})),
        }


def test_route_idempotency_answers_the_same_on_every_framework() -> None:
    """A route's own key is required and replayed, byte for byte on all three."""
    # Act
    answers = {name: _idempotent_answers(name) for name in FRAMEWORKS}

    # Assert
    reference = answers["fastapi"]
    assert reference["no_key"][0] == BAD_REQUEST
    assert reference["fresh"][2] == b'{"calls":1}'
    assert reference["replay"][2] == b'{"calls":1}'
    assert reference["replay"][1]["idempotent-replayed"] == "true"
    for name, answer in answers.items():
        for case, observed in answer.items():
            assert observed == reference[case], f"{name}: {case}"


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_idempotency_never_relaxes_the_component(
    framework: Framework,
) -> None:
    """`required=False` on a route leaves `require_key=True` in force."""
    # Arrange
    counter = Counter()
    app = _idempotent(framework, counter, required=False)
    Grelmicro(
        uses=[
            MemoryProvider(),
            ErrorResponses(),
            IdempotentRequests(ttl=60, methods=("PATCH",), require_key=True),
        ]
    ).install(app)

    # Act
    with _client(framework, app) as client:
        response = client.patch("/orders/1", json={})

    # Assert
    assert response.status_code == BAD_REQUEST
    assert counter.calls == 0


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_idempotency_without_a_key_runs_the_route(
    framework: Framework,
) -> None:
    """A key the route takes but does not require may be left out."""
    # Arrange
    counter = Counter()
    app = _idempotent(framework, counter, required=False)
    Grelmicro(
        uses=[MemoryProvider(), ErrorResponses(), IdempotentRequests(ttl=60)]
    ).install(app)

    # Act
    with _client(framework, app) as client:
        client.patch("/orders/1", json={})
        response = client.patch("/orders/1", json={})

    # Assert
    assert response.json() == {"calls": 2}


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_route_idempotency_on_a_read_is_refused(framework: Framework) -> None:
    """A read changes nothing, so a key declared on it alone is refused."""
    # Arrange
    if framework == "fastapi":
        app: Any = FastAPI(openapi_url=None)

        @app.get("/orders", dependencies=[on_fastapi.Idempotent()])
        async def fastapi_orders() -> None: ...

    elif framework == "starlette":

        @on_starlette.Idempotent()
        async def orders(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({})

        app = Starlette(routes=[Route("/orders", orders)])
    else:

        @get("/orders", opt=on_litestar.Idempotent())
        async def litestar_orders() -> None: ...

        app = Litestar([litestar_orders])

    # Act / Assert
    with pytest.raises(ValueError, match="change nothing"):
        Grelmicro(uses=[MemoryProvider(), IdempotentRequests(ttl=60)]).install(
            app
        )


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_route_idempotency_above_a_read_leaves_it_alone(
    framework: Framework,
) -> None:
    """An `Idempotent()` on a router covers its writes and skips its reads."""
    # Arrange
    reads = Counter()
    if framework == "fastapi":
        router = APIRouter(dependencies=[on_fastapi.Idempotent(required=True)])

        @router.get("/orders")
        async def fastapi_orders() -> dict[str, int]:
            return reads.serve()

        app: Any = FastAPI(openapi_url=None)
        app.include_router(router)
    else:

        @get("/orders")
        async def litestar_orders() -> dict[str, int]:
            return reads.serve()

        app = Litestar(
            [
                Router(
                    "/",
                    route_handlers=[litestar_orders],
                    opt=on_litestar.Idempotent(required=True),
                )
            ],
            openapi_config=None,
        )
    Grelmicro(
        uses=[MemoryProvider(), ErrorResponses(), IdempotentRequests(ttl=60)]
    ).install(app)

    # Act
    with _client(framework, app) as client:
        response = client.get("/orders")

    # Assert
    assert response.status_code == OK


def test_starlette_endpoint_methods_declare_their_key_one_by_one() -> None:
    """On an `HTTPEndpoint`, a decorated `post` takes a key and its `get` does not."""
    # Arrange
    writes = Counter()

    class Orders(HTTPEndpoint):
        async def get(self, request: Request) -> JSONResponse:  # noqa: ARG002
            return JSONResponse({"read": True})

        @on_starlette.Idempotent(required=True)
        async def put(self, request: Request) -> JSONResponse:  # noqa: ARG002
            return JSONResponse(writes.serve())

    app = Starlette(routes=[Route("/orders", Orders)])
    Grelmicro(
        uses=[MemoryProvider(), ErrorResponses(), IdempotentRequests(ttl=60)]
    ).install(app)

    # Act
    with StarletteClient(app) as client:
        read = client.get("/orders")
        refused = client.put("/orders")
        stored = client.put("/orders", headers={"Idempotency-Key": "k"})
        replayed = client.put("/orders", headers={"Idempotency-Key": "k"})

    # Assert
    assert read.status_code == OK
    assert refused.status_code == BAD_REQUEST
    assert stored.json() == replayed.json() == {"calls": 1}


def test_route_requiring_a_key_it_does_not_take_is_refused() -> None:
    """`idempotency_key_required` without `idempotent` reads no key, so it is refused."""
    # Arrange
    declaration = RouteDeclaration(
        "/orders",
        methods=frozenset({"POST"}),
        idempotency_key_required=True,
    )

    # Act / Assert
    with pytest.raises(ValueError, match="Declare both"):
        refuse_impossible(declaration)


# --- Precondition --------------------------------------------------------


def _conditional(framework: Framework) -> Any:  # noqa: ANN401
    """Return an app whose `PUT /carts/1` requires a precondition."""
    if framework == "fastapi":
        app = FastAPI(openapi_url=None)

        @app.put("/carts/1")
        async def fastapi_replace(
            conditional: on_fastapi.ConditionalRequired,  # noqa: ARG001
        ) -> dict[str, bool]:
            return {"saved": True}

        return app
    if framework == "starlette":

        @on_starlette.ConditionalRequired()
        async def starlette_replace(request: Request) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({"saved": True})

        return Starlette(
            routes=[Route("/carts/1", starlette_replace, methods=["PUT"])]
        )

    @put(
        "/carts/1",
        guards=[on_litestar.ConditionalRequired()],
        status_code=200,
    )
    async def litestar_replace() -> dict[str, bool]:
        return {"saved": True}

    return Litestar([litestar_replace], openapi_config=None)


def _conditional_answers(framework: Framework) -> dict[str, Answer]:
    """Write without a precondition, then with one."""
    app = _conditional(framework)
    Grelmicro(uses=[ErrorResponses(), ConditionalRequests()]).install(app)
    with _client(framework, app) as client:
        return {
            "unconditional": _answer(client.put("/carts/1")),
            "conditional": _answer(
                client.put("/carts/1", headers={"If-Match": '"3"'})
            ),
            "create": _answer(
                client.put("/carts/1", headers={"If-None-Match": "*"})
            ),
        }


def test_route_precondition_answers_the_same_on_every_framework() -> None:
    """A write without `If-Match` is answered `428`, byte for byte on all three."""
    # Act
    answers = {name: _conditional_answers(name) for name in FRAMEWORKS}

    # Assert
    reference = answers["fastapi"]
    assert reference["unconditional"][0] == PRECONDITION_REQUIRED
    assert reference["conditional"][0] == OK
    assert reference["create"][0] == OK
    for name, answer in answers.items():
        for case, observed in answer.items():
            assert observed == reference[case], f"{name}: {case}"


def test_starlette_precondition_runs_a_sync_endpoint_in_a_thread() -> None:
    """A sync endpoint behind `@ConditionalRequired()` is still served."""
    # Arrange

    @on_starlette.ConditionalRequired()
    def replace(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({"saved": True})

    app = Starlette(routes=[Route("/carts/1", replace, methods=["PUT"])])
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    with StarletteClient(app) as client:
        response = client.put("/carts/1", headers={"If-Match": '"1"'})

    # Assert
    assert response.json() == {"saved": True}


# --- Anonymous on Starlette ----------------------------------------------


def test_starlette_anonymous_opens_one_method_and_keeps_the_rest() -> None:
    """`@Anonymous()` on `get` serves it without a credential, and `post` still needs one."""
    # Arrange

    class Catalog(HTTPEndpoint):
        @on_starlette.Anonymous()
        async def get(self, request: Request) -> JSONResponse:  # noqa: ARG002
            return JSONResponse({"public": True})

        async def post(self, request: Request) -> JSONResponse:  # noqa: ARG002
            return JSONResponse({"written": True})

    app = Starlette(routes=[Route("/catalog", Catalog)])
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    with StarletteClient(app) as client:
        read = client.get("/catalog")
        write = client.post("/catalog")
        signed = client.post("/catalog", headers=bearer(token()))

    # Assert
    assert read.status_code == OK
    assert write.status_code == UNAUTHORIZED
    assert signed.status_code == OK


def test_starlette_anonymous_marks_only_the_route_it_wraps() -> None:
    """An endpoint served on two routes stays private where it is not wrapped."""

    # Arrange
    async def catalog(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({})

    app = Starlette(
        routes=[
            Route("/public", on_starlette.Anonymous()(catalog)),
            Route("/private", catalog),
        ]
    )
    Grelmicro(
        uses=[ErrorResponses(), AuthenticatedRequests(verifier())]
    ).install(app)

    # Act
    with StarletteClient(app) as client:
        public = client.get("/public")
        private = client.get("/private")

    # Assert
    assert public.status_code == OK
    assert private.status_code == UNAUTHORIZED


def test_starlette_declarations_leave_the_function_unmarked() -> None:
    """A cache or a key declared inline never reaches another route."""

    # Arrange
    def catalog(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({})

    # Act
    cached = on_starlette.CachedResponse(ttl=60)(catalog)
    keyed = on_starlette.Idempotent()(catalog)

    # Assert
    assert vars(catalog) == {}
    assert cached is not catalog
    assert keyed is not catalog
    assert keyed(None).status_code == OK


def test_starlette_anonymous_beside_authenticated_is_refused() -> None:
    """A public endpoint cannot require a caller, so the pair is refused."""
    # Arrange

    @on_starlette.Anonymous()
    @on_starlette.Authenticated()
    async def catalog(request: Request) -> JSONResponse:  # noqa: ARG001
        return JSONResponse({})

    app = Starlette(routes=[Route("/catalog", catalog)])

    # Act / Assert
    with pytest.raises(TypeError):
        Grelmicro(uses=[AuthenticatedRequests(verifier())]).install(app)


# --- OpenAPI -------------------------------------------------------------


def _documented(framework: Literal["fastapi", "litestar"]) -> dict[str, Any]:
    """Return the schema of an app declaring every per-route concern."""
    limiter = _limiter()
    uses = [MemoryProvider(), ErrorResponses(), IdempotentRequests(ttl=60)]
    uses.append(ConditionalRequests())
    if framework == "fastapi":
        app = FastAPI()

        @app.patch(
            "/orders/1",
            dependencies=[on_fastapi.Idempotent(required=True)],
        )
        async def update() -> None: ...

        @app.get(
            "/search",
            dependencies=[on_fastapi.RateLimited(limiter, key=_one_bucket)],
        )
        async def search() -> None: ...

        @app.get("/plain")
        async def plain() -> None: ...

        @app.post("/carts")
        async def create(
            conditional: on_fastapi.ConditionalRequired,
        ) -> None: ...

        Grelmicro(uses=uses).install(app)
        return app.openapi()

    @patch("/orders/1", opt=on_litestar.Idempotent(required=True))
    async def litestar_update() -> None: ...

    @get(
        "/search",
        middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
    )
    async def litestar_search() -> None: ...

    @get("/plain")
    async def litestar_plain() -> None: ...

    @post("/carts", guards=[on_litestar.ConditionalRequired()])
    async def litestar_create() -> None: ...

    app = Litestar(
        [litestar_update, litestar_search, litestar_plain, litestar_create]
    )
    Grelmicro(uses=uses).install(app)
    with LitestarClient(app) as client:
        return client.get("/schema/openapi.json").json()


def _parameter(operation: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Return the header parameter `name` of an operation, if listed."""
    return next(
        (
            parameter
            for parameter in operation.get("parameters", [])
            if parameter.get("name", "").lower() == name.lower()
        ),
        None,
    )


@pytest.mark.parametrize("framework", ["fastapi", "litestar"])
def test_route_declarations_are_described_in_the_schema(
    framework: Literal["fastapi", "litestar"],
) -> None:
    """The key, the `429` and the precondition each show on the route declaring it."""
    # Act
    schema = _documented(framework)

    # Assert
    paths = schema["paths"]
    key = _parameter(paths["/orders/1"]["patch"], "Idempotency-Key")
    assert key is not None
    assert key["required"] is True
    assert "429" in paths["/search"]["get"]["responses"]
    assert "429" not in paths["/plain"]["get"]["responses"]
    assert _parameter(paths["/plain"]["get"], "Idempotency-Key") is None
    precondition = _parameter(paths["/carts"]["post"], "If-Match")
    assert precondition is not None
    assert precondition["required"] is True
    assert "428" in paths["/carts"]["post"]["responses"]


def test_route_declarations_list_what_each_route_declares() -> None:
    """`route_declarations` reads every per-route concern off a Litestar app."""
    # Arrange
    limiter = _limiter()

    @get("/feed", opt=on_litestar.CachedResponse(ttl=timedelta(minutes=2)))
    async def feed() -> None: ...

    @post(
        "/search",
        middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
        opt=on_litestar.Idempotent(),
    )
    async def search() -> None: ...

    @put("/carts", guards=[on_litestar.ConditionalRequired()])
    async def replace() -> None: ...

    app = Litestar([feed, search, replace])

    # Act
    found = {
        declaration.path: declaration
        for declaration in on_litestar.route_declarations(app)
        if declaration.methods != frozenset({"OPTIONS"})
    }

    # Assert
    assert found["/feed"].cache == timedelta(minutes=2)
    assert found["/search"].rate_limited
    assert found["/search"].own_checks
    assert found["/search"].idempotent
    assert not found["/search"].idempotency_key_required
    assert found["/carts"].precondition_required


def test_litestar_rate_limit_leaves_a_call_without_a_bucket_alone() -> None:
    """A key that answers `None` leaves the call unmetered, and states nothing."""
    # Arrange
    limiter = _limiter()

    @get(
        "/search",
        middleware=[on_litestar.RateLimited(limiter, key=lambda scope: None)],  # noqa: ARG005
    )
    async def search() -> dict[str, bool]:
        return {"served": True}

    app = Litestar([search], openapi_config=None)
    Grelmicro(uses=[ErrorResponses()]).install(app)

    # Act
    with LitestarClient(app) as client:
        client.get("/search")
        response = client.get("/search")

    # Assert
    assert response.status_code == OK
    assert "ratelimit" not in response.headers


def test_litestar_rate_limit_lets_a_websocket_through() -> None:
    """Only an HTTP request is metered: a websocket handshake is handed on."""
    # Arrange
    limiter = _limiter()

    @websocket(
        "/live",
        middleware=[on_litestar.RateLimited(limiter, key=_one_bucket)],
    )
    async def live(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_text("hello")
        await socket.close()

    app = Litestar([live], openapi_config=None)

    # Act
    with LitestarClient(app) as client, client.websocket_connect("/live") as ws:
        received = ws.receive_text()

    # Assert
    assert received == "hello"


def test_route_cache_beside_its_own_rate_limit_is_refused_by_name() -> None:
    """A declaration caching and spending a rate limit is refused, own checks aside."""
    # Arrange
    declaration = RouteDeclaration(
        "/feed", methods=frozenset({"GET"}), cache=True, rate_limited=True
    )

    # Act / Assert
    with pytest.raises(ValueError, match="skip the rate limit"):
        refuse_impossible(declaration)


def test_transaction_checks_cover_the_writes_of_a_declared_route() -> None:
    """A reach that reads declarations covers a declared route outside its paths."""
    # Arrange
    declaration = RouteDeclaration(
        "/orders", methods=frozenset({"GET", "PATCH"}), idempotent=True
    )
    reach = Reach(
        label="IdempotentRequests",
        include=("/payments",),
        exclude=(),
        methods=frozenset({"POST"}),
        owns=True,
        declared=True,
    )

    # Act
    covered = covering(declaration, [reach])

    # Assert
    assert set(covered) == {"PATCH"}
