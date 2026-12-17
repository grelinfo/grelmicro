"""Credential redaction shared by URL-carrying settings and providers."""

from __future__ import annotations

import re
import string
import sys
from collections import abc
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from pathlib import PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from typing import Any, Final, cast
from urllib.parse import parse_qsl, quote_plus, unquote_plus, urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic.networks import (
    _BaseMultiHostUrl,
    _BaseUrl,
)
from pydantic_core import MultiHostUrl, Url

MASK = "***"

_USERINFO_RE = re.compile(r"(\A|://|:/|//)([^:/?#]*:)([^/?#]+)(@)")
_NESTED_USERINFO_RE = re.compile(r"(\A|://|:/|//|=)([^:/?#]*:)([^/?#]+)(@)")
"""Userinfo in a nested URL, including a scheme-less value after `=`."""
_SLASHED_PASSWORD_RE = re.compile(
    r"\A([A-Za-z][A-Za-z0-9+.-]*://)([^:/?#@]*:)[^/?#]*/[^?#]*(@)"
)
"""Userinfo whose password holds a raw `/`, masked up to the last `@`."""
_MULTI_HOST_USERINFO_RE = re.compile(
    r"(\A|://|:/|//|,)([^:,/?#]*:)"
    r"((?:(?!,[^:,/?#]*:)[^/?#])+)(@)"
)
_AMBIGUOUS_MULTI_HOST_USERINFO_RE = re.compile(
    r"(\A|://|:/|//|,)([^:,/?#]*:)([^,/@?#]+)(?=,[^/?#]*@)"
)
_EXACT_CREDENTIAL_QUERY_KEYS = frozenset(
    {
        "authorization",
        "code",
        "password",
        "passwd",
        "pwd",
        "token",
        "access_token",
        "auth",
        "secret",
        "client_secret",
        "sig",
        "signature",
        "sslpassword",
        "api_key",
        "apikey",
        "key",
    }
)


_CREDENTIAL_QUERY_KEY_PATTERN = re.compile(
    r"(?:^|[_-])(?:credential|key|password|secret|signature|token)(?:$|[_-])",
    re.IGNORECASE,
)
_CAMEL_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

_BENIGN_QUERY_KEYS = frozenset(
    {
        "cache_key",
        "partition_key",
        "routing_key",
        "shard_key",
        "sort_key",
    }
)
"""Names that read as credentials to the pattern and never carry one.

`*_key` is matched broadly on purpose, because an unknown name that holds
a secret costs more than a masked value that did not. These are the names
where that trade is already settled: each one addresses a row, a shard, or
an ordering, and masking them takes away what an operator reads the log
for. Anything not listed here is still masked.
"""

_QUALIFIER_SEPARATOR = re.compile(r"[-./\[\]]")
_PARAMETER_BOUNDARY = re.compile(r"[/?&;#]|%(?:2f|3b|26|3f)", re.IGNORECASE)
_ASSIGNMENT_SEPARATOR = re.compile(r"=|%3d", re.IGNORECASE)
_QUERY_DELIMITER = re.compile(r"(&)")
_FRAGMENT_DELIMITER = re.compile(r"(?!)")
_NESTED_URL = re.compile(
    r"[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:|//)",
)
_MAX_NESTED_URL_DECODE_DEPTH = 2
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_REDACTION_CANDIDATE = re.compile(
    r"@|auth|code|pass|pwd|token|secret|sig|key|credential"
)
"""Every lower-case credential key name, and userinfo, contains one of these.

A query or fragment that shows none of them, raw or decoded, holds nothing
to mask.
"""
_UNICODE_REDACTION_CANDIDATE = re.compile(
    _REDACTION_CANDIDATE.pattern, re.IGNORECASE
)
"""The same names under Unicode case folding, where the Kelvin sign reads as `k`."""
_QUERY_OR_FRAGMENT_START = re.compile(r"[?#]")
_URL_STRIPPED_CHARACTERS = frozenset("\t\n\r")
_CONTROL_CHARACTER = re.compile(r"[\x00-\x1f\x7f]")
"""A control character, which a URL parser may drop before it reads the URL."""
_MAX_PORT = 65535
_MAX_PORT_DIGITS = len(str(_MAX_PORT))


def _is_credential_query_key(key: str) -> bool:
    """Return whether `key` conventionally names credential material."""
    key = unquote_plus(key)
    lowered = key.lower()
    normalized = _QUALIFIER_SEPARATOR.sub(
        "_", _CAMEL_CASE_BOUNDARY.sub("_", key)
    )
    if normalized.lower() in _BENIGN_QUERY_KEYS:
        return False
    return (
        lowered in _EXACT_CREDENTIAL_QUERY_KEYS
        or _CREDENTIAL_QUERY_KEY_PATTERN.search(normalized) is not None
    )


def _redact_query(query: str | None) -> str | None:
    """Return `query` with credential-like values replaced by `***`.

    Matches exact credential names and separator-delimited credential
    patterns case-insensitively. Returns the input unchanged when no key
    matches.
    """
    if not query:
        return query
    return _redact_assignment_fields(query, _QUERY_DELIMITER)


def _redact_query_values(query: str | None) -> str | None:
    """Return a query with every value masked and parameter names retained."""
    if not query:
        return query
    return urlencode(
        [
            (key, MASK)
            for key, _value in parse_qsl(query, keep_blank_values=True)
        ],
        safe="*",
    )


