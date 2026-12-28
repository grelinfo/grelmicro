"""The transaction a request runs in.

A component that owns a request's transaction runs it at the route, as the
innermost grelmicro layer there. The route's response is held, and the
transaction commits on its last body chunk, inside the app's `send` call,
before the first byte reaches the client. A raise anywhere in the route
rolls it back.

Terms used here:

- The holder is the `send` the route writes its response to. It keeps
  every message until it decides.
- A raise is seen in two ways. On Starlette and FastAPI, the exception
  handlers the route reads from the scope are wrapped for the request, so
  each one marks the transaction before it answers. On Litestar, the
  `after_exception` hook `install` registers marks it. An exception no
  handler answers leaves the route, and the holder sees it there.

Nothing here knows why the transaction was opened. The component that
opened it passes what it stores before the commit, and what it refuses to
commit.
"""

from __future__ import annotations

import asyncio
import collections
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

import anyio

from grelmicro._paths import read_route
from grelmicro._redact import redact_url
from grelmicro.errors import OutOfContextError
from grelmicro.http._component import ErrorResponses, send_error
from grelmicro.http._kinds import (
    TRANSACTION_CONFLICT,
    TRANSACTION_FAILED,
    TRANSACTION_UNAVAILABLE,
    Kind,
    Occurrence,
)
from grelmicro.http.errors import TransactionUnavailableError

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Coroutine,
        MutableMapping,
        Sequence,
    )

    import asyncpg
    from asyncpg.transaction import Transaction

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "HANDLERS_KEY",
    "RETRY_AFTER",
    "TRANSACTION_KEY",
    "ClientDisconnectedError",
    "HeldResponse",
    "RequestTransaction",
    "TransactionAbortedError",
    "answer",
    "connection_of",
    "declare_accessor",
    "is_accessor",
    "mark_raised",
    "name_owner",
    "registered_errors",
    "serve",
    "watch_raises",
]

_logger = logging.getLogger("grelmicro")

TRANSACTION_KEY: Final = "grelmicro.transaction"
"""Where the component that opened a request's transaction leaves it."""

HANDLERS_KEY: Final = "starlette.exception_handlers"
"""Where Starlette's exception middleware leaves the handlers a route reads."""

RETRY_AFTER: Final = 1.0
"""Seconds a client is told to wait before it retries a transaction."""

_BUFFERED_EXTENSIONS: Final = frozenset(
    {"http.response.pathsend", "http.response.zerocopysend"}
)
"""Server extensions that send a response body without body chunks."""

_RETRYABLE: Final = frozenset({"40001", "40P01"})
"""SQLSTATEs of a serialization failure and a deadlock, which a retry clears."""

_MIN_ERROR_STATUS: Final = 400
"""Lowest status that reads as a failure to the client."""

_ABORTED: Final = "25P02"
"""SQLSTATE of a statement sent after an error aborted the transaction."""

_READ_AHEAD: Final = 64 * 1024
"""Bytes of request body, left unread by the route, kept while listening for a disconnect."""

_MIN_SERVER_ERROR: Final = 500
"""Lowest status that rolls the transaction back when the route returns it."""


class ClientDisconnectedError(OSError):
    """Raised into a route whose client left while its response was held."""


