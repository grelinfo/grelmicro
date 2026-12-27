"""Conditional requests.

`ConditionalRequests` registers the middleware that binds each request's
preconditions and puts an `ETag` on the response, and `check_precondition`
is what a handler calls to refuse a write whose `If-Match` no longer
matches. A handler that records a modification date gets `Last-Modified`
on its read and the `If-Modified-Since` and `If-Unmodified-Since` checks.

Read more in the [Conditional Requests](../http/conditional.md) docs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Self,
    cast,
)
from uuid import UUID

from pydantic import BaseModel, PositiveInt
from typing_extensions import Doc

from grelmicro._config import (
    Live,
    Reconfigurable,
    build_config,
    env_prefixes,
    resolve_config,
)
from grelmicro._guards import is_instance, type_name
from grelmicro._paths import (
    BARE_METHOD_MESSAGE,
    MethodNames,
    PathPatterns,
    as_patterns,
    route_path,
    selects,
)
from grelmicro.errors import OutOfContextError
from grelmicro.http._component import ErrorResponses, send_error
from grelmicro.http._gate import (
    AnswersAtRoute,
    AtRoute,
    edge_at,
    hand_on,
)
from grelmicro.http._kinds import (
    BODYLESS_STATUSES,
    PRECONDITION_REQUIRED,
    Kind,
    Occurrence,
)
from grelmicro.http._openapi import (
    add_error_schema,
    add_parameter,
    declaration_of,
    declared_operations,
    error_format,
    mark_required,
    merge_response,
    operations_of,
)
from grelmicro.http.errors import (
    PreconditionError,
    PreconditionFailedError,
    PreconditionRequiredError,
)

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterable,
        MutableMapping,
        Sequence,
    )
    from types import TracebackType

    from grelmicro.http._routes import RouteDeclaration

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "ConditionalRequests",
    "ConditionalRequestsMiddleware",
    "check_freshness",
    "check_precondition",
    "etag_of",
]


_ETAG_CHARS = re.compile(r"[\x21\x23-\x7e]*")
"""What an entity tag may hold, per RFC 9110: no quote, no control byte."""

_TAG_TOKEN = re.compile(r'(?:W/)?"[^"]*"|[^,]+')
"""One entry of an entity tag list: a quoted tag, or what runs to a comma."""

_WEAK_PREFIX = "W/"
"""Marks an entity tag that compares equal only under weak comparison."""

_SEPARATOR = ","
"""What separates two entity tags in one header, so no tag may hold it."""

_ANY = "*"
"""The wildcard tag, which matches whatever the resource currently is."""

_SAFE_METHODS = frozenset({"GET", "HEAD"})
"""Methods a `304` may answer, because they change nothing."""

_HTTP_304_NOT_MODIFIED = 304
"""Status answering a read whose entity tag the client already holds."""

_HTTP_206_PARTIAL_CONTENT = 206
"""Status of a response holding a part of the representation."""

_MIN_SUCCESS = 200
"""Lowest status an entity tag may describe."""

_MAX_SUCCESS = 299
"""Highest status an entity tag may describe."""

_DROPPED_ON_304 = frozenset(
    {
        b"content-encoding",
        b"content-language",
        b"content-length",
        b"content-range",
        b"content-type",
        b"etag",
        b"transfer-encoding",
    }
)
"""Headers about a body, which a `304` in place of the response leaves off."""

_KEPT_ON_304 = frozenset(
    {
        b"cache-control",
        b"content-location",
        b"date",
        b"etag",
        b"expires",
        b"vary",
    }
)
"""Headers a `304` carries, per RFC 9110. The rest describe content it has none of."""

_MONTHS: Final = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
"""Month names as an HTTP-date spells them."""

_MONTH = "(" + "|".join(_MONTHS) + ")"
_CLOCK = r"(\d{2}):(\d{2}):(\d{2})"

_IMF_FIXDATE = re.compile(
    rf"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), (\d{{2}}) {_MONTH} (\d{{4}}) {_CLOCK} GMT"
)
"""The preferred HTTP-date: `Sun, 06 Nov 1994 08:49:37 GMT`."""

_RFC_850 = re.compile(
    rf"(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day, (\d{{2}})-{_MONTH}-(\d{{2}}) "
    rf"{_CLOCK} GMT"
)
"""The obsolete RFC 850 form: `Sunday, 06-Nov-94 08:49:37 GMT`."""

_ASCTIME = re.compile(
    rf"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) {_MONTH} ([ \d]\d) {_CLOCK} (\d{{4}})"
)
"""The obsolete asctime form: `Sun Nov  6 08:49:37 1994`."""

_request: ContextVar[_Conditional] = ContextVar("grelmicro_conditional")
"""The current request's conditional state, bound by the middleware."""

_UNSET: Final = object()
"""Marks the version argument as not given, which `None` cannot.

`None` is the resource that does not exist, and that is a real answer the
guard acts on, so the absent argument needs a marker of its own.
"""


def etag_of(
    value: Annotated[
        object,
        Doc(
            """
            What identifies this version of the resource.

            A version token (`int`, `str`, `UUID`, `datetime`) becomes the
            entity tag itself, and a representation (`bytes`, a mapping, a
            sequence, or a pydantic model) is hashed into one.
            """
        ),
    ],
    *,
    weak: Annotated[
        bool,
        Doc(
            "Mark the tag weak. A weak tag answers `304` on a read and "
            "never matches an `If-Match`, which takes strong comparison."
        ),
    ] = False,
) -> str:
    """Build an entity tag for a resource.

    `check_freshness` and `check_precondition` build one for you, so a
    handler reaches for this only when it needs the tag itself: to set one
    on a response the middleware will not tag, to hand one to
    `check_precondition(etag=...)`, to store one beside a cached object, or
    to compare tags in a client of another service.

    Two ways in, because a service has one of two things at hand:

    ```python
    etag_of(cart.version)  # a version column: "7"
    etag_of(cart)  # a pydantic model: "b1946ac9..."
    ```

    A version token is used as it stands, since it already identifies the
    version and hashing it would only make it longer. A representation is
    serialized and hashed with SHA-256.

    | Value | Tag |
    |---|---|
    | `int`, `str`, `UUID` | the value, quoted |
    | `datetime` | its ISO 8601 form, quoted |
    | `bytes` | SHA-256 of the bytes |
    | a pydantic model, dict, list | SHA-256 of the canonical JSON |

    `weak=True` marks the tag weak, which says equivalent rather than byte
    for byte. A weak tag still answers `304` on a read and never satisfies
    an `If-Match`, which takes strong comparison.

    Prefer a version token. A hash of the representation changes whenever
    the serialization does, so adding a field to the model changes every
    entity tag your service has ever issued, and every client holding one
    gets `412` until it fetches again.

    The serialization is canonical: sorted keys, no spaces, and never the
    JSON library that happens to be installed, so every replica produces
    the same tag for the same value. A pydantic model goes through
    `model_dump(mode="json")` first.

    Read more in the [Conditional Requests](../http/conditional.md) docs.

    Raises:
        TypeError: If the value is a `bool`, or is neither a version token
            nor something that serializes to JSON.
        ValueError: If a version token holds a quote or a control
            character, which an entity tag cannot carry. An entity tag that
            is already one goes to `check_precondition(etag=...)` instead.
    """
    tag = f'"{_token(value)}"'
    return f"{_WEAK_PREFIX}{tag}" if weak else tag


