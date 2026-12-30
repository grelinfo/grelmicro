"""Idempotent requests whose record is kept in the request's own transaction.

`IdempotentRequests(postgres, ...)` registers `TransactionIdempotencyMiddleware`.
It runs at the route, as the innermost grelmicro layer there, and runs each
covered request in a transaction on one pooled connection. The endpoint's
writes on that connection and the stored response commit together, before
the first byte of the response is sent.
"""

from __future__ import annotations

import functools
import hashlib
import logging
from typing import TYPE_CHECKING, Any, Final

from grelmicro._paths import read_route, route_path, selects
from grelmicro._redact import redact_url
from grelmicro.http._gate import DECLARATION_KEY, edge_at, hand_on
from grelmicro.http._kinds import (
    _IN_FLIGHT_RETRY_AFTER,
    IDEMPOTENCY_IN_FLIGHT,
    IDEMPOTENCY_KEY_INVALID,
    REQUEST_BODY_TOO_LARGE,
    REQUEST_REFUSED,
    TRANSACTION_UNAVAILABLE,
)
from grelmicro.http._transaction import (
    RETRY_AFTER,
    HeldResponse,
    RequestTransaction,
    answer,
    serve,
)
from grelmicro.http.errors import TransactionUnavailableError
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyWaitTimeoutError,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, MutableMapping, Sequence
    from datetime import timedelta

    import asyncpg

    from grelmicro._config import Live
    from grelmicro.http._idempotency import RequestKeyFunction, _State
    from grelmicro.idempotency import Idempotency
    from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "RECORD_VERSION",
    "TransactionIdempotencyMiddleware",
    "UnreadableRecordError",
    "decode_record",
    "encode_record",
]

_logger = logging.getLogger("grelmicro")

RECORD_VERSION: Final = 1
"""The format of a stored response this release writes, its first byte.

Version 1 holds the status in two bytes, the header count in four, each
header name and value prefixed by its length in four bytes, then the body.
Every number is big-endian.
"""

_RETRYABLE: Final = frozenset({"40001", "40P01"})
"""SQLSTATEs of a serialization failure and a deadlock, which a retry clears."""

_LENGTH: Final = 4
"""Bytes of each length prefix in a stored response."""

_STATUS: Final = 2
"""Bytes of the status in a stored response."""


class UnreadableRecordError(ValueError):
    """Raised when a stored response is in a format this release cannot read."""


def encode_record(
    status: int, headers: Sequence[tuple[bytes, bytes]], body: bytes
) -> bytes:
    """Return a response as the bytes the record stores, in version 1."""
    out = bytearray((RECORD_VERSION,))
    out += status.to_bytes(_STATUS, "big")
    out += len(headers).to_bytes(_LENGTH, "big")
    for name, value in headers:
        out += len(name).to_bytes(_LENGTH, "big")
        out += name
        out += len(value).to_bytes(_LENGTH, "big")
        out += value
    out += body
    return bytes(out)


def decode_record(
    data: bytes,
) -> tuple[int, list[tuple[bytes, bytes]], bytes]:
    """Return the status, the headers and the body a record stores.

    Raises:
        UnreadableRecordError: If the record is in another version, or cut
            short.
    """
    view = memoryview(data)
    if not view or view[0] != RECORD_VERSION:
        version = view[0] if view else None
        msg = f"stored response format {version} is not one this release reads"
        raise UnreadableRecordError(msg)
    at = 1

    def take(size: int) -> bytes:
        nonlocal at
        if at + size > len(view):
            msg = "stored response is cut short"
            raise UnreadableRecordError(msg)
        chunk = bytes(view[at : at + size])
        at += size
        return chunk

    status = int.from_bytes(take(_STATUS), "big")
    count = int.from_bytes(take(_LENGTH), "big")
    headers = []
    for _ in range(count):
        name = take(int.from_bytes(take(_LENGTH), "big"))
        value = take(int.from_bytes(take(_LENGTH), "big"))
        headers.append((name, value))
    return status, headers, bytes(view[at:])


_UNSTORABLE: Final = {
    b"set-cookie": "it carries Set-Cookie",
    b"content-encoding": "it carries Content-Encoding",
}
"""Response headers that keep a response from being stored, with the reason."""


def _unstorable(held: HeldResponse) -> str | None:
    """Return why a response cannot be stored, or None.

    One carrying `Set-Cookie` would hand one caller's cookie to the next,
    one carrying `Content-Encoding` stores bytes another client may not
    read, and trailers are not stored.
    """
    for name, _value in held.headers:
        reason = _UNSTORABLE.get(name.lower())
        if reason is not None:
            return reason
    if held.trailers:
        return "it declares trailers"
    return None


