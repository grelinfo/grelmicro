"""The transaction a request runs in: holding, the commit point, raises."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import anyio
import anyio.lowlevel
import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import (
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from starlette.routing import Route

from grelmicro.errors import OutOfContextError
from grelmicro.http import ErrorResponses
from grelmicro.http._transaction import (
    _READ_AHEAD,
    HANDLERS_KEY,
    TRANSACTION_KEY,
    HeldResponse,
    RequestTransaction,
    _Client,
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
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        MutableMapping,
    )

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    App = Callable[[Scope, Receive, Send], Awaitable[None]]


class _SerializationError(Exception):
    """A commit Postgres refused for a conflict a retry clears."""

    sqlstate = "40001"


class _AbortedError(Exception):
    """A statement Postgres refused, since an earlier one aborted the transaction."""

    sqlstate = "25P02"


class FakeTransaction:
    """Stands in for an asyncpg transaction, writing what it does to a log."""

    def __init__(self, conn: FakeConnection) -> None:
        """Belong to `conn`."""
        self._conn = conn
        self._connection = conn

    async def start(self) -> None:
        """Begin."""
        if self._conn.fail_begin is not None:
            raise self._conn.fail_begin
        self._conn._top_xact = self
        self._conn.log.append("begin")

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
        self.commit_gate: asyncio.Event | None = None
        self.committing = asyncio.Event()
        self._top_xact: FakeTransaction | None = None
        self.aborted = False

    async def execute(self, query: str) -> str:
        """Run one statement, refused once the transaction is aborted.

        `COMMIT` answers with its command tag, `ROLLBACK` on an aborted
        transaction, as Postgres does.
        """
        if query == "COMMIT":
            return await self._commit()
        self.log.append(query)
        if self.aborted:
            raise _AbortedError
        return "INSERT 0 1"

    async def _commit(self) -> str:
        """Commit, or raise what the connection fails commits with."""
        if self.commit_gate is not None:
            self.log.append("committing")
            self.committing.set()
            await self.commit_gate.wait()
        if self.fail_commit is not None:
            self.log.append("commit-failed")
            raise self.fail_commit
        if self.aborted:
            self.log.append("commit-as-rollback")
            return "ROLLBACK"
        self.log.append("commit")
        return "COMMIT"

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
        self.gate: asyncio.Event | None = None

    async def acquire(self, *, timeout: float) -> FakeConnection:  # noqa: ASYNC109
        """Hand out the connection, or time out when exhausted."""
        self.timeouts.append(timeout)
        if self.exhausted:
            raise TimeoutError
        if self.gate is not None:
            await self.gate.wait()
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
        assert pool.conn._top_xact is not None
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

    async def test_refuses_the_taken_connection_once_ended(self) -> None:
        """A connection taken before the end is refused after it, not handed back released."""
        # Arrange
        transaction = _transaction(FakePool())
        await transaction.connection()
        await transaction.end(commit=True)

        # Act / Assert
        with pytest.raises(OutOfContextError, match="already ended"):
            await transaction.connection()

    async def test_an_end_while_waiting_for_the_pool_gives_it_back(
        self,
    ) -> None:
        """A connection acquired after the end is rolled back and released."""
        # Arrange
        pool = FakePool()
        pool.gate = asyncio.Event()
        transaction = _transaction(pool)
        waiting = asyncio.create_task(transaction.connection())
        queued = asyncio.create_task(transaction.connection())
        await asyncio.sleep(0)

        # Act
        await transaction.end(commit=True)
        pool.gate.set()

        # Assert
        for task in (waiting, queued):
            with pytest.raises(OutOfContextError, match="already ended"):
                await task
        assert pool.acquired == pool.released == 1
        assert "commit" not in pool.conn.log
        assert not transaction.opened

    @pytest.mark.parametrize("cancel", ["task", "timeout"])
    async def test_a_native_cancel_never_cuts_the_commit(
        self, cancel: str
    ) -> None:
        """`task.cancel()` and `asyncio.timeout` during the commit let it finish, then cancel."""
        # Arrange
        pool = FakePool()
        pool.conn.commit_gate = asyncio.Event()
        transaction = _transaction(pool)
        await transaction.connection()

        async def end() -> None:
            if cancel == "timeout":
                async with asyncio.timeout(0.01):
                    await transaction.end(commit=True)
            else:
                await transaction.end(commit=True)

        ending = asyncio.create_task(end())
        await pool.conn.committing.wait()

        # Act
        if cancel == "task":
            ending.cancel()
        await asyncio.sleep(0.05)
        assert not ending.done()
        pool.conn.commit_gate.set()

        # Assert
        with pytest.raises(
            asyncio.CancelledError if cancel == "task" else TimeoutError
        ):
            await ending
        assert pool.conn.log[-1] == "commit"
        assert pool.released == 1

    async def test_an_anyio_cancel_scope_never_cuts_the_commit(self) -> None:
        """An anyio deadline during the commit lets it finish, then the scope exits."""
        # Arrange
        pool = FakePool()
        pool.conn.commit_gate = asyncio.Event()
        transaction = _transaction(pool)
        await transaction.connection()
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, pool.conn.commit_gate.set)

        # Act
        with anyio.move_on_after(0.01) as scope:
            await transaction.end(commit=True)
            await anyio.lowlevel.checkpoint()

        # Assert
        assert scope.cancelled_caught
        assert pool.conn.log[-1] == "commit"
        assert pool.released == 1

    async def test_a_commit_failing_after_a_cancel_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The caller is cancelled, so the commit error goes to the log."""
        # Arrange
        pool = FakePool()
        pool.conn.commit_gate = asyncio.Event()
        pool.conn.fail_commit = RuntimeError("deferred")
        transaction = _transaction(pool)
        await transaction.connection()
        ending = asyncio.create_task(transaction.end(commit=True))
        await pool.conn.committing.wait()

        # Act
        ending.cancel()
        await asyncio.sleep(0)
        pool.conn.commit_gate.set()
        with (
            caplog.at_level(logging.ERROR),
            pytest.raises(asyncio.CancelledError),
        ):
            await ending

        # Assert
        assert pool.released == 1
        assert any(
            "deferred" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    async def test_a_commit_leaves_no_transaction_on_the_connection(
        self,
    ) -> None:
        """The pool takes the connection back with no transaction left to roll back."""
        # Arrange
        pool = FakePool()
        transaction = _transaction(pool)
        await transaction.connection()

        # Act
        await transaction.end(commit=True)

        # Assert
        assert pool.conn._top_xact is None
        assert pool.conn.log == ["begin", "commit"]

    def test_names_each_owner_once(self) -> None:
        """A component that names its fix twice is named once."""
        # Arrange
        from grelmicro.http import _transaction as core  # noqa: PLC0415

        before = list(core._OWNERS)

        # Act
        core.name_owner("Probe(include=...)")
        core.name_owner("Probe(include=...)")

        # Assert
        assert core._OWNERS.count("Probe(include=...)") == 1
        core._OWNERS[:] = before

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

    async def test_names_the_component_that_owns_transactions(self) -> None:
        """The refusal names the fix the owning component registered."""
        # Arrange
        import grelmicro.http._idempotency  # noqa: F401, PLC0415

        # Act / Assert
        with pytest.raises(OutOfContextError, match=r"IdempotentRequests\("):
            await connection_of(_scope())

    def test_core_carries_no_idempotency_names(self) -> None:
        """The transaction core names no component that opens a transaction."""
        # Arrange
        import grelmicro.http._transaction as core  # noqa: PLC0415

        # Act
        source = Path(core.__file__).read_text(encoding="utf-8")

        # Assert
        assert "idempot" not in source.lower()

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

    @pytest.mark.parametrize("status", [500, 503])
    async def test_a_returned_server_error_rolls_back(
        self, status: int
    ) -> None:
        """A returned `5xx` is sent as it is, and the work is undone."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(_respond(status, b"down"), pool)

        # Assert
        assert wire.status == status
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
        problem = json.loads(wire.body)
        assert problem["instance"] == "/orders"
        assert "retry_after" not in problem
        assert wire.header(b"retry-after") is None
        assert pool.conn.log == ["begin", "rollback"]
        assert any(
            "it is refused" in record.getMessage()
            for record in records_of(caplog, "grelmicro")
        )

    @pytest.mark.parametrize("status", [400, 409])
    async def test_a_refused_error_is_sent_as_it_is(self, status: int) -> None:
        """A refused `4xx` still reaches the client, rolled back."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(
            _respond(status, b"taken"),
            pool,
            refuse=lambda held: "no",  # noqa: ARG005
        )

        # Assert
        assert wire.status == status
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
        assert len(wire.messages) == 2  # noqa: PLR2004
        assert pool.conn.log == ["begin", "rollback"]

    async def test_a_response_of_exactly_the_cap_commits(self) -> None:
        """The cap is the largest response held, not the first one refused."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(
            _respond(200, b"x" * 10, chunks=2), pool, max_response_size=10
        )

        # Assert
        assert wire.status == 200  # noqa: PLR2004
        assert wire.body == b"x" * 10
        assert pool.conn.log == ["begin", "commit"]

    async def test_unavailable_after_an_oversized_answer_is_raised(
        self,
    ) -> None:
        """A route answered `500` already is never answered a second time."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await _respond(200, b"x" * 100, chunks=4)(scope, receive, send)
            raise TransactionUnavailableError(timeout=1.0)

        pool = FakePool()

        # Act
        with pytest.raises(TransactionUnavailableError):
            await _serve(app, pool, max_response_size=10)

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
        flags = [message["more_body"] for message in wire.messages[1:]]
        assert flags == [True, True, True, False]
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

    async def test_the_held_response_carries_its_headers_and_trailers(
        self,
    ) -> None:
        """`refuse` reads the status, headers, body and trailers flag held."""
        # Arrange
        seen: list[HeldResponse] = []

        def refuse(held: HeldResponse) -> None:
            seen.append(held)

        headers = [(b"x-order", b"1")]

        # Act
        await _serve(
            _respond(headers=headers, trailers=True), FakePool(), refuse=refuse
        )

        # Assert
        assert seen == [HeldResponse(201, headers, b'{"id":1}', trailers=True)]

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
            await send(
                {"type": "http.response.body", "body": b"ok", "more_body": True}
            )
            await send({"type": "http.response.body"})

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

    async def test_an_answer_renders_in_the_format_the_app_registered(
        self,
    ) -> None:
        """The app's `ErrorResponses` renders what the holder answers."""
        # Arrange
        app = SimpleNamespace(
            state=SimpleNamespace(
                grelmicro_error_responses=ErrorResponses.tmf()
            )
        )

        # Act
        wire, _ = await _serve(
            _respond(200, b"x" * 100),
            FakePool(),
            _scope(app=app),
            max_response_size=10,
        )

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert json.loads(wire.body)["code"] == "GREL-TRANSACTION-FAILED"


