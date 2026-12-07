"""Property tests for the request transaction's stored responses and keys.

Hypothesis draws statuses, headers, bodies, chunkings and keys. The stored
format must give back exactly what was stored, a replay must send exactly
what the route answered, a body must fingerprint the same however it was
cut into chunks, and a key must be refused or accepted the same way every
time.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import random
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from grelmicro.http import IdempotentRequestsConfig
from grelmicro.http._idempotency import (
    _KEY_CHARS,
    _MAX_KEY_LENGTH,
    _MIN_CONTENT_STATUS,
    _REPLAY_MARK,
    _buffer_request,
    _header_value,
    _state_of,
)
from grelmicro.http._idempotency_transaction import (
    RECORD_VERSION,
    TransactionIdempotencyMiddleware,
    UnreadableRecordError,
    decode_record,
    encode_record,
)
from grelmicro.http._kinds import BODYLESS_STATUSES
from grelmicro.http._transaction import HeldResponse

if TYPE_CHECKING:
    from collections.abc import MutableMapping

    Message = MutableMapping[str, Any]

MAX_BODY = IdempotentRequestsConfig(fingerprint_body=True).max_body_size
"""The default size limit on a request body and a held response."""

STATE = _state_of(IdempotentRequestsConfig(fingerprint_body=True))
"""The default configuration, as the middleware reads it."""

REPLAY = STATE.replay_header
"""The replay header, as it goes on the wire."""

PRINTABLE = range(0x20, 0x7F)
"""The code points a key may hold: printable US-ASCII."""

NAMES = st.one_of(
    st.sampled_from(
        [b"content-type", b"x-a", b"X-A", b"link", b"content-length", REPLAY]
    ),
    st.binary(max_size=40),
)
"""Header names: repeated common ones, the dropped ones, and any bytes."""

HEADERS = st.lists(st.tuples(NAMES, st.binary(max_size=200)), max_size=12)
"""Header lists, with repeated names and values outside ASCII."""


@st.composite
def bodies(draw: st.DrawFn) -> bytes:
    """Return a body: empty, small and binary, or up to the size limit."""
    if draw(st.booleans()):
        return draw(st.binary(max_size=2048))
    size = draw(st.sampled_from([0, 1, MAX_BODY - 1, MAX_BODY]))
    return random.Random(size).randbytes(size)  # noqa: S311


@settings(max_examples=300, deadline=None)
@given(status=st.integers(0, 65535), headers=HEADERS, body=bodies())
def test_record_round_trips(
    status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    """A stored response decodes to exactly what was encoded."""
    record = encode_record(status, headers, body)
    assert record[0] == RECORD_VERSION
    assert decode_record(record) == (status, headers, body)


@settings(max_examples=500, deadline=None)
@given(data=st.binary(max_size=300))
def test_any_bytes_decode_or_are_refused(data: bytes) -> None:
    """Any bytes read back as a record that re-encodes to them, or are refused."""
    try:
        status, headers, body = decode_record(data)
    except UnreadableRecordError:
        return
    assert encode_record(status, headers, body) == data


@settings(max_examples=300, deadline=None)
@given(
    status=st.integers(0, 65535), headers=HEADERS, body=st.binary(max_size=64)
)
def test_a_record_cut_in_its_headers_is_refused(
    status: int, headers: list[tuple[bytes, bytes]], body: bytes
) -> None:
    """A record cut before its body starts is refused, never read short."""
    record = encode_record(status, headers, body)
    start = len(record) - len(body)
    for cut in range(start):
        with pytest.raises(UnreadableRecordError):
            decode_record(record[:cut])


@settings(max_examples=100, deadline=None)
@given(data=st.binary(max_size=40), version=st.integers(0, 255))
def test_another_version_is_refused(data: bytes, version: int) -> None:
    """A first byte that is not this release's version is refused."""
    assume(version != RECORD_VERSION)
    with pytest.raises(UnreadableRecordError):
        decode_record(bytes([version]) + data)