class RequestTransaction:
    """The transaction one request runs in, on one pooled connection.

    It takes its connection on `open()`, or on the first `connection()`
    call, waiting at most `timeout` seconds for the pool. Two calls at once
    share one connection. `end()` commits or rolls back and gives the
    connection back to the pool once, and no cancellation cuts it.
    """

    __slots__ = (
        "_conn",
        "_ended",
        "_lock",
        "_on_end",
        "_pool",
        "_timeout",
        "_transaction",
        "raised",
    )

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        timeout: float,
        on_end: Callable[[asyncpg.Connection], None] | None = None,
    ) -> None:
        """Take connections from `pool`, waiting at most `timeout` seconds.

        `on_end` runs with the connection once the transaction ended,
        before the connection goes back to the pool.
        """
        self._pool = pool
        self._timeout = timeout
        self._on_end = on_end
        self._conn: asyncpg.Connection | None = None
        self._transaction: Transaction | None = None
        self._lock = asyncio.Lock()
        self._ended = False
        self.raised: str | None = None
        """The class name of the first exception a handler or the route raised."""

    @property
    def opened(self) -> bool:
        """Whether the transaction took a connection."""
        return self._conn is not None

    @property
    def ended(self) -> bool:
        """Whether the transaction committed or rolled back."""
        return self._ended

    def mark(self, exc: BaseException) -> None:
        """Mark the transaction for rollback, for a raise its request saw."""
        if self.raised is None:
            self.raised = type(exc).__name__

    async def connection(self) -> asyncpg.Connection:
        """Take a connection and begin, or return the one already taken.

        Raises:
            TransactionUnavailableError: If no connection came free within
                the timeout.
            OutOfContextError: If the transaction already ended, also while
                it waited for the pool.
        """
        if self._ended:
            raise OutOfContextError(_ENDED)
        conn = self._conn
        if conn is not None:
            return conn
        async with self._lock:
            if self._ended:
                raise OutOfContextError(_ENDED)
            if self._conn is None:
                await self._begin()
        return self._connection()

    def _connection(self) -> asyncpg.Connection:
        """Return the connection taken."""
        conn = self._conn
        assert conn is not None  # noqa: S101
        return conn

    async def _begin(self) -> None:
        """Take a connection from the pool and run `BEGIN` on it.

        A transaction that ended while it waited gives the connection back
        at once, rolled back.

        Raises:
            TransactionUnavailableError: If no connection came free within
                the timeout.
            OutOfContextError: If the transaction ended while it waited.
        """
        try:
            conn = await self._pool.acquire(timeout=self._timeout)
        except TimeoutError:
            raise TransactionUnavailableError(
                timeout=self._timeout, retry_after=RETRY_AFTER
            ) from None
        try:
            transaction = conn.transaction()
            await transaction.start()
        except BaseException:
            await _settle(self._release(conn))
            raise
        if self._ended:
            await _settle(self._finish(conn, transaction, commit=False))
            raise OutOfContextError(_ENDED)
        self._conn = conn
        self._transaction = transaction

    async def end(self, *, commit: bool) -> None:
        """Commit or roll back, then give the connection back to the pool.

        The commit or rollback and the release run in a task of their own,
        so no cancellation cuts them, whether it comes from anyio or from
        asyncio, such as `task.cancel()` or `asyncio.timeout`. A cancelled
        caller waits for them to finish, then is cancelled. Only the first
        call acts.

        Raises:
            Exception: What the commit raised. The connection still goes
                back to the pool. Logged instead when the caller was
                cancelled.
        """
        if self._ended:
            return
        self._ended = True
        conn = self._conn
        if conn is None:
            return
        transaction = self._transaction
        assert transaction is not None  # noqa: S101
        await _settle(self._finish(conn, transaction, commit=commit))

    async def _finish(
        self,
        conn: asyncpg.Connection,
        transaction: Transaction,
        *,
        commit: bool,
    ) -> None:
        """Commit or roll back `transaction`, then give `conn` back to the pool."""
        try:
            if commit:
                await _commit(conn, transaction)
            else:
                await transaction.rollback()
        finally:
            if self._on_end is not None:
                self._on_end(conn)
            await self._release(conn)

    async def _release(self, conn: asyncpg.Connection) -> None:
        """Give `conn` back to the pool, logging a release that fails."""
        try:
            await self._pool.release(conn)
        except Exception:
            _logger.exception(
                "A request transaction could not give its connection back "
                "to the pool."
            )


class TransactionAbortedError(Exception):
    """Raised when a commit found its transaction aborted, so Postgres rolled it back.

    A statement failed in the transaction, and the code that ran it caught
    the error without a savepoint.
    """

    sqlstate = "25P02"
    """The SQLSTATE Postgres gives every statement after the failed one."""