def _token(value: object) -> str:
    """Return the opaque part of the entity tag for `value`.

    Every shape test goes through the guards: `isinstance` reads
    `__class__`, which a lazy proxy raises from, and a version handed to
    this is caller data.
    """
    if is_instance(value, (bytes, bytearray)):
        return hashlib.sha256(cast("bytes", value)).hexdigest()
    if is_instance(value, bool):
        # Before `int`, which it subclasses. A boolean version is a
        # mistake worth naming rather than turning into "True".
        msg = "etag_of() takes a version or a representation, not a bool."
        raise TypeError(msg)
    if is_instance(value, (str, int, UUID)):
        return _checked(str(value))
    if is_instance(value, datetime):
        return _checked(cast("datetime", value).isoformat())
    return hashlib.sha256(_canonical(value)).hexdigest()


def _checked(token: str) -> str:
    """Return `token` when an entity tag can carry it.

    Raises:
        ValueError: If it holds a quote or a control character.
    """
    if not token or not _ETAG_CHARS.fullmatch(token) or _SEPARATOR in token:
        msg = (
            f"etag_of() cannot build an entity tag from {token!r}: it must "
            f"be a non-empty value without quotes, commas, or control "
            f"characters. "
            f"Pass the representation to have it hashed, or, if this is "
            f"already an entity tag, check_precondition(etag=...)."
        )
        raise ValueError(msg)
    return token


def _canonical(value: object) -> bytes:
    """Serialize a representation the same way on every replica.

    `sort_keys` so a dict built in another order hashes the same, compact
    separators so whitespace never counts, and the standard library rather
    than whichever JSON library is installed, because `orjson` and `json`
    disagree on spacing and a mixed fleet would issue two entity tags for
    one resource.

    Raises:
        TypeError: If the value does not serialize to JSON.
    """
    payload = value
    dump = cast("Callable[..., Any] | None", _attribute(value, "model_dump"))
    if callable(dump):
        # A pydantic model renders its own UUIDs, datetimes and decimals,
        # which is what makes the result plain JSON data.
        payload = dump(mode="json")
    try:
        return json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=_unsupported,
        ).encode()
    except KeyboardInterrupt, SystemExit:
        raise
    except BaseException as exc:
        # Serializing runs caller code: `__class__` on the way in, and
        # `keys`, `__iter__` or a `model_dump` property on the way
        # through. Whatever it raises, the answer is the same: this is not
        # something an entity tag can be built from.
        msg = (
            f"etag_of() takes a version token, bytes, a pydantic model, or "
            f"JSON data, got {type_name(value)}."
        )
        raise TypeError(msg) from exc


def _attribute(value: object, name: str) -> object | None:
    """Read one attribute of a caller's value, and never raise doing it.

    A property runs caller code, and a lazily-bound object raises from one
    the moment it is read. Answering None sends the value to the same
    place a missing attribute does.
    """
    try:
        return getattr(value, name, None)
    except KeyboardInterrupt, SystemExit:
        raise
    except BaseException:  # noqa: BLE001
        return None


def _unsupported(value: object) -> str:
    """Refuse a value JSON cannot carry, rather than guessing at it."""
    msg = f"not JSON data: {type_name(value)}"
    raise TypeError(msg)


_NO_RESOURCE: Final = (
    "The resource does not exist, so there is no entity tag to match. "
    "Create it without If-Match, or check the URL."
)
"""What `If-Match` on a missing resource is refused with."""

_ALREADY_EXISTS: Final = (
    "The resource already exists, so a create-only write is refused. Drop "
    "If-None-Match: * to replace it on purpose, or pick another URL."
)
"""What `If-None-Match: *` on an existing resource is refused with."""

_STILL_MATCHES: Final = (
    "The resource still has an entity tag the request named in "
    "If-None-Match, so the write is refused. Send it only once the resource "
    "has changed, or drop If-None-Match to write regardless."
)
"""What `If-None-Match` naming the current tag is refused with."""

_CHANGED_SINCE: Final = (
    "The resource changed after the date the request named in "
    "If-Unmodified-Since, so the write is refused. Read it again and send "
    "its new Last-Modified, or its ETag in If-Match."
)
"""What a stale `If-Unmodified-Since` is refused with."""


@dataclass(frozen=True, slots=True)
class _Preconditions:
    """What the request asked to be true before it runs.

    `None` means the header was absent, which is different from a header
    carrying no usable tag.
    """

    if_match: tuple[str, ...] | None = None
    if_none_match: tuple[str, ...] | None = None
    if_modified_since: datetime | None = None
    """Read on `GET` and `HEAD` only, the methods RFC 9110 gives it."""
    if_unmodified_since: datetime | None = None

    def check(
        self,
        current: str | None,
        *,
        require: bool,
        last_modified: datetime | None = None,
    ) -> None:
        """Evaluate the preconditions against the resource as it is now.

        The order is RFC 9110's: `If-Match` first, or `If-Unmodified-Since`
        when it is absent, then `If-None-Match`, then the service's own
        requirement that the request be conditional. A date precondition
        counts only where the handler gave a date to compare.

        Raises:
            PreconditionFailedError: If a precondition does not hold.
            PreconditionRequiredError: If `require` and no precondition
                the handler can evaluate was sent.
        """
        since = None if self.if_match is not None else self.if_unmodified_since
        dated = since is not None and last_modified is not None
        if self.if_match is not None:
            if current is None:
                raise PreconditionFailedError(_NO_RESOURCE)
            if not _matches_strong(self.if_match, current):
                raise PreconditionFailedError
        elif (
            since is not None
            and last_modified is not None
            and last_modified > since
        ):
            raise PreconditionFailedError(_CHANGED_SINCE)
        if self.if_none_match is not None:
            if _matches_weak(self.if_none_match, current):
                message = (
                    _ALREADY_EXISTS
                    if _ANY in self.if_none_match
                    else _STILL_MATCHES
                )
                raise PreconditionFailedError(message)
            return
        if require and self.if_match is None and not dated:
            raise PreconditionRequiredError


