"""Tests for the HTTP idempotency middleware."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any
from unittest.mock import patch

import pytest
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.security import APIKeyHeader
from fastapi.testclient import TestClient
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    SimpleUser,
)
from starlette.background import BackgroundTask, BackgroundTasks
from starlette.middleware import Middleware
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.base import (
    BaseHTTPMiddleware,
    RequestResponseEndpoint,
)
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Host, Mount, Route, Router
from starlette.status import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_404_NOT_FOUND,
    HTTP_409_CONFLICT,
    HTTP_413_CONTENT_TOO_LARGE,
    HTTP_422_UNPROCESSABLE_CONTENT,
    HTTP_502_BAD_GATEWAY,
)

from grelmicro import Grelmicro
from grelmicro.cache import Cache, TTLCache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.serializers import JsonSerializer
from grelmicro.cache.sqlite import SQLiteCacheAdapter
from grelmicro.errors import (
    OutOfContextError,
    _AmbientMissError,
)
from grelmicro.http import IdempotentRequests, IdempotentRequestsMiddleware
from grelmicro.http._idempotency import _default_storage_key
from grelmicro.idempotency import Idempotency
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyKeyFunctionError,
)
from grelmicro.providers.memory import MemoryProvider
from grelmicro.providers.sqlite import SQLiteProvider
from tests._routing import NEWLINE_MATCHES_ROUTE

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Iterator,
        MutableMapping,
    )

    from starlette.requests import HTTPConnection

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]

pytestmark = [pytest.mark.timeout(10)]

KEY = {"Idempotency-Key": "key-1"}
LARGE_BODY = b"x" * 4096
MAX_KEY_LENGTH = 255
DEFAULT_STORAGE_KEY_LENGTH = 67
POSTGRES_BTREE_INDEX_ITEM_LIMIT = 2704
TWO = 2


class _Forking(BaseHTTPMiddleware):
    """A middleware whose task group runs the rest in a copied context."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Pass the request through untouched."""
        return await call_next(request)


class _HeaderAuthentication(AuthenticationBackend):
    """Authenticate the caller named by a custom API-key header."""

    async def authenticate(
        self, conn: HTTPConnection
    ) -> tuple[AuthCredentials, SimpleUser] | None:
        """Return a standard Starlette identity when the header is present."""
        identity = conn.headers.get("x-api-key")
        if identity is None:
            return None
        return AuthCredentials(["authenticated"]), SimpleUser(identity)


async def _private_identity(request: Request) -> JSONResponse:
    """Answer the authenticated identity or reject an anonymous request."""
    if not request.user.is_authenticated:
        return JSONResponse(
            {"detail": "Unauthorized"}, status_code=HTTP_401_UNAUTHORIZED
        )
    return JSONResponse({"user": request.user.display_name})


def _register_result_routes(app: FastAPI, calls: dict[str, int]) -> None:
    """Register the routes covering ordinary results and failures."""

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        calls["count"] += 1
        return {"call": calls["count"]}

    @app.post("/fail")
    async def fail() -> Response:
        calls["count"] += 1
        return Response(
            content=b'{"detail":"downstream gone"}',
            status_code=502,
            media_type="application/json",
        )

    @app.post("/raise")
    async def raises() -> None:
        calls["count"] += 1
        msg = "boom"
        raise RuntimeError(msg)

    @app.post("/created")
    async def created() -> Response:
        calls["count"] += 1
        return Response(status_code=201, headers={"Location": "/orders/1"})

    @app.post("/text")
    async def text() -> Response:
        calls["count"] += 1
        return Response(content="plain", media_type="text/plain")

    @app.post("/echo")
    async def echo(request: Request) -> Response:
        calls["count"] += 1
        return Response(content=await request.body(), media_type="text/plain")


def _register_storage_routes(app: FastAPI, calls: dict[str, int]) -> None:
    """Register the routes covering the storage rules."""

    @app.post("/cookie")
    async def cookie() -> Response:
        calls["count"] += 1
        response = Response(content=b"{}", media_type="application/json")
        response.set_cookie("session", "abc")
        return response

    @app.post("/opt-out")
    async def opt_out() -> Response:
        calls["count"] += 1
        return Response(
            content=b'{"store":false}', media_type="application/json"
        )

    @app.post("/large")
    async def large() -> Response:
        calls["count"] += 1
        return Response(content=LARGE_BODY, media_type="text/plain")

    @app.post("/background")
    async def background() -> Response:
        calls["count"] += 1
        tasks = BackgroundTasks()
        tasks.add_task(lambda: None)
        return Response(content=b"{}", media_type="application/json")

    @app.post("/encoded")
    async def encoded() -> Response:
        calls["count"] += 1
        return Response(
            content=gzip.compress(b"{}"),
            media_type="application/json",
            headers={"Content-Encoding": "gzip"},
        )

    @app.post("/stream")
    async def stream() -> StreamingResponse:
        calls["count"] += 1

        async def chunks() -> AsyncIterator[bytes]:
            yield b"one "
            yield b"two"

        return StreamingResponse(chunks(), media_type="text/plain")

    @app.post("/no-content")
    async def no_content() -> Response:
        calls["count"] += 1
        return Response(status_code=204)

    @app.get("/read")
    async def read() -> dict[str, int]:
        calls["count"] += 1
        return {"call": calls["count"]}


def _register_idempotency(app: Any, **options: Any) -> None:  # noqa: ANN401
    """Register `IdempotentRequests(**options)` on `app` through `micro.install(app)`."""
    options.setdefault("fingerprint_body", False)
    Grelmicro(
        uses=[Cache(MemoryCacheAdapter()), IdempotentRequests(**options)]
    ).install(app)


def _registered_app() -> FastAPI:
    """Return a FastAPI app with `IdempotentRequests` registered."""
    app = FastAPI()
    _register_idempotency(app)
    return app


def build_app(**options: Any) -> FastAPI:  # noqa: ANN401
    """Build an app whose handlers exercise the middleware's storage rules."""
    options.setdefault("fingerprint_body", False)
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        **options,
    )
    micro.install(app)
    calls = {"count": 0}
    app.state.calls = calls
    _register_result_routes(app, calls)
    _register_storage_routes(app, calls)
    return app


@pytest.fixture
def client_factory() -> Iterator[
    Callable[..., tuple[TestClient, dict[str, int]]]
]:
    """Yield a factory building a started client and its call counter."""
    clients: list[TestClient] = []

    def factory(**options: Any) -> tuple[TestClient, dict[str, int]]:  # noqa: ANN401
        app = build_app(**options)
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client, app.state.calls

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