async def _commit(conn: asyncpg.Connection, transaction: Transaction) -> None:
    """Commit, reading the command tag asyncpg's own commit discards.

    Postgres answers the `COMMIT` of an aborted transaction with the tag
    `ROLLBACK`, and raises nothing.

    Raises:
        TransactionAbortedError: If Postgres rolled the transaction back.
    """
    # The transaction leaves asyncpg's book, as its own commit does, so
    # the pool takes the connection back without rolling back again.
    owner: Any = getattr(transaction, "_connection", None)
    if getattr(owner, "_top_xact", None) is transaction:
        owner._top_xact = None  # noqa: SLF001
    tag = await conn.execute("COMMIT")
    if tag == "ROLLBACK":
        raise TransactionAbortedError


_ENDED: Final = (
    "The transaction of this request already ended, so its connection is "
    "back in the pool. Code that runs after the response, such as a "
    "background task, opens a transaction of its own."
)
"""Why a connection is refused once its transaction ended."""


async def _settle(work: Coroutine[Any, Any, None]) -> None:
    """Run `work` to its end in a task of its own, whatever cancels the caller.

    A cancelled caller waits for `work`, then is cancelled. What `work`
    raised is then logged, since the caller can no longer answer it.

    Raises:
        Exception: What `work` raised, when the caller was not cancelled.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.wait((task,))
            except asyncio.CancelledError:
                cancelled = True
    if not cancelled:
        task.result()
        return
    error = None if task.cancelled() else task.exception()
    if error is not None:
        _logger.error(
            "A request transaction failed to end after its request was "
            "cancelled, so nothing it did was kept: %s: %s",
            type(error).__name__,
            error,
        )
    raise asyncio.CancelledError


_OWNERS: list[str] = []
"""How to cover a route with each component that runs requests in a transaction."""


def name_owner(fix: str) -> None:
    """Name how a component covers a route with a transaction.

    A request that asks for the connection on a route no component covers
    is refused with each fix named here.
    """
    if fix not in _OWNERS:
        _OWNERS.append(fix)


async def connection_of(scope: Scope) -> asyncpg.Connection:
    """Return the connection of the request's transaction.

    It is the connection of the transaction the component covering the
    route opened, whichever component that is. A request with no such
    transaction is logged at error level, naming its route, and refused.

    Raises:
        OutOfContextError: If no component runs this request in a
            transaction, or its transaction already ended.
        TransactionUnavailableError: If no connection came free in time.
    """
    transaction: RequestTransaction | None = scope.get(TRANSACTION_KEY)
    if transaction is None:
        route = redact_url(read_route(scope) or scope.get("path", ""))
        owners = " or ".join(_OWNERS) or "a component that runs it in one"
        msg = (
            f"The route {route} asked for the transaction connection, and no "
            f"component runs it in a transaction. Cover the route and its "
            f"method with {owners}."
        )
        _logger.error(msg)
        raise OutOfContextError(msg)
    return await transaction.connection()


_ACCESSOR: Final = "__grelmicro_transaction_connection__"
"""Set on a function that hands out the connection of the request's transaction."""


def declare_accessor[T](target: T) -> T:
    """Mark `target` as handing out the request's transaction connection.

    Route reading takes such a dependency as a plain value, never as a
    check of its own.
    """
    setattr(target, _ACCESSOR, True)
    return target


def is_accessor(target: object) -> bool:
    """Return whether `target` hands out the request's transaction connection."""
    return bool(getattr(target, _ACCESSOR, False))


async def mark_raised(exc: BaseException, scope: Scope) -> None:
    """Mark the request's transaction for rollback.

    Litestar runs it as an `after_exception` hook, for every exception it
    renders, before it renders it.
    """
    transaction: RequestTransaction | None = scope.get(TRANSACTION_KEY)
    if transaction is not None:
        transaction.mark(exc)