def _redact_fragment_path(path: str) -> str:
    """Mask credential assignments embedded in a path-like fragment."""
    return _redact_assignment_fields(path, _FRAGMENT_DELIMITER)


def _redact_assignment_fields(
    value: str,
    delimiter: re.Pattern[str],
    *,
    inspect_nested: bool = True,
) -> str:
    """Mask credential fields without treating encoded separators as endings."""
    parts = delimiter.split(value)
    for index in range(0, len(parts), 2):
        parts[index] = _redact_assignment_segment(
            parts[index],
            inspect_nested=inspect_nested,
        )
    return "".join(parts)


def _redact_assignment_segment(
    segment: str,
    *,
    inspect_nested: bool = True,
) -> str:
    """Mask one raw-delimiter-bounded assignment segment."""
    key, separator, raw_value = segment.partition("=")
    direct_credential = _PARAMETER_BOUNDARY.search(
        key
    ) is None and _is_credential_query_key(key)
    nested_credential = (
        inspect_nested
        and bool(separator)
        and _nested_url_has_credentials(raw_value)
    )
    if direct_credential or nested_credential:
        normalized = quote_plus(unquote_plus(key), safe="*")
        return f"{normalized}={MASK}"
    if not separator:
        encoded = _ASSIGNMENT_SEPARATOR.search(segment)
        if encoded is not None:
            redacted = _redact_encoded_assignment(
                segment,
                encoded,
                inspect_nested=inspect_nested,
            )
            if redacted is not None:
                return redacted
    boundaries = tuple(_PARAMETER_BOUNDARY.finditer(segment))
    for index, boundary in enumerate(boundaries):
        field_end = (
            boundaries[index + 1].start()
            if index + 1 < len(boundaries)
            else len(segment)
        )
        field = segment[boundary.end() : field_end]
        assignment = _ASSIGNMENT_SEPARATOR.search(field)
        if assignment is None:
            continue
        embedded_key = field[: assignment.start()]
        if _is_credential_query_key(embedded_key):
            if assignment.group(0) != "=" and separator:
                return f"{key}={MASK}"
            return (
                f"{segment[: boundary.start()]}{boundary.group(0)}"
                f"{unquote_plus(embedded_key)}={MASK}"
            )
    return segment


def _redact_encoded_assignment(
    segment: str,
    assignment: re.Match[str],
    *,
    inspect_nested: bool,
) -> str | None:
    """Mask a credential carried behind a percent-encoded equals sign."""
    key = segment[: assignment.start()]
    nested = inspect_nested and _nested_url_has_credentials(
        segment[assignment.end() :]
    )
    if not _is_credential_query_key(key) and not nested:
        return None
    return f"{unquote_plus(key)}={MASK}"


def _nested_url_has_credentials(value: str) -> bool:
    """Return whether a bounded decoding reveals credentials or leaves an escape."""
    candidate = value
    for _depth in range(_MAX_NESTED_URL_DECODE_DEPTH):
        if _NESTED_USERINFO_RE.search(candidate) is not None:
            return True
        if _NESTED_URL.match(candidate) and _url_text_has_credentials(
            candidate
        ):
            return True
        decoded = unquote_plus(candidate)
        if decoded == candidate:
            return False
        candidate = decoded
    if _PERCENT_ESCAPE.search(candidate) is not None:
        return True
    return _url_text_has_credentials(candidate)


def _url_text_has_credentials(value: str) -> bool:
    """Inspect one decoded URL-shaped value without recursively decoding it."""
    if _NESTED_USERINFO_RE.search(value) is not None:
        return True
    before_fragment, fragment_separator, fragment = value.partition("#")
    _before_query, query_separator, query = before_fragment.partition("?")
    if query_separator and (
        _redact_assignment_fields(
            query,
            _QUERY_DELIMITER,
            inspect_nested=False,
        )
        != query
    ):
        return True
    return bool(
        fragment_separator
        and _redact_fragment(fragment, inspect_nested=False) != fragment
    )


def _redact_fragment(
    fragment: str | None,
    *,
    inspect_nested: bool = True,
) -> str | None:
    """Redact credential-like parameters carried in a URL fragment."""
    if not fragment:
        return fragment
    path, separator, parameters = fragment.partition("?")
    safe_path = (
        _redact_fragment_path(path)
        if inspect_nested
        else _redact_assignment_fields(
            path,
            _FRAGMENT_DELIMITER,
            inspect_nested=False,
        )
    )
    if separator:
        safe_parameters = _redact_assignment_fields(
            parameters,
            _QUERY_DELIMITER,
            inspect_nested=inspect_nested,
        )
        return f"{safe_path}?{safe_parameters}"
    return safe_path


def _userinfo_pattern(*, multi_host: bool) -> re.Pattern[str]:
    """Return the userinfo grammar for one host or a comma-separated DSN."""
    return _MULTI_HOST_USERINFO_RE if multi_host else _USERINFO_RE


def _redact_unparsed_url(url: str, *, multi_host: bool = False) -> str:
    """Redact credentials without relying on the URL being structurally valid."""
    redacted = _userinfo_pattern(multi_host=multi_host).sub(
        rf"\1\2{MASK}\4", url
    )
    if multi_host:
        redacted = _AMBIGUOUS_MULTI_HOST_USERINFO_RE.sub(
            _redact_ambiguous_multi_host_userinfo, redacted
        )
    before_fragment, fragment_separator, fragment = redacted.partition("#")
    before_query, query_separator, query = before_fragment.partition("?")
    safe_query = _redact_query(query)
    safe_fragment = _redact_fragment(fragment)
    return (
        f"{before_query}{query_separator}{safe_query}"
        f"{fragment_separator}{safe_fragment}"
    )