class _Store:
    """Keeps what the middleware writes, in place of Postgres."""

    def __init__(self) -> None:
        self.written: bytes | None = None

    async def _store(self, conn: object, **kwargs: Any) -> None:  # noqa: ANN401, ARG002
        self.written = kwargs["response"]


def _middleware(store: object) -> TransactionIdempotencyMiddleware:
    return TransactionIdempotencyMiddleware(
        cast("Any", None),
        idempotency=cast("Any", SimpleNamespace(name="http")),
        store=cast("Any", store),
        key=lambda _scope, key: key,
        live=cast("Any", None),
        checked=lambda stored, _key: cast("str", stored),
    )


async def _store_then_replay(held: HeldResponse, method: str) -> list[Message]:
    store = _Store()
    middleware = _middleware(store)
    await middleware._write(
        "http", "key", timedelta(days=1), REPLAY, held, cast("Any", None)
    )
    assert store.written is not None
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await middleware._found(
        send,
        {"type": "http", "method": method, "path": "/"},
        STATE,
        ("fingerprint", store.written),
        "fingerprint",
    )
    return sent


@settings(max_examples=300, deadline=None)
@given(
    status=st.integers(100, 599),
    headers=HEADERS,
    body=bodies(),
    method=st.sampled_from(["POST", "HEAD"]),
)
def test_a_replay_sends_what_the_route_answered(
    status: int,
    headers: list[tuple[bytes, bytes]],
    body: bytes,
    method: str,
) -> None:
    """A replay sends the status, the headers and the body byte for byte.

    The stored headers drop `content-length` and the replay header, and
    the replay adds the length of the body and its marker.
    """
    held = HeldResponse(
        status=status, headers=headers, body=body, trailers=False
    )

    start, last = asyncio.run(_store_then_replay(held, method))

    kept = [
        (name, value)
        for name, value in headers
        if name.lower() not in {b"content-length", REPLAY}
    ]
    added = []
    if status >= _MIN_CONTENT_STATUS and status not in BODYLESS_STATUSES:
        added.append((b"content-length", str(len(body)).encode()))
    assert start == {
        "type": "http.response.start",
        "status": status,
        "headers": [*kept, *added, (REPLAY, _REPLAY_MARK)],
    }
    assert last == {
        "type": "http.response.body",
        "body": b"" if method == "HEAD" else body,
    }


def _chunked(body: bytes, cuts: list[int]) -> list[Message]:
    points = sorted({cut % (len(body) + 1) for cut in cuts})
    edges = [0, *points, len(body)]
    parts = [body[a:b] for a, b in itertools.pairwise(edges)]
    return [
        {"type": "http.request", "body": part, "more_body": True}
        for part in parts[:-1]
    ] + [{"type": "http.request", "body": parts[-1], "more_body": False}]


async def _buffered(
    messages: list[Message], max_body_size: int
) -> tuple[bytes | None, bool, list[Message]]:
    queue = [*messages, {"type": "http.disconnect"}]

    async def receive() -> Message:
        return queue.pop(0)

    body, too_large, replay = await _buffer_request(receive, max_body_size)
    seen = []
    if not too_large:
        while True:
            message = await replay()
            seen.append(message)
            if message["type"] == "http.disconnect":
                break
    return body, too_large, seen


@settings(max_examples=300, deadline=None)
@given(
    body=st.binary(max_size=512),
    cuts=st.lists(st.integers(0, 600), max_size=8),
    limit=st.integers(0, 600),
)
def test_a_body_reads_whole_however_it_is_chunked(
    body: bytes, cuts: list[int], limit: int
) -> None:
    """The body, its size check and what the route reads ignore the chunking."""
    messages = _chunked(body, cuts)

    read, too_large, seen = asyncio.run(_buffered(messages, limit))

    assert too_large == (len(body) > limit)
    if not too_large:
        assert read == body
        assert seen == [*messages, {"type": "http.disconnect"}]


@settings(max_examples=200, deadline=None)
@given(
    body=st.binary(min_size=1, max_size=256),
    cuts=st.lists(st.integers(0, 300), max_size=6),
)
def test_a_client_that_leaves_mid_body_is_never_fingerprinted(
    body: bytes, cuts: list[int]
) -> None:
    """A body cut by a disconnect reads as no body, not a shorter one."""
    messages = _chunked(body, cuts)
    messages[-1] = {**messages[-1], "more_body": True}

    read, too_large, _ = asyncio.run(_buffered(messages, MAX_BODY))

    assert read is None
    assert not too_large


@settings(max_examples=300, deadline=None)
@given(
    first=st.binary(max_size=256),
    second=st.binary(max_size=256),
    cuts=st.lists(st.integers(0, 300), max_size=6),
    other_cuts=st.lists(st.integers(0, 300), max_size=6),
)
def test_fingerprints_match_exactly_when_bodies_do(
    first: bytes, second: bytes, cuts: list[int], other_cuts: list[int]
) -> None:
    """Equal bodies fingerprint the same and different ones differ, however chunked."""
    one, _, _ = asyncio.run(_buffered(_chunked(first, cuts), MAX_BODY))
    two, _, _ = asyncio.run(_buffered(_chunked(second, other_cuts), MAX_BODY))
    assert one is not None
    assert two is not None

    same = hashlib.sha256(one).hexdigest() == hashlib.sha256(two).hexdigest()

    assert same == (first == second)


class _RefusedError(Exception):
    """Raised when an accepted key reaches the pool."""


class _Pool:
    def acquire(self, **_kwargs: Any) -> Any:  # noqa: ANN401
        raise _RefusedError


class _Provider:
    client = _Pool()


class _PoolStore:
    provider = _Provider()


async def _answer_to(key: str) -> int | None:
    """Return the status a key is refused with, or None when it is accepted."""
    middleware = _middleware(_PoolStore())
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/orders", "headers": []}
    try:
        await middleware._keyed(scope, receive, send, STATE, key)
    except _RefusedError:
        return None
    return sent[0]["status"]


KEYS = st.one_of(
    st.text(
        alphabet=st.characters(min_codepoint=0x20, max_codepoint=0x7E),
        min_size=1,
        max_size=300,
    ),
    st.text(min_size=1, max_size=20),
    st.text(
        alphabet=st.characters(max_codepoint=0xFF), min_size=1, max_size=20
    ),
)
"""Keys around the rules: printable ASCII of any length, and anything else."""


@settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(key=KEYS)
def test_a_key_is_refused_exactly_when_the_rule_says(key: str) -> None:
    """A key is refused with 400 iff it is too long or holds a character outside printable ASCII."""
    valid = len(key) <= _MAX_KEY_LENGTH and all(
        ord(char) in PRINTABLE for char in key
    )

    first = asyncio.run(_answer_to(key))
    second = asyncio.run(_answer_to(key))

    assert first == second
    assert (first is None) == valid
    if not valid:
        assert first == 400  # noqa: PLR2004
    assert bool(_KEY_CHARS.fullmatch(key)) == all(
        ord(char) in PRINTABLE for char in key
    )


@settings(max_examples=300, deadline=None)
@given(
    value=st.binary(max_size=40),
    pad=st.sampled_from([b"", b" ", b"\t", b" \t "]),
)
def test_a_key_header_reads_the_same_with_surrounding_blanks(
    value: bytes, pad: bytes
) -> None:
    """Spaces and tabs around a key never make it another key."""
    plain = _header_value([(b"idempotency-key", value)], b"idempotency-key")
    padded = _header_value(
        [(b"Idempotency-Key", pad + value + pad)], b"idempotency-key"
    )

    assert padded == plain
    assert plain == value.decode("latin-1").strip(" \t")
