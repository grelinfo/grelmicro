"""`IdempotentRequests` with a Postgres source, with no database.

Construction, the key functions, the stored format, the setup checks on
every framework, and each answer the middleware gives before a
transaction exists.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, cast
from unittest.mock import MagicMock

import asyncpg
import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from litestar import Litestar, asgi, post
from litestar.config.compression import CompressionConfig
from litestar.di import NamedDependency, Provide
from litestar.middleware import DefineMiddleware
from litestar.response import Stream
from litestar.testing import TestClient as LitestarTestClient
from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from grelmicro import Grelmicro
from grelmicro._component import answering_middleware
from grelmicro.cache import TTLCache
from grelmicro.errors import SettingsValidationError
from grelmicro.http import (
    AuthenticatedRequests,
    ConditionalRequests,
    IdempotencyMiddleware,
    IdempotentRequests,
    IdempotentRequestsConfig,
    TransactionUnavailableError,
    caller_scoped,
    route_scoped,
)
from grelmicro.http._idempotency import _default_storage_key
from grelmicro.http._idempotency_transaction import (
    RECORD_VERSION,
    TransactionIdempotencyMiddleware,
    UnreadableRecordError,
    _unstorable,
    decode_record,
    encode_record,
)
from grelmicro.http._routes import RouteDeclaration
from grelmicro.http._transaction import HeldResponse
from grelmicro.http._transaction_checks import Reach, refuse_transaction_routes
from grelmicro.idempotency import Idempotency, IdempotencyStateError
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyKeyFunctionError,
    IdempotencyWaitTimeoutError,
)
from grelmicro.idempotency.postgres import (
    PostgresIdempotencyAdapter,
    mark_claimed,
    unmark_claimed,
)
from grelmicro.integrations.fastapi import TransactionConnection
from grelmicro.integrations.litestar import (
    transaction_connection as litestar_connection,
)
from grelmicro.integrations.starlette import (
    transaction_connection as starlette_connection,
)
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from tests._logs import records_of
from tests._postgres import mock_pool
from tests.security.jwt_signing import Signer

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator

pytestmark = [pytest.mark.timeout(10)]

URL = "postgresql://user:password@localhost:5432/app"


def _provider(pool: Any = None) -> PostgresProvider:  # noqa: ANN401
    """Return a provider that never opens a connection of its own."""
    return PostgresProvider.from_client(
        pool or MagicMock(spec=asyncpg.Pool), table_names="prefixed"
    )


def _component(source: Any = None, **kwargs: Any) -> IdempotentRequests:  # noqa: ANN401
    """Return the source form with route scope."""
    kwargs.setdefault("key", route_scoped)
    return IdempotentRequests(
        source if source is not None else _provider(), **kwargs
    )


class TestConstruction:
    """What the constructor takes and refuses with a source."""

    def test_builds_its_store_from_a_provider(self) -> None:
        """A provider gives a store bound to it, opened with the app."""
        # Arrange
        provider = _provider()

        # Act
        component = _component(provider)

        # Assert
        assert isinstance(component.backend, PostgresIdempotencyAdapter)
        assert component.backend.provider is provider
        assert component.idempotency.name == "http"
        assert component.asgi_innermost
        assert (
            component.asgi_middleware()[0] is TransactionIdempotencyMiddleware
        )

    def test_shares_a_store_already_built(self) -> None:
        """An adapter is used as it is."""
        # Arrange
        store = _provider().idempotency_backend(table_name="http_records")

        # Act
        component = _component(store)

        # Assert
        assert component.backend is store

    def test_builds_a_provider_class(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The provider class is built from the environment, as `Outbox` does."""
        # Arrange
        monkeypatch.setenv("POSTGRES_URL", URL)

        # Act
        component = _component(PostgresProvider)

        # Assert
        assert isinstance(component.backend, PostgresIdempotencyAdapter)
        assert isinstance(component.backend.provider, PostgresProvider)

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param(RedisProvider("redis://localhost:6379/0"), id="redis"),
            pytest.param(object(), id="object"),
        ],
    )
    def test_refuses_a_source_that_is_not_postgres(
        self, source: object
    ) -> None:
        """The error names the sources it takes."""
        with pytest.raises(TypeError, match="PostgresProvider"):
            _component(source)

    def test_refuses_a_provider_on_a_sqlalchemy_engine(self) -> None:
        """A provider built with `from_engine` has no asyncpg connection."""
        # Arrange
        from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415

        engine = create_async_engine("postgresql+asyncpg://u:p@localhost/db")
        provider = PostgresProvider.from_engine(engine)

        # Act / Assert
        with pytest.raises(TypeError, match="from_engine"):
            _component(provider)

    def test_refuses_a_missing_key(self) -> None:
        """`key=` is required, and the error names both ready functions."""
        with pytest.raises(TypeError, match=r"route_scoped.*caller_scoped"):
            IdempotentRequests(_provider())

    @pytest.mark.parametrize(
        "kwargs",
        [
            pytest.param({"cache": MagicMock()}, id="cache"),
            pytest.param({"skip": lambda response: False}, id="skip"),  # noqa: ARG005
        ],
    )
    def test_refuses_cache_and_skip(self, kwargs: dict[str, Any]) -> None:
        """Neither has a meaning on the table."""
        with pytest.raises(TypeError, match=next(iter(kwargs))):
            _component(**kwargs)

    def test_refuses_an_explicit_unfingerprinted_body(self) -> None:
        """`fingerprint_body=False` is refused, `True` is accepted."""
        _component(fingerprint_body=True)
        with pytest.raises(SettingsValidationError, match="fingerprint_body"):
            _component(fingerprint_body=False)

    def test_refuses_a_max_wait(self) -> None:
        """A duplicate gets `409` at once, so a wait is refused."""
        with pytest.raises(SettingsValidationError, match="max_wait"):
            _component(max_wait=1.0)

    @pytest.mark.parametrize(
        ("variable", "field"),
        [
            ("GREL_IDEMPOTENT_REQUESTS_MAX_WAIT", "max_wait"),
            ("GREL_IDEMPOTENT_REQUESTS_FINGERPRINT_BODY", "fingerprint_body"),
        ],
    )
    def test_refuses_the_same_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, variable: str, field: str
    ) -> None:
        """An environment variable counts as an explicit value."""
        # Arrange
        monkeypatch.setenv(variable, "false" if "BODY" in variable else "2")

        # Act / Assert
        with pytest.raises(SettingsValidationError, match=field):
            _component(env_load=True)

    def test_from_config_takes_the_default_config(self) -> None:
        """The default config holds no explicit `max_wait`, so it works."""
        # Act
        component = IdempotentRequests.from_config(
            IdempotentRequestsConfig(),
            source=_provider(),
            key=route_scoped,
            ttl=timedelta(hours=1),
        )

        # Assert
        assert component.backend is not None
        assert component.idempotency._config.ttl == timedelta(hours=1)

    def test_from_config_without_a_source_keeps_the_cache(self) -> None:
        """`from_config(config)` works unchanged."""
        component = IdempotentRequests.from_config(
            IdempotentRequestsConfig(fingerprint_body=True)
        )
        assert component.backend is component.idempotency._get_cache()
        assert not component.asgi_innermost
        assert component.asgi_middleware()[0] is IdempotencyMiddleware

    @pytest.mark.parametrize("key", [route_scoped, caller_scoped])
    def test_ready_keys_need_a_source(self, key: Any) -> None:  # noqa: ANN401
        """The cache form refuses `route_scoped` and `caller_scoped`, on both doors."""
        with pytest.raises(TypeError, match=r"with a source.*key="):
            IdempotentRequests(key=key, fingerprint_body=True)
        with pytest.raises(TypeError, match=r"with a source.*key="):
            IdempotentRequests.from_config(
                IdempotentRequestsConfig(fingerprint_body=True), key=key
            )
        with pytest.raises(TypeError, match=r"with a source.*key="):
            IdempotencyMiddleware(
                MagicMock(),
                idempotency=Idempotency("http"),
                key=key,
                fingerprint_body=True,
            )

    def test_cache_form_backend_is_its_cache(self) -> None:
        """Like `Outbox.backend`, the cache form names the store its records live in."""
        component = IdempotentRequests(fingerprint_body=True)
        assert isinstance(component.backend, TTLCache)
        assert component.backend is component.idempotency._get_cache()

    def test_pool_timeout_needs_a_source(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`pool_timeout` is refused on the cache, in code or the environment."""
        assert _component(pool_timeout=1.0).backend is not None
        with pytest.raises(SettingsValidationError, match="pool_timeout"):
            IdempotentRequests(fingerprint_body=True, pool_timeout=1.0)
        monkeypatch.setenv("GREL_IDEMPOTENT_REQUESTS_POOL_TIMEOUT", "1")
        with pytest.raises(SettingsValidationError, match="pool_timeout"):
            IdempotentRequests(fingerprint_body=True, env_load=True)

    def test_answers_for_its_store_in_the_scope_check(self) -> None:
        """`requires=` is checked against the store, which every process reaches."""
        # Arrange
        component = _component(requires="cluster")

        # Act
        bindings = component._scope_bindings()

        # Assert
        assert component.requires == "cluster"
        assert len(bindings) == 1
        assert bindings[0].backend is component.backend

    def test_answers_transaction_unavailable(self) -> None:
        """An app that renders errors answers the accessor's `503` too."""
        assert TransactionUnavailableError in _component().handled_exceptions()


class TestStoreLifecycle:
    """The component opens the store, which counts its owners."""

    async def test_opens_one_cleanup_however_many_owners(self) -> None:
        """Two owners share one cleanup, stopped by the last to close."""
        # Arrange
        store = _provider(mock_pool()).idempotency_backend()
        component = _component(store)

        # Act
        async with store:
            await component.__aenter__()
            task = store._janitor_task
            await component.__aexit__(None, None, None)
            still = store._janitor_task

        # Assert
        assert task is not None
        assert still is task
        assert store._janitor_task is None

    def test_refuses_within_on_a_claimed_connection(self) -> None:
        """A request that claimed a key holds it alone."""
        # Arrange
        store = _provider().idempotency_backend()
        store._open = True
        conn = MagicMock()
        conn.is_in_transaction.return_value = True
        mark_claimed(conn)

        # Act / Assert
        try:
            with pytest.raises(IdempotencyStateError, match="one key"):
                store._connection(conn)
        finally:
            unmark_claimed(conn)
        assert store._connection(conn) is conn


class _Caller:
    """An authenticated caller, as `AuthenticatedRequests` leaves it."""

    is_authenticated = True

    def __init__(self, subject: str | None, issuer: str | None) -> None:
        """Name the caller."""
        self.subject = subject
        self.issuer = issuer


def _scope(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/orders",
        "root_path": "",
        "scheme": "https",
        "server": ("api.example.com", 443),
        "headers": [(b"host", b"api.example.com")],
        "query_string": b"",
    }
    scope.update(extra)
    return scope


class TestKeys:
    """`route_scoped` and `caller_scoped`."""

    def test_route_scoped_is_the_default_key(self) -> None:
        """The same key the cache form uses by default."""
        scope = _scope()
        assert route_scoped(scope, "k") == _default_storage_key(scope, "k")

    def test_route_scoped_keeps_routes_apart(self) -> None:
        """Two routes never share a record."""
        assert route_scoped(_scope(), "k") != route_scoped(
            _scope(path="/payments"), "k"
        )

    def test_caller_scoped_keeps_callers_apart(self) -> None:
        """Another subject or another issuer is another record."""
        # Arrange
        one = _scope(user=_Caller("alice", "https://a"))
        other = _scope(user=_Caller("bob", "https://a"))
        elsewhere = _scope(user=_Caller("alice", "https://b"))

        # Act
        keys = {caller_scoped(scope, "k") for scope in (one, other, elsewhere)}

        # Assert
        assert len(keys) == 3  # noqa: PLR2004
        assert caller_scoped(one, "k") == caller_scoped(
            _scope(user=_Caller("alice", "https://a")), "k"
        )
        assert caller_scoped(one, "k") != route_scoped(one, "k")

    def test_caller_scoped_falls_back_to_the_route(self) -> None:
        """A request with no verified caller is keyed by its route."""
        assert caller_scoped(_scope(), "k") == route_scoped(_scope(), "k")
        anonymous = _scope(user=MagicMock(is_authenticated=False))
        assert caller_scoped(anonymous, "k") == route_scoped(anonymous, "k")

    def test_caller_scoped_names_an_issuer_it_cannot_read(self) -> None:
        """A caller without an issuer string is still kept apart by subject."""
        assert caller_scoped(_scope(user=_Caller("a", None)), "k") != (
            caller_scoped(_scope(user=_Caller("b", None)), "k")
        )

    def test_caller_scoped_refuses_a_caller_with_no_subject(self) -> None:
        """A caller that names nobody cannot be kept apart."""
        with pytest.raises(IdempotencyKeyFunctionError, match="subject"):
            caller_scoped(_scope(user=_Caller(None, "https://a")), "k")


class TestRecord:
    """The stored response format."""

    @pytest.mark.parametrize(
        ("status", "headers", "body"),
        [
            (201, [(b"content-type", b"application/json")], b'{"id":1}'),
            (204, [], b""),
            (
                409,
                [(b"x-a", b""), (b"x-b", bytes(range(256)))],
                bytes(range(256)),
            ),
        ],
    )
    def test_round_trips(
        self, status: int, headers: list[tuple[bytes, bytes]], body: bytes
    ) -> None:
        """What is written reads back byte for byte."""
        record = encode_record(status, headers, body)
        assert record[0] == RECORD_VERSION
        assert decode_record(record) == (status, headers, body)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(b"", id="empty"),
            pytest.param(bytes((2,)) + b"rest", id="another version"),
            pytest.param(bytes((1, 0)), id="cut in the status"),
            pytest.param(
                encode_record(200, [(b"name", b"value")], b"")[:-3],
                id="cut in a header",
            ),
        ],
    )
    def test_refuses_what_it_cannot_read(self, record: bytes) -> None:
        """Another version, or a record cut short, is unreadable."""
        with pytest.raises(UnreadableRecordError):
            decode_record(record)