def watch_raises(scope: Scope, transaction: RequestTransaction) -> bool:
    """Make every exception handler of the request mark `transaction`.

    On Starlette and FastAPI, the handler maps Starlette's exception
    middleware left in the scope are replaced, for this request only, by
    new maps whose handlers mark the transaction, then answer as the
    original does. The shared maps are never changed. A sync handler still
    runs in the threadpool. On Litestar, the `after_exception` hook marks
    it, so nothing is replaced.

    Returns False when the scope carries neither, and logs at error level,
    so the request fails closed.
    """
    if "litestar_app" in scope:
        return True
    pair = scope.get(HANDLERS_KEY)
    if not (
        isinstance(pair, tuple)
        and len(pair) == 2  # noqa: PLR2004
        and all(isinstance(handlers, dict) for handlers in pair)
    ):
        _logger.error(
            "The request to %s carries no exception handler maps under %r, "
            "so a raise could not be told from a response. It was rolled "
            "back and answered 500. This Starlette (%s) is not one grelmicro "
            "reads the maps of.",
            redact_url(read_route(scope) or scope.get("path", "")),
            HANDLERS_KEY,
            _starlette_version(),
        )
        return False
    exception_handlers, status_handlers = pair
    scope[HANDLERS_KEY] = (
        {
            key: _marking(handler, transaction)
            for key, handler in exception_handlers.items()
        },
        {
            key: _marking(handler, transaction)
            for key, handler in status_handlers.items()
        },
    )
    return True


def _starlette_version() -> str:
    """Return the installed Starlette version, or `unknown`."""
    try:
        import starlette  # noqa: PLC0415
    except ImportError:  # pragma: no cover - Starlette ships with the apps
        return "unknown"
    return str(getattr(starlette, "__version__", "unknown"))


def _marking(
    handler: Callable[..., Any], transaction: RequestTransaction
) -> Callable[..., Awaitable[Any]]:
    """Return `handler`, marking `transaction` before it answers.

    The mark is read off the exception before the original runs, since
    Starlette clears its traceback once a handler answered.
    """
    from starlette._utils import is_async_callable  # noqa: PLC0415
    from starlette.concurrency import run_in_threadpool  # noqa: PLC0415

    if is_async_callable(handler):

        async def marked_async(conn: Any, exc: BaseException) -> Any:  # noqa: ANN401
            transaction.mark(exc)
            return await handler(conn, exc)

        return marked_async

    async def marked(conn: Any, exc: BaseException) -> Any:  # noqa: ANN401
        transaction.mark(exc)
        return await run_in_threadpool(handler, conn, exc)

    return marked


@dataclass(frozen=True, slots=True)
class HeldResponse:
    """A response the route returned, held whole until the commit."""

    status: int
    headers: Sequence[tuple[bytes, bytes]]
    body: bytes
    trailers: bool


def registered_errors(scope: Scope) -> ErrorResponses:
    """Return the app's `ErrorResponses`, or the default when none is set."""
    app = scope.get("app")
    registered = getattr(
        getattr(app, "state", None), "grelmicro_error_responses", None
    )
    return registered if registered is not None else ErrorResponses()


async def answer(
    send: Send,
    scope: Scope,
    kind: Kind,
    detail: str | None = None,
    *,
    retry_after: float | None = None,
) -> None:
    """Answer a request grelmicro refuses itself, in the app's error format.

    Rendered through whichever `ErrorResponses` the app registered, read
    from the app the scope carries, so what the schema publishes is what
    the wire returns. An app that registered none gets RFC 9457.
    """
    errors = registered_errors(scope)
    rendered = errors._render_occurrence(  # noqa: SLF001
        Occurrence(
            kind,
            detail=detail,
            extensions=(
                {} if retry_after is None else {"retry_after": retry_after}
            ),
        ),
        instance=scope["path"],
    )
    await send_error(send, rendered)