def _redact_ambiguous_multi_host_userinfo(match: re.Match[str]) -> str:
    """Mask a malformed authority segment that could be password material."""
    candidate = match.group(3)
    host = match.group(2)[:-1]
    if _is_valid_host_port(host, candidate):
        # In multi-host syntax this is the unambiguous host:port form.
        return match.group(0)
    return f"{match.group(1)}{match.group(2)}{MASK}"


def _is_valid_host_port(host: str, port: str) -> bool:
    """Return whether one malformed-authority segment is plainly host:port."""
    if not port.isascii() or not port.isdecimal():
        return False
    normalized = port.lstrip("0")
    if len(normalized) > _MAX_PORT_DIGITS or (
        len(normalized) == _MAX_PORT_DIGITS and normalized > str(_MAX_PORT)
    ):
        return False
    number = int(normalized or "0")
    try:
        parsed = MultiHostUrl(f"postgresql://{host}:{number}")
    except ValueError:
        return False
    hosts = parsed.hosts()
    return (
        len(hosts) == 1
        and hosts[0].get("username") is None
        and hosts[0].get("password") is None
    )


def _redact_single_host(parsed: Url) -> str | None:
    """Rebuild a single-host URL with its password and query redacted.

    Returns `None` when the URL carries nothing to redact, so the caller
    can hand back the original string untouched.
    """
    redacted_query = _redact_query(parsed.query)
    redacted_fragment = _redact_fragment(parsed.fragment)
    if (
        parsed.password is None
        and redacted_query == parsed.query
        and redacted_fragment == parsed.fragment
    ):
        return None
    rebuilt = Url.build(
        scheme=parsed.scheme,
        username=parsed.username,
        password=MASK if parsed.password is not None else None,
        host=parsed.host or "",
        port=parsed.port,
        path=parsed.path.lstrip("/") if parsed.path else None,
        query=redacted_query,
        fragment=redacted_fragment,
    )
    return str(rebuilt)


def _redact_multi_host(parsed: MultiHostUrl) -> str | None:
    """Rebuild a multi-host URL with every password and the query redacted.

    Returns `None` when the URL carries nothing to redact, so the caller
    can hand back the original string untouched.
    """
    hosts = parsed.hosts()
    redacted_query = _redact_query(parsed.query)
    redacted_fragment = _redact_fragment(parsed.fragment)
    if (
        not any(h.get("password") for h in hosts)
        and redacted_query == parsed.query
        and redacted_fragment == parsed.fragment
    ):
        return None
    redacted_hosts: list[Any] = []
    for h in hosts:
        entry: dict[str, Any] = {"host": h.get("host") or ""}
        if h.get("username"):
            entry["username"] = h["username"]
        if h.get("password"):
            entry["password"] = MASK
        port = h.get("port")
        if port is not None:
            entry["port"] = port
        redacted_hosts.append(entry)
    rebuilt = MultiHostUrl.build(
        scheme=parsed.scheme,
        hosts=redacted_hosts,
        path=parsed.path.lstrip("/") if parsed.path else None,
        query=redacted_query,
        fragment=redacted_fragment,
    )
    return str(rebuilt)


def redact_url(url: str, *, multi_host: bool = False) -> str:
    """Redact userinfo and credential-like query or fragment values with `***`.

    Tries structured parsing first, then sweeps with a conservative regex
    so a malformed URL, or one whose credential hides in a scheme-less
    `user:password@host:port` form, still cannot leak the password. A URL
    with nothing to redact is returned exactly as it came in, without being
    parsed. Set `multi_host` for URLs that carry several `host:port` pairs,
    such as a Postgres or MongoDB DSN.

    A parameter value is decoded at most twice, and a value that still
    holds a percent-escape after the second decode is masked whole. A
    password that holds a raw `/` is masked up to the last `@` before the
    query or fragment. A rebuilt URL shows an international host in its
    ASCII (punycode) form.
    """
    if _has_nothing_to_redact(url):
        return url
    return _redact_url_fully(url, multi_host=multi_host)


def _has_nothing_to_redact(url: str) -> bool:
    """Return whether `url` plainly carries no userinfo and no credential key.

    Answers `False` whenever it cannot tell, so the full redaction decides.
    """
    if "@" in url:
        return False
    start = _QUERY_OR_FRAGMENT_START.search(url)
    if start is None:
        return True
    tail = url[start.start() :]
    if not _URL_STRIPPED_CHARACTERS.isdisjoint(tail):
        return False
    for _depth in range(_MAX_NESTED_URL_DECODE_DEPTH + 1):
        if _may_name_a_credential(tail):
            return False
        if "%" not in tail:
            return True
        tail = unquote_plus(tail)
    return False


def _may_name_a_credential(text: str) -> bool:
    """Return whether `text` contains `@` or part of a credential key name."""
    if text.isascii():
        return _REDACTION_CANDIDATE.search(text.lower()) is not None
    return _UNICODE_REDACTION_CANDIDATE.search(text) is not None