def test_middleware_repeated_key_replays_stored_response(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A retry with the same key replays the response without re-running."""
    # Arrange
    client, calls = client_factory()
    # Act
    first = client.post("/charge", headers=KEY)
    second = client.post("/charge", headers=KEY)
    # Assert
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert calls == {"count": 1}
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize(
    "credentials",
    [
        pytest.param({"Authorization": "Bearer secret"}, id="authorization"),
        pytest.param({"Cookie": "session=secret"}, id="cookie"),
    ],
)
def test_middleware_unscoped_key_bypasses_private_requests(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
    credentials: dict[str, str],
) -> None:
    """A private response is never stored under the shared default key."""
    # Arrange
    client, calls = client_factory()
    headers = {**KEY, **credentials}
    # Act
    first = client.post("/charge", headers=headers)
    second = client.post("/charge", headers=headers)
    # Assert
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 2}
    assert calls == {"count": 2}
    assert "idempotent-replayed" not in second.headers


def test_middleware_replay_never_skips_route_authentication() -> None:
    """A cached response cannot turn an unauthenticated retry into a success."""
    # Arrange
    app = build_app()

    async def authenticate(request: Request) -> None:
        if request.headers.get("authorization") != "Bearer secret":
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    @app.post("/private", dependencies=[Depends(authenticate)])
    async def private() -> dict[str, str]:
        return {"secret": "sensitive"}

    # Act
    with TestClient(app) as client:
        authorized = client.post(
            "/private",
            headers={**KEY, "Authorization": "Bearer secret"},
        )
        unauthenticated = client.post("/private", headers=KEY)

    # Assert
    assert authorized.status_code == HTTP_200_OK
    assert authorized.json() == {"secret": "sensitive"}
    assert unauthenticated.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in unauthenticated.headers


def test_custom_header_dependency_runs_before_every_response() -> None:
    """An ordinary custom-header dependency cannot be skipped by a replay."""
    # Arrange
    app = _registered_app()

    async def authenticate(
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> None:
        if x_api_key != "expected":
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    @app.post("/custom-private", dependencies=[Depends(authenticate)])
    async def private() -> dict[str, str]:
        return {"private": "value"}

    # Act
    with TestClient(app) as client:
        authorized = client.post(
            "/custom-private", headers={**KEY, "X-API-Key": "expected"}
        )
        unauthenticated = client.post("/custom-private", headers=KEY)

    # Assert
    assert authorized.status_code == HTTP_200_OK
    assert unauthenticated.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in unauthenticated.headers


def test_a_reconfigured_component_still_runs_behind_the_route_checks() -> None:
    """A live reload keeps the middleware at the route, after its dependencies."""
    # Arrange
    app = FastAPI()
    component = IdempotentRequests(fingerprint_body=False)
    Grelmicro(uses=[Cache(MemoryCacheAdapter()), component]).install(app)

    async def authenticate(
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> None:
        if x_api_key is None:
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    @app.post("/whoami", dependencies=[Depends(authenticate)])
    async def whoami(x_api_key: Annotated[str, Header()]) -> dict[str, str]:
        return {"caller": x_api_key}

    asyncio.run(
        component.reconfigure(
            component.config.model_copy(update={"max_wait": 1.0})
        )
    )

    # Act
    with TestClient(app) as client:
        alice = client.post("/whoami", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/whoami", headers={**KEY, "X-API-Key": "bob"})

    # Assert
    assert alice.json() == {"caller": "alice"}
    assert bob.json() == {"caller": "bob"}
    assert "idempotent-replayed" not in bob.headers


def test_included_router_detects_authenticated_mount() -> None:
    """An included router cannot hide authentication inside one of its mounts."""
    # Arrange
    router = APIRouter()
    private = Starlette(
        routes=[Route("/identity", _private_identity, methods=["POST"])],
        middleware=[
            Middleware(
                AuthenticationMiddleware, backend=_HeaderAuthentication()
            )
        ],
    )
    router.mount("/private", private)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post(
            "/api/private/identity",
            headers={**KEY, "X-API-Key": "alice"},
        )
        bob = client.post(
            "/api/private/identity",
            headers={**KEY, "X-API-Key": "bob"},
        )
        anonymous = client.post("/api/private/identity", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_starlette_root_detects_mounted_fastapi_dependencies() -> None:
    """A non-FastAPI root still finds dependencies in a FastAPI mount."""
    # Arrange
    root = Starlette()
    app = FastAPI()
    api_key = APIKeyHeader(name="X-API-Key")

    @app.post("/private", dependencies=[Depends(api_key)])
    async def private() -> dict[str, str]:
        return {"private": "value"}

    root.mount("/api", app)
    _register_idempotency(root)

    # Act
    with TestClient(root) as client:
        authorized = client.post(
            "/api/private", headers={**KEY, "X-API-Key": "expected"}
        )
        unauthenticated = client.post("/api/private", headers=KEY)

    # Assert
    assert authorized.status_code == HTTP_200_OK
    assert unauthenticated.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in unauthenticated.headers


def test_middleware_wrapped_fastapi_mount_detects_dependencies() -> None:
    """Middleware around a mounted FastAPI app cannot hide its dependencies."""
    # Arrange
    root = Starlette()
    app = FastAPI()
    api_key = APIKeyHeader(name="X-API-Key")

    @app.post("/private", dependencies=[Depends(api_key)])
    async def private() -> dict[str, str]:
        return {"private": "value"}

    root.mount("/api", CORSMiddleware(app, allow_origins=["*"]))
    _register_idempotency(root)

    # Act
    with TestClient(root) as client:
        authorized = client.post(
            "/api/private", headers={**KEY, "X-API-Key": "expected"}
        )
        unauthenticated = client.post("/api/private", headers=KEY)

    # Assert
    assert authorized.status_code == HTTP_200_OK
    assert unauthenticated.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in unauthenticated.headers


@pytest.mark.parametrize("placement", ["behind authentication", "registered"])
def test_authenticated_asgi_scope_never_replays_across_callers(
    placement: str,
) -> None:
    """Standard ASGI authentication bypasses an unscoped default key."""

    # Arrange
    async def private(request: Request) -> JSONResponse:
        return JSONResponse({"user": request.user.display_name})

    app = Starlette(routes=[Route("/private", private, methods=["POST"])])

    def add_idempotency() -> None:
        app.add_middleware(
            IdempotentRequestsMiddleware,
            idempotency=Idempotency(
                "asgi-authentication",
                ttl=60,
                cache=TTLCache(
                    backend=MemoryCacheAdapter(), serializer=JsonSerializer()
                ),
            ),
            fingerprint_body=False,
        )

    if placement == "behind authentication":
        add_idempotency()
        app.add_middleware(
            AuthenticationMiddleware, backend=_HeaderAuthentication()
        )
    else:
        app.add_middleware(
            AuthenticationMiddleware, backend=_HeaderAuthentication()
        )
        _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert "idempotent-replayed" not in bob.headers


def test_a_loosely_marked_caller_never_replays_across_callers() -> None:
    """A truthy `is_authenticated` counts, so two callers never share a replay.

    A route refuses such a caller, but idempotency reads it the careful way:
    treating it as anonymous would replay one caller's response to another.
    """

    # Arrange
    async def private(request: Request) -> JSONResponse:
        return JSONResponse({"user": request.scope["user"].name})

    async def loose_authentication(
        scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] == "http":
            name = dict(scope["headers"]).get(b"x-api-key", b"").decode()
            scope["user"] = SimpleNamespace(is_authenticated=1, name=name)
        await app(scope, receive, send)

    app = Starlette(routes=[Route("/private", private, methods=["POST"])])
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency(
            "loose-authentication",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    # Act
    with TestClient(loose_authentication) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert "idempotent-replayed" not in bob.headers


def test_wrapped_application_authentication_runs_before_replay() -> None:
    """Authentication configured inside the wrapper cannot be skipped."""
    # Arrange
    route = Route("/private", _private_identity, methods=["POST"])
    app = Starlette(
        routes=[route],
        middleware=[
            Middleware(
                AuthenticationMiddleware, backend=_HeaderAuthentication()
            )
        ],
    )
    _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        anonymous = client.post("/private", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in anonymous.headers


def test_mounted_authentication_is_path_specific() -> None:
    """A protected mount bypasses replay without disabling a public sibling."""
    # Arrange
    private = Starlette(
        routes=[Route("/value", _private_identity, methods=["POST"])],
        middleware=[
            Middleware(
                AuthenticationMiddleware, backend=_HeaderAuthentication()
            )
        ],
    )
    calls = 0

    async def public(_request: Request) -> JSONResponse:
        nonlocal calls
        calls += 1
        return JSONResponse({"call": calls})

    root = Starlette()
    root.mount("/private", private)
    root.mount(
        "/public",
        Starlette(routes=[Route("/value", public, methods=["POST"])]),
    )
    _register_idempotency(root)

    # Act
    with TestClient(root) as client:
        alice = client.post(
            "/private/value", headers={**KEY, "X-API-Key": "alice"}
        )
        anonymous = client.post("/private/value", headers=KEY)
        public_first = client.post("/public/value", headers=KEY)
        public_replay = client.post("/public/value", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in anonymous.headers
    assert public_first.json() == {"call": 1}
    assert public_replay.json() == {"call": 1}
    assert public_replay.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize("placement", ["route", "router"])
def test_route_or_router_authentication_runs_before_replay(
    placement: str,
) -> None:
    """Native Starlette authentication placements cannot be skipped."""
    # Arrange
    middleware = [
        Middleware(AuthenticationMiddleware, backend=_HeaderAuthentication())
    ]
    route = Route(
        "/private",
        _private_identity,
        methods=["POST"],
        middleware=middleware if placement == "route" else None,
    )
    app = (
        Starlette(routes=[route])
        if placement == "route"
        else Starlette(
            routes=[
                Mount("", app=Router(routes=[route], middleware=middleware))
            ]
        )
    )
    _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})
        anonymous = client.post("/private", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_get_authentication_does_not_disable_public_post_idempotency() -> None:
    """An exact GET authentication boundary does not bleed onto a sibling POST."""
    calls = 0

    async def read(_request: Request) -> JSONResponse:
        return JSONResponse({"read": True})

    async def write(request: Request) -> JSONResponse:
        nonlocal calls
        calls += 1
        return JSONResponse(
            {"user": request.headers["x-api-key"], "calls": calls}
        )

    app = Router(
        routes=[
            Route(
                "/same",
                read,
                methods=["GET"],
                middleware=[
                    Middleware(
                        AuthenticationMiddleware,
                        backend=_HeaderAuthentication(),
                    )
                ],
            ),
            Route("/same", write, methods=["POST"]),
        ]
    )
    wrapped = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency(
            "method-aware-authentication",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    with TestClient(wrapped) as client:
        first = client.post(
            "/same",
            headers={**KEY, "X-API-Key": "alice"},
        )
        replayed = client.post(
            "/same",
            headers={**KEY, "X-API-Key": "mallory"},
        )

    assert first.json() == replayed.json() == {"user": "alice", "calls": 1}
    assert replayed.headers["idempotent-replayed"] == "true"
    assert calls == 1


def test_leaf_router_authentication_runs_before_replay() -> None:
    """A Router used as a Route endpoint cannot hide authentication."""
    # Arrange
    inner = Router(
        routes=[
            Route(
                "/private",
                _private_identity,
                methods=["POST"],
                middleware=[
                    Middleware(
                        AuthenticationMiddleware,
                        backend=_HeaderAuthentication(),
                    )
                ],
            )
        ]
    )
    middle = Router(routes=[Route("/private", inner)])
    app = Starlette(routes=[Route("/private", middle)])
    _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})
        anonymous = client.post("/private", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_leaf_fastapi_dependency_runs_before_replay() -> None:
    """A FastAPI router used as a Route endpoint cannot hide a dependency."""
    # Arrange
    inner = FastAPI()

    async def authenticate(
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> str:
        if x_api_key is None:
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)
        return x_api_key

    @inner.post("/private", dependencies=[Depends(authenticate)])
    async def private(request: Request) -> dict[str, str]:
        return {"user": request.headers["x-api-key"]}

    middle = Router(routes=[Route("/private", inner)])
    app = Starlette(routes=[Route("/private", middle)])
    _register_idempotency(app)

    # Act
    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})
        anonymous = client.post("/private", headers=KEY)

    # Assert
    assert alice.json() == {"user": "alice"}
    assert bob.json() == {"user": "bob"}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_public_leaf_router_remains_replayable() -> None:
    """A leaf router without a gate still uses default idempotency."""
    # Arrange
    calls = 0

    async def public(_request: Request) -> JSONResponse:
        nonlocal calls
        calls += 1
        return JSONResponse({"call": calls})

    inner = FastAPI()
    inner.add_api_route("/charge", public, methods=["POST"])
    app = Router(
        routes=[
            Route("/charge", inner),
            Route("/other", public, methods=["POST"]),
        ]
    )
    wrapped = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency(
            "public-leaf-router",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    # Act
    with TestClient(wrapped) as client:
        first = client.post("/charge", headers=KEY)
        replayed = client.post("/charge", headers=KEY)

    # Assert
    assert first.json() == replayed.json() == {"call": 1}
    assert replayed.headers["idempotent-replayed"] == "true"
    assert calls == 1


def test_self_mount_does_not_break_default_idempotency_discovery() -> None:
    """A cyclic mount stops discovery without disabling ordinary replay."""
    # Arrange
    calls = 0
    app = FastAPI()

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    app.mount("/v1", app)
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency(
            "cyclic-mount",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers=KEY)
        replayed = client.post("/charge", headers=KEY)

    # Assert
    assert first.json() == replayed.json() == {"call": 1}
    assert replayed.headers["idempotent-replayed"] == "true"


def test_idempotency_refreshes_gates_after_the_first_request() -> None:
    """A route added to the same router cannot inherit an empty gate cache."""
    app = FastAPI()

    @app.post("/public")
    async def public() -> dict[str, bool]:
        return {"public": True}

    _register_idempotency(app)
    calls = 0

    async def authenticate(request: Request) -> None:
        if request.headers.get("x-api-key") is None:
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    async def private(request: Request) -> dict[str, str | int]:
        nonlocal calls
        calls += 1
        return {
            "user": request.headers["x-api-key"],
            "calls": calls,
        }

    with TestClient(app) as client:
        assert client.post("/public", headers=KEY).status_code == HTTP_200_OK
        app.add_api_route(
            "/private",
            private,
            methods=["POST"],
            dependencies=[Depends(authenticate)],
        )
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})
        anonymous = client.post("/private", headers=KEY)

    assert alice.json() == {"user": "alice", "calls": 1}
    assert bob.json() == {"user": "bob", "calls": 2}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_idempotency_revalidates_same_length_route_replacement() -> None:
    """Replacing one public route with an authenticated one drops stale gates."""
    public_calls = 0
    private_calls = 0

    async def public(request: Request) -> JSONResponse:
        nonlocal public_calls
        public_calls += 1
        return JSONResponse(
            {"user": request.headers["x-api-key"], "calls": public_calls}
        )

    async def private(request: Request) -> JSONResponse:
        nonlocal private_calls
        private_calls += 1
        return JSONResponse(
            {"user": request.user.display_name, "calls": private_calls}
        )

    app = Starlette(routes=[Route("/same", public, methods=["POST"])])
    _register_idempotency(app)

    with TestClient(app) as client:
        alice = client.post(
            "/same",
            headers={**KEY, "X-API-Key": "alice"},
        )
        replayed = client.post(
            "/same",
            headers={**KEY, "X-API-Key": "mallory"},
        )
        app.routes[0] = Route(
            "/same",
            private,
            methods=["POST"],
            middleware=[
                Middleware(
                    AuthenticationMiddleware,
                    backend=_HeaderAuthentication(),
                )
            ],
        )
        mallory = client.post(
            "/same",
            headers={**KEY, "X-API-Key": "mallory"},
        )

    assert alice.json() == replayed.json() == {"user": "alice", "calls": 1}
    assert replayed.headers["idempotent-replayed"] == "true"
    assert mallory.json() == {"user": "mallory", "calls": 1}
    assert "idempotent-replayed" not in mallory.headers
    assert public_calls == private_calls == 1


def test_idempotency_reads_routes_added_during_lifespan() -> None:
    """A startup-added dependency is gated before the route first runs."""
    calls = 0

    async def authenticate(request: Request) -> None:
        if request.headers.get("x-api-key") is None:
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    async def private(request: Request) -> dict[str, str | int]:
        nonlocal calls
        calls += 1
        return {
            "user": request.headers["x-api-key"],
            "calls": calls,
        }

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        app.add_api_route(
            "/private",
            private,
            methods=["POST"],
            dependencies=[Depends(authenticate)],
        )
        yield

    app = FastAPI(lifespan=lifespan)
    _register_idempotency(app)

    with TestClient(app) as client:
        alice = client.post("/private", headers={**KEY, "X-API-Key": "alice"})
        bob = client.post("/private", headers={**KEY, "X-API-Key": "bob"})
        anonymous = client.post("/private", headers=KEY)

    assert alice.json() == {"user": "alice", "calls": 1}
    assert bob.json() == {"user": "bob", "calls": 2}
    assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in bob.headers
    assert "idempotent-replayed" not in anonymous.headers


def test_middleware_replay_never_skips_api_key_security() -> None:
    """A custom credential header cannot put a gated route in a shared entry."""
    # Arrange
    app = _registered_app()
    api_key = APIKeyHeader(name="X-API-Key")
    calls = 0

    @app.post("/api-private", dependencies=[Depends(api_key)])
    async def private() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    # Act
    with TestClient(app) as client:
        authorized = client.post(
            "/api-private", headers={**KEY, "X-API-Key": "secret"}
        )
        unauthenticated = client.post("/api-private", headers=KEY)

    # Assert
    assert authorized.json() == {"call": 1}
    assert "idempotent-replayed" not in authorized.headers
    assert unauthenticated.status_code == HTTP_401_UNAUTHORIZED
    assert "idempotent-replayed" not in unauthenticated.headers


def test_parent_security_does_not_disable_public_mounted_idempotency() -> None:
    """A parent's dependency is not enforced inside a mounted application."""
    # Arrange
    api_key = APIKeyHeader(name="X-API-Key")
    root = FastAPI(dependencies=[Depends(api_key)])
    root.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency(
            "mounted",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )
    sub = FastAPI()
    calls = 0

    @sub.post("/charge")
    async def charge() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"call": calls}

    root.mount("/sub", sub)

    # Act
    with TestClient(root) as client:
        first = client.post("/sub/charge", headers=KEY)
        replayed = client.post("/sub/charge", headers=KEY)

    # Assert
    assert first.json() == {"call": 1}
    assert replayed.json() == {"call": 1}
    assert replayed.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize("child_policy", ["public", "private"])