class _Acquire:
    """What `pool.acquire()` returns: awaitable, or an async context manager."""

    def __init__(self, pool: _Pool, timeout: float) -> None:
        self._pool = pool
        self._timeout = timeout

    def __await__(self) -> Any:  # noqa: ANN401
        return self._get().__await__()

    async def _get(self) -> Any:  # noqa: ANN401
        self._pool.timeouts.append(self._timeout)
        if self._pool.exhausted:
            raise TimeoutError
        return self._pool.conn

    async def __aenter__(self) -> Any:  # noqa: ANN401
        return await self._get()

    async def __aexit__(self, *exc: object) -> None:
        return None


class _Transaction:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def start(self) -> None:
        self._log.append("begin")

    async def rollback(self) -> None:
        self._log.append("rollback")


class _Conn:
    def __init__(self) -> None:
        self.log: list[str] = []

    def transaction(self) -> _Transaction:
        return _Transaction(self.log)

    async def execute(self, query: str) -> str:
        self.log.append(query.lower())
        return query


class _Pool:
    """A pool handing out one fake connection."""

    def __init__(self) -> None:
        self.conn = _Conn()
        self.exhausted = False
        self.timeouts: list[float] = []

    def acquire(self, *, timeout: float) -> _Acquire:
        return _Acquire(self, timeout)

    async def release(self, conn: _Conn) -> None:
        conn.log.append("release")


