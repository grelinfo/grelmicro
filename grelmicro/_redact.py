"""Credential redaction shared by URL-carrying settings and providers."""

from __future__ import annotations

import re
from collections import abc
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from enum import Enum
from pathlib import PurePath
from typing import Any, Final
from urllib.parse import parse_qsl, quote_plus, unquote_plus, urlencode
from uuid import UUID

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
    """Redact `url` by parsing it, without the clean-URL shortcut."""
    if not url:
        return url
    pattern = _userinfo_pattern(multi_host=multi_host)
    swept = pattern.sub(
        rf"\1\2{MASK}\4",
        _SLASHED_PASSWORD_RE.sub(rf"\1\2{MASK}\3", url),
    )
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


def _is_secret_type(value: object) -> bool:
    """Return whether `value` is one of pydantic's secret types."""
    from pydantic import Secret, SecretBytes, SecretStr  # noqa: PLC0415

    return isinstance(value, (Secret, SecretStr, SecretBytes))


MAX_DEPTH: Final = 16
"""How deep a value is opened before it is shown as its type alone."""

_PLAIN_SCALARS: Final = (
    str,
    int,
    float,
    bool,
    type(None),
    Enum,
    date,
    time,
    datetime,
    timedelta,
    tzinfo,
    UUID,
    Decimal,
    PurePath,
)
"""Values shown as they are: plain data that cannot hide anything else."""

_PLAIN_CONTAINERS: Final = (list, tuple, set, frozenset, dict)
"""Containers opened when exactly one of these types, never a subclass."""


def placeholder(value: object) -> str:
    """Return what a value no rule shows becomes: its type name, no content."""
    return f"<{type(value).__name__}>"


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


def is_own_config(config: object) -> bool:
    """Return whether `config` is a grelmicro config, whose types are checked."""
    return type(config).__module__.split(".", 1)[0] == "grelmicro"


def _is_url(value: object) -> bool:
    """Return whether `value` is one of pydantic's URL types.

    Checked by type only, never by the attributes an object happens to
    carry.
    """
    return isinstance(value, (Url, MultiHostUrl, _BaseUrl, _BaseMultiHostUrl))


def _redact_scalar(value: str | object) -> object:
    """Return a string or a pydantic URL with its credentials masked.

    The very object comes back when it holds nothing to mask.
    """
    if isinstance(value, str):
        text, multi_host = value, True
    else:
        text, multi_host = str(value), hasattr(value, "hosts")
    if "://" not in text:
        return value
    redacted = redact_url(text, multi_host=multi_host)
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

    - Plain data is shown as it is: text, numbers, booleans, `None`, enum
      members, dates, times, durations, UUIDs, decimals and paths, and the
      lists, tuples, sets, frozen sets and dicts that hold only these.
    - A URL, as text or as a pydantic URL type, is shown with its password
      masked. A `SecretUrl` shows that redacted form too.
    - A grelmicro config model is opened field by field, by these rules,
      and a field a secret source set in it reads `***`.
    - A grelmicro value type `_shown_value_types` lists, such as `Match`,
      is shown as it is.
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
    """Return `value` as a report may show it, and whether it changed."""
    leaf = _shown_leaf(value)
    if leaf is not None:
        return leaf
    if depth >= MAX_DEPTH or id(value) in path:
        return placeholder(value), True
    return _shown_container(value, depth, path | {id(value)})


def _shown_value_types() -> tuple[type, ...]:
    """Return the grelmicro value types a report shows as they are.

    Each is immutable and holds no credential. Any other grelmicro object
    that is not a config model is shown as its type, as any object is.
    """
    from grelmicro.resilience._match import Match  # noqa: PLC0415

    return (Match,)


def _shown_leaf(value: object) -> tuple[object, bool] | None:
    """Return a value no walk opens as a report shows it, `None` otherwise."""
    from pydantic import BaseModel  # noqa: PLC0415

    from grelmicro.types import SecretUrl  # noqa: PLC0415

    if _is_secret_type(value):
        return (str(value) if isinstance(value, SecretUrl) else MASK), True
    if isinstance(value, str) or _is_url(value):
        shown = _redact_scalar(value)
        return shown, shown is not value
    if isinstance(value, _PLAIN_SCALARS) or type(value) in _shown_value_types():
        return value, False
    if type(value) in _PLAIN_CONTAINERS or (
        isinstance(value, BaseModel) and is_own_config(value)
    ):
        return None
    return placeholder(value), True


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

    if isinstance(value, BaseModel):
        marked = secret_fields(value)
        return _shown_pairs(
            (
                (name, _SECRET if name in marked else getattr(value, name))
                for name in type(value).model_fields
            ),
            depth,
            path,
        )
    if isinstance(value, dict):
        if all(isinstance(key, _PLAIN_SCALARS) for key in value):
            return _shown_pairs(value.items(), depth, path)
        return placeholder(value), True
    return _shown_members(value, depth, path)


def _shown_members(
    value: object, depth: int, path: frozenset[int]
) -> tuple[object, bool]:
    """Return a list, a tuple or a set as a report shows it, as a new one."""
    if not isinstance(value, (list, tuple, set, frozenset)):  # pragma: no cover
        return placeholder(value), True
    members = [_shown(item, depth + 1, path) for item in value]
    changed = any(masked for _, masked in members)
    items = [shown for shown, _ in members]
    if isinstance(value, tuple):
        return tuple(items), changed
    if isinstance(value, (set, frozenset)):
        try:
            return (
                frozenset(items) if isinstance(value, frozenset) else set(items)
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
        shown[new_key] = new_item
        changed = changed or key_changed or item_changed
    return shown, changed


_SECRET: Final = object()
"""Stands for a field a secret source set, while a model is opened."""