@dataclass(slots=True)
class _Conditional:
    """What this request asked, and what the handler answered with.

    `etag` is empty until a handler records one with `check_freshness`. The
    middleware puts it on the response and compares against it, rather than
    hashing the body it would otherwise have to buffer.
    """

    preconditions: _Preconditions
    etag: str | None = None
    last_modified: datetime | None = None
    """The date a handler recorded with `check_freshness`, in whole seconds."""

    def fresh(self, etag: str | None) -> bool:
        """Return whether the client already holds the representation.

        `etag` is the tag the response carries. RFC 9110 has
        `If-None-Match` decide when it is sent, and `If-Modified-Since`
        only when it is not, so a client holding a stale tag is never
        answered `304` because of a date.
        """
        tags = self.preconditions.if_none_match
        if tags is not None:
            return _matches_weak(tags, etag)
        since = self.preconditions.if_modified_since
        return (
            since is not None
            and self.last_modified is not None
            and self.last_modified <= since
        )


def _matches_strong(tags: tuple[str, ...], current: str) -> bool:
    """Return whether one tag matches under strong comparison.

    `If-Match` takes strong comparison, so a weak tag never matches, and
    the wildcard matches any resource that exists. The caller refuses a
    missing resource before comparing.
    """
    if _ANY in tags:
        return True
    if current.startswith(_WEAK_PREFIX):
        return False
    return any(
        tag == current and not tag.startswith(_WEAK_PREFIX) for tag in tags
    )


def _matches_weak(tags: tuple[str, ...], current: str | None) -> bool:
    """Return whether one tag matches under weak comparison.

    `If-None-Match` takes weak comparison, so `W/"x"` and `"x"` are the
    same tag, and the wildcard matches any resource that exists.
    """
    if current is None:
        return False
    if _ANY in tags:
        return True
    opaque = _opaque(current)
    return any(_opaque(tag) == opaque for tag in tags)


def _opaque(tag: str) -> str:
    """Return the tag without its weakness marker."""
    return tag.removeprefix(_WEAK_PREFIX)


def _modified_at(value: object) -> datetime:
    """Return the modification date a handler gave, as HTTP sends it.

    HTTP-date counts whole seconds in GMT, so the date is turned to UTC
    and its fraction dropped. A date later than now is replaced by now, as
    RFC 9110 asks of an origin server whose clock says it lies in the
    future.

    Raises:
        TypeError: If it is not a `datetime`.
        ValueError: If it has no timezone, which leaves no instant to
            convert to GMT.
    """
    if not is_instance(value, datetime):
        msg = (
            f"last_modified= takes a datetime, got {type_name(value)}. "
            f"Pass the column the resource records its last change in."
        )
        raise TypeError(msg)
    stamp = cast("datetime", value)
    if stamp.utcoffset() is None:
        msg = (
            f"last_modified= takes a timezone-aware datetime, got "
            f"{stamp.isoformat()} with none, so there is no instant to send "
            f"in GMT. Attach the zone it was recorded in, such as "
            f"value.replace(tzinfo=UTC)."
        )
        raise ValueError(msg)
    now = datetime.now(UTC).replace(microsecond=0)
    return min(stamp.astimezone(UTC).replace(microsecond=0), now)


def _http_date(stamp: datetime) -> bytes:
    """Return `stamp` as an IMF-fixdate, the HTTP-date a sender uses."""
    return format_datetime(stamp, usegmt=True).encode("latin-1")


def _parse_http_date(value: str) -> datetime | None:
    """Return the instant an HTTP-date names, or None when it names none.

    A recipient takes all three forms RFC 9110 lists. A two-digit year
    more than 50 years ahead is the most recent past year with those
    digits.
    """
    try:
        if match := _IMF_FIXDATE.fullmatch(value):
            day, month, year, hour, minute, second = match.groups()
            return _instant(year, month, day, hour, minute, second)
        if match := _RFC_850.fullmatch(value):
            day, month, short, hour, minute, second = match.groups()
            year = _full_year(int(short))
            return _instant(year, month, day, hour, minute, second)
        if match := _ASCTIME.fullmatch(value):
            month, day, hour, minute, second, year = match.groups()
            return _instant(year, month, day, hour, minute, second)
    except ValueError:
        # A day or a time out of range, such as 31 Feb or 25:00.
        return None
    return None


def _instant(
    year: str | int,
    month: str,
    day: str,
    hour: str,
    minute: str,
    second: str,
) -> datetime:
    """Build the UTC instant one parsed HTTP-date names.

    Raises:
        ValueError: If a field is out of range.
    """
    return datetime(
        int(year),
        _MONTHS.index(month) + 1,
        int(day),
        int(hour),
        int(minute),
        int(second),
        tzinfo=UTC,
    )


def _full_year(short: int) -> int:
    """Return the year a two-digit RFC 850 year stands for."""
    this_year = datetime.now(UTC).year
    year = this_year - this_year % 100 + short
    return year - 100 if year > this_year + 50 else year


def _date_header(
    headers: Sequence[tuple[bytes, bytes]], name: bytes
) -> datetime | None:
    """Return the instant a date header names, or None when it is ignored.

    RFC 9110 ignores a date precondition that is not one valid HTTP-date,
    so one sent twice, or one that does not parse, reads as absent.
    """
    values = [
        raw_value.decode("latin-1").strip()
        for raw_name, raw_value in headers
        if raw_name.lower() == name
    ]
    if len(values) != 1:
        return None
    return _parse_http_date(values[0])


def check_precondition(
    version: Annotated[
        object,
        Doc(
            """
            What identifies the version the resource carries now.

            Whatever `etag_of` takes: a version token (`int`, `str`,
            `UUID`, `datetime`) or a representation (`bytes`, JSON data, a
            pydantic model). `None` says the resource does not exist,
            which is what makes `If-None-Match: *` a create.
            """
        ),
    ] = _UNSET,
    *,
    etag: Annotated[
        str | None,
        Doc(
            "An entity tag that is already one, quotes included. For a tag "
            "read from a store or an upstream service rather than built "
            "here. Pass this or the version, never both."
        ),
    ] = None,
    require: Annotated[
        bool,
        Doc(
            "Answer `428` when the request carries no precondition at all. "
            "Default `True`: a handler that checks is a handler whose "
            "write must be conditional."
        ),
    ] = True,
    last_modified: Annotated[
        datetime | None,
        Doc(
            "When the resource last changed, timezone-aware. Answers "
            "`If-Unmodified-Since` with `412` when the resource changed "
            "after the date the client sent. `If-Match` decides instead "
            "when both arrive."
        ),
    ] = None,
) -> None:
    """Refuse a write whose precondition no longer holds.

    Load the resource, hand over what identifies its version, and write
    only if this returns:

    ```python
    @app.put("/carts/{cart_id}")
    async def replace(cart_id: str, body: CartIn) -> Cart:
        cart = await repo.load(cart_id)
        check_precondition(cart.version)
        return await repo.save(cart.apply(body))
    ```

    The entity tag is built for you, the same way `etag_of` builds one, so
    a version column is all a handler has to hand over. Pass the whole
    resource where there is no version column, and `etag=` where the tag
    is already a tag.

    This is a check, not a lock. Between it and the write, another request
    can land, so the write itself has to be conditional too. Read
    [Conditional Requests](../http/conditional.md) for the three ways to
    do that, and which one to reach for.

    The request's headers come from `ConditionalRequests()`, so nothing is
    threaded through the handler signature and the same line works on
    every framework.

    A client that only speaks dates sends `If-Unmodified-Since`. Pass
    `last_modified=` to answer it as well:

    ```python
    check_precondition(cart.version, last_modified=cart.updated_at)
    ```

    Raises:
        PreconditionFailedError: If the resource is not in the state the
            request's `If-Match`, `If-None-Match` or `If-Unmodified-Since`
            asked for. Answers `412`.
        PreconditionRequiredError: If `require` and the request carried
            no precondition. Answers `428`.
        OutOfContextError: If `ConditionalRequests()` is not registered,
            so no request headers were ever read.
        TypeError: If neither the version nor `etag` is given, or both
            are, or `last_modified` is not a `datetime`.
        ValueError: If `last_modified` has no timezone.
    """
    current = _current(version, etag)
    stamp = None if last_modified is None else _modified_at(last_modified)
    _bound("check_precondition").preconditions.check(
        current, require=require, last_modified=stamp
    )