def _redact_url_fully(url: str, *, multi_host: bool = False) -> str:
    """Redact `url` by parsing it, without the clean-URL shortcut.

    The URL comes back rebuilt from its parsed parts, with every password
    and every credential of its query and fragment masked. The same URL
    masked in place, which keeps every other character as written and adds
    no trailing slash, comes back only when all of this holds:

    - The URL holds no control character.
    - The text masked in place is ASCII and masks as many parts as the
      rebuilt one.
    - The text masked in place parses, and each of its parts once parsed
      is the same part of the URL once parsed and masked.
    - The text masked in place does not change when masked once more.

    A URL that does not parse is swept as text.
    """
    if not url:
        return url
    swept = _sweep_userinfo(url, multi_host=multi_host)
    rebuilt = _redact_parsed(swept, multi_host=multi_host)
    in_place = _redact_unparsed_url(swept, multi_host=multi_host)
    if in_place == rebuilt or _CONTROL_CHARACTER.search(url) is not None:
        return rebuilt
    if not in_place.isascii() or in_place.count(MASK) != rebuilt.count(MASK):
        return rebuilt
    if _reads_as(in_place, swept, multi_host=multi_host):
        return in_place
    return rebuilt


def _sweep_userinfo(url: str, *, multi_host: bool) -> str:
    """Return `url` with every password its userinfo may hold masked."""
    return _userinfo_pattern(multi_host=multi_host).sub(
        rf"\1\2{MASK}\4",
        _SLASHED_PASSWORD_RE.sub(rf"\1\2{MASK}\3", url),
    )


def _parse(url: str, *, multi_host: bool) -> Url | MultiHostUrl | None:
    """Return `url` parsed, or `None` when it is not a valid URL."""
    try:
        return MultiHostUrl(url) if multi_host else Url(url)
    except ValueError:
        return None


def _reads_as(in_place: str, swept: str, *, multi_host: bool) -> bool:
    """Return whether a URL masked in place is proven to hide every credential of `swept`.

    True only when both parse, `in_place` masked once more as text does
    not change, and each part of `in_place` once parsed equals the same
    part of `swept` once parsed and masked: the scheme, each user name,
    password, host and port, the path, the query and the fragment.
    """
    shown = _parse(in_place, multi_host=multi_host)
    source = _parse(swept, multi_host=multi_host)
    if shown is None or source is None:
        return False
    if (
        _redact_unparsed_url(
            _sweep_userinfo(in_place, multi_host=multi_host),
            multi_host=multi_host,
        )
        != in_place
    ):
        return False
    return _parts(shown, masked=False) == _parts(source, masked=True)


def _parts(parsed: Url | MultiHostUrl, *, masked: bool) -> tuple[object, ...]:
    """Return the parts of a parsed URL, with its credentials masked or as parsed."""
    hosts: list[Any] = (
        parsed.hosts()
        if isinstance(parsed, MultiHostUrl)
        else [
            {
                "username": parsed.username,
                "password": parsed.password,
                "host": parsed.host,
                "port": parsed.port,
            }
        ]
    )
    query, fragment = parsed.query, parsed.fragment
    if masked:
        query, fragment = _redact_query(query), _redact_fragment(fragment)
    return (
        parsed.scheme,
        [
            (
                host.get("username"),
                MASK
                if masked and host.get("password") is not None
                else host.get("password"),
                host.get("host"),
                host.get("port"),
            )
            for host in hosts
        ],
        parsed.path,
        query,
        fragment,
    )


def _redact_parsed(swept: str, *, multi_host: bool) -> str:
    """Return a swept URL rebuilt from its parsed parts, with credentials masked."""
    try:
        parsed = MultiHostUrl(swept) if multi_host else Url(swept)
    except ValueError:
        return _redact_unparsed_url(swept, multi_host=multi_host)
    redacted = (
        _redact_multi_host(parsed)
        if isinstance(parsed, MultiHostUrl)
        else _redact_single_host(parsed)
    )
    if redacted is not None:
        if isinstance(parsed, MultiHostUrl):
            return redacted
        return _redact_unparsed_url(redacted, multi_host=multi_host)
    # Structured parsing found nothing. A scheme-less `user:pw@host:port`
    # parses as a path and hides its credential that way, so sweep the
    # original once more. The substitution is a no-op when there is
    # genuinely nothing to redact, which keeps the input string intact.
    return _redact_unparsed_url(swept, multi_host=multi_host)


_MRO: Final = type.__dict__["__mro__"]
"""The `__mro__` of a class, read past anything its metaclass defines."""


def has_type(value: object, *types: type) -> bool:
    """Return whether the real type of `value` is or derives from one of `types`.

    Reads `type(value)` and its `__mro__`, never `__class__`, which an
    object can make answer anything. Compares by identity, so a class
    that refuses `==` or hashing is still checked. Never raises: the real
    `__mro__` of a class is always a tuple of classes.
    """
    mro = _MRO.__get__(type(value))
    return any(base is wanted for base in mro for wanted in types)


def _is_secret_type(value: object) -> bool:
    """Return whether `value` is one of pydantic's secret types."""
    from pydantic import Secret, SecretBytes, SecretStr  # noqa: PLC0415

    return has_type(value, Secret, SecretStr, SecretBytes)


MAX_DEPTH: Final = 16
"""How deep a value is opened before it is shown as its type alone."""

_PLAIN_SCALARS: Final = (
    str,
    int,
    float,
    bool,
    type(None),
    date,
    time,
    datetime,
    timedelta,
    timezone,
    ZoneInfo,
    UUID,
    Decimal,
    PurePosixPath,
    PureWindowsPath,
    PosixPath,
    WindowsPath,
)
"""Types shown as they are: plain data that cannot hide anything else.

Matched by exact type, never a subclass, whose `str` or `repr` could say
anything. An enum member whose value is one of these is plain too.
"""