async def serve(
    app: ASGIApp,
    scope: Scope,
    receive: Receive,
    send: Send,
    transaction: RequestTransaction,
    *,
    max_response_size: int,
    refuse: Callable[[HeldResponse], str | None] | None = None,
    store: Callable[[HeldResponse, asyncpg.Connection], Awaitable[None]]
    | None = None,
) -> None:
    """Run the route in `transaction`, and commit before its first byte.

    A response the route returns is held, up to `max_response_size`. On its
    last body chunk, inside the route's `send`, it commits and is sent, or
    rolls back:

    - A raise a handler answered, or a status of 500 or more, rolls back,
      and the response is sent as is.
    - `refuse` returns why a response cannot be committed, or None. A
      refused response rolls back, logged at error level. A status of 400
      or more is sent as is, and a lower one is answered `500`, so the
      client never reads a success for work that was undone. A response
      over `max_response_size` is refused the same way.
    - Otherwise `store` writes on the connection, the transaction commits,
      and the connection goes back to the pool before the response is
      forwarded.

    A commit that fails is raised into the route's `send`, so the route
    stops. Once the route unwinds, it is answered `503` with
    `Retry-After` for a serialization failure or a deadlock, and `500`
    otherwise. A route that returns without a last body chunk is rolled
    back and answered `500`. An exception that leaves the route rolls back
    and is raised again, except `TransactionUnavailableError`, answered
    `503`.

    A request whose scope carries no exception handler maps the
    transaction can read is rolled back and answered `500`.

    A client that leaves while a streamed response is held rolls it back:
    the route's next `send` raises `ClientDisconnectedError`, as a server
    on ASGI 2.4 does.
    """
    if not watch_raises(scope, transaction):
        await transaction.end(commit=False)
        await answer(send, scope, TRANSACTION_FAILED)
        return
    extensions = scope.get("extensions")
    if extensions:
        scope["extensions"] = {
            name: value
            for name, value in extensions.items()
            if name not in _BUFFERED_EXTENSIONS
        }
    scope[TRANSACTION_KEY] = transaction
    client = _Client(receive)
    holder = _Holder(
        send,
        scope,
        transaction,
        client,
        max_response_size=max_response_size,
        refuse=refuse,
        store=store,
    )
    try:
        try:
            await app(scope, client, holder)
        except BaseException as exc:
            if await holder.raised(exc):
                return
            raise
        await holder.returned()
    finally:
        client.close()


class _Client:
    """The `receive` a route reads, which also tells when the client left.

    While a response is held, nothing reaches the client, so a server on
    ASGI 2.4 or later never fails a `send`, and a held stream would run on
    until `max_response_size`. So the holder listens for the disconnect
    itself while it holds a stream. One `receive` runs at a time, shared
    by the route and the holder. A request body message the holder reads
    first is kept for the route, up to `_READ_AHEAD` bytes.
    """

    __slots__ = (
        "_ahead",
        "_ahead_size",
        "_direct",
        "_pending",
        "_receive",
        "left",
    )

    def __init__(self, receive: Receive) -> None:
        """Read messages from `receive`."""
        self._receive = receive
        self._pending: asyncio.Future[Message] | None = None
        self._ahead: collections.deque[Message] = collections.deque()
        self._ahead_size = 0
        self._direct = 0
        self.left = False
        """Whether the client disconnected."""

    async def __call__(self) -> Message:
        """Return the next message, in the order the server sent them."""
        if self._ahead:
            return self._ahead.popleft()
        if self.left:
            return {"type": "http.disconnect"}
        pending = self._pending
        self._direct += 1
        try:
            if pending is None:
                message = await self._receive()
            else:
                message = await asyncio.shield(pending)
                self._pending = None
        finally:
            self._direct -= 1
        if message["type"] == "http.disconnect":
            self.left = True
        return message

    def gone(self) -> bool:
        """Return whether the client left, listening for it from now on.

        Never while the route waits on a message of its own, and no longer
        once the request body it left unread is over `_READ_AHEAD` bytes.
        """
        if self.left or self._direct:
            return self.left
        pending = self._pending
        if pending is not None:
            if not pending.done():
                return False
            if pending.cancelled() or pending.exception() is not None:
                return False
            self._pending = None
            message = pending.result()
            if message["type"] == "http.disconnect":
                self.left = True
                return True
            self._ahead.append(message)
            self._ahead_size += len(message.get("body", b""))
        if self._ahead_size <= _READ_AHEAD:
            self._pending = asyncio.ensure_future(self._receive())
        return False

    def close(self) -> None:
        """Stop listening once the request is settled."""
        pending = self._pending
        if pending is None:
            return
        if not pending.done():
            pending.cancel()
        elif not pending.cancelled():
            pending.exception()