def _check_sent_precondition(
    if_match: str | None,
    if_none_match: str | None,
    version: object = _UNSET,
    *,
    etag: str | None = None,
    require: bool = True,
    if_unmodified_since: str | None = None,
    last_modified: datetime | None = None,
) -> None:
    """Evaluate preconditions read somewhere other than the request scope.

    What the FastAPI dependency calls: it declares the headers itself,
    so it answers from those rather than from the middleware's binding, and
    a route that injects it works whether or not the component is
    registered.

    Raises:
        PreconditionFailedError: If the client's entity tag is not the one
            the resource carries.
        PreconditionRequiredError: If `require` and neither header arrived.
    """
    current = _current(version, etag)
    stamp = None if last_modified is None else _modified_at(last_modified)
    _Preconditions(
        if_match=_split(if_match),
        if_none_match=_split(if_none_match),
        if_unmodified_since=(
            None
            if if_unmodified_since is None
            else _parse_http_date(if_unmodified_since.strip())
        ),
    ).check(current, require=require, last_modified=stamp)


def _split(value: str | None) -> tuple[str, ...] | None:
    """Return the entity tags of one header value, or None when absent."""
    if value is None:
        return None
    return _entity_tags([value]) or None


def _entity_tags(values: Iterable[str]) -> tuple[str, ...]:
    """Return the entity tags these header values list, in order.

    A comma inside a quoted tag belongs to the tag.
    """
    return tuple(
        tag
        for value in values
        for token in _TAG_TOKEN.findall(value)
        if (tag := token.strip())
    )


def _current(version: object, etag: str | None) -> str | None:
    """Return the entity tag the resource carries, from either door.

    Raises:
        TypeError: If neither door was used, or both were.
    """
    if etag is not None:
        if version is not _UNSET:
            msg = (
                "Pass the version or etag=, not both. Pass the version and "
                "the entity tag is built for you."
            )
            raise TypeError(msg)
        return etag
    if version is _UNSET:
        msg = (
            "Pass what identifies the resource's version, such as "
            "check_precondition(cart.version). Pass None when the resource "
            "does not exist yet."
        )
        raise TypeError(msg)
    return None if version is None else etag_of(version)


def check_freshness(
    version: Annotated[
        object,
        Doc(
            """
            What identifies the version the resource carries now.

            Whatever `etag_of` takes: a version token (`int`, `str`,
            `UUID`, `datetime`) or a representation (`bytes`, JSON data, a
            pydantic model).
            """
        ),
    ] = _UNSET,
    *,
    etag: Annotated[
        str | None,
        Doc(
            "An entity tag that is already one, quotes included. Pass this "
            "or the version, never both."
        ),
    ] = None,
    last_modified: Annotated[
        datetime | None,
        Doc(
            "When the resource last changed, timezone-aware. The response "
            "carries it as `Last-Modified`, and a read whose "
            "`If-Modified-Since` is not older is answered `304`. Given "
            "alone, it is the only validator the handler records."
        ),
    ] = None,
) -> bool:
    """Answer this read with an entity tag, and say whether it changed.

    A write can only be conditional if the read handed out a tag first, so
    this is the other half of `check_precondition`:

    ```python
    @app.get("/carts/{cart_id}")
    async def read(cart_id: str) -> Cart:
        version = await repo.version(cart_id)  # one cheap column
        check_freshness(version)
        return await repo.load(cart_id)
    ```

    The response carries the tag, with no `Response` object in the handler
    signature and no header string to spell. A client that sends it back
    in `If-None-Match` is answered `304 Not Modified` with no body.

    Returns `True` when the client already holds this version, so a
    handler that can skip work does:

    ```python
    if check_freshness(version):
        raise HTTPException(status_code=304)
    ```

    Ignoring the return value is correct too: the answer is the same `304`,
    it just costs the work of building a body nobody reads.

    Recording a tag also spares the middleware hashing the response body,
    which it does only for a handler that recorded none.

    A client that only speaks dates sends `If-Modified-Since`. Pass the
    modification date too, and one call answers both:

    ```python
    if check_freshness(cart.version, last_modified=cart.updated_at):
        raise HTTPException(status_code=304)
    ```

    The response carries `Last-Modified` as an HTTP-date, in whole seconds
    of GMT. RFC 9110 has `If-None-Match` decide whenever it is sent, so a
    date is compared only for a client that sent no entity tag. Prefer the
    version: two writes inside one second share a date, and a client
    holding the first one misses the second.

    Raises:
        OutOfContextError: If `ConditionalRequests()` is not registered,
            so no request headers were ever read.
        TypeError: If neither the version, `etag` nor `last_modified` is
            given, if both the version and `etag` are, or if
            `last_modified` is not a `datetime`.
        ValueError: If `last_modified` has no timezone, so no instant to
            send in GMT.
    """
    stamp = None if last_modified is None else _modified_at(last_modified)
    current = (
        None
        if stamp is not None and version is _UNSET and etag is None
        else _current(version, etag)
    )
    conditional = _bound("check_freshness")
    conditional.etag = current
    conditional.last_modified = stamp
    return conditional.fresh(current)


def _bound(caller: str) -> _Conditional:
    """Return the current request's conditional state.

    Raises:
        OutOfContextError: If the middleware never bound a request.
    """
    try:
        return _request.get()
    except LookupError:
        raise OutOfContextError(_OUT_OF_CONTEXT_HINT.format(caller)) from None


_OUT_OF_CONTEXT_HINT = (
    "{}() read no request. Register ConditionalRequests() in uses=[...] "
    "and call micro.install(app), so the middleware binds each request's "
    "If-Match and If-None-Match headers."
)