class TestAbortedTransaction:
    """A database error the route caught without a savepoint aborts the transaction."""

    @staticmethod
    def _caught(status: int) -> App:
        """Return an app whose statement fails, and which answers `status` anyway."""

        async def app(scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG001
            conn = cast("FakeConnection", await connection_of(scope))
            conn.aborted = True
            await send(
                {"type": "http.response.start", "status": status, "headers": []}
            )
            await send({"type": "http.response.body", "body": b"caught"})

        return app

    @staticmethod
    async def _store(held: HeldResponse, conn: Any) -> None:  # noqa: ANN401, ARG004
        """Store as the record does: one statement on the connection."""
        await conn.execute("INSERT")

    @pytest.mark.parametrize("status", [400, 409])
    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
    async def test_an_error_status_is_sent_as_is(
        self, caplog: pytest.LogCaptureFixture, *, keyed: bool, status: int
    ) -> None:
        """A `4xx` the route answered after the error reaches the client as is."""
        # Arrange
        pool = FakePool()
        store = self._store if keyed else None

        # Act
        with caplog.at_level(logging.WARNING):
            wire, _ = await _serve(self._caught(status), pool, store=store)

        # Assert
        assert wire.status == status
        assert wire.body == b"caught"
        assert pool.released == 1
        assert "commit" not in pool.conn.log
        if keyed:
            assert pool.conn.log[-1] == "rollback"
            assert [
                record.levelno
                for record in records_of(caplog, "grelmicro")
                if "savepoint" in record.getMessage()
            ] == [logging.WARNING]

    @pytest.mark.parametrize("keyed", [True, False], ids=["keyed", "keyless"])
    async def test_a_success_becomes_500(
        self, caplog: pytest.LogCaptureFixture, *, keyed: bool
    ) -> None:
        """The client never reads a success for work that was rolled back."""
        # Arrange
        pool = FakePool()
        store = self._store if keyed else None

        # Act
        with caplog.at_level(logging.ERROR):
            wire, _ = await _serve(self._caught(201), pool, store=store)

        # Assert
        assert wire.status == 500  # noqa: PLR2004
        assert b"transaction-failed" in wire.body
        assert pool.conn.log[-1] in {"rollback", "commit-as-rollback"}
        assert "commit" not in pool.conn.log
        assert pool.released == 1
        assert [
            record.levelno
            for record in records_of(caplog, "grelmicro")
            if "savepoint" in record.getMessage()
        ] == [logging.ERROR]

    async def test_a_live_keyless_success_commits(self) -> None:
        """A keyless success commits with no statement of grelmicro's before it."""
        # Arrange
        pool = FakePool()

        # Act
        wire, _ = await _serve(_respond(), pool)

        # Assert
        assert wire.status == 201  # noqa: PLR2004
        assert pool.conn.log == ["begin", "commit"]


_GONE_AT = 3
"""The chunk a streaming route sends when its client leaves."""


class TestDisconnect:
    """A client that leaves while a held response streams."""

    @staticmethod
    def _client(gone: asyncio.Event) -> Receive:
        """Return a receive that sends the body, then the disconnect once `gone` is set."""
        sent = False

        async def receive() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await gone.wait()
            return {"type": "http.disconnect"}

        return receive

    async def test_a_held_stream_stops_once_the_client_left(self) -> None:
        """Under ASGI 2.4 nothing listens for the disconnect, so the holder does."""
        # Arrange
        pool = FakePool()
        gone = asyncio.Event()
        chunks = 0

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            nonlocal chunks
            await receive()
            await connection_of(scope)
            await send(
                {"type": "http.response.start", "status": 200, "headers": []}
            )
            while True:
                await send(
                    {
                        "type": "http.response.body",
                        "body": b"x",
                        "more_body": True,
                    }
                )
                chunks += 1
                if chunks == _GONE_AT:
                    gone.set()
                await asyncio.sleep(0)

        wire = Wire()
        transaction = _transaction(pool)
        scope = _scope(asgi={"version": "3.0", "spec_version": "2.4"})

        # Act
        await serve(
            app,
            scope,
            self._client(gone),
            wire,
            transaction,
            max_response_size=1 << 20,
        )

        # Assert
        assert wire.messages == []
        assert chunks < 10  # noqa: PLR2004
        assert pool.conn.log[-1] == "rollback"
        assert pool.released == 1

    async def test_a_starlette_stream_stops_once_the_client_left(self) -> None:
        """A real `StreamingResponse` on ASGI 2.4 stops, rolls back, and raises nothing."""
        # Arrange
        pool = FakePool()
        gone = asyncio.Event()
        chunks = 0

        async def forever() -> AsyncIterator[bytes]:
            nonlocal chunks
            while True:
                chunks += 1
                if chunks == _GONE_AT:
                    gone.set()
                yield b"x"
                await asyncio.sleep(0)

        async def endpoint(request: Request) -> StreamingResponse:
            await connection_of(request.scope)
            return StreamingResponse(forever())

        app = Starlette(routes=[Route("/orders", endpoint, methods=["POST"])])
        route = app.router.routes[0]
        original = route.app  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

        async def in_transaction(
            scope: Scope, receive: Receive, send: Send
        ) -> None:
            await serve(
                original,
                scope,
                receive,
                send,
                _transaction(pool),
                max_response_size=1 << 20,
            )

        route.app = in_transaction  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
        wire = Wire()

        # Act
        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.4"},
                "method": "POST",
                "path": "/orders",
                "root_path": "",
                "headers": [],
                "query_string": b"",
            },
            self._client(gone),
            wire,
        )

        # Assert
        assert wire.messages == []
        assert chunks < 10  # noqa: PLR2004
        assert pool.conn.log[-1] == "rollback"
        assert pool.released == 1

    async def test_a_route_listening_itself_shares_the_disconnect(self) -> None:
        """A route that waits on receive while it streams reads the disconnect too."""
        # Arrange
        pool = FakePool()
        gone = asyncio.Event()
        heard: list[str] = []

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await receive()
            await connection_of(scope)
            await send(
                {"type": "http.response.start", "status": 200, "headers": []}
            )
            await send(
                {"type": "http.response.body", "body": b"x", "more_body": True}
            )
            gone.set()
            heard.append((await receive())["type"])
            heard.append((await receive())["type"])

        wire = Wire()
        transaction = _transaction(pool)

        # Act
        await serve(
            app,
            _scope(),
            self._client(gone),
            wire,
            transaction,
            max_response_size=1024,
        )

        # Assert
        assert heard == ["http.disconnect", "http.disconnect"]
        assert pool.conn.log[-1] == "rollback"
        assert wire.status == 500  # noqa: PLR2004

    async def test_a_cancel_after_the_client_left_goes_on(self) -> None:
        """Only an error is dropped once the client left, never a cancellation."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await receive()
            await connection_of(scope)
            await send(
                {"type": "http.response.start", "status": 200, "headers": []}
            )
            try:
                while True:
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"x",
                            "more_body": True,
                        }
                    )
                    gone.set()
                    await asyncio.sleep(0)
            except OSError:
                raise asyncio.CancelledError from None

        pool = FakePool()
        gone = asyncio.Event()

        # Act / Assert
        with pytest.raises(asyncio.CancelledError):
            await serve(
                app,
                _scope(),
                self._client(gone),
                Wire(),
                _transaction(pool),
                max_response_size=1 << 20,
            )
        assert pool.conn.log[-1] == "rollback"


class TestClient:
    """The shared `receive` that listens for a disconnect."""

    @staticmethod
    def _server(*messages: Message) -> tuple[Receive, list[int]]:
        """Return a receive that sends `messages`, then blocks forever."""
        queue = list(messages)
        calls = [0]

        async def receive() -> Message:
            calls[0] += 1
            if queue:
                return queue.pop(0)
            await asyncio.Event().wait()
            raise AssertionError  # pragma: no cover

        return receive, calls

    async def test_keeps_the_body_it_read_first_for_the_route(self) -> None:
        """A body the route left unread reaches it whole, in order, then the disconnect."""
        # Arrange
        one = {"type": "http.request", "body": b"a", "more_body": True}
        two = {"type": "http.request", "body": b"b", "more_body": False}
        receive, _ = self._server(one, two, {"type": "http.disconnect"})
        client = _Client(receive)

        # Act
        seen = [client.gone()]
        while not client.left:
            await asyncio.sleep(0)
            seen.append(client.gone())

        # Assert
        assert seen[-1] is True
        assert [await client(), await client(), await client()] == [
            one,
            two,
            {"type": "http.disconnect"},
        ]
        client.close()

    async def test_stops_reading_ahead_past_its_cap(self) -> None:
        """A large body the route never reads is not buffered without bound."""
        # Arrange
        big = {
            "type": "http.request",
            "body": b"x" * (_READ_AHEAD + 1),
            "more_body": True,
        }
        receive, calls = self._server(big)
        client = _Client(receive)
        client.gone()
        await asyncio.sleep(0)

        # Act
        for _ in range(3):
            assert not client.gone()
            await asyncio.sleep(0)

        # Assert
        assert calls[0] == 1
        assert await client() == big
        client.close()

    @pytest.mark.parametrize(
        ("sizes", "listens"),
        [
            ((_READ_AHEAD,), True),
            ((_READ_AHEAD // 2, _READ_AHEAD // 2), True),
            ((_READ_AHEAD // 2, _READ_AHEAD // 2 + 1), False),
        ],
    )
    async def test_reads_ahead_up_to_its_cap_in_total(
        self, sizes: tuple[int, ...], *, listens: bool
    ) -> None:
        """Bodies kept for the route add up, and the cap itself still listens."""
        # Arrange
        messages = [
            {"type": "http.request", "body": b"x" * size, "more_body": True}
            for size in sizes
        ]
        receive, calls = self._server(*messages)
        client = _Client(receive)

        # Act
        for _ in range(len(sizes) + 1):
            client.gone()
            await asyncio.sleep(0)

        # Assert
        assert calls[0] == len(sizes) + listens
        client.close()

    async def test_never_listens_while_any_route_read_waits(self) -> None:
        """Two reads of the route at once both keep the holder from listening."""
        # Arrange
        gates = [asyncio.Event(), asyncio.Event()]
        calls = 0

        async def receive() -> Message:
            nonlocal calls
            calls += 1
            await gates[min(calls, 2) - 1].wait()
            return {"type": "http.request", "body": b"", "more_body": True}

        client = _Client(receive)
        first = asyncio.create_task(client())
        await asyncio.sleep(0)
        second = asyncio.create_task(client())
        await asyncio.sleep(0)
        gates[0].set()
        await first

        # Act
        assert not client.gone()
        await asyncio.sleep(0)

        # Assert
        assert calls == 2  # noqa: PLR2004
        second.cancel()
        client.close()

    async def test_a_disconnect_the_route_read_is_kept(self) -> None:
        """Once the route read the disconnect, it is not read from the server again."""
        # Arrange
        receive, calls = self._server({"type": "http.disconnect"})
        client = _Client(receive)

        # Act
        first = await client()
        gone = client.gone()
        second = await client()

        # Assert
        assert first == second == {"type": "http.disconnect"}
        assert gone
        assert calls[0] == 1

    async def test_never_listens_while_the_route_waits(self) -> None:
        """The route's own wait is the one `receive` in flight."""
        # Arrange
        receive, calls = self._server()
        client = _Client(receive)
        waiting = asyncio.create_task(client())
        await asyncio.sleep(0)

        # Act
        assert not client.gone()

        # Assert
        assert calls[0] == 1
        waiting.cancel()
        client.close()

    async def test_leaves_a_failed_receive_to_the_route(self) -> None:
        """A receive that raised stops the listening, and the route reads the error."""

        # Arrange
        async def receive() -> Message:
            msg = "closed"
            raise RuntimeError(msg)

        client = _Client(receive)
        client.gone()
        await asyncio.sleep(0)

        # Act / Assert
        assert not client.gone()
        with pytest.raises(RuntimeError, match="closed"):
            await client()
        client.close()

    async def test_the_route_takes_the_message_the_holder_waits_on(
        self,
    ) -> None:
        """A route reading while the holder listens gets the message once."""
        # Arrange
        gate = asyncio.Event()

        async def receive() -> Message:
            await gate.wait()
            return {"type": "http.request", "body": b"late", "more_body": False}

        client = _Client(receive)
        client.gone()
        reading = asyncio.create_task(client())
        await asyncio.sleep(0)

        # Act
        gate.set()
        await asyncio.sleep(0)
        listening = client.gone()
        message = await reading

        # Assert
        assert not listening
        assert message["body"] == b"late"
        assert not client._ahead
        client.close()

    async def test_close_cancels_a_listen_in_flight(self) -> None:
        """A listen still waiting is cancelled once, and a second close is a no-op."""
        # Arrange
        receive, _ = self._server()
        client = _Client(receive)
        client.gone()
        pending = client._pending
        assert pending is not None

        # Act
        client.close()
        await asyncio.sleep(0)
        client.close()

        # Assert
        assert pending.cancelled()

    async def test_close_reads_a_failure_nobody_read(self) -> None:
        """A receive that failed after the request settled leaves no warning behind."""

        # Arrange
        async def receive() -> Message:
            msg = "closed"
            raise RuntimeError(msg)

        client = _Client(receive)
        client.gone()
        await asyncio.sleep(0)

        # Act
        client.close()

        # Assert
        assert client._pending is not None
        assert client._pending.done()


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
        assert b"transaction-conflict" in wire.body
        assert b"transaction-failed" not in wire.body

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

    async def test_a_swallowed_serialization_failure_answers_503(
        self,
    ) -> None:
        """A route that returns after a failed commit is answered by its cause."""
        # Arrange
        pool = FakePool()
        pool.conn.fail_commit = _SerializationError()

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            with contextlib.suppress(_SerializationError):
                await _respond()(scope, receive, send)

        # Act
        wire, _ = await _serve(app, pool)

        # Assert
        assert wire.status == 503  # noqa: PLR2004
        assert b"transaction-conflict" in wire.body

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
                message, [TransactionUnavailableError(timeout=1.0)]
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

    async def test_unavailable_after_the_response_goes_on(self) -> None:
        """A response already sent is never followed by a `503`."""

        # Arrange
        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await _respond()(scope, receive, send)
            raise TransactionUnavailableError(timeout=1.0)

        # Act / Assert
        with pytest.raises(TransactionUnavailableError):
            await _serve(app, FakePool())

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

        handled: list[tuple[str, str]] = []

        def sync_handler(request: Request, exc: Exception) -> JSONResponse:
            handled.append((request.url.path, type(exc).__name__))
            return JSONResponse({"sync": True}, status_code=200)

        async def async_handler(
            request: Request, exc: Exception
        ) -> JSONResponse:
            handled.append((request.url.path, type(exc).__name__))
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
        assert handled == [
            ("/orders", "HTTPException"),
            ("/orders", "LookupError"),
            ("/orders", "KeyError"),
        ]
        handlers = app.exception_handlers
        assert handlers[LookupError] is sync_handler
        assert handlers[KeyError] is async_handler

    @pytest.mark.parametrize(
        "maps",
        [
            ["not", "a", "tuple"],
            ({}, {}, {}),
            ({},),
            ("not", "maps"),
            ({}, "not a map"),
        ],
    )
    async def test_fails_closed_without_handler_maps(
        self, caplog: pytest.LogCaptureFixture, maps: object
    ) -> None:
        """A scope with no maps grelmicro reads answers `500` and logs."""
        # Arrange
        pool = FakePool()
        scope = _scope()
        scope[HANDLERS_KEY] = maps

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

    async def test_failing_closed_rolls_back_a_transaction_already_open(
        self,
    ) -> None:
        """A claim taken before the route is undone, never committed."""
        # Arrange
        pool = FakePool()
        transaction = _transaction(pool)
        await transaction.connection()
        scope = _scope()
        del scope[HANDLERS_KEY]

        # Act
        await serve(
            _respond(),
            scope,
            _receive,
            Wire(),
            transaction,
            max_response_size=1024,
        )

        # Assert
        assert pool.conn.log == ["begin", "rollback"]

    def test_litestar_scopes_are_watched_by_the_hook(self) -> None:
        """A Litestar request needs no map, its hook marks the transaction."""
        # Arrange
        scope = _scope(litestar_app=object())
        del scope[HANDLERS_KEY]

        # Act / Assert
        assert watch_raises(scope, _transaction(FakePool()))
        assert HANDLERS_KEY not in scope