def test_mounted_router_idempotency_does_not_merge_parent_local_coordinates(
    child_policy: str,
) -> None:
    """A mounted `/x` reads its own gates, not the parent's unrelated `/x`."""
    private_child = child_policy == "private"
    parent = FastAPI()

    async def parent_gate() -> None:
        return None

    @parent.post(
        "/x",
        dependencies=None if private_child else [Depends(parent_gate)],
    )
    async def parent_x() -> dict[str, bool]:
        return {"parent": True}

    calls = 0

    async def authenticate(request: Request) -> None:
        if request.headers.get("x-api-key") is None:
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    child_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @child_app.post(
        "/x",
        dependencies=[Depends(authenticate)] if private_child else None,
    )
    async def child_x() -> dict[str, int]:
        nonlocal calls
        calls += 1
        return {"calls": calls}

    parent.mount("/sub", child_app)
    _register_idempotency(parent)

    with TestClient(parent) as client:
        headers = {
            **KEY,
            **({"X-API-Key": "alice"} if private_child else {}),
        }
        first = client.post("/sub/x", headers=headers)
        second = client.post("/sub/x", headers=headers)
        anonymous = (
            client.post("/sub/x", headers=KEY) if private_child else None
        )

    if private_child:
        assert first.json() == {"calls": 1}
        assert second.json() == {"calls": 2}
        assert "idempotent-replayed" not in second.headers
        assert anonymous is not None
        assert anonymous.status_code == HTTP_401_UNAUTHORIZED
    else:
        assert first.json() == second.json() == {"calls": 1}
        assert second.headers["idempotent-replayed"] == "true"


@pytest.mark.parametrize("credential", ["Authorization", "Cookie"])
def test_private_header_does_not_bypass_required_key(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
    credential: str,
) -> None:
    """Credentialed requests still obey the required-key contract."""
    # Arrange
    client, calls = client_factory(require_key=True)
    # Act
    response = client.post("/charge", headers={credential: "ignored"})
    # Assert
    assert response.status_code == HTTP_400_BAD_REQUEST
    assert calls == {"count": 0}


def test_middleware_request_without_key_passes_through(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A request with no key runs every time and stores nothing."""
    # Arrange
    client, _calls = client_factory()
    # Act
    client.post("/charge")
    second = client.post("/charge")
    # Assert
    assert second.json() == {"call": 2}


def test_middleware_unlisted_method_passes_through(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A GET carrying a key is untouched, because only POST is listed."""
    # Arrange
    client, _calls = client_factory()
    # Act
    client.get("/read", headers=KEY)
    second = client.get("/read", headers=KEY)
    # Assert
    assert second.json() == {"call": 2}


@pytest.mark.parametrize(
    ("options", "headers"),
    [
        pytest.param({}, {}, id="no key"),
        pytest.param(
            {}, {**KEY, "Authorization": "Bearer secret"}, id="private"
        ),
        pytest.param({"exclude": ("/echo",)}, KEY, id="excluded"),
    ],
)
def test_middleware_passed_through_request_keeps_its_body(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
    options: dict[str, Any],
    headers: dict[str, str],
) -> None:
    """A request the middleware leaves alone reaches the handler whole."""
    # Arrange
    client, _calls = client_factory(**options)
    # Act
    response = client.post("/echo", headers=headers, content=b"payload")
    # Assert
    assert response.content == b"payload"
    assert "idempotent-replayed" not in response.headers


def test_middleware_different_key_executes_again(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A different key is a different operation."""
    # Arrange
    client, _calls = client_factory()
    # Act
    client.post("/charge", headers=KEY)
    second = client.post("/charge", headers={"Idempotency-Key": "key-2"})
    # Assert
    assert second.json() == {"call": 2}


def test_middleware_same_key_on_another_route_executes_again(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """The stored key is scoped per route, so routes never cross-replay."""
    # Arrange
    client, _calls = client_factory()
    # Act
    client.post("/charge", headers=KEY)
    other = client.post("/created", headers=KEY)
    # Assert
    assert other.status_code == HTTP_201_CREATED


def test_default_storage_key_does_not_read_legacy_entries() -> None:
    """An upgraded process never replays an entry from the unsafe key format."""
    # Arrange
    middleware = IdempotentRequestsMiddleware(
        FastAPI(),
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
    )
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/private",
        "query_string": b"",
    }
    legacy_keys = {
        "POST\x1f/private\x1fkey-1",
        "v2\x1fPOST\x1f/private\x1fkey-1",
        "v3:c76e3d88ba132d35646eeed3c855df0be7d25bc0cc8b4787c94cb587ae1c5e22",
    }

    # Act
    storage_key = middleware._storage_key(scope, "key-1")

    # Assert
    assert storage_key == (
        "v4:6c3217ce821a7bec6c518c2598e9b83fbf01b8d3680bef3fb9758d23f0c4c6d2"
    )
    assert storage_key.startswith("v4:")
    assert storage_key not in legacy_keys
    assert storage_key.isascii()
    assert len(storage_key) == DEFAULT_STORAGE_KEY_LENGTH
    without_query = {k: v for k, v in scope.items() if k != "query_string"}
    assert middleware._storage_key(without_query, "key-1") == (
        "v4:7e9abf0609ad3c649d4c988f3c4c88a6615bb5c589f548450ea6623fbd77288c"
    )


def test_default_key_isolates_host_routed_tenants() -> None:
    """The same path and client key cannot replay across Host routes."""
    calls = {"alice": 0, "bob": 0}

    def tenant(name: str) -> Router:
        async def charge(_request: Request) -> JSONResponse:
            calls[name] += 1
            return JSONResponse({"tenant": name, "call": calls[name]})

        return Router(routes=[Route("/charge", charge, methods=["POST"])])

    routed = Router(
        routes=[
            Host("alice.example", app=tenant("alice")),
            Host("bob.example", app=tenant("bob")),
        ]
    )
    wrapped = IdempotentRequestsMiddleware(
        routed,
        idempotency=Idempotency(
            "host-tenants",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    with TestClient(wrapped) as client:
        alice = client.post("/charge", headers={**KEY, "Host": "alice.example"})
        bob = client.post("/charge", headers={**KEY, "Host": "bob.example"})
        alice_replay = client.post(
            "/charge", headers={**KEY, "Host": "ALICE.EXAMPLE:80"}
        )

    assert (
        alice.json()
        == alice_replay.json()
        == {
            "tenant": "alice",
            "call": 1,
        }
    )
    assert bob.json() == {"tenant": "bob", "call": 1}
    assert "idempotent-replayed" not in bob.headers
    assert alice_replay.headers["idempotent-replayed"] == "true"


def test_default_key_isolates_schemes_on_one_authority() -> None:
    """HTTP and HTTPS never share an idempotency operation."""
    calls = 0

    async def charge(request: Request) -> JSONResponse:
        nonlocal calls
        calls += 1
        return JSONResponse({"scheme": request.scope["scheme"], "call": calls})

    wrapped = IdempotentRequestsMiddleware(
        Router(routes=[Route("/charge", charge, methods=["POST"])]),
        idempotency=Idempotency(
            "schemes",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    with TestClient(wrapped) as client:
        plain = client.post("http://same.example/charge", headers=KEY)
        secure = client.post("https://same.example/charge", headers=KEY)
        replay = client.post("http://same.example/charge", headers=KEY)

    assert plain.json() == replay.json() == {"scheme": "http", "call": 1}
    assert secure.json() == {"scheme": "https", "call": 2}
    assert "idempotent-replayed" not in secure.headers
    assert replay.headers["idempotent-replayed"] == "true"


def test_default_key_isolates_mount_root_paths() -> None:
    """One mounted app does not replay the same route across mount points."""
    calls = 0

    async def charge(_request: Request) -> JSONResponse:
        nonlocal calls
        calls += 1
        return JSONResponse({"call": calls})

    mounted = IdempotentRequestsMiddleware(
        Router(routes=[Route("/charge", charge, methods=["POST"])]),
        idempotency=Idempotency(
            "mounts",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )
    root = Router(
        routes=[Mount("/one", app=mounted), Mount("/two", app=mounted)]
    )

    with TestClient(root) as client:
        one = client.post("/one/charge", headers=KEY)
        two = client.post("/two/charge", headers=KEY)
        one_replay = client.post("/one/charge", headers=KEY)
        two_replay = client.post("/two/charge", headers=KEY)

    assert one.json() == one_replay.json() == {"call": 1}
    assert two.json() == two_replay.json() == {"call": 2}
    assert one_replay.headers["idempotent-replayed"] == "true"
    assert two_replay.headers["idempotent-replayed"] == "true"


def test_default_key_canonicalizes_authority_and_route_path() -> None:
    """Equivalent Host/server and rooted path spellings make the same key."""
    host_scope: Scope = {
        "type": "http",
        "scheme": "HTTP",
        "root_path": "/api",
        "method": "POST",
        "path": "/api/charge",
        "query_string": b"",
        "headers": [(b"host", b"EXAMPLE.COM:080")],
    }
    server_scope: Scope = {
        **host_scope,
        "scheme": b"http",
        "root_path": b"/api",
        "method": b"POST",
        "path": b"/charge",
        "headers": [],
        "server": (b"example.com", b"80"),
    }

    assert _default_storage_key(host_scope, "key-1") == _default_storage_key(
        server_scope, "key-1"
    )


def test_default_key_serialization_has_no_delimiter_collisions() -> None:
    """Control characters cannot move data between structured fields."""
    base: Scope = {
        "type": "http",
        "scheme": "http",
        "root_path": "",
        "method": "POST",
        "headers": [(b"host", b"example.test")],
    }
    path_then_query = _default_storage_key(
        {**base, "path": "/a\x1fb", "query_string": b"c"}, "same"
    )
    path_before_query = _default_storage_key(
        {**base, "path": "/a", "query_string": b"b\x1fc"}, "same"
    )
    query_then_key = _default_storage_key(
        {**base, "path": "/a", "query_string": b"b"}, "c\x1fd"
    )
    query_before_key = _default_storage_key(
        {**base, "path": "/a", "query_string": b"b\x1fc"}, "d"
    )
    unicode_bytes = _default_storage_key(
        {
            **base,
            "path": "/coffee-\u00e9/\u2603",
            "query_string": b"\xff\x1f",
        },
        "key-1",
    )
    lone_surrogate = _default_storage_key(
        {**base, "path": "/a\ud800", "query_string": b""}, "key-1"
    )

    assert path_then_query != path_before_query
    assert query_then_key != query_before_key
    assert unicode_bytes.isascii()
    assert lone_surrogate.isascii()
    assert "\x00" not in unicode_bytes
    assert "\x1f" not in unicode_bytes


def test_default_key_has_fixed_postgres_compatible_size() -> None:
    """Large request fields still produce one bounded backend storage key."""
    authority = (
        "".join(chr(33 + (index * 37) % 90) for index in range(4096))
        .replace(":", "x")
        .replace("[", "y")
    )
    path = "/" + "".join(
        chr(0x80 + (index * 71) % 0x700) for index in range(4096)
    )
    query = bytes((index * 73) % 256 for index in range(4096))
    client_key = "".join(chr(0x20 + (index * 43) % 95) for index in range(4096))
    base: Scope = {
        "type": "http",
        "scheme": "https",
        "root_path": "/gateway",
        "method": "POST",
        "path": "/charge",
        "query_string": b"",
        "headers": [(b"host", b"example.test")],
    }

    keys = (
        _default_storage_key(
            {**base, "headers": [(b"host", authority.encode("ascii"))]},
            "key-1",
        ),
        _default_storage_key({**base, "path": path}, "key-1"),
        _default_storage_key({**base, "query_string": query}, "key-1"),
        _default_storage_key(base, client_key),
        _default_storage_key(
            {
                **base,
                "headers": [(b"host", authority.encode("ascii"))],
                "path": path,
                "query_string": query,
            },
            client_key,
        ),
    )

    assert all(key.startswith("v4:") and key.isascii() for key in keys)
    assert {len(key) for key in keys} == {DEFAULT_STORAGE_KEY_LENGTH}
    assert len(set(keys)) == len(keys)
    assert len(keys[-1].encode()) < POSTGRES_BTREE_INDEX_ITEM_LIMIT


async def test_delimiter_injection_cannot_replay_another_request() -> None:
    """A decoded path separator cannot absorb the raw query field."""
    calls = 0

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        body = json.dumps(
            {
                "call": calls,
                "path": scope["path"],
                "query": scope["query_string"].decode("latin-1"),
            }
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": HTTP_200_OK,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    wrapped = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency(
            "delimiter-injection",
            ttl=60,
            cache=TTLCache(
                backend=MemoryCacheAdapter(), serializer=JsonSerializer()
            ),
        ),
        fingerprint_body=False,
    )

    async def request(path: str, query: bytes) -> list[Message]:
        sent: list[Message] = []

        async def receive() -> Message:
            return {
                "type": "http.request",
                "body": b"",
                "more_body": False,
            }

        async def send(message: Message) -> None:
            sent.append(message)

        await wrapped(
            {
                "type": "http",
                "scheme": "http",
                "server": ("example.test", 80),
                "root_path": "",
                "method": "POST",
                "path": path,
                "query_string": query,
                "headers": [(b"idempotency-key", b"same")],
            },
            receive,
            send,
        )
        return sent

    first = await request("/a\x1fb", b"c")
    second = await request("/a", b"b\x1fc")

    first_body = json.loads(first[-1]["body"])
    second_body = json.loads(second[-1]["body"])
    assert first_body == {"call": 1, "path": "/a\x1fb", "query": "c"}
    assert second_body == {"call": 2, "path": "/a", "query": "b\x1fc"}
    assert all(
        (b"idempotent-replayed", b"true") not in message.get("headers", ())
        for message in second
    )


def test_default_key_represents_query_presence_and_exclusion_policy() -> None:
    """Missing, empty, included, and deliberately excluded queries differ."""
    base: Scope = {
        "type": "http",
        "scheme": "http",
        "root_path": "",
        "method": "POST",
        "path": "/charge",
        "headers": [],
        "server": ("example.test", 80),
    }
    missing = _default_storage_key(base, "key-1")
    empty = _default_storage_key(
        {**base, "query_string": b""},
        "key-1",
    )
    excluded_empty = _default_storage_key(
        {**base, "query_string": b""},
        "key-1",
        include_query=False,
    )
    excluded_value = _default_storage_key(
        {**base, "query_string": b"x=\x1f"},
        "key-1",
        include_query=False,
    )
    present_none = _default_storage_key(
        {**base, "query_string": None},
        "key-1",
    )

    assert missing != empty
    assert present_none not in {missing, empty}
    assert excluded_empty == excluded_value
    assert excluded_empty not in {missing, empty, present_none}


def test_idempotency_middleware_key_function_output_is_stored_unchanged() -> (
    None
):
    """Structured encoding applies only to the built-in key."""
    custom = "tenant\x1froute\x1fkey-1"
    middleware = IdempotentRequestsMiddleware(
        FastAPI(),
        idempotency=Idempotency("custom"),
        key=lambda _scope, _key: custom,
        fingerprint_body=False,
    )
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/charge",
        "query_string": b"",
        "headers": [],
    }

    assert middleware._storage_key(scope, "key-1") == custom


def test_middleware_query_string_is_part_of_the_key(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A different query string is a different operation."""
    # Arrange
    client, _calls = client_factory()
    # Act
    client.post("/charge?dry_run=1", headers=KEY)
    second = client.post("/charge", headers=KEY)
    # Assert
    assert second.json() == {"call": 2}


def test_idempotency_middleware_key_function_isolates_two_callers(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """One caller never replays another caller's stored response."""
    # Arrange
    client, _calls = client_factory(
        key=lambda scope, key: (
            dict(scope["headers"]).get(b"x-tenant", b"").decode()
            + "|"
            + scope["path"]
            + "|"
            + key
        )
    )
    # Act
    first = client.post("/charge", headers={**KEY, "X-Tenant": "a"})
    second = client.post("/charge", headers={**KEY, "X-Tenant": "b"})
    # Assert
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 2}


def test_middleware_error_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A returned 5xx is stored, so a retry cannot re-run the side effect."""
    # Arrange
    client, calls = client_factory()
    # Act
    first = client.post("/fail", headers=KEY)
    second = client.post("/fail", headers=KEY)
    # Assert
    assert first.status_code == HTTP_502_BAD_GATEWAY
    assert second.status_code == HTTP_502_BAD_GATEWAY
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_raised_exception_stores_nothing(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A handler that raises leaves the key free for a fresh retry."""
    # Arrange
    client, calls = client_factory()
    # Act
    with pytest.raises(RuntimeError):
        client.post("/raise", headers=KEY)
    with pytest.raises(RuntimeError):
        client.post("/raise", headers=KEY)
    # Assert
    assert calls == {"count": 2}


def test_middleware_empty_body_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A 201 with no body replays, which JSON-only storage would miss."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/created", headers=KEY)
    second = client.post("/created", headers=KEY)
    # Assert
    assert second.status_code == HTTP_201_CREATED
    assert second.headers["location"] == "/orders/1"
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_non_json_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """Bodies are opaque bytes, so a text response replays like any other."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/text", headers=KEY)
    second = client.post("/text", headers=KEY)
    # Assert
    assert second.text == "plain"
    assert calls == {"count": 1}


def test_middleware_set_cookie_response_is_not_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """Replaying a cookie would leak a session, so the response is skipped."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/cookie", headers=KEY)
    second = client.post("/cookie", headers=KEY)
    # Assert
    assert calls == {"count": 2}
    assert "idempotent-replayed" not in second.headers