class ConditionalRequestsConfig(BaseModel, frozen=True, extra="forbid"):
    """Conditional Requests Config."""

    etag_responses: Annotated[
        bool,
        Doc(
            "Add an `ETag` to a `2xx` response that carries a complete "
            "body and none of its own."
        ),
    ] = True
    require_precondition: Annotated[
        MethodNames,
        Doc(
            "Methods answered `428` when they carry no precondition. "
            "Empty leaves the decision to `check_precondition()` per route."
        ),
    ] = ()
    include: Annotated[
        PathPatterns,
        Doc(
            "Paths this middleware acts on. Empty means every path. Exact "
            "match unless the pattern ends with `*`."
        ),
    ] = ()
    exclude: Annotated[
        PathPatterns,
        Doc("Paths this middleware leaves alone, whatever `include` says."),
    ] = ()
    max_body_size: Annotated[
        PositiveInt,
        Doc("Largest response body held in memory to hash, in bytes."),
    ] = 1024 * 1024


@dataclass(frozen=True, slots=True)
class _State:
    """What the middleware answers one request from."""

    config: ConditionalRequestsConfig
    require_precondition: frozenset[str]
    routed: AtRoute | None = None
    """Where a registered component runs the middleware at the route."""


def _state_of(
    config: ConditionalRequestsConfig, routed: AtRoute | None = None
) -> _State:
    """Derive what the request path needs from a configuration.

    The methods are folded to upper case once here, because a scope
    carries them upper case and a caller may not have.
    """
    return _State(
        config=config,
        require_precondition=frozenset(
            method.upper() for method in config.require_precondition
        ),
        routed=routed,
    )


class ConditionalRequestsMiddleware:
    """Bind each request's preconditions and put an `ETag` on the response.

    Five things, none of which a handler should have to write:

    - Every `If-Match` and `If-None-Match` header is parsed and bound for
      the request, so `check_precondition(...)` reads them with no request
      object in the handler signature.
    - A `2xx` response that carries a complete body and no `ETag` of its
      own gets one, hashed from the body it just produced.
    - A `GET` or `HEAD` whose `If-None-Match` matches that tag is answered
      `304 Not Modified` with no body.
    - A method named in `require_precondition` that carries neither
      precondition header is answered `428`, before it reaches a handler.
    - A modification date a handler recorded goes on the response as
      `Last-Modified`, and a `GET` or `HEAD` whose `If-Modified-Since` is
      not older is answered `304`, unless it sent `If-None-Match`.

    ```python
    from grelmicro import Grelmicro
    from grelmicro.http import ConditionalRequestsMiddleware

    app.add_middleware(ConditionalRequestsMiddleware)
    ```

    Register `ConditionalRequests()` instead to have `micro.install(app)`
    add it for you.

    Added by hand, it decides from `include` and `exclude` alone, and does
    not see a route's own checks.

    The `304` saves the response, not the work: the handler has already
    run by the time the body is there to hash. A handler that knows its
    resource's version cheaply should compare it itself and skip the load.

    A response over `max_body_size`, or one streamed in chunks past it, is
    forwarded as it comes and gets no entity tag, so a large download is
    never held in memory.

    The middleware is pure ASGI and works with any ASGI framework
    (Starlette, Litestar, ...). It acts on `http` scopes and passes every
    other scope through untouched.
    """

    def __init__(
        self,
        app: Annotated[
            ASGIApp,
            Doc("The next ASGI application in the middleware chain."),
        ],
        *,
        etag_responses: Annotated[
            bool,
            Doc(
                "Add an `ETag` to a `2xx` response that carries a complete "
                "body and none of its own."
            ),
        ] = True,
        require_precondition: Annotated[
            Sequence[str],
            Doc(
                """
                Methods answered `428` when they carry no precondition.

                `("PUT", "PATCH", "DELETE")` refuses every unconditional
                write in the app, before it reaches a handler. `POST` is
                left out of that set on purpose: a create has nothing to
                match against yet.

                Either header counts, so `If-None-Match: *` still creates
                under enforcement. Empty by default, which leaves the
                decision to `check_precondition()` per route.
                """
            ),
        ] = (),
        include: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware acts on. Empty means every path. "
                "Exact match unless the pattern ends with `*`, which "
                "matches as a prefix, so a router mounted under "
                '`/payments` is `"/payments/*"`.'
            ),
        ] = (),
        exclude: Annotated[
            tuple[str, ...],
            Doc(
                "Paths this middleware leaves alone, whatever `include` "
                "says. Same matching."
            ),
        ] = (),
        max_body_size: Annotated[
            int,
            Doc(
                "Largest response body held in memory to hash, in bytes. "
                "A larger one is forwarded untouched."
            ),
        ] = 1024 * 1024,
        live: Annotated[
            Live[_State] | None,
            Doc(
                "The cell a registered `ConditionalRequests` publishes its "
                "snapshot into, filled by `micro.install(app)`. Passing it "
                "makes the other options the component's to decide."
            ),
        ] = None,
    ) -> None:
        """Initialize the middleware with its entity tag policy.

        Raises:
            TypeError: If `require_precondition` is given as a string.
                `tuple("PUT")` is three one-letter methods, none of which
                a request carries, so it would enforce nothing at all.
        """
        if isinstance(require_precondition, str):
            raise TypeError(BARE_METHOD_MESSAGE)
        self.app = app
        # A middleware built by hand owns its cell and never sees a new
        # snapshot, so the two doors read exactly the same way.
        self._live = (
            live
            if live is not None
            else Live(
                _state_of(
                    build_config(
                        ConditionalRequestsConfig,
                        etag_responses=etag_responses,
                        require_precondition=tuple(require_precondition),
                        include=as_patterns(include, name="include"),
                        exclude=as_patterns(exclude, name="exclude"),
                        max_body_size=max_body_size,
                    )
                )
            )
        )

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Bind the preconditions, then shape the response around them."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # One read, at the top, for the whole request.
        state = self._live.state
        edge = edge_at(state.routed, scope)
        if edge is not None:
            await hand_on(self.app, edge, scope, receive, send)
            return
        config = state.config
        if not selects(
            route_path(scope),
            include=config.include,
            exclude=config.exclude,
        ):
            await self.app(scope, receive, send)
            return

        headers = scope["headers"]
        readable = scope["method"] in _SAFE_METHODS
        preconditions = _Preconditions(
            if_match=_tags(headers, b"if-match"),
            if_none_match=_tags(headers, b"if-none-match"),
            if_modified_since=(
                _date_header(headers, b"if-modified-since")
                if readable
                else None
            ),
            if_unmodified_since=_date_header(headers, b"if-unmodified-since"),
        )
        if scope["method"] in state.require_precondition and (
            preconditions.if_match is None
            and preconditions.if_none_match is None
        ):
            await _refuse(send, scope, PRECONDITION_REQUIRED)
            return

        conditional = _Conditional(preconditions)
        token = _request.set(conditional)
        try:
            shaper = _ResponseShaper(
                send,
                conditional=conditional,
                max_body_size=config.max_body_size,
                readable=readable,
                hash_body=config.etag_responses,
                head=scope["method"] == "HEAD",
            )
            await self.app(scope, receive, shaper)
            await shaper.flush()
        finally:
            _request.reset(token)


