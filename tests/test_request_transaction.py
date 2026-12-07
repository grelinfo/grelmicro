"""The transaction a request runs in: holding, the commit point, raises."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from grelmicro.errors import OutOfContextError
from grelmicro.http._transaction import (
    HANDLERS_KEY,
    TRANSACTION_KEY,
    HeldResponse,
    RequestTransaction,
    connection_of,
    declare_accessor,
    is_accessor,
    mark_raised,
    serve,
    watch_raises,
)
from grelmicro.http.errors import TransactionUnavailableError
from tests._logs import records_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, MutableMapping

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    App = Callable[[Scope, Receive, Send], Awaitable[None]]


class _SerializationError(Exception):
    """A commit Postgres refused for a conflict a retry clears."""

    sqlstate = "40001"


class FakeTransaction:
    """Stands in for an asyncpg transaction, writing what it does to a log."""

    def __init__(self, conn: FakeConnection) -> None:
        """Belong to `conn`."""
        self._conn = conn

    async def start(self) -> None:
        """Begin."""
        if self._conn.fail_begin is not None:
            raise self._conn.fail_begin
        self._conn.log.append("begin")

    async def commit(self) -> None:
        """Commit, or raise what the connection fails commits with."""
        if self._conn.fail_commit is not None:
            self._conn.log.append("commit-failed")
            raise self._conn.fail_commit
        self._conn.log.append("commit")

    async def rollback(self) -> None:
        """Roll back."""
        self._conn.log.append("rollback")


class FakeConnection:
    """Stands in for a pooled asyncpg connection."""

    def __init__(self) -> None:
        """Start with an empty log."""
        self.log: list[str] = []
        self.fail_commit: Exception | None = None
        self.fail_begin: BaseException | None = None

    def transaction(self) -> FakeTransaction:
        """Return a new transaction."""
        return FakeTransaction(self)


class FakePool:
    """Stands in for an asyncpg pool handing out one connection."""

    def __init__(self, conn: FakeConnection | None = None) -> None:
        """Hand out `conn`."""
        self.conn = conn or FakeConnection()
        self.exhausted = False
        self.release_error: Exception | None = None
        self.acquired = 0
        self.released = 0
        self.timeouts: list[float] = []

    async def acquire(self, *, timeout: float) -> FakeConnection:  # noqa: ASYNC109
        """Hand out the connection, or time out when exhausted."""
        self.timeouts.append(timeout)
        if self.exhausted:
            raise TimeoutError
        await asyncio.sleep(0)
        self.acquired += 1
        return self.conn

    async def release(self, conn: FakeConnection) -> None:
        """Take the connection back."""
        assert conn is self.conn
        self.released += 1
        if self.release_error is not None:
            raise self.release_error


def _transaction(pool: FakePool, **kwargs: Any) -> RequestTransaction:  # noqa: ANN401
    return RequestTransaction(pool, timeout=2.0, **kwargs)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]


def _scope(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    """Return an HTTP scope carrying empty handler maps, as Starlette leaves it."""
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/orders",
        "root_path": "",
        "headers": [],
        "query_string": b"",
        HANDLERS_KEY: ({}, {}),
    }
    scope.update(extra)
    return scope


async def _receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


class Wire:
    """Collects what reaches the client."""

    def __init__(self) -> None:
        """Start empty."""
        self.messages: list[Message] = []

    async def __call__(self, message: Message) -> None:
        """Keep one message."""
        self.messages.append(message)

    @property
    def status(self) -> int:
        """Return the status that reached the client."""
        return self.messages[0]["status"]

    @property
    def body(self) -> bytes:
        """Return the body that reached the client."""
        return b"".join(
            message.get("body", b"")
            for message in self.messages
            if message["type"] == "http.response.body"
        )

    def header(self, name: bytes) -> bytes | None:
        """Return one header of the response."""
        for key, value in self.messages[0]["headers"]:
            if key.lower() == name:
                return value
        return None


def _respond(
    status: int = 201,
    body: bytes = b'{"id":1}',
    *,
    chunks: int = 1,
    headers: list[tuple[bytes, bytes]] | None = None,
    use: bool = True,
    trailers: bool = False,
) -> App:
    """Return an app that takes the connection, then answers."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
        if use:
            await connection_of(scope)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": headers or [],
                "trailers": trailers,
            }
        )
        size = max(1, len(body) // chunks)
        parts = [body[i : i + size] for i in range(0, len(body), size)] or [b""]
        for index, part in enumerate(parts):
            await send(
                {
                    "type": "http.response.body",
                    "body": part,
                    "more_body": index < len(parts) - 1,
                }
            )
        if trailers:
            await send({"type": "http.response.trailers", "headers": []})

    return app


async def _serve(
    app: App,
    pool: FakePool,
    scope: dict[str, Any] | None = None,
    **kwargs: Any,  # noqa: ANN401
) -> tuple[Wire, RequestTransaction]:
    wire = Wire()
    transaction = _transaction(pool)
    kwargs.setdefault("max_response_size", 1024)
    await serve(app, scope or _scope(), _receive, wire, transaction, **kwargs)
    return wire, transaction


class TestRequestTransaction:
    """Taking, committing and releasing the connection."""

    async def test_takes_one_connection_for_concurrent_callers(self) -> None:
        """Two calls at once share one connection and one `BEGIN`."""
        # Arrange
        pool = FakePool()
        transaction = _transaction(pool)

        # Act
        first, second = await asyncio.gather(
            transaction.connection(), transaction.connection()
        )

        # Assert
        assert first is second is pool.conn
        assert pool.acquired == 1
        assert pool.conn.log == ["begin"]
        assert pool.timeouts == [2.0]

    async def test_answers_unavailable_when_the_pool_times_out(self) -> None:
        """No connection within the timeout raises a retryable error."""
        # Arrange
        pool = FakePool()
        pool.exhausted = True

        # Act / Assert
        with pytest.raises(TransactionUnavailableError) as raised:
            await _transaction(pool).connection()
        assert raised.value.timeout == 2.0  # noqa: PLR2004
        assert raised.value.retry_after == 1.0

    async def test_releases_a_connection_whose_begin_failed(self) -> None:
        """A `BEGIN` that fails gives the connection back."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_begin = ConnectionError("gone")
        transaction = _transaction(pool)

        # Act / Assert
        with pytest.raises(ConnectionError):
            await transaction.connection()
        assert pool.released == 1
        assert not transaction.opened

    async def test_end_commits_once_then_releases(self) -> None:
        """Only the first `end` acts, and the hook sees the connection."""
        # Arrange
        pool = FakePool()
        ended: list[object] = []
        transaction = _transaction(pool, on_end=ended.append)
        await transaction.connection()

        # Act
        await transaction.end(commit=True)
        await transaction.end(commit=False)

        # Assert
        assert pool.conn.log == ["begin", "commit"]
        assert pool.released == 1
        assert ended == [pool.conn]
        assert transaction.ended

    async def test_end_without_a_connection_does_nothing(self) -> None:
        """A transaction that never took a connection ends quietly."""
        # Arrange
        pool = FakePool()
        transaction = _transaction(pool)

        # Act
        await transaction.end(commit=True)

        # Assert
        assert pool.acquired == pool.released == 0
        assert transaction.ended

    async def test_a_failed_commit_still_releases(self) -> None:
        """The commit error is raised and the connection goes back."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_commit = RuntimeError("deferred")
        transaction = _transaction(pool)
        await transaction.connection()

        # Act / Assert
        with pytest.raises(RuntimeError, match="deferred"):
            await transaction.end(commit=True)
        assert pool.released == 1

    async def test_a_failed_release_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A pool that refuses the connection back is logged, not raised."""
        # Arrange
        pool = FakePool()
        pool.release_error = RuntimeError("closed")
        transaction = _transaction(pool)
        await transaction.connection()

        # Act
        with caplog.at_level(logging.ERROR):
            await transaction.end(commit=False)

        # Assert
        assert any(
            "could not give its connection back" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    async def test_refuses_a_connection_once_ended(self) -> None:
        """Code after the response cannot take the request's connection."""
        # Arrange
        transaction = _transaction(FakePool())
        await transaction.end(commit=True)

        # Act / Assert
        with pytest.raises(OutOfContextError, match="already ended"):
            await transaction.connection()

    async def test_mark_keeps_the_first_raise(self) -> None:
        """The first exception a request saw is the one named."""
        # Arrange
        transaction = _transaction(FakePool())

        # Act
        transaction.mark(ValueError())
        transaction.mark(KeyError())

        # Assert
        assert transaction.raised == "ValueError"


class TestAccessor:
    """Reading the connection off the request."""

    async def test_refuses_a_request_without_transaction(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No component runs the route in a transaction: logged and refused."""
        # Act / Assert
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(OutOfContextError, match="/orders"),
        ):
            await connection_of(_scope())
        assert any(
            "/orders" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    async def test_reads_the_transaction_left_on_the_scope(self) -> None:
        """The connection is the one of the transaction on the scope."""
        # Arrange
        pool = FakePool()
        scope = _scope(**{TRANSACTION_KEY: _transaction(pool)})

        # Act
        conn = await connection_of(scope)

        # Assert
        assert conn is pool.conn

    def test_marks_an_accessor(self) -> None:
        """A marked function reads as the accessor, any other does not."""

        # Arrange
        @declare_accessor
        def accessor() -> None:
            """Hand out the connection."""

        # Act / Assert
        assert is_accessor(accessor)
        assert not is_accessor(print)
        assert not is_accessor(None)

    async def test_litestar_hook_marks_the_transaction(self) -> None:
        """The `after_exception` hook marks the request's transaction."""
        # Arrange
        transaction = _transaction(FakePool())
        scope = _scope(**{TRANSACTION_KEY: transaction})

        # Act
        await mark_raised(ValueError(), scope)
        await mark_raised(ValueError(), _scope())

        # Assert
        assert transaction.raised == "ValueError"


class TestCommitPoint:
    """What the holder decides on the last body chunk."""

    async def test_commits_before_the_first_byte(self) -> None:
        """A returned response commits, then reaches the client whole."""
        # Arrange
        pool = FakePool()
        order: list[str] = []

        async def store(held: HeldResponse, conn: Any) -> None:  # noqa: ANN401
            order.append(f"store {held.status} {held.body!r}")
            assert conn is pool.conn

        async def recording(message: Message) -> None:
            order.append(message["type"])

        transaction = _transaction(pool)

        # Act
        await serve(
            _respond(chunks=3),
            _scope(),
            _receive,
            recording,
            transaction,
            max_response_size=1024,
            store=store,
        )

        # Assert
        assert order == [
            "store 201 b'{\"id\":1}'",
            "http.response.start",
            "http.response.body",
        ]
        assert pool.conn.log == ["begin", "commit"]
        assert pool.released == 1

    async def test_a_keyless_route_that_never_asks_takes_nothing(self) -> None:
        """No connection, nothing to commit, the response goes through."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(_respond(use=False), pool)

        # Assert
        assert wire.status == 201  # noqa: PLR2004
        assert pool.acquired == 0

    async def test_a_returned_server_error_rolls_back(self) -> None:
        """A returned `503` is sent as it is, and the work is undone."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(_respond(503, b"down"), pool)

        # Assert
        assert wire.status == 503  # noqa: PLR2004
        assert wire.body == b"down"
        assert pool.conn.log == ["begin", "rollback"]

    async def test_a_refused_success_becomes_500(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A success that cannot be kept rolls back and answers `500`."""
        # Arrange
        pool = FakePool()

        # Act
        with caplog.at_level(logging.ERROR):
            wire, _ = await _serve(
                _respond(200),
                pool,
                refuse=lambda held: "it is refused",  # noqa: ARG005
            )

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert b"transaction-failed" in wire.body
        assert pool.conn.log == ["begin", "rollback"]
        assert any(
            "it is refused" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    async def test_a_refused_error_is_sent_as_it_is(self) -> None:
        """A refused `4xx` still reaches the client, rolled back."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(
            _respond(409, b"taken"),
            pool,
            refuse=lambda held: "no",  # noqa: ARG005
        )

        # Assert
        assert wire.status == 409  # noqa: PLR2004
        assert wire.body == b"taken"
        assert pool.conn.log == ["begin", "rollback"]

    async def test_an_oversized_success_becomes_500(self) -> None:
        """A response over the cap rolls back and answers `500`."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(
            _respond(200, b"x" * 100, chunks=4), pool, max_response_size=10
        )

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert pool.conn.log == ["begin", "rollback"]

    async def test_an_oversized_error_streams_on(self) -> None:
        """An error over the cap rolls back and reaches the client whole."""
        # Arrange
        pool = FakePool()
        body = bytes(range(100))

        # Act
        wire, _ = await _serve(
            _respond(400, body, chunks=4), pool, max_response_size=30
        )

        # Assert
        assert wire.status == 400  # noqa: PLR2004
        assert wire.body == body
        assert pool.conn.log == ["begin", "rollback"]

    async def test_an_oversized_response_with_no_connection_streams_on(
        self,
    ) -> None:
        """Nothing to commit, so a large response goes through as it is."""
        # Arrange
        pool = FakePool()
        body = b"y" * 100

        # Act
        wire, transaction = await _serve(
            _respond(200, body, chunks=4, use=False),
            pool,
            max_response_size=10,
        )

        # Assert
        assert wire.status == 200  # noqa: PLR2004
        assert wire.body == body
        assert pool.acquired == 0
        assert transaction.ended

    async def test_trailers_pass_on_after_the_commit(self) -> None:
        """A trailers message after the last chunk reaches the client."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(_respond(trailers=True), pool)

        # Assert
        assert [message["type"] for message in wire.messages] == [
            "http.response.start",
            "http.response.body",
            "http.response.trailers",
        ]

    async def test_a_torn_response_rolls_back_and_answers_500(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A route that returns without its last chunk is not committed."""

        # Arrange
        async def torn(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            await connection_of(scope)
            await send({"type": "http.response.start", "status": 200})
            await send(
                {"type": "http.response.body", "body": b"a", "more_body": True}
            )

        pool = FakePool()

        # Act
        with caplog.at_level(logging.ERROR):
            wire, _ = await _serve(torn, pool)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert pool.conn.log == ["begin", "rollback"]

    async def test_messages_before_start_are_ignored(self) -> None:
        """A body before any start, and an unknown message, are dropped."""

        # Arrange
        async def odd(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            await send({"type": "http.response.body", "body": b"early"})
            await send({"type": "http.response.debug"})
            await send({"type": "http.response.start", "status": 201})
            await send({"type": "http.response.body", "body": b"ok"})

        # Act
        wire, _ = await _serve(odd, FakePool())

        # Assert
        assert wire.status == 201  # noqa: PLR2004
        assert wire.body == b"ok"

    async def test_strips_the_extensions_that_skip_body_chunks(self) -> None:
        """`pathsend` and `zerocopysend` are taken off, others kept."""
        # Arrange
        seen: dict[str, Any] = {}

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            seen.update(scope["extensions"])
            await _respond(use=False)(scope, receive, send)

        extensions = {
            "http.response.pathsend": {},
            "http.response.zerocopysend": {},
            "http.response.trailers": {},
        }
        scope = _scope(extensions=extensions)

        # Act
        await _serve(app, FakePool(), scope)

        # Assert
        assert set(seen) == {"http.response.trailers"}
        assert len(extensions) == 3  # noqa: PLR2004


class TestCommitFailure:
    """A commit that fails inside the route's `send`."""

    async def test_a_failed_commit_answers_500_once_the_route_unwinds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The route stops, and the client gets `500`."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_commit = RuntimeError("deferred constraint")
        after: list[str] = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await _respond()(scope, receive, send)
            after.append("background")

        # Act
        with caplog.at_level(logging.ERROR):
            wire, _ = await _serve(app, pool)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert after == []
        assert pool.released == 1
        assert [
            record
            for record in records_of(caplog, "grelmicro")
            if "failed to commit" in record.getMessage()
        ]

    async def test_a_serialization_failure_answers_503(self) -> None:
        """A commit a retry clears answers `503` with `Retry-After`."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_commit = _SerializationError()

        # Act
        wire, _ = await _serve(_respond(), pool)

        # Assert
        assert wire.status == 503  # noqa: PLR2004
        assert wire.header(b"retry-after") == b"1"

    async def test_a_failed_store_rolls_back(self) -> None:
        """A store that raises is a failed commit."""
        # Arrange
        pool = FakePool()

        async def store(held: HeldResponse, conn: Any) -> None:  # noqa: ANN401, ARG001
            raise ValueError

        # Act
        wire, _ = await _serve(_respond(), pool, store=store)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert pool.conn.log == ["begin", "rollback"]

    async def test_a_route_that_swallows_the_failure_still_gets_500(
        self,
    ) -> None:
        """A framework that renders its own error after the failure is dropped."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_commit = RuntimeError("deferred")

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            try:
                await _respond()(scope, receive, send)
            except RuntimeError:
                await _respond(500, b"framework", use=False)(
                    scope, receive, send
                )

        # Act
        wire, _ = await _serve(app, pool)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert b"transaction-failed" in wire.body
        assert len(wire.messages) == 2  # noqa: PLR2004

    async def test_a_cancelled_store_rolls_back(self) -> None:
        """A cancellation while storing rolls back and goes on."""
        # Arrange
        pool = FakePool()

        async def store(held: HeldResponse, conn: Any) -> None:  # noqa: ANN401, ARG001
            raise asyncio.CancelledError

        # Act / Assert
        with pytest.raises(asyncio.CancelledError):
            await _serve(_respond(), pool, store=store)
        assert pool.conn.log == ["begin", "rollback"]


class TestRaises:
    """A raise that leaves the route, or reaches a handler."""

    async def test_an_unhandled_raise_rolls_back_and_goes_on(self) -> None:
        """The exception leaves, and nothing commits."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            await connection_of(scope)
            raise ValueError

        pool = FakePool()

        # Act / Assert
        with pytest.raises(ValueError):  # noqa: PT011
            await _serve(app, pool)
        assert pool.conn.log == ["begin", "rollback"]

    async def test_unavailable_inside_the_route_answers_503(self) -> None:
        """A keyless request that found no connection answers `503`."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            await connection_of(scope)

        pool = FakePool()
        pool.exhausted = True

        # Act
        wire, _ = await _serve(app, pool)

        # Assert
        assert wire.status == 503  # noqa: PLR2004
        assert wire.header(b"retry-after") == b"1"
        assert b"transaction-unavailable" in wire.body

    async def test_unavailable_in_a_group_answers_503(self) -> None:
        """A task group carrying the error alone answers `503` too."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            message = "group"
            raise BaseExceptionGroup(
                message, [TransactionUnavailableError(1.0)]
            )

        # Act
        wire, _ = await _serve(app, FakePool())

        # Assert
        assert wire.status == 503  # noqa: PLR2004

    async def test_a_raise_after_the_response_goes_on(self) -> None:
        """An error after the commit cannot undo it, and is raised."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await _respond()(scope, receive, send)
            raise ValueError

        pool = FakePool()

        # Act / Assert
        with pytest.raises(ValueError):  # noqa: PT011
            await _serve(app, pool)
        assert pool.conn.log == ["begin", "commit"]

    async def test_a_handled_raise_rolls_back_and_sends_the_answer(
        self,
    ) -> None:
        """Every handler in the maps marks the transaction, sync ones too.

        The shared maps are never changed.
        """
        # Arrange
        pool = FakePool()
        raised: list[str | None] = []

        async def endpoint(request: Request) -> PlainTextResponse:
            await connection_of(request.scope)
            kind = request.query_params["kind"]
            if kind == "http":
                raise HTTPException(418)
            if kind == "domain":
                raise LookupError
            raise KeyError

        def sync_handler(request: Request, exc: Exception) -> JSONResponse:  # noqa: ARG001
            return JSONResponse({"sync": True}, status_code=200)

        async def async_handler(
            request: Request,  # noqa: ARG001
            exc: Exception,  # noqa: ARG001
        ) -> JSONResponse:
            return JSONResponse({"async": True}, status_code=200)

        app = Starlette(
            routes=[Route("/orders", endpoint, methods=["POST"])],
            exception_handlers={
                LookupError: sync_handler,
                418: async_handler,
                KeyError: async_handler,
            },
        )
        route = app.router.routes[0]
        original = route.app  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        async def in_transaction(
            scope: Scope, receive: Receive, send: Send
        ) -> None:
            transaction = _transaction(pool)
            await serve(
                original,
                scope,
                receive,
                send,
                transaction,
                max_response_size=1024,
            )
            raised.append(transaction.raised)

        route.app = in_transaction  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        responses = []

        # Act
        for kind in ("http", "domain", "lookup"):
            wire = Wire()
            pool.conn.log.clear()
            await app(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/orders",
                    "root_path": "",
                    "headers": [],
                    "query_string": f"kind={kind}".encode(),
                },
                _receive,
                wire,
            )
            responses.append((wire.status, json.loads(wire.body)))
            assert pool.conn.log == ["begin", "rollback"]

        # Assert
        assert responses == [
            (200, {"async": True}),
            (200, {"sync": True}),
            (200, {"async": True}),
        ]
        assert raised == ["HTTPException", "LookupError", "KeyError"]
        handlers = app.exception_handlers
        assert handlers[LookupError] is sync_handler
        assert handlers[KeyError] is async_handler

    async def test_fails_closed_without_handler_maps(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A scope with no maps grelmicro reads answers `500` and logs."""
        # Arrange
        pool = FakePool()
        scope = _scope()
        scope[HANDLERS_KEY] = ["not", "a", "tuple"]

        # Act
        with caplog.at_level(logging.ERROR):
            wire, _ = await _serve(_respond(), pool, scope)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert pool.acquired == 0
        assert any(
            "exception handler maps" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    def test_litestar_scopes_are_watched_by_the_hook(self) -> None:
        """A Litestar request needs no map, its hook marks the transaction."""
        # Arrange
        scope = _scope(litestar_app=object())
        del scope[HANDLERS_KEY]

        # Act / Assert
        assert watch_raises(scope, _transaction(FakePool()))
        assert HANDLERS_KEY not in scope