def _is_plain_scalar(value: object) -> bool:
    """Return whether `value` is plain data of an exact type.

    An enum member counts when its value is plain data of an exact type.
    """
    if has_type(value, Enum):
        value = cast("Enum", value).value
    return _is_plain_type(type(value))


def _is_plain_type(cls: type) -> bool:
    """Return whether `cls` is a plain scalar type, by identity.

    One of `_PLAIN_SCALARS`, or a validated scalar type of grelmicro that
    holds no secret, such as `TimeZoneName`.
    """
    from grelmicro.types import TimeZoneName  # noqa: PLC0415

    return _exact(cls, _PLAIN_SCALARS) or cls is TimeZoneName


def _exact(cls: type, types: tuple[type, ...]) -> bool:
    """Return whether `cls` is one of `types`, by identity.

    Never hashes or compares `cls`, whose metaclass may refuse both.
    """
    return any(cls is allowed for allowed in types)


_PLAIN_CONTAINERS: Final = (list, tuple, set, frozenset, dict)
"""Containers opened when exactly one of these types, never a subclass."""


def placeholder(value: object) -> str:
    """Return what a value no rule shows becomes: its type name, no content."""
    name = type.__dict__["__name__"].__get__(type(value))
    return f"<{name}>"


SECRET_HINTS = frozenset(
    {
        "auth",
        "certificate",
        "credential",
        "key",
        "password",
        "secret",
        "token",
    }
)
"""Fragments that make a field name read as a credential, in a config grelmicro does not own.

Matched anywhere in the name, as 0.45 did, so `api_keys`, `apikey`,
`refresh_tokens` and `authorization` are all masked. grelmicro types every
credential of its own as a secret, and a contract test keeps it so, so its
fields are masked by type only. A config written elsewhere comes with no
such promise, and is never masked less than it was in 0.45.
"""


def names_a_secret(name: str) -> bool:
    """Return whether `name` holds one of `SECRET_HINTS`, in any case."""
    lowered = name.lower()
    return any(hint in lowered for hint in SECRET_HINTS)


CONFIG_CLASSES: Final = (
    "grelmicro.cache.ttl.TTLCacheConfig",
    "grelmicro.coordination._base.BaseLockConfig",
    "grelmicro.coordination.leaderelection.LeaderElectionConfig",
    "grelmicro.coordination.lock.LockConfig",
    "grelmicro.coordination.readwritelock.ReadWriteLockConfig",
    "grelmicro.coordination.tasklock.TaskLockConfig",
    "grelmicro.health._checks.HealthChecksConfig",
    "grelmicro.http._authentication.AuthenticatedRequestsConfig",
    "grelmicro.http._conditional.ConditionalRequestsConfig",
    "grelmicro.http._idempotency.IdempotentRequestsConfig",
    "grelmicro.http._ratelimit.RateLimitedRequestsConfig",
    "grelmicro.http._response_cache.CachedResponsesConfig",
    "grelmicro.http._server.OpsServerConfig",
    "grelmicro.idempotency.config.IdempotencyConfig",
    "grelmicro.log._access.AccessLogConfig",
    "grelmicro.log._dedup.DuplicateFilterConfig",
    "grelmicro.log._ratelimit.RateLimitFilterConfig",
    "grelmicro.log.config.LogConfig",
    "grelmicro.metrics.config.MetricsConfig",
    "grelmicro.outbox._config.OutboxConfig",
    "grelmicro.providers.postgres.PostgresConfig",
    "grelmicro.providers.redis.RedisConfig",
    "grelmicro.providers.sqlite.SQLiteConfig",
    "grelmicro.providers.valkey.ValkeyConfig",
    "grelmicro.resilience.bulkhead.BulkheadConfig",
    "grelmicro.resilience.circuitbreaker.consecutive_count.ConsecutiveCountConfig",
    "grelmicro.resilience.fallback.FallbackConfig",
    "grelmicro.resilience.ratelimiter.sliding_window.SlidingWindowConfig",
    "grelmicro.resilience.ratelimiter.token_bucket.TokenBucketConfig",
    "grelmicro.resilience.retry.RetryConfig",
    "grelmicro.resilience.shield._api.ApiShieldConfig",
    "grelmicro.resilience.shield._internal.InternalShieldConfig",
    "grelmicro.resilience.shield._slow.SlowShieldConfig",
    "grelmicro.resilience.timeout.TimeoutConfig",
    "grelmicro.security.bans.ClientBansConfig",
    "grelmicro.security.jwt.DiscoveryConfig",
    "grelmicro.security.jwt.JWKSConfig",
    "grelmicro.security.jwt.JWTKeysConfig",
    "grelmicro.security.oauth.ClientCredentialsConfig",
    "grelmicro.security.oauth.OAuthClientConfig",
    "grelmicro.security.oauth.TokenExchangeConfig",
    "grelmicro.task._tasks.TasksConfig",
    "grelmicro.trace.config.TraceConfig",
    "grelmicro.resilience.backoffs.constant.ConstantBackoff",
    "grelmicro.resilience.backoffs.exponential.ExponentialBackoff",
    "grelmicro.resilience.backoffs.fibonacci.FibonacciBackoff",
    "grelmicro.resilience.backoffs.linear.LinearBackoff",
    "grelmicro.resilience.backoffs.random.RandomBackoff",
    "grelmicro.security.jwt.JWTKey",
)
"""Every grelmicro config class, and every model their fields declare.

A report opens these, matched by module and qualified name, never by
importing one, so a missing optional dependency cannot break a report.
Any other model, grelmicro's own included, shows as its type. A test keeps
this list equal to the configs grelmicro ships and the models they hold.
"""