class _ResponseShaper:
    """Shape one response: tag it, or answer `304` in place of it.

    A status cannot change once it is on the wire, so the decision has to
    be made while the response is still here. It is held only as long as
    that can pay off, which is while the body arrives in one piece and
    stays under `max_body_size`. A streamed response goes out as it comes.

    A handler that recorded a version needs none of that: its entity tag
    is known before the first byte, so even a stream carries it, and even
    a stream is swapped for a `304` when the client already holds it. A
    recorded modification date is known that early too, and joins the
    same decision.
    """

    def __init__(
        self,
        send: Send,
        *,
        conditional: _Conditional,
        max_body_size: int,
        readable: bool,
        hash_body: bool,
        head: bool,
    ) -> None:
        """Initialize the shaper around the downstream `send`."""
        self._send = send
        self._conditional = conditional
        self._max_body_size = max_body_size
        self._readable = readable
        self._hash_body = hash_body
        self._head = head
        self._start: Message | None = None
        self._chunks: list[bytes] = []
        self._size = 0
        self._released = False
        self._answered = False

    async def __call__(self, message: Message) -> None:
        """Shape the response, or forward what is no longer shapeable."""
        if self._answered:
            # A `304` went out in place of this response, so what the app
            # is still producing has nowhere to go.
            return
        if self._released:
            await self._send(message)
            return
        if message["type"] == "http.response.start":
            message.setdefault("headers", [])
            self._start = message
            if message.get("trailers"):
                # Trailers follow the body, so a response that declares
                # them cannot be held back and reordered.
                await self._release()
            return
        if message["type"] != "http.response.body":
            # A message this does not shape. Whatever is held goes first,
            # so nothing reaches the client out of order.
            await self._release()
            await self._forward(message)
            return
        if message.get("more_body", False):
            # A body arriving in pieces is one the app is streaming.
            # Holding it to hash it would turn an event stream into one
            # message at the end.
            await self._release()
            await self._forward(message)
            return
        chunk = message.get("body", b"")
        self._size += len(chunk)
        if self._size > self._max_body_size:
            await self._release()
            await self._forward(message)
            return
        self._chunks.append(chunk)
        # Decided here rather than after the app returns: a framework runs
        # background tasks inside that call, and a response held until they
        # finish is a response the client waits for.
        await self._decide()

    async def flush(self) -> None:
        """Send whatever is still held once the app has returned.

        Only an app that stopped without finishing its body reaches this,
        since a complete response is decided the moment it completes.
        """
        if self._released or self._answered or self._start is None:
            return
        await self._release()

    async def _decide(self) -> None:
        """Answer with the entity tag, a `304`, or what the handler sent."""
        start = self._start
        if start is None:  # pragma: no cover
            return
        body = b"".join(self._chunks)
        etag = self._tag(body)
        if self._not_modified(etag):
            await self._send_not_modified(etag)
            self._released = True
            self._answered = True
            return
        if etag is not None and _own_etag(start) is None:
            start["headers"] = [
                *start["headers"],
                (b"etag", etag.encode("latin-1")),
            ]
        await self._release(complete=True)

    def _tag(self, body: bytes) -> str | None:
        """Return the entity tag this response is identified by, if any.

        The handler's own wins, then the version it recorded, then a hash
        of the body. A `304` the handler answered itself is tagged too,
        which is what RFC 9110 asks of one. A `206` holds a part only, and
        an empty `HEAD` body holds nothing, so neither is hashed.
        """
        start = self._start
        if start is None:  # pragma: no cover
            return None
        own = _own_etag(start)
        recorded = self._conditional.etag
        if start["status"] in (
            _HTTP_206_PARTIAL_CONTENT,
            _HTTP_304_NOT_MODIFIED,
        ):
            return own or recorded
        if not _carries_a_representation(start["status"]):
            return None
        if own is not None or recorded is not None:
            return own if own is not None else recorded
        if not self._hash_body or (self._head and not body):
            return None
        return etag_of(body)

    def _not_modified(self, etag: str | None) -> bool:
        """Return whether the client already holds this representation.

        `If-None-Match` decides when it was sent, against the tag this
        response carries. Otherwise `If-Modified-Since` does, against the
        date the handler recorded, which is the only date compared.
        """
        status = self._start["status"] if self._start else 0
        if not self._readable or not _carries_a_representation(status):
            return False
        return self._conditional.fresh(etag)

    async def _send_not_modified(self, etag: str | None) -> None:
        """Answer `304`, leaving off the headers that describe the body.

        It carries its entity tag, or the recorded `Last-Modified` when it
        has none, which is what RFC 9110 lets a `304` guide a cache with.
        """
        start = self._start
        if start is None:  # pragma: no cover
            return
        headers = [
            (name, value)
            for name, value in start["headers"]
            if name.lower() not in _DROPPED_ON_304
        ]
        if etag is not None:
            headers.append((b"etag", etag.encode("latin-1")))
        else:
            headers = _with_last_modified(
                headers, self._conditional.last_modified
            )
        await self._send(
            {
                "type": "http.response.start",
                "status": _HTTP_304_NOT_MODIFIED,
                "headers": headers,
            }
        )
        await self._send({"type": "http.response.body", "body": b""})

    async def _forward(self, message: Message) -> None:
        """Send a message unless a `304` already answered this request."""
        if self._answered:
            return
        await self._send(message)

    async def _release(self, *, complete: bool = False) -> None:
        """Send what is held and stop shaping.

        `complete` says the held chunks are the whole body, which is the
        one case where this closes the response rather than leaving it
        open for what the app is still sending.

        A recorded version or date tags the response and can still answer
        `304` here, because neither needs the body. A tag the handler set
        itself decides that `304` in place of the recorded one.
        """
        if self._released:  # pragma: no cover
            return
        start = self._start
        recorded = self._conditional.etag
        stamp = self._conditional.last_modified
        if start is not None and (recorded is not None or stamp is not None):
            own = _own_etag(start)
            tag = own or recorded
            if self._not_modified(tag):
                await self._send_not_modified(tag)
                self._released = True
                self._answered = True
                return
            status = start["status"]
            if (
                recorded is not None
                and _carries_a_representation(status)
                and own is None
            ):
                start["headers"] = [
                    *start["headers"],
                    (b"etag", recorded.encode("latin-1")),
                ]
            if _carries_a_representation(status) or (
                status == _HTTP_304_NOT_MODIFIED and tag is None
            ):
                start["headers"] = _with_last_modified(start["headers"], stamp)
        self._released = True
        if start is not None:  # pragma: no branch
            await self._send(start)
        if self._chunks or complete:
            await self._send(
                {
                    "type": "http.response.body",
                    "body": b"".join(self._chunks),
                    "more_body": not complete,
                }
            )