class _Store:
    """Stands in for what the middleware calls on the adapter."""

    def __init__(self) -> None:
        self.found: tuple[str | None, bytes] | None = None
        self.claim: BaseException | bytes | None = None
        self.stored: list[bytes] = []

    async def peek(self, conn: Any, name: str, key: str) -> Any:  # noqa: ANN401, ARG002
        return self.found

    async def claim_key(self, conn: Any, **kwargs: Any) -> bytes | None:  # noqa: ANN401, ARG002
        if isinstance(self.claim, BaseException):
            raise self.claim
        return self.claim

    async def store(self, conn: Any, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        self.stored.append(kwargs["response"])


class _Serialization(Exception):  # noqa: N818
    sqlstate = "40001"


class _Unknown(Exception):  # noqa: N818
    sqlstate = "23505"


FINGERPRINT_OF_EMPTY = (
    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
)
"""The SHA-256 of an empty body."""


class Harness:
    """A Starlette app wired with the source form, on a fake pool and store."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> None:  # noqa: ANN401
        """Build the app."""
        self.pool = _Pool()
        self.fake = _Store()
        provider = _provider()
        store = provider.idempotency_backend()
        kwargs.setdefault("include", ("/orders",))
        component = _component(store, **kwargs)
        self.passed = 0
        monkeypatch.setattr(store, "_provider", MagicMock(client=self.pool))
        monkeypatch.setattr(store, "_peek", self.fake.peek)
        monkeypatch.setattr(store, "_claim", self.fake.claim_key)
        monkeypatch.setattr(store, "_store", self.fake.store)
        self.ran = 0

        async def endpoint(request: Any) -> JSONResponse:  # noqa: ANN401
            await request.body()
            await starlette_connection(request)
            self.ran += 1
            return JSONResponse({"ran": self.ran}, status_code=201)

        async def other(request: Any) -> PlainTextResponse:  # noqa: ANN401, ARG001
            self.passed += 1
            return PlainTextResponse("other")

        self.micro = Grelmicro(uses=[component])
        self.app = Starlette(
            routes=[
                Route("/orders", endpoint, methods=["POST", "PUT", "HEAD"]),
                Route("/other", other, methods=["POST"]),
            ]
        )
        self.micro.install(self.app)

    async def post(
        self,
        key: str | None = "k",
        body: bytes = b"",
        method: str = "POST",
        path: str = "/orders",
    ) -> httpx.Response:
        """Send one request."""
        headers = {} if key is None else {"Idempotency-Key": key}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
        ) as client:
            return await client.request(
                method, path, content=body, headers=headers
            )


class TestMiddleware:
    """What the middleware answers around the transaction."""

    @pytest.fixture
    def harness(self, monkeypatch: pytest.MonkeyPatch) -> Harness:
        """Return the app on a fake store."""
        return Harness(monkeypatch)

    async def test_runs_and_stores_a_first_request(
        self, harness: Harness
    ) -> None:
        """The claim holds, the route runs, the response is stored and committed."""
        # Act
        response = await harness.post()

        # Assert
        assert response.status_code == 201  # noqa: PLR2004
        assert response.json() == {"ran": 1}
        assert harness.pool.conn.log == ["begin", "commit", "release"]
        status, headers, body = decode_record(harness.fake.stored[0])
        assert (status, body) == (201, b'{"ran":1}')
        assert all(name != b"content-length" for name, _ in headers)

    async def test_replays_a_live_record(self, harness: Harness) -> None:
        """A stored record replays without a transaction or a run."""
        # Arrange
        harness.fake.found = (
            FINGERPRINT_OF_EMPTY,
            encode_record(201, [(b"x-order", b"7")], b"stored"),
        )

        # Act
        response = await harness.post()

        # Assert
        assert response.status_code == 201  # noqa: PLR2004
        assert response.content == b"stored"
        assert response.headers["idempotent-replayed"] == "true"
        assert response.headers["x-order"] == "7"
        assert harness.ran == 0
        assert harness.pool.conn.log == []

    async def test_refuses_a_live_record_of_another_body(
        self, harness: Harness
    ) -> None:
        """A key stored with another body answers `422`."""
        harness.fake.found = ("other", encode_record(201, [], b""))
        response = await harness.post()
        assert response.status_code == 422  # noqa: PLR2004
        assert harness.ran == 0

    async def test_refuses_a_record_it_cannot_read(
        self, harness: Harness, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A record in another format answers `503` and never runs the route."""
        # Arrange
        harness.fake.found = (FINGERPRINT_OF_EMPTY, bytes((9,)))

        # Act
        with caplog.at_level(logging.ERROR):
            response = await harness.post()

        # Assert
        assert response.status_code == 503  # noqa: PLR2004
        assert response.headers["retry-after"] == "1"
        assert harness.ran == 0
        assert records_of(caplog, "grelmicro")

    async def test_answers_503_when_the_replay_read_waits_too_long(
        self, harness: Harness
    ) -> None:
        """No connection for the read, nothing runs."""
        harness.pool.exhausted = True
        response = await harness.post()
        assert response.status_code == 503  # noqa: PLR2004
        assert "transaction-unavailable" in response.text

    async def test_answers_503_when_the_claim_waits_too_long(
        self, harness: Harness, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The read got a connection, the transaction did not."""
        # Arrange
        reads = 0

        async def peek(conn: Any, name: str, key: str) -> None:  # noqa: ANN401, ARG001
            nonlocal reads
            reads += 1
            harness.pool.exhausted = True

        monkeypatch.setattr(harness.fake, "peek", peek)
        component = cast("IdempotentRequests", harness.micro.components[0])
        monkeypatch.setattr(component.backend, "_peek", peek)

        # Act
        response = await harness.post()

        # Assert
        assert reads == 1
        assert response.status_code == 503  # noqa: PLR2004

    @pytest.mark.parametrize(
        ("raised", "status"),
        [
            pytest.param(
                IdempotencyWaitTimeoutError(name="http", key="k", timeout=0),
                409,
                id="in flight",
            ),
            pytest.param(
                IdempotencyConflictError(name="http", key="k"), 422, id="reused"
            ),
            pytest.param(_Serialization(), 409, id="serialization"),
        ],
    )
    async def test_answers_a_claim_that_fails(
        self, harness: Harness, raised: BaseException, status: int
    ) -> None:
        """The claim rolls back and answers without running the route."""
        # Arrange
        harness.fake.claim = raised

        # Act
        response = await harness.post()

        # Assert
        assert response.status_code == status
        assert harness.ran == 0
        assert harness.pool.conn.log == ["begin", "rollback", "release"]
        if status == 409:  # noqa: PLR2004
            assert response.headers["retry-after"] == "1"

    @pytest.mark.parametrize(
        "raised",
        [
            pytest.param(_Unknown(), id="error"),
            pytest.param(asyncio.CancelledError(), id="cancel"),
        ],
    )
    async def test_rolls_back_a_claim_that_raises(
        self, harness: Harness, raised: BaseException
    ) -> None:
        """Anything else the claim raises rolls back and goes on."""
        harness.fake.claim = raised
        with pytest.raises(type(raised)):
            await harness.post()
        assert harness.pool.conn.log == ["begin", "rollback", "release"]

    async def test_replays_a_record_committed_after_the_read(
        self, harness: Harness
    ) -> None:
        """The claim found a record committed meanwhile: replay it."""
        harness.fake.claim = encode_record(200, [], b"meanwhile")
        response = await harness.post()
        assert response.content == b"meanwhile"
        assert response.headers["idempotent-replayed"] == "true"
        assert harness.pool.conn.log == ["begin", "rollback", "release"]

    @pytest.mark.parametrize(
        ("key", "detail"),
        [("x" * 256, "longer than"), ("café", "character")],
    )
    async def test_refuses_a_malformed_key(
        self, harness: Harness, key: str, detail: str
    ) -> None:
        """A key it cannot carry answers `400`."""
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=harness.app),
            base_url="http://test",
        ) as client:
            response = await client.post(
                "/orders", headers=[(b"idempotency-key", key.encode())]
            )
        assert response.status_code == 400  # noqa: PLR2004
        assert detail in response.text

    async def test_refuses_a_body_over_the_cap(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A body over `max_body_size` answers `413` before any connection."""
        harness = Harness(monkeypatch, max_body_size=4)
        response = await harness.post(body=b"too large")
        assert response.status_code == 413  # noqa: PLR2004
        assert harness.pool.timeouts == []

    async def test_requires_a_key_when_asked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No key on a route that requires one answers `400`."""
        harness = Harness(monkeypatch, require_key=True)
        response = await harness.post(key=None)
        assert response.status_code == 400  # noqa: PLR2004
        assert harness.pool.timeouts == []

    async def test_runs_a_keyless_request_in_a_transaction(
        self, harness: Harness
    ) -> None:
        """Nothing is stored, and the work commits."""
        response = await harness.post(key=None)
        assert response.status_code == 201  # noqa: PLR2004
        assert harness.fake.stored == []
        assert harness.pool.conn.log == ["begin", "commit", "release"]

    async def test_passes_a_method_it_does_not_cover(
        self, harness: Harness, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A method outside `methods` has no transaction to hand out."""
        from grelmicro.errors import OutOfContextError  # noqa: PLC0415

        with caplog.at_level(logging.ERROR), pytest.raises(OutOfContextError):
            await harness.post(method="PUT")
        assert any(
            "/orders" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    async def test_says_nothing_to_a_client_that_left_mid_body(
        self, harness: Harness
    ) -> None:
        """A body that never ended takes no connection and gets no answer."""
        # Arrange
        sent: list[Any] = []
        messages = iter(
            [
                {"type": "http.request", "body": b"a", "more_body": True},
                {"type": "http.disconnect"},
            ]
        )

        async def receive() -> Any:  # noqa: ANN401
            return next(messages)

        async def send(message: Any) -> None:  # noqa: ANN401
            sent.append(message)

        # Act
        await harness.app(
            {
                "type": "http",
                "method": "POST",
                "path": "/orders",
                "raw_path": b"/orders",
                "root_path": "",
                "scheme": "http",
                "query_string": b"",
                "server": ("test", 80),
                "headers": [(b"host", b"test"), (b"idempotency-key", b"k")],
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
            },
            receive,
            send,
        )

        # Assert
        assert sent == []
        assert harness.pool.timeouts == []

    async def test_passes_a_path_it_does_not_cover(
        self, harness: Harness
    ) -> None:
        """A route outside `include` runs with no transaction and no claim."""
        response = await harness.post(path="/other")
        assert response.text == "other"
        assert harness.passed == 1
        assert harness.pool.timeouts == []

    async def test_a_head_replay_carries_no_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A replayed `HEAD` sends the headers alone."""
        # Arrange
        harness = Harness(monkeypatch, methods=("HEAD", "POST"))
        harness.fake.found = (
            FINGERPRINT_OF_EMPTY,
            encode_record(200, [], b"body"),
        )

        # Act
        response = await harness.post(method="HEAD")

        # Assert
        assert response.status_code == 200  # noqa: PLR2004
        assert response.content == b""


class TestSetupChecks:
    """What install and the app's startup refuse, framework by framework."""

    def test_refuses_two_components_on_one_route(self) -> None:
        """A cache form beside a source on one route is refused, naming both."""
        # Arrange
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        micro = Grelmicro(
            uses=[
                IdempotentRequests(fingerprint_body=True, name="cache"),
                _component(name="table"),
            ]
        )

        # Act / Assert
        with pytest.raises(RuntimeError, match=r"POST /orders.*cache.*table"):
            micro.install(app)

    def test_refuses_a_route_added_after_install_at_startup(self) -> None:
        """A route declared after `install` is checked when the app starts."""
        # Arrange
        micro = Grelmicro(
            uses=[
                IdempotentRequests(fingerprint_body=True, name="cache"),
                _component(name="table"),
            ]
        )
        app = FastAPI()
        micro.install(app)

        @app.post("/orders")
        async def create() -> None: ...

        # Act / Assert
        with pytest.raises(RuntimeError, match="POST /orders"), TestClient(app):
            pass

    def test_lets_disjoint_components_through(self) -> None:
        """Two components on different routes install."""
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        @app.post("/legacy")
        async def legacy() -> None: ...

        micro = Grelmicro(
            uses=[
                IdempotentRequests(
                    fingerprint_body=True, name="cache", include=("/legacy",)
                ),
                _component(name="table", include=("/orders",)),
            ]
        )
        micro.install(app)

    def test_refuses_caller_scoped_without_authentication(self) -> None:
        """No caller is ever verified, so every caller shares a record."""
        app = FastAPI()
        micro = Grelmicro(uses=[_component(key=caller_scoped)])
        with pytest.raises(RuntimeError, match="AuthenticatedRequests"):
            micro.install(app)

    def test_refuses_route_scoped_behind_authentication(self) -> None:
        """A route requiring a caller needs `caller_scoped`."""
        # Arrange
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        micro = Grelmicro(uses=[_authentication(), _component()])

        # Act / Assert
        with pytest.raises(RuntimeError, match="caller_scoped"):
            micro.install(app)

    def test_lets_route_scoped_on_an_excluded_path_through(self) -> None:
        """A path authentication leaves alone takes no credential."""
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        micro = Grelmicro(
            uses=[_authentication(exclude=("/orders",)), _component()]
        )
        micro.install(app)

    def test_lets_caller_scoped_behind_authentication_through(self) -> None:
        """The pair the design names installs."""
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        micro = Grelmicro(
            uses=[_authentication(), _component(key=caller_scoped)]
        )
        micro.install(app)

    def test_refuses_a_mount_it_cannot_walk_into(self) -> None:
        """A covered path that reaches an opaque app is refused."""

        # Arrange
        async def opaque(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
            """An ASGI app grelmicro cannot read."""  # noqa: D401

        app = Starlette(routes=[Mount("/legacy", app=opaque)])
        micro = Grelmicro(uses=[_component()])

        # Act / Assert
        with pytest.raises(RuntimeError, match=r"mount at /legacy.*exclude"):
            micro.install(app)

    @pytest.mark.parametrize("framework", ["fastapi", "starlette"])
    def test_lets_a_static_files_mount_through(
        self, framework: str, tmp_path: Path
    ) -> None:
        """Static files answer only `GET` and `HEAD`, which no source covers here."""
        # Arrange
        static = StaticFiles(directory=tmp_path)
        app: Any
        if framework == "fastapi":
            app = FastAPI()
            app.mount("/static", static)
        else:
            app = Starlette(routes=[Mount("/static", app=static)])

        # Act / Assert
        Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_static_files_mount_a_covered_method_reaches(
        self, tmp_path: Path
    ) -> None:
        """Covering `GET` on static files is refused, as for any mount."""
        app = Starlette(
            routes=[Mount("/static", app=StaticFiles(directory=tmp_path))]
        )
        micro = Grelmicro(uses=[_component(methods=("POST", "GET"))])
        with pytest.raises(RuntimeError, match="mount at /static"):
            micro.install(app)

    def test_lets_an_excluded_mount_through(self) -> None:
        """`exclude=` is the fix the message names."""

        async def opaque(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
            """An ASGI app grelmicro cannot read."""  # noqa: D401

        app = Starlette(routes=[Mount("/legacy", app=opaque)])
        Grelmicro(uses=[_component(exclude=("/legacy/*",))]).install(app)

    def test_refuses_a_declared_stream(self) -> None:
        """A FastAPI route whose response class streams is refused."""
        app = FastAPI()

        @app.post("/orders", response_class=StreamingResponse)
        async def create() -> StreamingResponse:
            return StreamingResponse(iter(()))

        micro = Grelmicro(uses=[_component()])
        with pytest.raises(RuntimeError, match="streaming"):
            micro.install(app)

    def test_refuses_a_yielding_endpoint(self) -> None:
        """An endpoint that yields streams its response."""
        app = FastAPI()

        @app.post("/orders")
        async def create() -> Any:  # noqa: ANN401
            yield b"chunk"

        micro = Grelmicro(uses=[_component()])
        with pytest.raises(RuntimeError, match="streaming"):
            micro.install(app)

    def test_refuses_the_connection_on_an_uncovered_route(self) -> None:
        """`TransactionConnection` needs a source covering its method."""
        # Arrange
        app = FastAPI()

        @app.put("/orders")
        async def update(conn: TransactionConnection) -> None: ...

        micro = Grelmicro(uses=[_component()])

        # Act / Assert
        with pytest.raises(
            RuntimeError, match=r"PUT /orders.*TransactionConnection"
        ):
            micro.install(app)

    def test_refuses_the_connection_with_no_component(self) -> None:
        """No component at all still refuses the accessor."""
        app = FastAPI()

        @app.post("/orders")
        async def create(conn: TransactionConnection) -> None: ...

        with pytest.raises(RuntimeError, match="no IdempotentRequests"):
            Grelmicro().install(app)

    def test_refuses_the_connection_on_a_websocket(self) -> None:
        """A websocket route has no transaction."""
        app = FastAPI()

        @app.websocket("/live")
        async def live(conn: TransactionConnection) -> None: ...

        with pytest.raises(RuntimeError, match="its requests"):
            Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_sync_endpoint(self) -> None:
        """A sync endpoint cannot use an asyncpg connection."""
        app = FastAPI()

        @app.post("/orders")
        def create(conn: TransactionConnection) -> None: ...

        with pytest.raises(RuntimeError, match="sync"):
            Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_sync_dependency(self) -> None:
        """A sync dependency taking the connection is refused."""
        app = FastAPI()

        @app.post("/orders")
        async def create(
            repo: Annotated[object, Depends(repository)],
        ) -> None: ...

        with pytest.raises(RuntimeError, match=r"repository.*sync"):
            Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_default_scope_yield_dependency(self) -> None:
        """Its code after yield would run on a released connection."""
        app = FastAPI()

        @app.post("/orders")
        async def create(_: Annotated[None, Depends(audit)]) -> None: ...

        with pytest.raises(RuntimeError, match='scope="function"'):
            Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_yield_dependency_one_step_removed(self) -> None:
        """A unit of work whose repository takes the connection is refused too."""
        app = FastAPI()

        @app.post("/orders")
        async def create(_: Annotated[None, Depends(unit_of_work)]) -> None: ...

        with pytest.raises(
            RuntimeError, match=r"unit_of_work.*scope=\"function\""
        ):
            Grelmicro(uses=[_component()]).install(app)

    def test_refuses_a_sync_yield_dependency_one_step_removed(self) -> None:
        """A sync generator above the connection runs its teardown late as well."""
        app = FastAPI()

        @app.post("/orders")
        async def create(_: Annotated[None, Depends(sync_unit)]) -> None: ...

        with pytest.raises(
            RuntimeError, match=r"sync_unit.*scope=\"function\""
        ):
            Grelmicro(uses=[_component()]).install(app)

    def test_lets_a_function_scope_unit_of_work_through(self) -> None:
        """The fix the message names installs, and a yield dependency without the connection too."""
        app = FastAPI()

        @app.post("/orders")
        async def create(
            _: Annotated[None, Depends(unit_of_work, scope="function")],
            __: Annotated[None, Depends(plain_session)],
        ) -> None: ...

        Grelmicro(uses=[_component()]).install(app)

    def test_lets_a_function_scope_yield_dependency_through(self) -> None:
        """The fix the message names installs, as does an async callable."""
        app = FastAPI()

        @app.post("/orders")
        async def create(
            _: Annotated[None, Depends(audit, scope="function")],
            repo: Annotated[object, Depends(Repository())],
            tasks: BackgroundTasks,
        ) -> None: ...

        Grelmicro(uses=[_component()]).install(app)

    def test_reads_the_connection_as_a_plain_value(self) -> None:
        """A route taking only the connection runs no check of its own."""
        from grelmicro.integrations.fastapi import (  # noqa: PLC0415
            route_declarations,
        )

        app = FastAPI()

        @app.post("/orders")
        async def create(conn: TransactionConnection) -> None: ...

        Grelmicro(uses=[_component()]).install(app)
        (declaration,) = [
            found
            for found in route_declarations(app)
            if found.path == "/orders"
        ]
        assert not declaration.own_checks

    def test_places_the_transaction_innermost(self) -> None:
        """Registered first, it still runs after every other layer."""
        # Arrange
        component = _component()
        micro = Grelmicro(uses=[component, ConditionalRequests()])
        app = Starlette()

        # Act
        micro.install(app)
        order = [entry.cls for entry in app.user_middleware]

        # Assert
        assert order[-1] is TransactionIdempotencyMiddleware
        answering = [cls for cls, _ in answering_middleware(micro.components)]
        assert answering[-1] is TransactionIdempotencyMiddleware

    def test_describes_the_transaction_in_the_schema(self) -> None:
        """The schema names the fingerprint refusals and the `503`."""
        app = FastAPI()

        @app.post("/orders")
        async def create() -> None: ...

        Grelmicro(uses=[_component()]).install(app)
        responses = app.openapi()["paths"]["/orders"]["post"]["responses"]
        assert {"409", "413", "422", "503"} <= set(responses)


def repository(conn: TransactionConnection) -> object:
    """A sync dependency taking the connection."""  # noqa: D401
    return conn


async def audit(conn: TransactionConnection) -> AsyncIterator[None]:
    """A yield dependency taking the connection."""  # noqa: D401
    del conn
    yield


async def get_repository(conn: TransactionConnection) -> object:
    """An async dependency taking the connection."""  # noqa: D401
    return conn


async def unit_of_work(
    repo: Annotated[object, Depends(get_repository)],
) -> AsyncIterator[None]:
    """A yield dependency one step removed from the connection."""  # noqa: D401
    del repo
    yield


def sync_unit(
    repo: Annotated[object, Depends(get_repository)],
) -> Iterator[None]:
    """A sync yield dependency one step removed from the connection."""  # noqa: D401
    del repo
    yield


async def plain_session() -> AsyncIterator[None]:
    """A yield dependency that never takes the connection."""  # noqa: D401
    yield


class Repository:
    """An async callable dependency taking the connection."""

    async def __call__(self, conn: TransactionConnection) -> object:
        """Return the connection."""
        return conn


def _authentication(**kwargs: Any) -> AuthenticatedRequests:  # noqa: ANN401
    """Return authentication with a key no request presents."""
    from grelmicro.security import JWTKey, JWTVerifier  # noqa: PLC0415

    signer = Signer()
    verifier = JWTVerifier.keys(
        JWTKey.pem(signer.public_pem("RS256"), algorithm="RS256", kid="k1"),
        audience="orders",
    )
    return AuthenticatedRequests(verifier, **kwargs)


class TestLitestarChecks:
    """What install refuses on Litestar."""

    def test_refuses_compression_on_a_covered_route(self) -> None:
        """Litestar compresses inside the route, so nothing could be stored."""

        @post("/orders")
        async def create() -> None: ...

        app = Litestar([create], compression_config=CompressionConfig("gzip"))
        with pytest.raises(RuntimeError, match="CompressionConfig"):
            Grelmicro(uses=[_component()]).install(app)

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(
                CompressionConfig("gzip", exclude=["/orders"]), id="pattern"
            ),
            pytest.param(
                CompressionConfig("gzip", exclude="/orders"), id="one pattern"
            ),
            pytest.param(
                CompressionConfig("gzip", exclude_opt_key="raw"), id="opt"
            ),
        ],
    )
    def test_lets_excluded_compression_through(
        self, config: CompressionConfig
    ) -> None:
        """A covered route compression leaves alone installs."""

        @post("/orders", opt={"raw": True})
        async def create() -> None: ...

        @post("/other")
        async def other() -> None: ...

        app = Litestar([create, other], compression_config=config)
        Grelmicro(uses=[_component(include=("/orders",))]).install(app)

    def test_refuses_a_declared_stream(self) -> None:
        """A handler returning `Stream` is refused."""

        @post("/orders")
        async def create() -> Stream:
            return Stream(iter(()))

        with pytest.raises(RuntimeError, match="streaming"):
            Grelmicro(uses=[_component()]).install(Litestar([create]))

    def test_refuses_a_mount(self) -> None:
        """An ASGI mount hides its raises."""

        @asgi("/legacy", is_mount=True, copy_scope=True)
        async def legacy(scope: Any, receive: Any, send: Any) -> None: ...  # noqa: ANN401

        with pytest.raises(RuntimeError, match="mount at /legacy"):
            Grelmicro(uses=[_component()]).install(Litestar([legacy]))

    def test_refuses_authentication_behind_the_router(self) -> None:
        """Authentication passed to the app runs after the transaction layer."""
        authentication = _authentication()
        middleware, options = authentication.asgi_middleware()

        @post("/orders")
        async def create() -> None: ...

        app = Litestar(
            [create], middleware=[DefineMiddleware(middleware, **options)]
        )
        micro = Grelmicro(uses=[authentication, _component(key=caller_scoped)])
        with pytest.raises(RuntimeError, match="Grelmicro"):
            micro.install(app)

    def test_reads_the_provided_connection_as_a_plain_value(self) -> None:
        """`Provide(transaction_connection)` is no check of its own."""
        from grelmicro.integrations.litestar import (  # noqa: PLC0415
            route_declarations,
        )

        @post("/orders", dependencies={"conn": Provide(litestar_connection)})
        async def create(conn: NamedDependency[asyncpg.Connection]) -> None: ...

        app = Litestar([create])
        Grelmicro(uses=[_component()]).install(app)
        (declaration,) = [
            found
            for found in route_declarations(app)
            if found.path == "/orders" and "POST" in (found.methods or ())
        ]
        assert not declaration.own_checks

    def test_starts_checking_on_startup(self) -> None:
        """A handler registered after install is checked when the app starts."""
        app = Litestar([], compression_config=CompressionConfig("gzip"))
        micro = Grelmicro(uses=[_component()])
        micro.install(app)

        @post("/orders")
        async def create() -> None: ...

        app.register(create)
        with (
            pytest.raises(BaseExceptionGroup) as raised,
            LitestarTestClient(app),
        ):
            pass
        assert raised.group_contains(RuntimeError, match="CompressionConfig")

    def test_registers_the_raise_hook(self) -> None:
        """The transaction's hook is one of the app's `after_exception`."""
        from grelmicro.http._transaction import mark_raised  # noqa: PLC0415

        app = Litestar([])
        Grelmicro(uses=[_component()]).install(app)
        assert mark_raised in app.after_exception


class TestChecks:
    """The checks on their own, for what an app rarely declares."""

    def test_reads_no_route_without_a_reason(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No transaction and no accessor in use: the routes are not read."""
        from grelmicro.integrations import starlette  # noqa: PLC0415

        monkeypatch.delitem(sys.modules, starlette._ACCESSOR_MODULE)
        app = MagicMock(spec=Starlette)
        starlette._check_request_transactions(app, [object()])
        assert not app.mock_calls

    def test_refuses_trailers(self) -> None:
        """A response declaring trailers cannot be stored."""
        held = HeldResponse(status=200, headers=[], body=b"", trailers=True)
        assert _unstorable(held) == "it declares trailers"
        assert _unstorable(replace(held, trailers=False)) is None

    def test_skips_routes_without_methods(self) -> None:
        """A websocket route or a mount declaration carries no HTTP request."""
        refuse_transaction_routes([RouteDeclaration("/live")], [_component()])

    def test_does_nothing_without_an_owner(self) -> None:
        """Components that run no transaction are not checked."""
        refuse_transaction_routes(
            [RouteDeclaration("/orders", methods=frozenset({"POST"}))],
            [IdempotentRequests(fingerprint_body=True), object()],
            mounts=[("/legacy", None)],
        )

    def test_names_a_reach(self) -> None:
        """A reach reads as its component."""
        reach = _component()._reach()
        assert isinstance(reach, Reach)
        assert reach.owns
        assert reach.methods == frozenset({"POST"})


def test_accessors_load_lazily() -> None:
    """Each integration serves its accessor from the public module."""
    assert starlette_connection.__module__ == "grelmicro.integrations.starlette"
    assert litestar_connection.__module__ == "grelmicro.integrations.litestar"


@pytest.mark.parametrize(
    "callable_",
    [starlette_connection, litestar_connection],
)
async def test_accessor_reads_the_scope(callable_: Callable[..., Any]) -> None:
    """The accessor refuses a request no component runs in a transaction."""
    from grelmicro.errors import OutOfContextError  # noqa: PLC0415

    request = MagicMock(scope={"type": "http", "path": "/x", "headers": []})
    with pytest.raises(OutOfContextError):
        await callable_(request)


def test_fastapi_accessor_is_a_dependency() -> None:
    """`TransactionConnection` is an annotated dependency."""
    assert TransactionConnection.__metadata__  # type: ignore[attr-defined]