_CONFIG_CLASS_NAMES: Final = frozenset(CONFIG_CLASSES)


def is_own_config(config: object) -> bool:
    """Return whether `config` is a grelmicro config, whose types are checked.

    Only the classes `CONFIG_CLASSES` names count, and the settings class
    grelmicro builds over one of them. A subclass of yours does not, nor
    any other grelmicro model. The class must be the very one its module,
    already imported, holds under that name: a class that only borrows the
    name and the module does not count. Never imports, never raises.
    """
    try:
        actual = type(config)
        declared = actual.__dict__.get("__grelmicro_config__", actual)
        module_name, qualname = declared.__module__, declared.__qualname__
        if type(module_name) is not str or type(qualname) is not str:
            return False
        if f"{module_name}.{qualname}" not in _CONFIG_CLASS_NAMES:
            return False
        module = sys.modules.get(module_name)
        held = vars(module).get(qualname) if module is not None else None
        mro = _MRO.__get__(actual)
    except Exception:  # noqa: BLE001
        return False
    return held is declared and any(base is declared for base in mro)


_PYDANTIC_PACKAGES: Final = frozenset({"pydantic", "pydantic_core"})
"""The packages whose URL types a report reads as URLs."""


def _is_url(value: object) -> bool:
    """Return whether `value` is one of pydantic's URL types.

    Checked by its real type, never by `__class__` or the attributes an
    object happens to carry. A subclass declared outside pydantic is not
    a URL.
    """
    if not has_type(value, Url, MultiHostUrl, _BaseUrl, _BaseMultiHostUrl):
        return False
    module = type(value).__module__
    return module.split(".", 1)[0] in _PYDANTIC_PACKAGES


_SAFE_NAME: Final = re.compile(r"[A-Za-z0-9._~-]*")
"""A user name shown as it is: ASCII letters, digits, `-`, `.`, `_` and `~`."""

_SCHEME_TAIL: Final = "+-.0123456789"
"""What a URL scheme name may hold besides ASCII letters."""

_PLAIN_LEAD: Final = re.compile(r"[\x20-\x24\x26-\x7e]*")
"""Text before a URL shown as it is: printable ASCII with no `%`."""


def redact_text(text: str) -> str:
    """Return text with every password a URL in it may carry masked.

    A password stands between a `:` and an `@`, and may hold any character:
    a space, a quote, a bracket, `/`, `#`, `?`, `@`, `:` or a whole URL.
    So the text is never split into URLs. One span is masked, from where
    the first password may begin to the last `@` of the whole text:

    - The span begins after the first `:` of the text. A `://` that
      follows a scheme name is skipped once, when it holds that first `:`,
      and the span then begins after the next `:`.
    - What stands before that `:` is read as a user name. Its start is
      the end of the skipped `://`, else the end of a `//` that comes
      first, else the start of the text. A user name of ASCII letters,
      digits, `-`, `.`, `_` and `~` is kept. Any other one is masked too,
      as is the text before the user name when it holds a `%` or anything
      but printable ASCII.
    - With no `:` to begin the span, in a text that holds a `://`, a user
      name alone is kept by the same rule, and anything else before the
      last `@` is masked. A text with no `://` and no `:` before its last
      `@`, such as `Ops <ops@example.com>`, holds no password and is kept.

    No character between the first such `:` and the last `@` is ever
    shown, so no reading of the text shows any part of a password. A text
    with several URLs shows the start of the first and the host of the
    last. A text with no `@` is not changed here.

    A name followed by `://` that holds the first `:` of the text is read
    as a URL scheme, never as a user of that name whose password starts
    with `//`.

    When the last `@` stands after the first `?` or `#` of the text, what
    follows it is shown only when the text from that `?` or `#` on holds no
    credential, read as a query and a fragment, and no tab, carriage return
    or line feed. When the last `@` stands before it, a query and fragment
    that hold a tab, a carriage return or a line feed are masked whole.

    `redact_url` then masks what a query or a fragment carries.
    """
    return redact_url(_mask_passwords(text), multi_host=True)


def _mask_passwords(text: str) -> str:
    """Return `text` with the span that may hold a password masked."""
    end = text.rfind("@")
    if end < 0:
        return text
    head = text[:end]
    if ":" not in head and "://" not in text:
        return text
    start = _user_name_start(head)
    colon = head.find(":", start)
    name = head[start:] if colon < 0 else head[start:colon]
    if _SAFE_NAME.fullmatch(name) is None:
        begin = start
    elif colon < 0:
        return text
    else:
        begin = colon + 1
    return f"{text[:begin]}{MASK}{_shown_after(text, end)}"


def _shown_after(text: str, end: int) -> str:
    """Return what `text` shows from its last `@`, at `end`, after a masked span.

    The text from the first `?` or `#` on is read as a query and a
    fragment. When the last `@` stands in it, the rest of the text is
    shown only when this query and fragment hold no credential and no tab,
    carriage return or line feed. Nothing is shown otherwise. When the
    last `@` stands before it, a query and fragment that hold a tab, a
    carriage return or a line feed are masked whole.
    """
    parameters = _QUERY_OR_FRAGMENT_START.search(text)
    if parameters is None:
        return text[end:]
    tail = text[parameters.start() :]
    plain = _URL_STRIPPED_CHARACTERS.isdisjoint(tail)
    if parameters.start() > end:
        return text[end:] if plain else f"{text[end : parameters.end()]}{MASK}"
    if plain and _redact_unparsed_url(tail, multi_host=True) == tail:
        return text[end:]
    return ""