def _with_last_modified(
    headers: list[tuple[bytes, bytes]], stamp: datetime | None
) -> list[tuple[bytes, bytes]]:
    """Return the headers with the recorded `Last-Modified` added.

    A `Last-Modified` the handler set itself is kept in its place.
    """
    if stamp is None or any(
        name.lower() == b"last-modified" for name, _ in headers
    ):
        return headers
    return [*headers, (b"last-modified", _http_date(stamp))]


def _own_etag(start: Message) -> str | None:
    """Return the entity tag the handler set itself, if it set one."""
    for name, value in start["headers"]:
        if name.lower() == b"etag":
            return value.decode("latin-1")
    return None


def _carries_a_representation(status: int) -> bool:
    """Return whether a response with this status has one to tag.

    A failure describes nothing to tag, and a `204` carries no
    representation, so hashing its empty body would give every empty
    resource in the app the same entity tag.
    """
    return (
        _MIN_SUCCESS <= status <= _MAX_SUCCESS
        and status not in BODYLESS_STATUSES
    )


def _tags(
    headers: Sequence[tuple[bytes, bytes]], name: bytes
) -> tuple[str, ...] | None:
    """Return the entity tags of one header, or None when it is absent.

    A header present but empty reads as absent: it asks for nothing, and
    treating it as a list of no tags would refuse every request.
    """
    values = [
        raw_value.decode("latin-1").strip()
        for raw_name, raw_value in headers
        if raw_name.lower() == name
    ]
    if not values:
        return None
    return _entity_tags(values) or None


async def _refuse(send: Send, scope: Scope, kind: Kind) -> None:
    """Answer a request the middleware refuses itself, before the app runs.

    A middleware sits outside the routing layer, so no exception handler
    sees what it decides. It renders through whichever `ErrorResponses`
    the app registered, so what the schema publishes for this response is
    what the wire returns.
    """
    app = scope.get("app")
    registered = getattr(
        getattr(app, "state", None), "grelmicro_error_responses", None
    )
    errors = registered if registered is not None else ErrorResponses()
    rendered = errors._render_occurrence(  # noqa: SLF001
        Occurrence(kind), instance=scope["path"]
    )
    await send_error(send, rendered)


