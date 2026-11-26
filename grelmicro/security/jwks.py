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
            client.stream("GET", url, headers=_UNENCODED) as response,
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

    A `deflate` body is read as a zlib stream, or as a raw deflate stream
    when it carries no zlib header.

    Raises:
        decoding_error: If the body does not decode.
    """
    decoder = zlib.decompressobj(_ZLIB_WINDOW.get(coding, zlib.MAX_WBITS))
    first = coding == "deflate"
    body = bytearray()
    try:
        async for chunk in response.aiter_raw():
            data = chunk
            while data:
                try:
                    body += decoder.decompress(data, limit + 1 - len(body))
                except zlib.error:
                    if not first:
                        raise
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    body += decoder.decompress(data, limit + 1 - len(body))
                first = False
                if len(body) > limit:
                    return None
                data = decoder.unconsumed_tail
        body += decoder.flush()
    except zlib.error as error:
        msg = f"the {coding} body does not decode: {error}"
        raise decoding_error(msg) from None
    if len(body) > limit:
        return None
    return bytes(body)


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