def _user_name_start(head: str) -> int:
    """Return where the first user name of `head` may begin.

    After the `://` of a scheme that holds the first `:`, or after a `//`
    that comes before any `:`. The start of the text otherwise, and
    whenever the text before that point is not plain.
    """
    colon = head.find(":")
    slashes = head.find("//")
    if slashes < 0:
        return 0
    if colon < 0 or slashes < colon:
        lead = slashes
    elif slashes == colon + 1 and _ends_with_scheme_name(head[:colon]):
        lead = colon
    else:
        return 0
    if _PLAIN_LEAD.fullmatch(head, 0, lead) is None:
        return 0
    return slashes + 2


def _ends_with_scheme_name(text: str) -> bool:
    """Return whether `text` ends with a URL scheme name."""
    rest = text.rstrip(string.ascii_letters + _SCHEME_TAIL)
    return bool(text[len(rest) :].lstrip(_SCHEME_TAIL))


def _redact_scalar(value: str | object) -> object:
    """Return a string or a pydantic URL with its credentials masked.

    The very object comes back when it holds nothing to mask.
    """
    if type(value) is str:
        redacted = redact_text(value)
        return value if redacted == value else redacted
    text = str(value)
    redacted = redact_url(text, multi_host=hasattr(value, "hosts"))
    return value if redacted == text else redacted


def mask_setting(
    value: object,
    *,
    name: str | None = None,
    own: bool = True,
    secret: bool = False,
) -> tuple[object, bool]:
    """Return a setting as it may be shown, and whether it was masked.

    The one rule `describe()` and `describe_config()` share, deny by
    default:

    - Plain data is shown as it is: text, numbers, booleans, `None`,
      dates, times, durations, time zones and their names, UUIDs,
      decimals and paths, and the lists, tuples, sets, frozen sets and
      dicts that hold only these. An enum
      member whose value is one of these is shown as that value.
    - A URL, as text or as a pydantic URL type, is shown with its password
      masked. A `SecretUrl` shows that redacted form too.
    - A grelmicro config model is opened field by field, by these rules,
      and a field a secret source set in it reads `***`.
    - A `Match` keeps the names it is made of, and each value it holds is
      shown by these rules.
    - A secret type reads `***`.
    - Anything else, such as a model or a dataclass of yours or any other
      object, is shown as its type name alone, such as `<UserCreds>`. So is
      a container nested deeper than `MAX_DEPTH` or one that holds itself.

    `secret` says the value came from a source that holds secrets, such as
    the `secrets=` source of `ExternalConfig`, and masks it whatever it is.
    A field of a config grelmicro does not own is masked as well when its
    `name` reads as a credential, as 0.45 masked it: pass `own=False`.

    A container comes back as a new one, built now, so the result shares
    nothing the config can still change, and never holds a secret object
    that could be unwrapped. The flag says whether anything was masked.
    """
    if secret or (not own and name is not None and names_a_secret(name)):
        return MASK, True
    return _shown(value, 0, frozenset())


def _shown(
    value: object, depth: int, path: frozenset[int]
) -> tuple[object, bool]:
    """Return `value` as a report may show it, and whether it changed.

    Never raises: a value that fails to render shows as its type name.
    """
    try:
        leaf = _shown_leaf(value)
        if leaf is not None:
            return leaf
        if depth >= MAX_DEPTH or id(value) in path:
            return placeholder(value), True
        return _shown_container(value, depth, path | {id(value)})
    except Exception:  # noqa: BLE001
        return placeholder(value), True


def _is_match(value: object) -> bool:
    """Return whether `value` is a `Match`, exactly, never a subclass."""
    from grelmicro.resilience._match import Match  # noqa: PLC0415

    return type(value) is Match


def _holds_values(match: object) -> bool:
    """Return whether a `Match` holds a value the caller passed."""
    from grelmicro.resilience._match import (  # noqa: PLC0415
        Match,
        is_match_literal,
        match_parts,
    )

    return any(
        is_match_literal(part) for part in match_parts(cast("Match", match))
    )


def _shown_match(
    match: object, depth: int, path: frozenset[int]
) -> tuple[object, bool]:
    """Return a `Match` that holds values as a report shows it.

    The names it is made of are kept, and each value it holds is shown as
    any value is. The very object comes back when every value in it is
    shown as it is. Its text comes back otherwise, such as
    `Match.result(<Credentials>)`.
    """
    from grelmicro.resilience._match import (  # noqa: PLC0415
        Match,
        is_match_literal,
        match_literal,
        match_parts,
    )

    pieces = ["Match."]
    untouched = True
    changed = False
    for part in match_parts(cast("Match", match)):
        if not is_match_literal(part):
            pieces.append(cast("str", part))
            continue
        literal = match_literal(part)
        shown, masked = _shown(literal, depth + 1, path)
        untouched = untouched and shown is literal
        changed = changed or masked
        if masked and type(shown) is str and type(literal) is not str:
            pieces.append(shown)
        else:
            pieces.append(repr(shown))
    if untouched:
        return match, False
    return "".join(pieces), changed