class ConditionalRequests(
    AnswersAtRoute, Reconfigurable[ConditionalRequestsConfig]
):
    """Answer conditional requests, wired by `micro.install(app)`.

    Register it and `install` adds `ConditionalRequestsMiddleware`, so
    every request's preconditions are bound for `check_precondition(...)`
    and every response carries an `ETag`:

    ```python
    from fastapi import FastAPI

    from grelmicro import Grelmicro
    from grelmicro.http import ConditionalRequests, ErrorResponses

    micro = Grelmicro(uses=[ErrorResponses(), ConditionalRequests()])
    app = FastAPI()
    micro.install(app)
    ```

    Every option of `ConditionalRequestsMiddleware` is taken here and
    forwarded, so a registered component and a hand-added middleware
    answer the same.

    A framework that serves no HTTP, such as FastStream, ignores it.

    Read more in the [Conditional Requests](../http/conditional.md) docs.
    """

    kind: ClassVar[str] = "conditional_requests"

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        ConditionalRequestsConfig.model_fields
    )
    """Every field, because every one of them protects a write.

    Live reload tunes what a request costs, never what it is protected
    by. Narrowing the reach lets an unconditional write through, turning
    `etag_responses` off leaves a client with no tag to send, and
    lowering `max_body_size` stops large responses carrying one. Each of
    those removes the protection against a lost update without telling
    anybody, so this component is configured at startup and changed by a
    deploy, where it is reviewed.

    Read off the config rather than listed, so a field added later is
    covered by this decision instead of becoming live by omission.
    """

    def __init__(
        self,
        *,
        etag_responses: Annotated[
            bool | None,
            Doc(
                "Add an `ETag` to a `2xx` response that carries a complete "
                "body and none of its own."
            ),
        ] = None,
        require_precondition: Annotated[
            Sequence[str] | None,
            Doc(
                """
                Methods answered `428` when they carry no precondition.

                `("PUT", "PATCH", "DELETE")` refuses every unconditional
                write in the app. `POST` is left out of that set on
                purpose: a create has nothing to match against yet.

                Empty by default, which leaves the decision to
                `check_precondition()` per route.
                """
            ),
        ] = None,
        include: Annotated[
            tuple[str, ...] | None,
            Doc(
                "Paths this middleware acts on. Empty means every path. "
                "Exact match unless the pattern ends with `*`, which "
                "matches as a prefix, so a router mounted under "
                '`/payments` is `"/payments/*"`.'
            ),
        ] = None,
        exclude: Annotated[
            tuple[str, ...] | None,
            Doc(
                "Paths this middleware leaves alone, whatever `include` "
                "says. Same matching."
            ),
        ] = None,
        max_body_size: Annotated[
            int | None,
            Doc(
                "Largest response body held in memory to hash, in bytes. "
                "A larger one is forwarded untouched."
            ),
        ] = None,
        openapi: Annotated[
            bool,
            Doc(
                "Describe `If-Match`, `If-None-Match` and the responses "
                "they lead to in the OpenAPI schema, so a client built "
                "from it sends the headers and Swagger offers the fields. "
                "Read once when the schema is built, so it is not live."
            ),
        ] = True,
        name: Annotated[
            str,
            Doc("Registration name, for a second set of rules on one app."),
        ] = "default",
        env_prefix: Annotated[
            str | None,
            Doc(
                "Override the derived prefix, `GREL_CONDITIONAL_REQUESTS_` "
                "for the default instance."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. `None` follows the "
                "process-wide `GREL_ENV_LOAD` flag."
            ),
        ] = None,
    ) -> None:
        """Answer conditional requests through the registered middleware."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "CONDITIONAL_REQUESTS", name, env_prefix
        )
        config = resolve_config(
            ConditionalRequestsConfig,
            explicit=None,
            kwargs={
                "etag_responses": etag_responses,
                "require_precondition": require_precondition,
                "include": include,
                "exclude": exclude,
                "max_body_size": max_body_size,
            },
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        self._setup(config, name=name, openapi=openapi)
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            ConditionalRequestsConfig,
            Doc("The pre-built conditional requests configuration."),
        ],
        *,
        name: Annotated[
            str,
            Doc("Registration name, for a second set of rules on one app."),
        ] = "default",
        openapi: Annotated[
            bool,
            Doc("Describe the headers in the OpenAPI schema."),
        ] = True,
    ) -> ConditionalRequests:
        """Build the component from a configuration that is already whole.

        The one declarative door. What you pass is what runs: no
        environment variable is read, and the instance is not registered
        for live reload.
        """
        instance = cls.__new__(cls)
        instance._setup(config, name=name, openapi=openapi)  # noqa: SLF001
        return instance

    def _setup(
        self,
        config: ConditionalRequestsConfig,
        *,
        name: str,
        openapi: bool,
    ) -> None:
        """Hold the configuration and the cell the middleware reads."""
        self._name = name
        self._openapi = openapi
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._routed = AtRoute(self.asgi_middleware)
        self._live: Live[_State] = Live(_state_of(config, self._routed))

    async def _apply_reconfigure(
        self, new_config: ConditionalRequestsConfig
    ) -> None:
        """Publish the snapshot the next request reads."""
        self._live.state = _state_of(new_config, self._routed)

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    def asgi_middleware(self) -> tuple[type[Any], dict[str, Any]]:
        """Return the middleware class and the arguments to build it with.

        The middleware is handed the cell rather than the values, so a
        live reconfigure reaches it without the stack being rebuilt,
        which a framework will not do once it is serving.
        """
        return ConditionalRequestsMiddleware, {"live": self._live}

    def _document_openapi(
        self,
        schema: Annotated[
            dict[str, Any],
            Doc("The OpenAPI schema to describe the component in."),
        ],
        *,
        routes: Annotated[
            Iterable[RouteDeclaration],
            Doc(
                "The app's route declarations. A route declaring "
                "`precondition_required` gets `If-Match` marked required."
            ),
        ] = (),
        errors: Annotated[
            ErrorResponses | None,
            Doc(
                "The registered format refusals are answered in. `None` "
                "publishes RFC 9457 problem details."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Describe the conditional headers and responses, and return the schema.

        Every operation the middleware covers, by `include` and `exclude`:

        - A `GET` or `HEAD` gains `If-None-Match`, `If-Modified-Since` and
          the `304` they can answer.
        - A `PUT`, `PATCH` or `DELETE` gains `If-Match` and
          `If-Unmodified-Since`, the `412` a stale one gets, and the `428`
          a missing one gets. So does any other
          method named in `require_precondition` or declared
          `precondition_required`, where `If-Match` is marked required.

        The schema is edited in place, and a second call changes nothing.
        With `openapi=False` it is returned untouched.

        `micro.install(app)` calls it when FastAPI or Litestar builds the
        schema.
        """
        if self._openapi:
            describe_conditional(
                schema,
                self._live.state.config,
                declared_operations(routes),
                errors,
            )
        return schema

    def handled_exceptions(self) -> tuple[type[Exception], ...]:
        """Return what this component answers rather than letting through.

        Registering it is the opt-in: a service that asked for conditional
        requests gets `412` and `428` on the wire, not a `500`, whether or
        not an `ErrorResponses` is registered. That component chooses the
        format, this one decides these two are answered at all.
        """
        return (PreconditionError,)

    async def __aenter__(self) -> Self:
        """Open the component.

        Nothing to open. The wiring happens in `micro.install(app)`, which
        reads the registration and adds the middleware to the framework
        before it serves. This is the declaration that it should.

        Raises:
            RuntimeError: If an app without authentication lists a route
                that carries no gate, so the middleware never runs there.
        """
        self._routed.refuse_ungated()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close the component. Nothing to close."""
        return None


_PRECONDITION_REQUIRED: Final = "__grelmicro_precondition_required__"
"""Set on a dependency that answers `428` to a request without a precondition."""


def declare_precondition_required[T](target: T) -> T:
    """Mark `target` as answering `428` to a request carrying no precondition."""
    setattr(target, _PRECONDITION_REQUIRED, True)
    return target


def declares_precondition_required(target: object) -> bool:
    """Return whether `target` answers `428` to a request carrying no precondition."""
    return bool(getattr(target, _PRECONDITION_REQUIRED, False))


_CREATE_CASE: Final = (
    "Required, unless the request creates with `If-None-Match: *`."
)
"""What `required` alone cannot say: either header satisfies the rule."""

_READ_METHODS: Final = ("get", "head")
"""Methods a `304` may answer."""

_WRITE_METHODS: Final = ("put", "patch", "delete")
"""Methods a precondition guards unless a route or the rules name another."""


def describe_conditional(
    schema: dict[str, Any],
    config: ConditionalRequestsConfig,
    declared: dict[tuple[str, str | None], RouteDeclaration],
    errors: ErrorResponses | None,
) -> None:
    """Add the conditional headers and responses to covered operations."""
    media_type, model = error_format(errors)
    required = {method.lower() for method in config.require_precondition}

    def declares(path: str, method: str) -> bool:
        found = declaration_of(declared, path, method)
        return found is not None and found.precondition_required

    covered = [
        entry
        for entry in operations_of(schema)
        if selects(entry.path, include=config.include, exclude=config.exclude)
    ]
    reads = [entry for entry in covered if entry.method in _READ_METHODS]
    writes = [
        (entry, entry.method in required or declares(entry.path, entry.method))
        for entry in covered
        if entry.method in _WRITE_METHODS
        or entry.method in required
        or declares(entry.path, entry.method)
    ]
    if not reads and not writes:
        return
    ref = add_error_schema(schema, model)
    for _path, path_item, operation, _method in reads:
        add_parameter(
            operation,
            path_item,
            {
                "name": "If-None-Match",
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": (
                    "Entity tag the client already holds, from the `ETag` "
                    "of an earlier read. The service answers `304 Not "
                    "Modified` while it still matches."
                ),
            },
        )
        add_parameter(
            operation,
            path_item,
            {
                "name": "If-Modified-Since",
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": (
                    "`Last-Modified` of the version the client holds, for "
                    "a client without an entity tag. Checked only where the "
                    "service records a modification date. There it answers "
                    "`304 Not Modified` while the resource has not changed "
                    "since. Elsewhere it is ignored, and it is ignored "
                    "whenever `If-None-Match` is sent."
                ),
            },
        )
        merge_response(
            operation,
            "304",
            "The entity tag still matches, or the resource has not changed "
            "since `If-Modified-Since`, so the body is not sent again.",
            "",
            media_type,
        )
    for (_path, path_item, operation, _method), needed in writes:
        if needed:
            mark_required(operation, "If-Match", _CREATE_CASE)
        add_parameter(
            operation,
            path_item,
            {
                "name": "If-Match",
                "in": "header",
                "required": needed,
                "schema": {"type": "string"},
                "description": (
                    "Entity tag of the version being updated, from the "
                    "`ETag` of an earlier read. The write is refused if "
                    "the resource changed since."
                    + (f" {_CREATE_CASE}" if needed else "")
                ),
            },
        )
        add_parameter(
            operation,
            path_item,
            {
                "name": "If-Unmodified-Since",
                "in": "header",
                "required": False,
                "schema": {"type": "string"},
                "description": (
                    "`Last-Modified` of the version being updated, for a "
                    "client without an entity tag. Checked only where the "
                    "service records a modification date. There the write "
                    "is refused if the resource changed since. Elsewhere it "
                    "is ignored and does not make the write conditional. "
                    "Ignored when `If-Match` is sent."
                ),
            },
        )
        merge_response(
            operation,
            "412",
            "The entity tag in `If-Match` is not the one the resource "
            "carries now, or the resource changed since "
            "`If-Unmodified-Since`.",
            ref,
            media_type,
        )
        merge_response(
            operation,
            "428",
            "This request must carry a precondition.",
            ref,
            media_type,
        )