class _Holder:
    """The `send` a route answers through, holding its response until the commit."""

    __slots__ = (
        "_chunks",
        "_client",
        "_max",
        "_refuse",
        "_scope",
        "_send",
        "_size",
        "_start",
        "_store",
        "_transaction",
        "commit_error",
        "sent",
        "state",
    )

    def __init__(
        self,
        send: Send,
        scope: Scope,
        transaction: RequestTransaction,
        client: _Client,
        *,
        max_response_size: int,
        refuse: Callable[[HeldResponse], str | None] | None,
        store: Callable[[HeldResponse, asyncpg.Connection], Awaitable[None]]
        | None,
    ) -> None:
        """Hold what the route sends to `send`."""
        self._send = send
        self._scope = scope
        self._transaction = transaction
        self._client = client
        self._max = max_response_size
        self._refuse = refuse
        self._store = store
        self._start: Message | None = None
        self._chunks: list[bytes] = []
        self._size = 0
        self.commit_error: Exception | None = None
        self.sent = False
        """Whether anything reached the client."""
        self.state = "holding"
        """`holding`, `passing` once forwarding, `dropping` once replaced."""

    async def __call__(self, message: Message) -> None:
        """Hold the message, or decide on the last body chunk."""
        if self.state == "passing":
            await self._send(message)
            return
        if self.state == "dropping":
            return
        kind = message["type"]
        if kind == "http.response.start":
            self._start = message
            return
        if kind != "http.response.body" or self._start is None:
            return
        chunk = message.get("body", b"")
        self._size += len(chunk)
        if self._size > self._max:
            await self._over(message)
            return
        self._chunks.append(chunk)
        if message.get("more_body", False):
            if self._client.gone():
                await self._left()
            return
        await self._decide()

    async def _left(self) -> None:
        """Roll back a response the client left before it was sent.

        Raised into the route, as a server on ASGI 2.4 raises from a `send`
        to a closed connection, so a stream stops.

        Raises:
            ClientDisconnectedError: Always.
        """
        self.state = "dropping"
        await self._transaction.end(commit=False)
        raise ClientDisconnectedError

    def _held(self) -> HeldResponse:
        """Return the response held so far."""
        start = self._start
        assert start is not None  # noqa: S101
        return HeldResponse(
            status=start["status"],
            headers=list(start.get("headers", ())),
            body=b"".join(self._chunks),
            trailers=bool(start.get("trailers", False)),
        )

    async def _over(self, message: Message) -> None:
        """Give up holding a response over the size the commit waits for.

        A transaction that never took a connection has nothing to commit,
        so the response streams on as it is.
        """
        transaction = self._transaction
        status = self._held().status
        if not transaction.opened:
            await transaction.end(commit=False)
            await self._forward(message)
            return
        await transaction.end(commit=False)
        _logger.error(
            "The response of %s was rolled back: its body is over "
            "max_response_size (%d bytes), the most held until the commit.",
            self._route(),
            self._max,
        )
        if status >= _MIN_ERROR_STATUS:
            await self._forward(message)
            return
        await self._fail()

    async def _decide(self) -> None:
        """Commit and send, or roll back, on the last body chunk.

        Raises:
            Exception: What storing or committing raised, into the route.
        """
        transaction = self._transaction
        held = self._held()
        if transaction.raised is not None or held.status >= _MIN_SERVER_ERROR:
            await transaction.end(commit=False)
            await self._forward(None)
            return
        reason = None if self._refuse is None else self._refuse(held)
        if reason is not None:
            await transaction.end(commit=False)
            _logger.error(
                "The response of %s was rolled back: %s.",
                self._route(),
                reason,
            )
            if held.status >= _MIN_ERROR_STATUS:
                await self._forward(None)
            else:
                await self._fail()
            return
        try:
            if self._store is not None and transaction.opened:
                await self._store(held, await transaction.connection())
            await transaction.end(commit=True)
        except Exception as error:
            if getattr(error, "sqlstate", None) == _ABORTED:
                await self._aborted(held)
                return
            self.commit_error = error
            self.state = "dropping"
            await transaction.end(commit=False)
            raise
        except BaseException:
            await transaction.end(commit=False)
            raise
        await self._forward(None)

    async def _aborted(self, held: HeldResponse) -> None:
        """Roll back a transaction a caught database error aborted.

        The route caught the error without a savepoint, so Postgres refuses
        every later statement and nothing can commit. A status of 400 or
        more is sent as is, and a lower one is answered `500`, so the client
        never reads a success for work that was undone.
        """
        await self._transaction.end(commit=False)
        _logger.log(
            logging.WARNING
            if held.status >= _MIN_ERROR_STATUS
            else logging.ERROR,
            "The route %s caught a database error, so its transaction was "
            "aborted and rolled back, and nothing was kept. Catch a database "
            "error inside a savepoint, async with conn.transaction(), to "
            "go on after it.",
            self._route(),
        )
        if held.status >= _MIN_ERROR_STATUS:
            await self._forward(None)
            return
        await self._fail()

    async def _forward(self, last: Message | None) -> None:
        """Send the held response, then pass the rest of the route's messages on.

        `last` is the message that ended the holding, sent as it is after
        the held chunks. None sends the held body as one last chunk.
        """
        self.state = "passing"
        self.sent = True
        start = self._start
        assert start is not None  # noqa: S101
        await self._send(start)
        if last is None:
            await self._send(
                {
                    "type": "http.response.body",
                    "body": b"".join(self._chunks),
                    "more_body": False,
                }
            )
            return
        if self._chunks:
            await self._send(
                {
                    "type": "http.response.body",
                    "body": b"".join(self._chunks),
                    "more_body": True,
                }
            )
        self._chunks.clear()
        await self._send(last)

    async def _fail(
        self, kind: Kind = TRANSACTION_FAILED, retry_after: float | None = None
    ) -> None:
        """Answer the request, dropping whatever the route sends after."""
        self.state = "dropping"
        self.sent = True
        await answer(self._send, self._scope, kind, retry_after=retry_after)

    def _route(self) -> str:
        """Return the route of the request, for a log line."""
        return redact_url(
            read_route(self._scope) or self._scope.get("path", "")
        )

    async def returned(self) -> None:
        """Settle a route that returned.

        A failed commit is answered now that the route unwound. A route
        that never sent its last body chunk is rolled back and answered
        `500`.
        """
        if self.commit_error is not None:
            await self._commit_failed(self.commit_error)
            return
        if self.state != "holding":
            return
        await self._transaction.end(commit=False)
        _logger.error(
            "The route %s returned without finishing its response, so its "
            "transaction was rolled back and it was answered 500.",
            self._route(),
        )
        await self._fail()

    async def raised(self, exc: BaseException) -> bool:
        """Settle a route that raised, and return whether it was answered.

        A failed commit is answered now that the route unwound, and so is
        a transaction that could not take a connection. The error a route
        raises once its client left is dropped, since nobody is there to
        read an answer. Anything else rolls back and is raised again.
        """
        transaction = self._transaction
        if self.commit_error is not None:
            await self._commit_failed(self.commit_error)
            return True
        if (
            isinstance(exc, Exception)
            and self._client.left
            and self.state == "dropping"
            and not self.sent
        ):
            return True
        if not transaction.ended:
            transaction.mark(exc)
        await transaction.end(commit=False)
        if not self.sent and isinstance(
            _unwrapped(exc), TransactionUnavailableError
        ):
            await self._fail(TRANSACTION_UNAVAILABLE, RETRY_AFTER)
            return True
        return False

    async def _commit_failed(self, error: Exception) -> None:
        """Answer a commit that failed: `503` when a retry clears it, else `500`.

        Nothing reached the client: the commit comes before the first byte,
        and what the route sends after a failed one is dropped.
        """
        retryable = getattr(error, "sqlstate", None) in _RETRYABLE
        _logger.error(
            "The transaction of %s failed to commit, so nothing it did was "
            "kept: %s: %s",
            self._route(),
            type(error).__name__,
            error,
        )
        if retryable:
            await self._fail(TRANSACTION_CONFLICT, RETRY_AFTER)
            return
        await self._fail()


def _unwrapped(exc: BaseException) -> BaseException:
    """Return the one exception a group of one carries, or `exc` itself."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc
