"""Fetching the documents a verifier loads its signing keys from.

An OIDC provider serves its signing keys over HTTP and rotates them. Fetching
them is network I/O, and verifying a token is not, so fetching lives here and
runs only when a verifier refreshes, never on the request path.

Read more in the [JWT](../security/jwt.md) docs.
"""

from __future__ import annotations

import zlib
from importlib import import_module
from typing import Annotated, Any, Protocol

from typing_extensions import Doc

from grelmicro.errors import DependencyNotFoundError, GrelmicroError

__all__ = [
    "Fetcher",
    "SigningKeysUnavailableError",
    "fetch_with_httpx",
]


class SigningKeysUnavailableError(GrelmicroError, RuntimeError):
    """The signing keys could not be loaded.

    Raised by `refresh` when a document cannot be fetched or read, and by
    `verify` before any key set has loaded. A refresh that fails keeps the
    keys already loaded, so a provider that goes down does not take
    authentication down with it until those keys expire on its side.
    """


class Fetcher(Protocol):
    """Fetches a document a verifier loads its keys from.

    Supply your own to reuse a client that already carries your proxy
    settings, certificate authority, or mutual TLS identity, and to keep the
    request inside whatever tracing and retry policy that client has.
    """

    async def __call__(
        self,
        url: str,
        *,
        timeout: float,  # noqa: ASYNC109
        max_bytes: int,
    ) -> bytes:
        """Return the document body, refusing anything over `max_bytes`."""
        ...  # pragma: no cover


async def fetch_with_httpx(
    url: Annotated[str, Doc("The document to fetch.")],
    *,
    # The client applies this per connect, read and write phase, which one
    # cancel scope around the call cannot express, so it stays an argument.
    timeout: Annotated[float, Doc("Seconds to wait for the endpoint.")],  # noqa: ASYNC109
    max_bytes: Annotated[int, Doc("Largest body accepted.")],
) -> bytes:
    """Fetch a document with `httpx`, the default fetcher.

    Either `httpx` or `httpx2` will do, whichever the application already
    has, because the ecosystem is split across the two lines.

    The body is read in chunks and abandoned the moment it passes
    `max_bytes`, rather than trusting the length the server declares.
    Redirects are not followed: a key set that answers from somewhere else is
    a key set from somewhere else.

    Raises:
        SigningKeysUnavailableError: If the endpoint cannot be reached, times
            out, answers anything but `200`, or serves too large a body.
    """
    httpx = _httpx()

    try:
        async with (
            httpx.AsyncClient(
                timeout=timeout, follow_redirects=False
            ) as client,
            client.stream(
                "GET", headers=_UNENCODED, **url_and_auth(httpx, url)
            ) as response,
        ):
            if response.status_code != httpx.codes.OK:
                answered = f"endpoint answered {response.status_code}"
                raise SigningKeysUnavailableError(answered)
            body = await _read_limited(response, max_bytes, httpx.DecodingError)
            if body is None:
                msg = f"document is larger than {max_bytes} bytes"
                raise SigningKeysUnavailableError(msg)
            return body
    except httpx.HTTPError as error:
        msg = f"endpoint could not be reached: {type(error).__name__}"
        raise SigningKeysUnavailableError(msg) from error
    except httpx.InvalidURL:
        # Its message quotes the part of the URL it could not read.
        msg = "endpoint could not be reached: InvalidURL"
    raise SigningKeysUnavailableError(msg)


def url_and_auth(httpx: Any, url: str) -> dict[str, Any]:  # noqa: ANN401
    """Return the `url` and `auth` arguments that request `url`.

    The username and password in `url` go in `auth`, as `httpx` would send
    them itself. It logs each URL it requests, so none is left in it.
    """
    parsed = httpx.URL(url)
    if not (parsed.username or parsed.password):
        return {"url": url}
    return {
        "url": parsed.copy_with(userinfo=b""),
        "auth": (parsed.username, parsed.password),
    }


_UNENCODED = {"Accept-Encoding": "identity"}
"""Request headers asking a server to send the body without compression."""

_ZLIB_WINDOW = {"gzip": 16 + zlib.MAX_WBITS, "x-gzip": 16 + zlib.MAX_WBITS}
"""Window bits that make `zlib` read a gzip stream."""


