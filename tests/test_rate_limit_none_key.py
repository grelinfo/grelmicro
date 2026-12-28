"""A `key=` of your own that returns `None` lets the request through, and says so.

`None` leaves a request unmetered, as the `key=` docs promise. A key that
calls `by_caller` itself returns `None` for a request with no verified
caller, and never falls back to the address. Each limiter logs that once,
so such a setup is never silent.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient as FastAPIClient
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.status import HTTP_200_OK, HTTP_429_TOO_MANY_REQUESTS
from starlette.testclient import TestClient

from grelmicro import Grelmicro
from grelmicro.http import (
    ErrorResponses,
    RateLimitedRequestsMiddleware,
    by_caller,
)
from grelmicro.integrations.fastapi import RateLimited as FastAPIRateLimited
from grelmicro.integrations.starlette import RateLimited as StarletteRateLimited
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from grelmicro.security import TrustedProxies

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.timeout(10)]

CALLER = ("203.0.113.7", 50000)
SAID = "returned None for it, and None leaves a request unmetered"


def _limiter() -> RateLimiter:
    """Return a limiter that lets one request through."""
    return RateLimiter.sliding_window(
        "login", limit=1, window=60, backend=MemoryRateLimiterAdapter()
    )


def _wrapped(scope: Any) -> str | None:  # noqa: ANN401
    """Call `by_caller` from a key of your own."""
    return by_caller(scope)


def _no_key(_scope: Any) -> str | None:  # noqa: ANN401
    """Leave every request unmetered."""
    return None


def _said(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the warnings that say a request went through unmetered."""
    return [r.getMessage() for r in caplog.records if SAID in r.getMessage()]


def _starlette_codes(
    key: Callable[[Any], str | None], trusted: TrustedProxies | None = None
) -> list[int]:
    """Return the status of five calls to a Starlette route metered by `key`."""

    @StarletteRateLimited(_limiter(), key=key, trusted=trusted)
    async def login(request: Request) -> Response:  # noqa: ARG001
        return Response(b"ok")

    app = Starlette(routes=[Route("/login", login, methods=["POST"])])
    Grelmicro(uses=[ErrorResponses()]).install(app)
    with TestClient(app, client=CALLER) as client:
        return [client.post("/login").status_code for _ in range(5)]


def _fastapi_codes(
    key: Callable[[Any], str | None], trusted: TrustedProxies | None = None
) -> list[int]:
    """Return the status of five calls to a FastAPI route metered by `key`."""
    app = FastAPI()
    Grelmicro(uses=[ErrorResponses()]).install(app)

    @app.post(
        "/login",
        dependencies=[FastAPIRateLimited(_limiter(), key=key, trusted=trusted)],
    )
    async def login() -> dict[str, bool]:
        return {"ok": True}

    with FastAPIClient(app, client=CALLER) as client:
        return [client.post("/login").status_code for _ in range(5)]


def _middleware_codes(
    key: Callable[[Any], str | None], trusted: TrustedProxies | None = None
) -> list[int]:
    """Return the status of five calls through the app-wide middleware."""

    async def login(request: Request) -> Response:  # noqa: ARG001
        return Response(b"ok")

    app = Starlette(
        routes=[Route("/login", login, methods=["POST"])],
        middleware=[
            Middleware(
                RateLimitedRequestsMiddleware,
                limiters=[_limiter()],
                key=key,
                trusted=trusted,
            )
        ],
    )
    with TestClient(app, client=CALLER) as client:
        return [client.post("/login").status_code for _ in range(5)]


RUNS = [_starlette_codes, _fastapi_codes, _middleware_codes]
RUN_IDS = ["starlette route", "fastapi route", "middleware"]


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
@pytest.mark.parametrize(
    ("key", "name"),
    [(_wrapped, "_wrapped"), (_no_key, "_no_key")],
    ids=["wraps by_caller", "None"],
)
def test_a_key_that_returns_none_lets_requests_through_and_says_so_once(
    caplog: pytest.LogCaptureFixture,
    run: Callable[..., list[int]],
    key: Callable[[Any], str | None],
    name: str,
) -> None:
    """Five calls pass unmetered, and the limiter says why once."""
    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        codes = run(key)

    assert codes == [HTTP_200_OK] * 5
    [said] = _said(caplog)
    assert f"key={name} returned None" in said
    assert "pass either as key= with trusted=" in said


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_a_key_that_returns_none_behind_trusted_stays_quiet(
    caplog: pytest.LogCaptureFixture, run: Callable[..., list[int]]
) -> None:
    """With `trusted=`, `None` is read as the choice the docs describe."""
    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        codes = run(_no_key, trusted=TrustedProxies(["10.0.0.0/8"]))

    assert codes == [HTTP_200_OK] * 5
    assert _said(caplog) == []


@pytest.mark.parametrize("run", RUNS, ids=RUN_IDS)
def test_a_key_that_returns_a_bucket_meters_and_says_nothing(
    caplog: pytest.LogCaptureFixture, run: Callable[..., list[int]]
) -> None:
    """A bucket from your key is metered as before."""
    with caplog.at_level(logging.WARNING, logger="grelmicro"):
        codes = run(lambda _scope: "tenant-1")

    assert codes[0] == HTTP_200_OK
    assert HTTP_429_TOO_MANY_REQUESTS in codes
    assert _said(caplog) == []