def _shown_leaf(value: object) -> tuple[object, bool] | None:
    """Return a value no walk opens as a report shows it, `None` otherwise."""
    from pydantic import BaseModel  # noqa: PLC0415

    outright = _masked_outright(value)
    if outright is not None:
        return outright
    original = value
    if has_type(value, Enum):
        # Shown as its value, never as the member, whose `repr` is the
        # user's own.
        member = cast("Enum", value).value
        value = member if _is_plain_type(type(member)) else _NOT_PLAIN
    if type(value) is str or _is_url(value):
        shown = _redact_scalar(value)
        return (value, False) if shown is value else (shown, True)
    opened = _is_match(value) and _holds_values(value)
    if _is_plain_scalar(value) or (_is_match(value) and not opened):
        return value, False
    if value is _NOT_PLAIN:
        return placeholder(original), True
    if (
        opened
        or _exact(type(value), _PLAIN_CONTAINERS)
        or (has_type(value, BaseModel) and is_own_config(value))
    ):
        return None
    return placeholder(original), True


def _masked_outright(value: object) -> tuple[object, bool] | None:
    """Return a field that could not be read or a secret type, masked."""
    from grelmicro.types import SecretUrl  # noqa: PLC0415

    if value is UNREADABLE:
        return "<unreadable>", True
    if _is_secret_type(value):
        return (
            _shown_secret_url(value) if type(value) is SecretUrl else MASK
        ), True
    return None


def _shown_secret_url(value: object) -> str:
    """Return a `SecretUrl` redacted from the URL it holds.

    Only text or a pydantic URL type inside is redacted. Anything else
    reads `***`. Never calls the `str` of an object pydantic did not build.
    """
    from pydantic import Secret  # noqa: PLC0415

    inner = Secret.get_secret_value(cast("Secret[object]", value))
    if type(inner) is str:
        return redact_text(inner)
    if _is_url(inner):
        return redact_url(
            str(inner),
            multi_host=has_type(inner, MultiHostUrl, _BaseMultiHostUrl),
        )
    return MASK


_NOT_PLAIN: Final = object()
"""Stands for the value of an enum member that is not plain data."""


def _shown_container(
    value: object, depth: int, path: frozenset[int]
) -> tuple[object, bool]:
    """Return a plain container or a grelmicro model as a report shows it.

    Always a new container, built now, so a report never shares an object
    the config can still change. A grelmicro model becomes a dict, each
    field a secret source set masked, by the marks of that very model. A
    dict with a key that is not a plain scalar is shown as its type.
    """
    from pydantic import BaseModel  # noqa: PLC0415

    from grelmicro._config import secret_fields  # noqa: PLC0415

    if _is_match(value):
        return _shown_match(value, depth, path)
    if has_type(value, BaseModel):
        marked = secret_fields(cast("BaseModel", value))
        return _shown_pairs(
            (
                (name, _SECRET if name in marked else read_field(value, name))
                for name in field_names(value)
            ),
            depth,
            path,
        )
    if type(value) is dict:
        value = cast("dict[object, object]", value)
        if all(_is_plain_scalar(key) for key in value):
            return _shown_pairs(value.items(), depth, path)
        return placeholder(value), True
    return _shown_members(value, depth, path)


def _shown_members(
    value: object, depth: int, path: frozenset[int]
) -> tuple[object, bool]:
    """Return a list, a tuple or a set as a report shows it, as a new one."""
    kind = type(value)
    members = [
        _shown(item, depth + 1, path)
        for item in cast("abc.Iterable[object]", value)
    ]
    changed = any(masked for _, masked in members)
    items = [shown for shown, _ in members]
    if kind is tuple:
        return tuple(items), changed
    if kind is set or kind is frozenset:
        try:
            return (
                frozenset(items) if kind is frozenset else set(items)
            ), changed
        except TypeError:
            return items, changed
    return items, changed


def _shown_pairs(
    pairs: abc.Iterable[tuple[object, object]],
    depth: int,
    path: frozenset[int],
) -> tuple[object, bool]:
    """Return a dict or a model as a new dict, and whether a part changed."""
    shown: dict[object, object] = {}
    changed = False
    for key, item in pairs:
        new_key, key_changed = _shown(key, depth + 1, path)
        new_item, item_changed = (
            (MASK, True) if item is _SECRET else _shown(item, depth + 1, path)
        )
        if new_key in shown:
            new_key, key_changed = _unique_key(new_key, shown), True
        shown[new_key] = new_item
        changed = changed or key_changed or item_changed
    return shown, changed


def _unique_key(key: object, taken: abc.Container[object]) -> str:
    """Return `key` with the first ` (n)` suffix no entry holds yet.

    Two keys masked into the same text, such as two URLs that differ only
    by their password, both keep their entry.
    """
    number = 2
    while f"{key} ({number})" in taken:
        number += 1
    return f"{key} ({number})"


class _Unreadable:
    """Stands for a field whose value could not be read."""

    __slots__ = ()


UNREADABLE: Final = _Unreadable()
"""Stands for a field whose value could not be read. Shown as `<unreadable>`."""


def read_field(model: object, name: str) -> object:
    """Return a field of `model`, or `UNREADABLE` when reading it raises."""
    try:
        return getattr(model, name)
    except Exception:  # noqa: BLE001
        return UNREADABLE


def field_names(model: object) -> tuple[str, ...]:
    """Return the declared fields of `model`, or none when they cannot be read."""
    from pydantic import BaseModel  # noqa: PLC0415

    try:
        return tuple(cast("type[BaseModel]", type(model)).model_fields)
    except Exception:  # noqa: BLE001
        return ()


_SECRET: Final = object()
"""Stands for a field a secret source set, while a model is opened."""