def test_middleware_skip_predicate_blocks_storage(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """`skip` sees the finished response and can refuse to store it."""
    # Arrange
    client, calls = client_factory(
        skip=lambda response: b'"store":false' in response["body"]
    )
    # Act
    client.post("/opt-out", headers=KEY)
    client.post("/opt-out", headers=KEY)
    # Assert
    assert calls == {"count": 2}


def test_middleware_skip_predicate_allows_other_responses(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A response the predicate passes still replays."""
    # Arrange
    client, calls = client_factory(
        skip=lambda response: response["status"] != HTTP_200_OK
    )
    # Act
    client.post("/charge", headers=KEY)
    second = client.post("/charge", headers=KEY)
    # Assert
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_skip_predicate_reads_the_response_headers(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """`skip` sees the headers the response carries."""
    # Arrange
    client, calls = client_factory(
        skip=lambda response: response["headers"]["content-type"].startswith(
            "text/plain"
        )
    )
    # Act
    client.post("/text", headers=KEY)
    client.post("/text", headers=KEY)
    # Assert
    assert calls == {"count": 2}


def test_middleware_oversized_response_is_not_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A body over max_body_size streams through unstored."""
    # Arrange
    client, calls = client_factory(max_body_size=1024)
    # Act
    first = client.post("/large", headers=KEY)
    client.post("/large", headers=KEY)
    # Assert
    assert first.content == LARGE_BODY
    assert calls == {"count": 2}


def test_middleware_response_at_the_size_limit_is_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A body of exactly max_body_size still replays."""
    # Arrange
    client, calls = client_factory(max_body_size=len(LARGE_BODY))
    # Act
    client.post("/large", headers=KEY)
    second = client.post("/large", headers=KEY)
    # Assert
    assert second.content == LARGE_BODY
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_chunked_response_over_the_size_limit_is_not_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """The limit counts every chunk, not only the largest one."""
    # Arrange
    client, calls = client_factory(max_body_size=len("one "))
    # Act
    first = client.post("/stream", headers=KEY)
    client.post("/stream", headers=KEY)
    # Assert
    assert first.text == "one two"
    assert calls == {"count": 2}


def test_middleware_background_task_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A response with a background task still stores and replays."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/background", headers=KEY)
    second = client.post("/background", headers=KEY)
    # Assert
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_missing_key_rejected_when_required(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """`require_key` turns a missing header into a 400."""
    # Arrange
    client, calls = client_factory(require_key=True)
    # Act
    response = client.post("/charge")
    # Assert
    assert response.status_code == HTTP_400_BAD_REQUEST
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["type"].endswith("#idempotency-key-invalid")
    assert "Idempotency-Key" in body["detail"]
    assert body["instance"] == "/charge"
    assert calls == {"count": 0}


def test_middleware_oversized_key_rejected(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """An unbounded key would grow the store, so it is rejected."""
    # Arrange
    client, calls = client_factory()
    # Act
    response = client.post("/charge", headers={"Idempotency-Key": "x" * 256})
    # Assert
    assert response.status_code == HTTP_400_BAD_REQUEST
    assert calls == {"count": 0}


def test_middleware_key_at_the_length_limit_is_accepted(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A key of exactly the maximum length is still a key."""
    # Arrange
    client, calls = client_factory()
    key = {"Idempotency-Key": "x" * MAX_KEY_LENGTH}
    # Act
    client.post("/charge", headers=key)
    second = client.post("/charge", headers=key)
    # Assert
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_reused_key_with_new_body_conflicts(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """`fingerprint_body` answers 422 when the payload changed."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True)
    # Act
    first = client.post("/charge", headers=KEY, content=b'{"a":1}')
    second = client.post("/charge", headers=KEY, content=b'{"a":2}')
    # Assert
    assert first.status_code == HTTP_200_OK
    assert second.status_code == HTTP_422_UNPROCESSABLE_CONTENT
    assert second.headers["content-type"] == "application/problem+json"
    assert second.json()["type"].endswith("#idempotency-key-reused")
    assert calls == {"count": 1}


def test_middleware_reused_key_with_same_body_replays(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """The buffered body reaches the handler and the same payload replays."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True)
    # Act
    client.post("/charge", headers=KEY, content=b'{"a":1}')
    second = client.post("/charge", headers=KEY, content=b'{"a":1}')
    # Assert
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_empty_body_is_fingerprinted(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """An empty body replays to an empty body and conflicts with any other."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True)
    # Act
    first = client.post("/charge", headers=KEY, content=b"")
    same = client.post("/charge", headers=KEY, content=b"")
    changed = client.post("/charge", headers=KEY, content=b'{"a":1}')
    # Assert
    assert first.status_code == HTTP_200_OK
    assert same.headers["idempotent-replayed"] == "true"
    assert changed.status_code == HTTP_422_UNPROCESSABLE_CONTENT
    assert calls == {"count": 1}


def test_middleware_oversized_body_rejected_when_fingerprinting(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A body too large to hash is a 413 rather than an unbounded buffer."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True, max_body_size=16)
    # Act
    response = client.post("/charge", headers=KEY, content=b"x" * 64)
    # Assert
    assert response.status_code == HTTP_413_CONTENT_TOO_LARGE
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"].endswith("#request-body-too-large")
    assert calls == {"count": 0}


def test_middleware_body_at_the_size_limit_is_fingerprinted(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A body of exactly max_body_size is hashed, not refused."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True, max_body_size=16)
    # Act
    response = client.post("/charge", headers=KEY, content=b"x" * 16)
    # Assert
    assert response.status_code == HTTP_200_OK
    assert calls == {"count": 1}


def test_middleware_bodyless_status_replays_without_content_length(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A 204 replay carries no Content-Length, which its status forbids."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/no-content", headers=KEY)
    second = client.post("/no-content", headers=KEY)
    # Assert
    assert second.status_code == HTTP_204_NO_CONTENT
    assert "content-length" not in second.headers
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_content_encoding_response_is_not_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """Encoded bytes must not reach a client that never negotiated them."""
    # Arrange
    client, calls = client_factory()
    # Act
    client.post("/encoded", headers=KEY)
    client.post("/encoded", headers=KEY)
    # Assert
    assert calls == {"count": 2}


def test_middleware_streaming_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A chunked response is stored whole once its last chunk arrives."""
    # Arrange
    client, calls = client_factory()
    # Act
    first = client.post("/stream", headers=KEY)
    second = client.post("/stream", headers=KEY)
    # Assert
    assert first.text == "one two"
    assert second.text == "one two"
    assert calls == {"count": 1}


def test_middleware_fingerprinted_streaming_response_is_replayed(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A chunked response to a fingerprinted body is stored whole and replayed."""
    # Arrange
    client, calls = client_factory(fingerprint_body=True)
    # Act
    first = client.post("/stream", headers=KEY, content=b"{}")
    second = client.post("/stream", headers=KEY, content=b"{}")
    changed = client.post("/stream", headers=KEY, content=b'{"a":1}')
    # Assert
    assert first.text == "one two"
    assert second.text == "one two"
    assert second.headers["idempotent-replayed"] == "true"
    assert changed.status_code == HTTP_422_UNPROCESSABLE_CONTENT
    assert calls == {"count": 1}


def test_middleware_fingerprinted_chunked_response_over_the_size_limit_is_not_stored(
    client_factory: Callable[..., tuple[TestClient, dict[str, int]]],
) -> None:
    """A fingerprinted body whose chunked response is too large runs every time."""
    # Arrange
    client, calls = client_factory(
        fingerprint_body=True, max_body_size=len("one ")
    )
    # Act
    first = client.post("/stream", headers=KEY, content=b"{}")
    second = client.post("/stream", headers=KEY, content=b"{}")
    # Assert
    assert first.text == "one two"
    assert second.text == "one two"
    assert calls == {"count": 2}


def test_middleware_added_after_install_still_resolves_the_cache() -> None:
    """Adding the middleware after `install` replays as adding it before does."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    micro.install(app)
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
    )
    calls = {"count": 0}

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        calls["count"] += 1
        return {"call": calls["count"]}

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def test_middleware_resolves_the_cache_under_a_forking_middleware() -> None:
    """A `BaseHTTPMiddleware` in between copies the context, and binding holds."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    micro.install(app)
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
    )
    app.add_middleware(_Forking)
    calls = {"count": 0}

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        calls["count"] += 1
        return {"call": calls["count"]}

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert first.json() == {"call": 1}
    assert second.json() == {"call": 1}
    assert second.headers["idempotent-replayed"] == "true"
    assert calls == {"count": 1}


def _app_with_key_function(key_function: Any) -> FastAPI:  # noqa: ANN401
    """Build an installed app whose middleware uses `key_function`."""
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    micro.install(app)
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        key=key_function,
        fingerprint_body=False,
    )

    @app.post("/charge")
    async def charge() -> dict[str, bool]:
        return {"ok": True}

    return app


def test_idempotency_middleware_key_with_an_unresolved_none_is_refused() -> (
    None
):
    """A key built from a value that was not set yet merges every caller.

    This is the shape a scope-reading key function takes when the middleware
    it depends on runs inside this one. The key still looks per-caller and
    separates nobody, so it is refused rather than stored under.
    """
    # Arrange
    app = _app_with_key_function(
        lambda scope, key: f"{scope.get('state', {}).get('missing')}|{key}"
    )

    # Act
    with (
        TestClient(app) as client,
        pytest.raises(
            IdempotencyKeyFunctionError, match="unresolved None"
        ) as caught,
    ):
        client.post("/charge", headers=KEY)

    # Assert
    assert "None|key-1" not in str(caught.value)


def test_idempotency_middleware_key_dropping_the_client_key_is_refused() -> (
    None
):
    """Without the client's key every request to the route shares one entry."""
    # Arrange
    app = _app_with_key_function(lambda scope, _key: scope["path"])

    # Act
    with (
        TestClient(app) as client,
        pytest.raises(
            IdempotencyKeyFunctionError, match="drops the client"
        ) as caught,
    ):
        client.post("/charge", headers=KEY)

    # Assert
    assert "/charge" not in str(caught.value)


def test_idempotency_middleware_empty_key_is_refused() -> None:
    """An empty key is one bucket for the whole application."""
    # Arrange
    app = _app_with_key_function(lambda _scope, _key: "")

    # Act / Assert
    with (
        TestClient(app) as client,
        pytest.raises(IdempotencyKeyFunctionError, match="non-empty key"),
    ):
        client.post("/charge", headers=KEY)


def test_idempotency_middleware_key_with_a_none_lookalike_is_accepted() -> None:
    """A tenant whose name merely contains None is not a partial key."""
    # Arrange
    app = _app_with_key_function(lambda _scope, key: f"NoneSuchCorp\x1f{key}")

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert first.status_code == HTTP_200_OK
    assert second.headers["idempotent-replayed"] == "true"


def test_middleware_without_grelmicro_scope_names_the_fix() -> None:
    """The out-of-context error tells the reader to call `micro.install`."""
    # Arrange
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
    )

    @app.post("/charge")
    async def charge() -> dict[str, str]:
        return {"status": "ok"}

    # Act
    with (
        TestClient(app) as client,
        pytest.raises(OutOfContextError, match=r"micro\.install"),
    ):
        client.post("/charge", headers=KEY)


async def _drive(
    middleware: IdempotentRequestsMiddleware,
    messages: list[Message],
    *,
    method: str = "POST",
) -> list[Message]:
    """Run one request through the middleware and collect what it sends."""
    incoming = iter(messages)
    sent: list[Message] = []

    async def receive() -> Message:
        return next(incoming, {"type": "http.disconnect"})

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "method": method,
        "path": "/charge",
        "headers": [(b"idempotency-key", b"key-1")],
    }
    await middleware(scope, receive, send)
    return sent


_START: Message = {"type": "http.response.start", "status": 200, "headers": []}
"""The start of a response that declares nothing of its own."""


def _sending(
    *messages: Message,
) -> tuple[Callable[[Scope, Receive, Send], Awaitable[None]], list[int]]:
    """Return an app sending `messages` for each request, and its call log."""
    calls: list[int] = []

    async def app(
        scope: Scope,  # noqa: ARG001
        receive: Receive,  # noqa: ARG001
        send: Send,
    ) -> None:
        calls.append(1)
        for message in messages:
            await send(dict(message))

    return app, calls


def _chunk(body: bytes, *, more_body: bool) -> Message:
    """Return one request body message."""
    return {"type": "http.request", "body": body, "more_body": more_body}


async def test_middleware_hashes_a_chunked_request_body() -> None:
    """A multi-chunk body is buffered whole and replayed to the handler."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    seen: list[bytes] = []

    async def app(
        scope: Scope,  # noqa: ARG001
        receive: Receive,
        send: Send,
    ) -> None:
        chunks = []
        while True:
            message = await receive()
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        seen.append(b"".join(chunks))
        # A second read falls through to the original receive.
        assert (await receive())["type"] == "http.disconnect"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    # Act
    async with micro:
        sent = await _drive(
            middleware,
            [
                {"type": "http.request", "body": b"one ", "more_body": True},
                {"type": "http.request", "body": b"two", "more_body": False},
            ],
        )
    # Assert
    assert seen == [b"one two"]
    assert sent[0]["status"] == HTTP_200_OK


async def test_middleware_disconnect_before_body_is_not_fingerprinted() -> None:
    """A truncated body is never hashed as if it were whole."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])

    async def app(
        scope: Scope,  # noqa: ARG001
        receive: Receive,  # noqa: ARG001
        send: Send,
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    # Act
    async with micro:
        sent = await _drive(middleware, [{"type": "http.disconnect"}])
        retry = await _drive(middleware, [_chunk(b"{}", more_body=False)])
    # Assert
    assert sent[0]["status"] == HTTP_200_OK
    # No fingerprint was stored, so a body on the retry is no payload change.
    assert retry[0]["status"] == HTTP_200_OK
    assert (b"idempotent-replayed", b"true") in retry[0]["headers"]


async def test_middleware_request_message_without_a_body_is_fingerprinted() -> (
    None
):
    """A request message may leave `body` out, which reads as empty."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    # Act
    async with micro:
        sent = await _drive(middleware, [{"type": "http.request"}])
    # Assert
    assert sent[0]["status"] == HTTP_200_OK
    assert calls == [1]


async def test_middleware_chunked_request_over_the_size_limit_is_refused() -> (
    None
):
    """The limit counts every chunk, not only the largest one."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
        max_body_size=16,
    )
    # Act
    async with micro:
        sent = await _drive(
            middleware,
            [
                _chunk(b"x" * 10, more_body=True),
                _chunk(b"x" * 10, more_body=False),
            ],
        )
    # Assert
    assert sent[0]["status"] == HTTP_413_CONTENT_TOO_LARGE
    assert calls == []


async def test_middleware_unread_body_is_hashed_whole() -> None:
    """A handler that never reads the body still has all of it fingerprinted."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    # Act
    async with micro:
        await _drive(
            middleware,
            [_chunk(b"one ", more_body=True), _chunk(b"two", more_body=False)],
        )
        same = await _drive(middleware, [_chunk(b"one two", more_body=False)])
        changed = await _drive(
            middleware,
            [_chunk(b"one ", more_body=True), _chunk(b"six", more_body=False)],
        )
    # Assert
    assert (b"idempotent-replayed", b"true") in same[0]["headers"]
    assert changed[0]["status"] == HTTP_422_UNPROCESSABLE_CONTENT
    assert calls == [1]


async def test_middleware_partly_read_body_is_hashed_whole() -> None:
    """The chunks a handler leaves unread are hashed after the ones it read."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    calls: list[int] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        calls.append(1)
        await receive()
        await send(dict(_START))
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    chunks = [b"one ", b"two ", b"three"]
    # Act
    async with micro:
        await _drive(
            middleware,
            [_chunk(c, more_body=c != chunks[-1]) for c in chunks],
        )
        changed = await _drive(
            middleware,
            [_chunk(b"one two four", more_body=False)],
        )
        same = await _drive(
            middleware, [_chunk(b"one two three", more_body=False)]
        )
    # Assert
    assert changed[0]["status"] == HTTP_422_UNPROCESSABLE_CONTENT
    assert (b"idempotent-replayed", b"true") in same[0]["headers"]
    assert calls == [1]


async def test_middleware_fingerprint_matches_a_whole_body_hash() -> None:
    """A fingerprint stored as the SHA-256 of the whole body compares equal.

    That is the digest every version stores, so a rolling deploy keeps
    replaying what an older replica stored.
    """
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idempotency: Idempotency[Any] = Idempotency("http", ttl=60)
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=idempotency, fingerprint_body=True
    )
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/charge",
        "headers": [(b"idempotency-key", b"key-1")],
    }
    stored = {"status": 200, "headers": [], "body": "{}"}
    # Act
    async with micro:
        await idempotency._persist(
            _default_storage_key(scope, "key-1"),
            stored,
            hashlib.sha256(b"one two").hexdigest(),
            idempotency.config.ttl,
        )
        same = await _drive(
            middleware,
            [_chunk(b"one ", more_body=True), _chunk(b"two", more_body=False)],
        )
    # Assert
    assert (b"idempotent-replayed", b"true") in same[0]["headers"]
    assert calls == []


