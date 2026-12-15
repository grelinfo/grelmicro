"""A rejection raised at the route of a mounted app answers as it does on the app it is mounted in.

A mounted FastAPI or Starlette app answers an error its route raised with
its own handlers, and with a `500` when it has none, before the error
reaches the app it is mounted in. Once the app starts, every app mounted
under it answers the rejections grelmicro answers on it, on every layout:
mounted directly, two levels down, after `micro.install(app)`, behind a
mount's middleware, through an included router, and in a Starlette app.
A handler the mounted app registered itself still wins.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount

from grelmicro import Grelmicro
from grelmicro.errors import AdmissionError
from grelmicro.http import (
    ConditionalRequests,
    ErrorResponses,
    RateLimitedRequests,
    check_precondition,
)
from grelmicro.integrations.fastapi import RateLimited
from grelmicro.integrations.starlette import error_response
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.errors import RateLimitExceededError
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.security import TrustedProxies

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable


pytestmark = [pytest.mark.timeout(5)]

HTTP_200_OK = 200
HTTP_409_CONFLICT = 409
HTTP_412_PRECONDITION_FAILED = 412
HTTP_418_IM_A_TEAPOT = 418
HTTP_429_TOO_MANY_REQUESTS = 429
CALLER = ("203.0.113.7", 5000)
PROBLEM = "application/problem+json"


def _limiter(name: str, limit: int) -> RateLimiter:
    """Return a limiter over a backend of its own."""
    return RateLimiter.sliding_window(
        name, limit=limit, window=60, backend=MemoryRateLimiterAdapter()
    )


def _mounted() -> FastAPI:
    """Return an app whose `/search` takes one call and whose `/feed` holds a version."""
    app = FastAPI()

    @app.get(
        "/search",
        dependencies=[RateLimited(_limiter("search", 1), key=lambda _: "k")],
    )
    async def search() -> dict[str, int]:
        return {"hits": 1}

    @app.put("/feed")
    async def write() -> dict[str, int]:
        check_precondition(1)
        return {"written": 1}

    return app


def _directly(outer: Starlette, micro: Grelmicro) -> str:
    """Mount the app on `outer` before `micro.install`."""
    outer.mount("/v1", _mounted())
    micro.install(outer)
    return "/v1"


def _after_install(outer: Starlette, micro: Grelmicro) -> str:
    """Mount the app on `outer` after `micro.install`."""
    micro.install(outer)
    outer.mount("/v1", _mounted())
    return "/v1"


def _nested(outer: Starlette, micro: Grelmicro) -> str:
    """Mount the app in an app that `outer` mounts."""
    middle = FastAPI()
    middle.mount("/b", _mounted())
    outer.mount("/a", middle)
    micro.install(outer)
    return "/a/b"


def _behind_middleware(outer: Starlette, micro: Grelmicro) -> str:
    """Mount the app behind middleware the mount wraps it in."""
    outer.router.routes.append(
        Mount("/v1", _mounted(), middleware=[Middleware(GZipMiddleware)])
    )
    micro.install(outer)
    return "/v1"


def _through_router(outer: Starlette, micro: Grelmicro) -> str:
    """Mount the app on a router that a router `outer` includes holds."""
    inner = APIRouter()
    inner.mount("/v1", _mounted())
    router = APIRouter()

    @router.get("/health")
    async def health() -> dict[str, int]:
        return {"ok": 1}

    router.include_router(inner)
    if isinstance(outer, FastAPI):
        outer.include_router(router)
    else:
        outer.mount("", router)
    micro.install(outer)
    return "/v1"


LAYOUTS: dict[str, Callable[[Starlette, Grelmicro], str]] = {
    "directly": _directly,
    "after install": _after_install,
    "two levels down": _nested,
    "behind middleware": _behind_middleware,
    "through a router": _through_router,
}

OUTER: dict[str, Callable[[], Starlette]] = {
    "fastapi": FastAPI,
    "starlette": Starlette,
}


def _components(answering: str) -> list[Any]:
    """Return what answers the rejections: `ErrorResponses`, or the components alone."""
    if answering == "error responses":
        return [ErrorResponses(), ConditionalRequests()]
    return [
        RateLimitedRequests(
            _limiter("api", 100), trusted=TrustedProxies(["10.0.0.0/8"])
        ),
        ConditionalRequests(),
    ]


@pytest.mark.parametrize("answering", ["error responses", "components"])
@pytest.mark.parametrize("outer", list(OUTER))
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_a_mounted_route_refused_by_its_rate_limit_answers_429(
    layout: str, outer: str, answering: str
) -> None:
    """The refusal of a mounted route is the one the app answers with."""
    # Arrange
    app = OUTER[outer]()
    micro = Grelmicro(environment="test", uses=_components(answering))
    under = LAYOUTS[layout](app, micro)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get(f"{under}/search")
        refused = client.get(f"{under}/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS
    assert refused.headers["content-type"] == PROBLEM
    assert '"search";r=0' in refused.headers["ratelimit"]
    assert refused.headers["retry-after"]


@pytest.mark.parametrize("answering", ["error responses", "components"])
@pytest.mark.parametrize("outer", list(OUTER))
@pytest.mark.parametrize("layout", list(LAYOUTS))
def test_a_mounted_route_refusing_a_stale_tag_answers_412(
    layout: str, outer: str, answering: str
) -> None:
    """A precondition a mounted handler checks answers like one at the top."""
    # Arrange
    app = OUTER[outer]()
    micro = Grelmicro(environment="test", uses=_components(answering))
    under = LAYOUTS[layout](app, micro)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        refused = client.put(f"{under}/feed", headers={"If-Match": '"stale"'})

    # Assert
    assert refused.status_code == HTTP_412_PRECONDITION_FAILED
    assert refused.headers["content-type"] == PROBLEM


def test_a_mounted_route_answers_in_the_registered_format() -> None:
    """The format the app registered reaches what a component answers in a mounted app."""
    # Arrange
    app = FastAPI()
    micro = Grelmicro(
        environment="test",
        uses=[
            ErrorResponses.tmf(),
            RateLimitedRequests(
                _limiter("api", 100), trusted=TrustedProxies(["10.0.0.0/8"])
            ),
        ],
    )
    under = _directly(app, micro)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get(f"{under}/search")
        refused = client.get(f"{under}/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS
    assert refused.headers["content-type"] != PROBLEM
    assert refused.json()["code"]


def test_a_mounted_app_keeps_a_handler_of_its_own() -> None:
    """A rejection the mounted app answers itself is not taken from it."""
    # Arrange
    app = FastAPI()
    mounted = _mounted()

    @mounted.exception_handler(RateLimitExceededError)
    async def own(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse({"own": 1}, status_code=HTTP_418_IM_A_TEAPOT)

    app.mount("/v1", mounted)
    Grelmicro(environment="test", uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/v1/search")
        refused = client.get("/v1/search")

    # Assert
    assert refused.status_code == HTTP_418_IM_A_TEAPOT
    assert refused.json() == {"own": 1}


def test_an_app_mounted_inside_itself_starts() -> None:
    """A mount cycle is read once."""
    # Arrange
    app = FastAPI()
    mounted = _mounted()
    mounted.mount("/again", app)
    app.mount("/v1", mounted)
    Grelmicro(environment="test", uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/v1/search")
        refused = client.get("/v1/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS


def test_a_mounted_route_answers_without_the_lifespan() -> None:
    """An app served without startup answers what was mounted when it was installed."""
    # Arrange
    app = FastAPI()
    under = _directly(
        app, Grelmicro(environment="test", uses=[ErrorResponses()])
    )
    client = TestClient(app, client=CALLER, raise_server_exceptions=False)

    # Act
    client.get(f"{under}/search")
    refused = client.get(f"{under}/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS


def test_an_app_mounted_by_the_apps_own_lifespan_answers_429() -> None:
    """A mount the app's own startup adds is answered too."""

    # Arrange
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.mount("/v1", _mounted())
        yield

    app = FastAPI(lifespan=lifespan)
    Grelmicro(environment="test", uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/v1/search")
        refused = client.get("/v1/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS


def test_an_app_under_an_installed_app_answers_in_its_format() -> None:
    """An installed app hands down its own format, not the one above it."""
    # Arrange
    middle = FastAPI()
    middle.mount("/b", _mounted())
    Grelmicro(environment="test", uses=[ErrorResponses.tmf()]).install(middle)
    app = FastAPI()
    app.mount("/a", middle)
    Grelmicro(environment="test", uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/a/b/search")
        refused = client.get("/a/b/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS
    assert refused.headers["content-type"] != PROBLEM


def test_a_mounted_app_keeps_its_handler_for_a_wider_error() -> None:
    """A handler the mounted app registered for a base class still answers."""
    # Arrange
    app = FastAPI()
    mounted = _mounted()

    @mounted.exception_handler(AdmissionError)
    async def own(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse({"own": 1}, status_code=HTTP_418_IM_A_TEAPOT)

    app.mount("/v1", mounted)
    Grelmicro(
        environment="test", uses=[ErrorResponses(), *_components("components")]
    ).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/v1/search")
        refused = client.get("/v1/search")

    # Assert
    assert refused.status_code == HTTP_418_IM_A_TEAPOT


def test_a_mounted_app_takes_the_handler_the_app_registered_itself() -> None:
    """A rejection the app answers with its own handler is answered so below it too."""
    # Arrange
    app = FastAPI()

    @app.exception_handler(RateLimitExceededError)
    async def own(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse({"own": 1}, status_code=HTTP_418_IM_A_TEAPOT)

    under = _directly(
        app, Grelmicro(environment="test", uses=[ErrorResponses()])
    )

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get(f"{under}/search")
        refused = client.get(f"{under}/search")

    # Assert
    assert refused.status_code == HTTP_418_IM_A_TEAPOT


def test_a_mounted_app_that_already_served_answers_429() -> None:
    """An app that answered a request before it was mounted takes the handlers too."""
    # Arrange
    mounted = _mounted()
    with TestClient(mounted) as alone:
        alone.get("/feed")
    app = FastAPI()
    app.mount("/v1", mounted)
    Grelmicro(environment="test", uses=[ErrorResponses()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        client.get("/v1/search")
        refused = client.get("/v1/search")

    # Assert
    assert refused.status_code == HTTP_429_TOO_MANY_REQUESTS


def test_an_error_response_in_a_mounted_app_takes_the_registered_format() -> (
    None
):
    """`error_response` in a mounted handler renders like the app above it."""
    # Arrange
    app = FastAPI()
    mounted = FastAPI()

    @mounted.get("/conflict")
    async def conflict(request: Request) -> Response:
        return error_response(request, status=HTTP_409_CONFLICT)

    app.mount("/v1", mounted)
    Grelmicro(environment="test", uses=[ErrorResponses.tmf()]).install(app)

    # Act
    with TestClient(
        app, client=CALLER, raise_server_exceptions=False
    ) as client:
        answer = client.get("/v1/conflict")

    # Assert
    assert answer.status_code == HTTP_409_CONFLICT
    assert answer.headers["content-type"] != PROBLEM