class TransactionIdempotencyMiddleware:
    """Run each covered request in a transaction that also stores its response.

    Registered by `IdempotentRequests` with a Postgres source, never added by
    hand. A request carrying a key is read whole and fingerprinted, a live
    record replays without a transaction, and a new key is claimed in the
    request's transaction before the route runs. A request without a key
    runs in a transaction that takes its connection on the first accessor
    call, and stores nothing.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        idempotency: Idempotency[Any],
        store: PostgresIdempotencyAdapter,
        key: RequestKeyFunction,
        live: Live[_State],
        checked: Callable[[object, str], str],
    ) -> None:
        """Run `app` at the route, storing through `store`."""
        self.app = app
        self._idempotency = idempotency
        self._store = store
        self._key = key
        self._live = live
        self._checked = checked

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Replay, run in a transaction, or pass the request through."""
        state = self._live.state
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        edge = edge_at(state.routed, scope)
        if edge is not None:
            await hand_on(self.app, edge, scope, receive, send)
            return
        from grelmicro.http._idempotency import (  # noqa: PLC0415
            _header_value,
            declared_key,
        )

        declared = declared_key(scope)
        config = state.config
        if declared is None and (
            scope["method"] not in state.methods
            or DECLARATION_KEY not in scope
            or not selects(
                route_path(scope),
                include=config.include,
                exclude=config.exclude,
            )
        ):
            await self.app(scope, receive, send)
            return
        key = _header_value(scope["headers"], state.header)
        if not key:
            if config.require_key or (
                declared is not None and declared.idempotency_key_required
            ):
                await answer(
                    send,
                    scope,
                    IDEMPOTENCY_KEY_INVALID,
                    f"The {config.key_header} header is required on this "
                    f"request and was not sent.",
                )
                return
            await serve(
                self.app,
                scope,
                receive,
                send,
                RequestTransaction(self._pool(), timeout=self._timeout()),
                max_response_size=self._max_response_size(),
            )
            return
        await self._keyed(scope, receive, send, state, key)

    def _pool(self) -> asyncpg.Pool:
        """Return the pool of the store's provider."""
        return self._store.provider.client

    def _timeout(self) -> float:
        """Return how long a request waits for a pool connection."""
        return self._live.state.config.pool_timeout

    def _max_response_size(self) -> int:
        """Return the largest response held until the commit."""
        config = self._live.state.config
        return config.max_response_size or config.max_body_size

    async def _keyed(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        state: _State,
        key: str,
    ) -> None:
        """Refuse a bad key, then replay or run the request under its claim."""
        from grelmicro.http._idempotency import (  # noqa: PLC0415
            _KEY_CHARS,
            _MAX_KEY_LENGTH,
            _buffer_request,
        )

        config = state.config
        header = config.key_header
        if len(key) > _MAX_KEY_LENGTH:
            await answer(
                send,
                scope,
                IDEMPOTENCY_KEY_INVALID,
                f"The {header} header is longer than {_MAX_KEY_LENGTH} "
                f"characters.",
            )
            return
        if not _KEY_CHARS.fullmatch(key):
            await answer(
                send,
                scope,
                IDEMPOTENCY_KEY_INVALID,
                f"The {header} header holds a character it cannot carry. Use "
                f"printable ASCII, such as a UUID.",
            )
            return
        body, too_large, receive = await _buffer_request(
            receive, config.max_body_size
        )
        if too_large:
            await answer(send, scope, REQUEST_BODY_TOO_LARGE)
            return
        if body is None:
            # The client left before its body ended. No connection was taken.
            return
        fingerprint = hashlib.sha256(body).hexdigest()
        storage_key = self._checked(self._key(scope, key), key)
        name = self._idempotency.name
        timeout = config.pool_timeout
        pool = self._pool()
        try:
            async with pool.acquire(timeout=timeout) as conn:
                found = await self._store._peek(conn, name, storage_key)  # noqa: SLF001
        except TimeoutError:
            await _unavailable(send, scope)
            return
        if found is not None:
            await self._found(send, scope, state, found, fingerprint)
            return
        await self._claimed(
            scope, receive, send, state, storage_key, fingerprint
        )

    async def _claimed(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        state: _State,
        storage_key: str,
        fingerprint: str,
    ) -> None:
        """Claim the key in a new transaction, then run the route in it."""
        from grelmicro.idempotency.postgres import (  # noqa: PLC0415
            mark_claimed,
            unmark_claimed,
        )

        name = self._idempotency.name
        ttl = self._idempotency._config.ttl  # noqa: SLF001
        transaction = RequestTransaction(
            self._pool(), timeout=self._timeout(), on_end=unmark_claimed
        )
        try:
            conn = await transaction.connection()
        except TransactionUnavailableError:
            await _unavailable(send, scope)
            return
        try:
            stored = await self._store._claim(  # noqa: SLF001
                conn,
                name=name,
                key=storage_key,
                fingerprint=fingerprint,
                ttl=ttl,
                max_wait=0,
            )
        except IdempotencyConflictError:
            await transaction.end(commit=False)
            await self._reused(send, scope, state)
            return
        except IdempotencyWaitTimeoutError:
            await transaction.end(commit=False)
            await _in_flight(send, scope, state)
            return
        except Exception as error:
            await transaction.end(commit=False)
            if getattr(error, "sqlstate", None) not in _RETRYABLE:
                raise
            await _in_flight(send, scope, state)
            return
        except BaseException:
            await transaction.end(commit=False)
            raise
        if stored is not None:
            await transaction.end(commit=False)
            await self._found(send, scope, state, (fingerprint, stored), None)
            return
        mark_claimed(conn)
        await serve(
            self.app,
            scope,
            receive,
            send,
            transaction,
            max_response_size=self._max_response_size(),
            refuse=_unstorable,
            store=functools.partial(
                self._write, name, storage_key, ttl, state.replay_header
            ),
        )

    async def _write(
        self,
        name: str,
        key: str,
        ttl: timedelta,
        replay_header: bytes,
        held: HeldResponse,
        conn: asyncpg.Connection,
    ) -> None:
        """Store the held response under the claim, in the transaction."""
        dropped = (b"content-length", replay_header)
        headers = [
            (name_, value)
            for name_, value in held.headers
            if name_.lower() not in dropped
        ]
        await self._store._store(  # noqa: SLF001
            conn,
            name=name,
            key=key,
            response=encode_record(held.status, headers, held.body),
            ttl=ttl,
        )

    async def _found(
        self,
        send: Send,
        scope: Scope,
        state: _State,
        found: tuple[str | None, bytes],
        fingerprint: str | None,
    ) -> None:
        """Replay a live record, or refuse a key reused with another body."""
        from grelmicro.http._idempotency import (  # noqa: PLC0415
            _REPLAYED_SCOPE_KEY,
            _Entry,
            _send_stored,
        )

        stored_fingerprint, response = found
        if (
            fingerprint is not None
            and stored_fingerprint is not None
            and stored_fingerprint != fingerprint
        ):
            await self._reused(send, scope, state)
            return
        try:
            status, headers, body = decode_record(response)
        except UnreadableRecordError:
            _logger.exception(
                "The stored response of %s could not be read, so the "
                "request was refused rather than run again.",
                redact_url(read_route(scope) or scope.get("path", "")),
            )
            await answer(
                send,
                scope,
                REQUEST_REFUSED,
                "The stored response of this request is in a format this "
                "replica cannot read. Retry after the delay in the "
                "Retry-After header.",
                retry_after=RETRY_AFTER,
            )
            return
        scope[_REPLAYED_SCOPE_KEY] = True
        await _send_stored(
            send,
            _Entry(
                status=status,
                headers=[
                    (name.decode("latin-1"), value.decode("latin-1"))
                    for name, value in headers
                ],
                body=body.decode("latin-1"),
            ),
            head=scope["method"] == "HEAD",
            replay_header=state.replay_header,
        )

    async def _reused(self, send: Send, scope: Scope, state: _State) -> None:
        """Refuse a key reused with another body."""
        await answer(
            send,
            scope,
            state.reused,
            f"The {state.config.key_header} header was already used with a "
            f"different request payload. Use a fresh key, or resend the "
            f"original payload.",
        )


async def _in_flight(send: Send, scope: Scope, state: _State) -> None:
    """Refuse a duplicate of a request whose transaction still holds the key."""
    await answer(
        send,
        scope,
        IDEMPOTENCY_IN_FLIGHT,
        f"A request with this {state.config.key_header} is still running. "
        f"Retry after the delay in the Retry-After header to read its "
        f"response.",
        retry_after=_IN_FLIGHT_RETRY_AFTER,
    )


async def _unavailable(send: Send, scope: Scope) -> None:
    """Refuse a request no pool connection came free for in time."""
    await answer(send, scope, TRANSACTION_UNAVAILABLE, retry_after=RETRY_AFTER)