async def _whole_body_fingerprint(chunks: list[bytes], reads: int) -> None:
    """Store a response for `chunks`, read `reads` at a time by the handler.

    Raises:
        IdempotencyConflictError: If the stored fingerprint is not the
            SHA-256 of the whole body.
    """
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idempotency: Idempotency[Any] = Idempotency("http", ttl=60)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        for _ in range(reads):
            await receive()
        await send(dict(_START))
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = IdempotentRequestsMiddleware(
        app, idempotency=idempotency, fingerprint_body=True
    )
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/charge",
        "headers": [(b"idempotency-key", b"key-1")],
    }
    body = b"".join(chunks)
    last = len(chunks) - 1
    async with micro:
        await _drive(
            middleware,
            [_chunk(c, more_body=i < last) for i, c in enumerate(chunks)],
        )
        stored_key = _default_storage_key(scope, "key-1")
        await idempotency._replay(stored_key, hashlib.sha256(body).hexdigest())
        with pytest.raises(IdempotencyConflictError):
            await idempotency._replay(
                stored_key, hashlib.sha256(body + b"!").hexdigest()
            )


@given(
    chunks=st.lists(st.binary(max_size=64), min_size=1, max_size=8),
    reads=st.integers(min_value=0, max_value=8),
)
@settings(max_examples=200, deadline=None)
def test_middleware_fingerprint_is_the_whole_body_hash(
    chunks: list[bytes], reads: int
) -> None:
    """Any split of any body, read in part or not at all, hashes as the whole."""
    asyncio.run(_whole_body_fingerprint(chunks, reads))


async def test_middleware_change_in_a_later_request_chunk_conflicts() -> None:
    """The fingerprint covers the whole body, not its first chunk."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    # Act
    async with micro:
        await _drive(
            middleware,
            [_chunk(b"one ", more_body=True), _chunk(b"two", more_body=False)],
        )
        second = await _drive(
            middleware,
            [_chunk(b"one ", more_body=True), _chunk(b"six", more_body=False)],
        )
    # Assert
    assert second[0]["status"] == HTTP_422_UNPROCESSABLE_CONTENT
    assert calls == [1]


async def test_middleware_response_declaring_trailers_is_not_stored() -> None:
    """A replay could not send the trailers, so a retry runs the handler."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(
        {**_START, "trailers": True},
        {"type": "http.response.body", "body": b"{}"},
        {"type": "http.response.trailers", "headers": []},
    )
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    # Act
    async with micro:
        await _drive(middleware, [])
        await _drive(middleware, [])
    # Assert
    assert calls == [1, 1]


async def test_middleware_response_message_without_a_body_is_replayed() -> None:
    """A body message may leave `body` out, which stores an empty body."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body"})
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    # Act
    async with micro:
        await _drive(middleware, [])
        second = await _drive(middleware, [])
    # Assert
    assert (b"idempotent-replayed", b"true") in second[0]["headers"]
    assert second[1]["body"] == b""
    assert calls == [1]


async def test_middleware_response_torn_off_midway_is_not_stored() -> None:
    """A body whose last chunk never arrives is never replayed."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(
        _START, {"type": "http.response.body", "body": b"{", "more_body": True}
    )
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    # Act
    async with micro:
        await _drive(middleware, [])
        await _drive(middleware, [])
    # Assert
    assert calls == [1, 1]


async def test_middleware_head_replay_sends_no_body() -> None:
    """A HEAD replay states the stored length and carries no content."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        methods=("HEAD",),
        fingerprint_body=False,
    )
    # Act
    async with micro:
        await _drive(middleware, [], method="HEAD")
        second = await _drive(middleware, [], method="HEAD")
    # Assert
    assert (b"content-length", b"2") in second[0]["headers"]
    assert second[1]["body"] == b""
    assert calls == [1]


async def test_middleware_head_replay_keeps_the_length_the_handler_stated() -> (
    None
):
    """A HEAD body is empty, so the length the handler stated is the one kept."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(
        {**_START, "headers": [(b"content-length", b"100")]},
        {"type": "http.response.body", "body": b""},
    )
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        methods=("HEAD",),
        fingerprint_body=False,
    )
    # Act
    async with micro:
        await _drive(middleware, [], method="HEAD")
        second = await _drive(middleware, [], method="HEAD")
    # Assert
    lengths = [
        value
        for name, value in second[0]["headers"]
        if name == b"content-length"
    ]
    assert lengths == [b"100"]
    assert calls == [1]


async def test_middleware_start_message_without_headers_is_replayed() -> None:
    """The headers of a start message are optional in ASGI."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(
        {"type": "http.response.start", "status": 200},
        {"type": "http.response.body", "body": b"{}"},
    )
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    # Act
    async with micro:
        first = await _drive(middleware, [])
        second = await _drive(middleware, [])
    # Assert
    assert first[0]["status"] == HTTP_200_OK
    assert (b"idempotent-replayed", b"true") in second[0]["headers"]
    assert calls == [1]


@pytest.mark.parametrize("key", [b"\x85order-1", b"\xa0order-1", b"order-1\n"])
async def test_middleware_key_around_other_whitespace_is_refused(
    key: bytes,
) -> None:
    """Only spaces and tabs around the key are dropped."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app, calls = _sending(_START, {"type": "http.response.body", "body": b"{}"})
    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": "/charge",
        "headers": [(b"idempotency-key", key)],
    }
    # Act
    async with micro:
        await middleware(scope, receive, send)
    # Assert
    assert sent[0]["status"] == HTTP_400_BAD_REQUEST
    assert calls == []


async def _echo_body(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
    """Answer the request body, or `400` when the client left before it ended."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            status, body = HTTP_400_BAD_REQUEST, b"torn"
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            status, body = HTTP_200_OK, b"".join(chunks)
            break
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": body})


@pytest.mark.parametrize("fingerprint_body", [True, False])
@pytest.mark.parametrize(
    "torn",
    [
        pytest.param([{"type": "http.disconnect"}], id="before any body"),
        pytest.param(
            [
                {"type": "http.request", "body": b"{", "more_body": True},
                {"type": "http.disconnect"},
            ],
            id="after a partial chunk",
        ),
    ],
)
async def test_middleware_request_the_client_left_is_not_stored(
    torn: list[Message],
    fingerprint_body: bool,  # noqa: FBT001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A request whose body never arrived whole leaves the retry to run."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    middleware = IdempotentRequestsMiddleware(
        _echo_body,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=fingerprint_body,
    )
    whole: list[Message] = [
        {"type": "http.request", "body": b"{}", "more_body": False}
    ]

    # Act
    async with micro:
        with caplog.at_level(logging.WARNING, logger="grelmicro.http"):
            await _drive(middleware, torn)
        retry = await _drive(middleware, whole)

    # Assert
    assert retry[0]["status"] == HTTP_200_OK
    assert retry[1]["body"] == b"{}"
    assert b"idempotent-replayed" not in dict(retry[0]["headers"])
    assert "client left" in caplog.text


async def test_middleware_disconnect_once_answered_is_stored() -> None:
    """The disconnect a server sends once the response ended is no torn request."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        await send(
            {"type": "http.response.start", "status": 200, "headers": []}
        )
        await send({"type": "http.response.body", "body": b"{}"})
        while (await receive())["type"] != "http.disconnect":
            pass

    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    unread: list[Message] = [
        {"type": "http.request", "body": b"{", "more_body": True}
    ]

    # Act
    async with micro:
        await _drive(middleware, unread)
        retry = await _drive(middleware, unread)

    # Assert
    assert dict(retry[0]["headers"])[b"idempotent-replayed"] == b"true"


@pytest.mark.parametrize("fingerprint_body", [True, False])
async def test_middleware_request_left_after_its_whole_body_is_stored(
    fingerprint_body: bool,  # noqa: FBT001
) -> None:
    """A client leaving once its body arrived still gets the replay it retries for."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    middleware = IdempotentRequestsMiddleware(
        _echo_body,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=fingerprint_body,
    )
    whole: list[Message] = [
        {"type": "http.request", "body": b"{}", "more_body": False}
    ]

    # Act
    async with micro:
        await _drive(middleware, [*whole, {"type": "http.disconnect"}])
        retry = await _drive(middleware, whole)

    # Assert
    assert retry[1]["body"] == b"{}"
    assert dict(retry[0]["headers"])[b"idempotent-replayed"] == b"true"


async def test_middleware_forwards_unknown_response_messages() -> None:
    """A message that is neither start nor body passes through untouched."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])

    async def app(
        scope: Scope,  # noqa: ARG001
        receive: Receive,  # noqa: ARG001
        send: Send,
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"trailer", b"expires")],
                "trailers": True,
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})
        await send(
            {
                "type": "http.response.trailers",
                "headers": [(b"expires", b"0")],
            }
        )

    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )
    # Act
    async with micro:
        sent = await _drive(
            middleware,
            [{"type": "http.request", "body": b"", "more_body": False}],
        )
    # Assert
    assert sent[-1]["type"] == "http.response.trailers"
    assert not any(
        message.get("headers")
        and any(
            name == b"idempotent-replayed" for name, _ in message["headers"]
        )
        for message in sent
    )


async def test_middleware_duplicate_in_flight_waits_and_replays() -> None:
    """A duplicate mid-flight waits for the first, then replays it."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
    )
    micro.install(app)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    @app.post("/slow")
    async def slow() -> dict[str, int]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"call": calls}

    async with micro:
        from httpx import ASGITransport, AsyncClient  # noqa: PLC0415

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            # Act
            first = asyncio.create_task(client.post("/slow", headers=KEY))
            await started.wait()
            second = asyncio.create_task(client.post("/slow", headers=KEY))
            await asyncio.sleep(0)
            release.set()
            first_response, second_response = await asyncio.gather(
                first, second
            )

    # Assert
    assert first_response.json() == {"call": 1}
    assert second_response.json() == {"call": 1}
    assert second_response.headers["idempotent-replayed"] == "true"
    assert calls == 1


@pytest.mark.parametrize(
    ("duplicate_body", "status", "replayed"),
    [
        pytest.param(b'{"a":1}', HTTP_200_OK, True, id="same body"),
        pytest.param(
            b'{"a":2}', HTTP_422_UNPROCESSABLE_CONTENT, False, id="other body"
        ),
    ],
)
async def test_middleware_duplicate_in_flight_checks_its_body(
    duplicate_body: bytes,
    status: int,
    replayed: bool,  # noqa: FBT001
) -> None:
    """A duplicate that waited replays only when its body matches the first."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=True,
    )
    micro.install(app)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    @app.post("/slow")
    async def slow(request: Request) -> dict[str, int]:
        nonlocal calls
        calls += 1
        await request.body()
        started.set()
        await release.wait()
        return {"call": calls}

    async with micro:
        from httpx import ASGITransport, AsyncClient  # noqa: PLC0415

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            # Act
            first = asyncio.create_task(
                client.post("/slow", headers=KEY, content=b'{"a":1}')
            )
            await started.wait()
            second = asyncio.create_task(
                client.post("/slow", headers=KEY, content=duplicate_body)
            )
            # Long enough for the duplicate to queue behind the first.
            await asyncio.sleep(0.05)
            release.set()
            first_response, second_response = await asyncio.gather(
                first, second
            )

    # Assert
    assert first_response.json() == {"call": 1}
    assert second_response.status_code == status
    assert ("idempotent-replayed" in second_response.headers) is replayed
    assert calls == 1


async def test_middleware_duplicate_in_flight_times_out_with_conflict() -> None:
    """A duplicate past `max_wait` gets 409 instead of holding the socket."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http", ttl=60),
        max_wait=0.05,
        fingerprint_body=False,
    )
    micro.install(app)
    started = asyncio.Event()
    release = asyncio.Event()

    @app.post("/slow")
    async def slow() -> dict[str, str]:
        started.set()
        await release.wait()
        return {"status": "done"}

    async with micro:
        from httpx import ASGITransport, AsyncClient  # noqa: PLC0415

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            # Act
            first = asyncio.create_task(client.post("/slow", headers=KEY))
            await started.wait()
            second = await client.post("/slow", headers=KEY)
            release.set()
            await first

    # Assert
    assert second.status_code == HTTP_409_CONFLICT
    assert second.headers["retry-after"] == "1"
    assert second.headers["content-type"] == "application/problem+json"
    assert second.json()["type"].endswith("#idempotency-in-flight")


def _background_app(
    framework: str,
    task: Callable[[], Awaitable[None]],
    calls: list[int],
    **options: Any,  # noqa: ANN401
) -> Starlette:
    """Return an installed app whose handler answers, then runs `task`.

    The task runs as the framework's own background task, after the
    response body was sent.
    """
    if framework == "fastapi":
        app = FastAPI()

        @app.post("/charge")
        async def charge(background_tasks: BackgroundTasks) -> dict[str, int]:
            calls.append(1)
            background_tasks.add_task(task)
            return {"charged": len(calls)}

    else:

        async def starlette_charge(request: Request) -> JSONResponse:  # noqa: ARG001
            calls.append(1)
            return JSONResponse(
                {"charged": len(calls)}, background=BackgroundTask(task)
            )

        app = Starlette(
            routes=[Route("/charge", starlette_charge, methods=["POST"])]
        )
    _register_idempotency(app, **options)
    return app


@pytest.mark.parametrize("framework", ["starlette", "fastapi"])
def test_a_background_task_that_raises_stores_nothing(
    framework: str,
) -> None:
    """The response is stored once the task ends, so the retry runs again."""
    # Arrange
    calls: list[int] = []

    async def failing() -> None:
        msg = "background failure"
        raise RuntimeError(msg)

    app = _background_app(framework, failing, calls)

    # Act
    with TestClient(app, raise_server_exceptions=False) as client:
        first = client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert first.status_code == HTTP_200_OK
    assert second.json() == {"charged": 2}
    assert "idempotent-replayed" not in second.headers
    assert calls == [1, 1]


@pytest.mark.parametrize("framework", ["starlette", "fastapi"])
async def test_a_duplicate_waits_for_a_background_task_until_max_wait(
    framework: str,
) -> None:
    """A duplicate sent while the task runs gets `409` past `max_wait`."""
    # Arrange
    calls: list[int] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow() -> None:
        started.set()
        await release.wait()

    app = _background_app(framework, slow, calls, max_wait=0.05)
    from httpx import ASGITransport, AsyncClient  # noqa: PLC0415

    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        first = asyncio.create_task(client.post("/charge", headers=KEY))
        await started.wait()

        # Act
        second = await client.post("/charge", headers=KEY)
        release.set()
        await first
        third = await client.post("/charge", headers=KEY)

    # Assert
    assert second.status_code == HTTP_409_CONFLICT
    assert second.json()["type"].endswith("#idempotency-in-flight")
    assert third.json() == {"charged": 1}
    assert third.headers["idempotent-replayed"] == "true"
    assert calls == [1]


async def test_middleware_exception_after_the_last_chunk_stores_nothing() -> (
    None
):
    """What raises once the response ended propagates, and the retry runs again."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    calls: list[int] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        calls.append(1)
        await send(dict(_START))
        await send({"type": "http.response.body", "body": b"{}"})
        if len(calls) == 1:
            msg = "background failure"
            raise RuntimeError(msg)

    # A key left locked would answer the retry with `409` past `max_wait`.
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
        max_wait=1,
    )

    # Act
    async with micro:
        with pytest.raises(RuntimeError, match="background failure"):
            await _drive(middleware, [])
        retry = await _drive(middleware, [])

    # Assert
    assert retry[0]["status"] == HTTP_200_OK
    assert b"idempotent-replayed" not in dict(retry[0]["headers"])
    assert calls == [1, 1]


async def test_middleware_exception_before_the_last_chunk_releases_the_key() -> (
    None
):
    """A response that raised midway stores nothing and frees the key at once."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    calls: list[int] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        calls.append(1)
        await send(dict(_START))
        if len(calls) == 1:
            await send(
                {"type": "http.response.body", "body": b"{", "more_body": True}
            )
            msg = "handler failure"
            raise RuntimeError(msg)
        await send({"type": "http.response.body", "body": b"{}"})

    # A key left locked would answer the retry with `409` past `max_wait`.
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
        max_wait=1,
    )

    # Act
    async with micro:
        with pytest.raises(RuntimeError, match="handler failure"):
            await _drive(middleware, [])
        retry = await _drive(middleware, [])

    # Assert
    assert retry[0]["status"] == HTTP_200_OK
    assert b"idempotent-replayed" not in dict(retry[0]["headers"])
    assert calls == [1, 1]


@pytest.mark.parametrize(
    "complete",
    [
        pytest.param(True, id="after the last chunk"),
        pytest.param(False, id="before the last chunk"),
    ],
)
async def test_middleware_cancelled_request_releases_the_key(
    complete: bool,  # noqa: FBT001
) -> None:
    """A cancelled request stores nothing and frees the key."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    calls: list[int] = []
    sent = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        calls.append(1)
        await send(dict(_START))
        if len(calls) > 1:
            await send({"type": "http.response.body", "body": b"{}"})
            return
        await send(
            {"type": "http.response.body", "body": b"{}", "more_body": False}
            if complete
            else {"type": "http.response.body", "body": b"{", "more_body": True}
        )
        sent.set()
        await asyncio.Event().wait()

    # A key left locked would answer the retry with `409` past `max_wait`.
    middleware = IdempotentRequestsMiddleware(
        app,
        idempotency=Idempotency("http", ttl=60),
        fingerprint_body=False,
        max_wait=1,
    )

    # Act
    async with micro:
        first = asyncio.create_task(_drive(middleware, []))
        await sent.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        retry = await _drive(middleware, [])

    # Assert
    assert retry[0]["status"] == HTTP_200_OK
    assert b"idempotent-replayed" not in dict(retry[0]["headers"])
    assert calls == [1, 1]


async def test_middleware_last_chunk_sent_from_another_task_releases_the_lock() -> (
    None
):
    """A lock backend is released by the task that took it.

    A response can send its body from a task of its own, as a Starlette
    streaming response does.
    """
    # Arrange
    micro = Grelmicro(uses=[MemoryProvider()])
    calls: list[int] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        calls.append(1)
        await send(dict(_START))

        async def last_chunk() -> None:
            await send({"type": "http.response.body", "body": b"{}"})

        await asyncio.create_task(last_chunk())

    middleware = IdempotentRequestsMiddleware(
        app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )

    # Act
    async with micro:
        first = await _drive(middleware, [])
        retry = await _drive(middleware, [])

    # Assert
    assert first[0]["status"] == HTTP_200_OK
    assert dict(retry[0]["headers"])[b"idempotent-replayed"] == b"true"
    assert calls == [1]


def _document(app: FastAPI, **options: Any) -> None:  # noqa: ANN401
    """Describe a middleware added by hand, through a component built alike."""
    options.setdefault("fingerprint_body", False)
    idempotent = IdempotentRequests(**options)
    original = app.openapi

    def openapi() -> dict[str, Any]:
        return idempotent._document_openapi(original())

    app.openapi = openapi


def _documented_app(**options: Any) -> FastAPI:  # noqa: ANN401
    """Build an app whose schema describes its hand-added middleware."""
    app = build_app(**options)

    @app.post("/declared")
    async def declared(
        key: Annotated[str, Header(alias="Idempotency-Key")],
    ) -> dict[str, str]:
        return {"key": key}

    _document(app, **options)
    return app


def test_idempotent_requests_openapi_adds_the_header_and_responses() -> None:
    """A covered operation gains the header parameter and the responses."""
    # Arrange
    app = _documented_app(fingerprint_body=True)
    # Act
    operation = app.openapi()["paths"]["/charge"]["post"]
    # Assert
    assert ("Idempotency-Key", "header") in [
        (p["name"], p["in"]) for p in operation["parameters"]
    ]
    assert {"400", "409", "413", "422"} <= set(operation["responses"])


def test_idempotent_requests_openapi_gives_each_operation_its_own_schema() -> (
    None
):
    """Editing the key header of one operation leaves the others alone."""
    # Arrange
    app = _documented_app(fingerprint_body=True)

    @app.post("/refund")
    async def refund() -> dict[str, int]:
        return {"amount": 100}

    # Act
    paths = app.openapi()["paths"]
    schemas = [
        parameter["schema"]
        for path in ("/charge", "/refund")
        for parameter in paths[path]["post"]["parameters"]
        if parameter["name"] == "Idempotency-Key"
    ]

    # Assert
    assert len(schemas) == TWO
    assert schemas[0] is not schemas[1]


def test_idempotent_requests_openapi_keeps_a_declaration_of_its_own() -> None:
    """A route that documents the marker itself is left with one entry."""
    # Arrange
    app = build_app()

    @app.post(
        "/documented",
        responses={
            200: {
                "headers": {
                    "idempotent-replayed": {"schema": {"type": "string"}}
                }
            }
        },
    )
    async def documented() -> dict[str, int]:
        return {"amount": 100}

    _document(app)

    # Act
    headers = app.openapi()["paths"]["/documented"]["post"]["responses"]["200"][
        "headers"
    ]

    # Assert
    assert list(headers) == ["idempotent-replayed"]


def test_idempotent_requests_openapi_second_edit_changes_nothing() -> None:
    """A second edit over one schema must not read the first one's work."""
    # Arrange
    idempotent = IdempotentRequests(fingerprint_body=False)
    schema = build_app().openapi()
    idempotent._document_openapi(schema)

    # Act
    idempotent._document_openapi(schema)

    # Assert
    responses = schema["paths"]["/charge"]["post"]["responses"]
    assert list(responses["200"]["headers"]) == ["Idempotent-Replayed"]
    # Declared once, whatever the number of wrappers over the schema.
    assert list(responses["409"]["headers"]) == ["Idempotent-Replayed"]


def test_idempotent_requests_openapi_describes_each_registered_component() -> (
    None
):
    """Two sets of rules on one app, each with its own paths and headers."""
    # Arrange
    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(fingerprint_body=False, include=("/a/*",)),
            IdempotentRequests(
                fingerprint_body=False,
                name="b",
                include=("/b/*",),
                key_header="X-Idempotency-Key",
                replay_header="X-Replayed",
            ),
        ]
    )
    app = FastAPI()

    @app.post("/a/charge")
    async def charge_a() -> dict[str, int]:
        return {"amount": 100}

    @app.post("/b/charge")
    async def charge_b() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    paths = app.openapi()["paths"]

    # Assert
    first = paths["/a/charge"]["post"]
    second = paths["/b/charge"]["post"]
    assert [p["name"] for p in first["parameters"]] == ["Idempotency-Key"]
    assert [p["name"] for p in second["parameters"]] == ["X-Idempotency-Key"]
    assert "Idempotent-Replayed" in first["responses"]["200"]["headers"]
    assert "X-Replayed" in second["responses"]["200"]["headers"]


def test_idempotent_requests_openapi_overlapping_rules_mark_once_each() -> None:
    """Two components on one path describe two markers, and no refusal."""
    # Arrange
    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(
                fingerprint_body=False,
                key_header="X-A-Key",
                replay_header="X-A",
            ),
            IdempotentRequests(
                fingerprint_body=False,
                name="b",
                key_header="X-B-Key",
                replay_header="X-B",
            ),
        ]
    )
    app = FastAPI()

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    responses = app.openapi()["paths"]["/charge"]["post"]["responses"]

    # Assert
    assert set(responses["200"]["headers"]) == {"X-A", "X-B"}
    # A refusal one answers is stored and replayed by the other above it.
    assert set(responses["409"]["headers"]) == {"X-A", "X-B"}


def test_idempotent_requests_openapi_leaves_another_method_alone() -> None:
    """An `include` that matches a path under another verb is followed."""
    # Arrange
    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(
                fingerprint_body=False, include=("/payments/*",)
            ),
        ]
    )
    app = FastAPI()

    @app.post("/orders")
    async def order() -> dict[str, int]:
        return {"amount": 100}

    @app.get("/payments/{payment_id}")
    async def payment(payment_id: int) -> dict[str, int]:
        return {"amount": payment_id}

    micro.install(app)

    # Act
    operation = app.openapi()["paths"]["/orders"]["post"]

    # Assert
    assert "parameters" not in operation
    assert "409" not in operation["responses"]


def test_idempotent_requests_openapi_follows_an_exclude_that_empties_it() -> (
    None
):
    """A service naming its own routes is followed, not second-guessed."""
    # Arrange
    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(fingerprint_body=False, exclude=("/webhook",)),
        ]
    )
    app = FastAPI()

    @app.post("/webhook")
    async def webhook() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    operation = app.openapi()["paths"]["/webhook"]["post"]

    # Assert
    assert "parameters" not in operation
    assert "409" not in operation["responses"]


def test_idempotent_requests_openapi_ignores_a_subclass_holding_its_own_store() -> (
    None
):
    """A middleware the app added describes nothing, the component does."""

    # Arrange
    class TenantIdempotencyMiddleware(IdempotentRequestsMiddleware):
        def __init__(self, app: Any, **options: Any) -> None:  # noqa: ANN401
            super().__init__(app, idempotency=Idempotency("http"), **options)

    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(fingerprint_body=False),
        ]
    )
    app = FastAPI()
    app.add_middleware(TenantIdempotencyMiddleware)

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    operation = app.openapi()["paths"]["/charge"]["post"]

    # Assert
    assert [p["name"] for p in operation["parameters"]] == ["Idempotency-Key"]


def test_a_root_path_shortens_only_a_whole_segment() -> None:
    """`/api` is a prefix of `/api/keys`, and not of `/apikeys`."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http"),
        include=("/charge",),
        fingerprint_body=False,
    )

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    with TestClient(app, root_path="/") as client:
        client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert second.headers["idempotent-replayed"] == "true"


def test_a_replay_from_a_nested_middleware_reaches_the_client() -> None:
    """The one below stores it, and the one above forwards what it says."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("inner"),
        fingerprint_body=False,
    )
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("outer"),
        # The one above stores nothing, so only the one below replays.
        skip=lambda response: True,  # noqa: ARG005
        fingerprint_body=False,
    )

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(app)

    # Act
    with TestClient(app) as client:
        first = client.post("/charge", headers=KEY)
        second = client.post("/charge", headers=KEY)

    # Assert
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"


def test_a_mounted_app_selects_paths_by_its_own_routes() -> None:
    """A pattern is the route, not the prefix the mount adds to the wire."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    sub = FastAPI()
    sub.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("http"),
        include=("/charge",),
        fingerprint_body=False,
    )

    @sub.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    micro.install(sub)
    _document(sub, include=("/charge",))
    root = FastAPI()
    root.mount("/sub", sub)

    # Act
    with TestClient(root) as client:
        first = client.post("/sub/charge", headers=KEY)
        second = client.post("/sub/charge", headers=KEY)
    operation = sub.openapi()["paths"]["/charge"]["post"]

    # Assert
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"
    assert [p["name"] for p in operation["parameters"]] == ["Idempotency-Key"]


def test_idempotent_requests_openapi_describes_a_middleware_added_by_hand() -> (
    None
):
    """A hand-added middleware serves the component, so it is described."""
    # Arrange
    micro = Grelmicro(
        uses=[
            Cache(MemoryCacheAdapter()),
            IdempotentRequests(fingerprint_body=False),
        ]
    )
    app = FastAPI()
    app.add_middleware(
        IdempotentRequestsMiddleware,
        idempotency=Idempotency("by-hand"),
        fingerprint_body=False,
    )

    @app.post("/charge")
    async def charge() -> dict[str, int]:
        return {"amount": 100}

    # `install` adds no middleware of its own where the app wired one.
    micro.install(app)

    # Act
    operation = app.openapi()["paths"]["/charge"]["post"]

    # Assert
    assert [p["name"] for p in operation["parameters"]] == ["Idempotency-Key"]
    assert "409" in operation["responses"]


def test_idempotent_requests_openapi_follows_the_path_selection() -> None:
    """An operation the middleware passes through is not described as covered."""
    # Arrange
    app = _documented_app(include=("/charge",))

    # Act
    paths = app.openapi()["paths"]

    # Assert
    covered = paths["/charge"]["post"]
    passed_through = paths["/declared"]["post"]
    assert "409" in covered["responses"]
    assert "409" not in passed_through["responses"]
    assert "headers" not in passed_through["responses"]["200"]


def test_idempotent_requests_openapi_describes_the_replay_marker() -> None:
    """The name is a service's to pick, so the schema is where it is read."""
    # Arrange
    app = build_app(replay_header="X-Idempotent-Replayed")

    @app.post("/refuses", responses={400: {"description": "Refused."}})
    async def refuses() -> dict[str, int]:
        return {"amount": 100}

    _document(app, replay_header="X-Idempotent-Replayed")

    # Act
    responses = app.openapi()["paths"]["/refuses"]["post"]["responses"]

    # Assert
    header = responses["200"]["headers"]["X-Idempotent-Replayed"]
    assert header["schema"] == {"type": "string", "enum": ["true"]}
    # A stored error replays like any other response the app answers.
    assert "X-Idempotent-Replayed" in responses["400"]["headers"]


def test_idempotent_requests_openapi_publishes_the_problem_body() -> None:
    """A client generated from the schema knows the body it will get."""
    # Arrange
    app = _documented_app(fingerprint_body=True)
    # Act
    schema = app.openapi()
    response = schema["paths"]["/charge"]["post"]["responses"]["409"]
    # Assert
    assert response["content"] == {
        "application/problem+json": {
            "schema": {"$ref": "#/components/schemas/ProblemDetail"}
        }
    }
    assert "ProblemDetail" in schema["components"]["schemas"]


def test_idempotent_requests_openapi_never_points_at_someone_elses_model() -> (
    None
):
    """An app may publish a `ProblemDetail` of its own under that name.

    Pointing the middleware's responses at it would hand a generated client
    the wrong shape to decode, so grelmicro's goes beside it.
    """

    # Arrange
    class ProblemDetail(BaseModel):
        """A model of the app's own that happens to share the name."""

        mine: str

    app = build_app()

    @app.post("/declined", responses={402: {"model": ProblemDetail}})
    async def declined() -> dict[str, str]:
        return {"ok": "yes"}

    _document(app)

    # Act
    schema = app.openapi()
    schemas = schema["components"]["schemas"]
    content = schema["paths"]["/charge"]["post"]["responses"]["409"]["content"]

    # Assert
    assert schemas["ProblemDetail"]["properties"] == {
        "mine": {"type": "string", "title": "Mine"}
    }
    assert content["application/problem+json"]["schema"] == {
        "$ref": "#/components/schemas/GrelmicroProblemDetail"
    }
    assert "type" in schemas["GrelmicroProblemDetail"]["properties"]


def test_idempotent_requests_openapi_says_nothing_when_both_names_are_taken() -> (
    None
):
    """Naming the wrong shape is worse than naming none.

    Taking both names is a deliberate act, so the responses are still
    described and simply carry no body schema.
    """

    # Arrange
    class ProblemDetail(BaseModel):
        """The app's own, under the plain name."""

        mine: str

    class GrelmicroProblemDetail(BaseModel):
        """The app's own, under the qualified name too."""

        also_mine: str

    app = build_app()

    @app.post(
        "/declined",
        responses={
            402: {"model": ProblemDetail},
            403: {"model": GrelmicroProblemDetail},
        },
    )
    async def declined() -> dict[str, str]:
        return {"ok": "yes"}

    _document(app)

    # Act
    response = app.openapi()["paths"]["/charge"]["post"]["responses"]["409"]

    # Assert
    assert "still in flight" in response["description"]
    assert "content" not in response


def test_idempotent_requests_openapi_publishes_nothing_when_nothing_matched() -> (
    None
):
    """An app the middleware never covers gains no unreferenced component."""
    # Arrange
    app = build_app(methods=("PATCH",))
    _document(app, methods=("PATCH",))
    # Act
    schema = app.openapi()
    # Assert
    assert "ProblemDetail" not in schema.get("components", {}).get(
        "schemas", {}
    )


def test_idempotent_requests_openapi_leaves_other_methods_alone() -> None:
    """A method the middleware ignores keeps its schema untouched."""
    # Arrange
    app = _documented_app()
    # Act
    operation = app.openapi()["paths"]["/read"]["get"]
    # Assert
    assert not [
        p for p in operation.get("parameters", []) if p["in"] == "header"
    ]
    assert "409" not in operation["responses"]


def test_idempotent_requests_openapi_keeps_a_declared_header() -> None:
    """An operation that declares the header keeps its own declaration."""
    # Arrange
    app = _documented_app()
    # Act
    parameters = app.openapi()["paths"]["/declared"]["post"]["parameters"]
    headers = [p for p in parameters if p["in"] == "header"]
    # Assert
    assert len(headers) == 1
    assert headers[0]["required"] is True


def test_idempotent_requests_openapi_keeps_the_validation_error_schema() -> (
    None
):
    """The auto-generated 422 keeps its schema and gains the description."""
    # Arrange
    app = _documented_app(fingerprint_body=True)
    # Act
    # `/declared` validates a required header, so FastAPI generates a 422.
    response = app.openapi()["paths"]["/declared"]["post"]["responses"]["422"]
    # Assert
    assert "application/json" in response["content"]
    assert "Validation Error" in response["description"]
    assert "different request payload" in response["description"]


def test_idempotent_requests_openapi_is_stable_across_calls() -> None:
    """Rebuilding the schema does not duplicate the injected entries."""
    # Arrange
    app = _documented_app(fingerprint_body=True)
    # Act
    first = json.dumps(app.openapi())
    cached = json.dumps(app.openapi())  # served from the cache, annotated once
    app.openapi_schema = None
    rebuilt = json.dumps(app.openapi())  # regenerated from the routes
    # Assert
    assert cached == first
    assert rebuilt == first


def test_idempotent_requests_openapi_marks_a_required_key() -> None:
    """`require_key` makes the documented parameter required."""
    # Arrange
    app = _documented_app(require_key=True)
    # Act
    parameters = app.openapi()["paths"]["/charge"]["post"]["parameters"]
    header = next(p for p in parameters if p["in"] == "header")
    # Assert
    assert header["required"] is True


def test_idempotent_requests_openapi_covers_a_custom_method() -> None:
    """A method the middleware covers is annotated, standard or not."""
    # Arrange
    app = build_app(methods=("POST", "PURGE"))

    async def purge() -> dict[str, bool]:
        return {"purged": True}

    app.add_api_route("/thing", purge, methods=["PURGE"])
    _document(app, methods=("POST", "PURGE"))
    # Act
    operation = app.openapi()["paths"]["/thing"]["purge"]
    # Assert
    assert [p["name"] for p in operation["parameters"]] == ["Idempotency-Key"]
    assert "409" in operation["responses"]


def test_idempotent_requests_openapi_gives_each_operation_its_own_parameter() -> (
    None
):
    """Editing one injected parameter never edits another operation's."""
    # Arrange
    app = _documented_app()
    schema = app.openapi()
    # Act
    charge = schema["paths"]["/charge"]["post"]["parameters"][-1]
    created = schema["paths"]["/created"]["post"]["parameters"][-1]
    charge["description"] = "edited"
    # Assert
    assert created["description"] != "edited"


def test_a_trailing_newline_never_replays_past_a_route_dependency() -> None:
    """Starlette routes `/private` and a final newline to `/private`, gate included."""
    # Arrange
    app = _registered_app()

    async def authenticate(
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> None:
        if x_api_key != "expected":
            raise HTTPException(status_code=HTTP_401_UNAUTHORIZED)

    @app.post("/private", dependencies=[Depends(authenticate)])
    async def private() -> dict[str, str]:
        return {"private": "value"}

    # Act
    with TestClient(app) as client:
        authorized = client.post(
            "/private%0A", headers={**KEY, "X-API-Key": "expected"}
        )
        unauthenticated = client.post("/private%0A", headers=KEY)

    # Assert
    assert authorized.status_code == (
        HTTP_200_OK if NEWLINE_MATCHES_ROUTE else HTTP_404_NOT_FOUND
    )
    assert unauthenticated.status_code == (
        HTTP_401_UNAUTHORIZED if NEWLINE_MATCHES_ROUTE else HTTP_404_NOT_FOUND
    )
    assert "idempotent-replayed" not in unauthenticated.headers


async def _ok_app(_scope: Scope, _receive: Receive, send: Send) -> None:
    """Answer every request with an empty JSON body."""
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


async def test_middleware_in_an_app_without_a_cache_names_registering_it() -> (
    None
):
    """An open app with no Cache is told to register one, not to open it."""
    # Arrange
    middleware = IdempotentRequestsMiddleware(
        _ok_app, idempotency=Idempotency("http", ttl=60), fingerprint_body=False
    )

    # Act
    async with Grelmicro():
        with pytest.raises(OutOfContextError) as error:
            await _drive(middleware, [{"type": "http.request", "body": b""}])

    # Assert
    msg = str(error.value)
    assert "Register a Cache component" in msg
    assert "micro.install" not in msg


async def test_middleware_on_a_closed_cache_backend_keeps_its_error() -> None:
    """A cache backend that is not open reports itself, not a wiring miss."""
    # Arrange
    provider = SQLiteProvider(":memory:")
    cache = TTLCache(backend=SQLiteCacheAdapter(provider=provider))
    middleware = IdempotentRequestsMiddleware(
        _ok_app,
        idempotency=Idempotency("http", ttl=60, cache=cache),
        fingerprint_body=False,
    )

    # Act
    with pytest.raises(OutOfContextError) as error:
        await _drive(middleware, [{"type": "http.request", "body": b""}])

    # Assert
    assert "SQLiteProvider is not open" in str(error.value)
    assert "resolved no cache backend" not in str(error.value)


async def test_middleware_passes_through_a_miss_on_another_component() -> None:
    """Only a miss on the cache is reworded as a cache miss."""
    # Arrange
    miss = _AmbientMissError(
        "Lock('x') resolved no backend.",
        key=("coordination", "default"),
        bound=True,
    )
    idempotency = Idempotency("http", ttl=60)
    middleware = IdempotentRequestsMiddleware(
        _ok_app, idempotency=idempotency, fingerprint_body=False
    )

    # Act
    with (
        patch.object(
            type(idempotency("key-1")), "__aenter__", side_effect=miss
        ),
        pytest.raises(OutOfContextError) as error,
    ):
        await _drive(middleware, [{"type": "http.request", "body": b""}])

    # Assert
    assert error.value is miss