async def _read_limited(
    response: Any,  # noqa: ANN401
    limit: int,
    decoding_error: type[Exception],
) -> bytes | None:
    """Return the decoded body of `response`, or `None` past `limit` bytes.

    The body is read from the wire and decoded here, chunk by chunk, so no
    more than `limit` decoded bytes are held whatever the compression ratio.
    A `gzip` or `deflate` body is decoded. A body without
    `Content-Encoding`, or one already read, is taken as the client gives it.

    Raises:
        decoding_error: If the body uses another encoding or does not
            decode.
    """
    header = response.headers.get("content-encoding", "")
    codings = [
        coding.strip().lower()
        for coding in header.split(",")
        if coding.strip().lower() not in {"", "identity"}
    ]
    if not codings or response.is_stream_consumed:
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > limit:
                return None
        return bytes(body)
    if len(codings) > 1 or codings[0] not in {"gzip", "x-gzip", "deflate"}:
        msg = f"unsupported Content-Encoding {header!r}"
        raise decoding_error(msg)
    return await _read_decompressed(response, limit, codings[0], decoding_error)


async def _read_decompressed(
    response: Any,  # noqa: ANN401
    limit: int,
    coding: str,
    decoding_error: type[Exception],
) -> bytes | None:
    """Return a `gzip` or `deflate` body, or `None` past `limit` bytes.

    A `deflate` body is read as a zlib stream when its first two bytes
    form a zlib header, and as a raw deflate stream otherwise. A body
    that stops before its stream ends, or that carries data after it,
    such as a second gzip member, is refused.

    Raises:
        decoding_error: If the body does not decode.
    """
    stream = _Inflater(coding, limit)
    try:
        async for chunk in response.aiter_raw():
            if not stream.feed(chunk):
                return None
        finished = stream.finish()
    except zlib.error as error:
        msg = f"the {coding} body does not decode: {error}"
        raise decoding_error(msg) from None
    except _TrailingDataError:
        msg = f"the {coding} body carries data after its end"
        raise decoding_error(msg) from None
    if finished is None:
        return None
    if not stream.ended:
        msg = f"the {coding} body ends before its stream does"
        raise decoding_error(msg)
    return finished


_ZLIB_METHOD_DEFLATE = 8
"""The compression method of a zlib header that holds a deflate stream."""

_ZLIB_MAX_WINDOW_INFO = 7
"""The largest window size a zlib header can name."""


class _TrailingDataError(Exception):
    """Data follows the end of a compressed stream."""


class _Inflater:
    """Decode a `gzip` or `deflate` stream chunk by chunk, within a limit."""

    def __init__(self, coding: str, limit: int) -> None:
        self._decoder: Any = (
            None
            if coding == "deflate"
            else zlib.decompressobj(_ZLIB_WINDOW[coding])
        )
        self._pending = b""
        self._limit = limit
        self._body = bytearray()

    @property
    def ended(self) -> bool:
        """Whether the stream reached its end."""
        return bool(self._decoder is not None and self._decoder.eof)

    def feed(self, data: bytes) -> bool:
        """Decode `data`, returning False once the body is past the limit.

        Raises:
            zlib.error: If the data does not decode.
            _TrailingDataError: If data follows the end of the stream.
        """
        if self._decoder is None:
            self._pending += data
            if len(self._pending) < 2:  # noqa: PLR2004
                return True
            self._decoder = zlib.decompressobj(
                zlib.MAX_WBITS
                if _is_zlib_header(self._pending)
                else -zlib.MAX_WBITS
            )
            data, self._pending = self._pending, b""
        decoder = self._decoder
        while data:
            if decoder.eof:
                raise _TrailingDataError
            self._body += decoder.decompress(
                data, self._limit + 1 - len(self._body)
            )
            if len(self._body) > self._limit:
                return False
            data = decoder.unconsumed_tail or decoder.unused_data
        return True

    def finish(self) -> bytes | None:
        """Flush the decoder and return the body, or `None` past the limit.

        Raises:
            zlib.error: If the data does not decode.
        """
        if self._decoder is None:
            self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
            self._body += self._decoder.decompress(self._pending)
        self._body += self._decoder.flush()
        if len(self._body) > self._limit:
            return None
        return bytes(self._body)


def _is_zlib_header(data: bytes) -> bool:
    """Return whether `data` starts with a zlib header (RFC 1950)."""
    first, second = data[0], data[1]
    return (
        first & 0x0F == _ZLIB_METHOD_DEFLATE
        and first >> 4 <= _ZLIB_MAX_WINDOW_INFO
        and (first << 8 | second) % 31 == 0
    )


def _httpx() -> Any:  # noqa: ANN401
    """Return whichever httpx the application has installed.

    Both lines are accepted because the ecosystem is split across them.
    FastAPI's `standard` extra pulls `httpx<1.0`, and Starlette's `full`
    extra pulls both, so either one can be the client an application already
    has. This fetcher touches only what the two have in common.

    `httpx` is tried first because it is what FastAPI installs today. Once
    FastAPI moves to `httpx2` alone, the other name can go and this becomes
    a plain import again.
    """
    for name in ("httpx", "httpx2"):
        try:
            return import_module(name)
        except ImportError:
            continue
    raise DependencyNotFoundError(module="httpx")
