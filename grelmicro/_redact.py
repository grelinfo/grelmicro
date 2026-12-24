"""Credential redaction shared by URL-carrying settings and providers."""

from __future__ import annotations

import re
from itertools import takewhile
from urllib.parse import parse_qsl, quote_plus, unquote_plus, urlencode

MASK = "***"

_URL_START = re.compile(r"[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:)?//")
"""What comes before the username of a URL, a scheme or a bare ``//``."""

_PASSWORD_START = re.compile(r":|%(?:25)*3a", re.IGNORECASE)
"""The `:` before a password, raw or percent-encoded any number of times."""

_USERNAME_END = re.compile(r"[:/?#\[\],@\\\s]|%(?:25)*3a", re.IGNORECASE)
"""The first character that cannot be part of a username."""

_AUTHORITY_END = re.compile(r"[/?#\\]")
_HOST = re.compile(r"(?:\[[^\[\]]*\]|[^:\[\]]*)(?::([0-9]+))?")
"""One `host`, `host:port` or `[ipv6]:port`. A `:` with no port is no host."""

_PARAMETER_START = re.compile(r"[?#&]")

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
_PARAMETER_BOUNDARY = re.compile(r"[/?&;#]|%(?:2f|3b|26|3f|23)", re.IGNORECASE)
_ASSIGNMENT_SEPARATOR = re.compile(r"=|%3d", re.IGNORECASE)
_ENCODED_AT = re.compile(r"%(?:25)*40")
_NESTED_USERNAME = re.compile(
    r"(?:/|%(?:25)*2f){2}(?:(?!%(?:25)*(?:2f|3a))[^/:])*(?::|%(?:25)*3a)",
    re.IGNORECASE,
)
"""The `//`, the username and the `:` of a URL, raw or percent-encoded."""
_NESTED_URL = re.compile(
    r"[\x00-\x20]*(?:[A-Za-z][A-Za-z0-9+.-]*:|//)",
)
_MAX_NESTED_URL_DECODE_DEPTH = 2
_PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
_QUERY_OR_FRAGMENT_START = re.compile(r"[?#]")
_URL_STRIPPED = re.compile(r"[\t\r\n]")
"""The characters every URL parser drops wherever they are."""

_MAX_PORT = 65535
_MAX_PORT_DIGITS = 5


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


def _redact_parameters(text: str, *, inspect_nested: bool = True) -> str:
    """Mask the first credential in the query or fragment of `text`, and all after it.

    A value may hold any raw character, so nothing after the name of a
    credential is known to be outside its value.
    """
    first = _QUERY_OR_FRAGMENT_START.search(text)
    if first is None:
        return text
    start = first.end()
    last_at = _last_encoded_at(text) if inspect_nested else -1
    while True:
        following = _PARAMETER_START.search(text, start)
        end = len(text) if following is None else following.start()
        segment = text[start:end]
        redacted = _redact_assignment_segment(
            segment, inspect_nested=inspect_nested
        )
        if redacted == segment and start < last_at:
            redacted = _redact_split_password(segment, last_at - start)
        if redacted != segment:
            return f"{text[:start]}{redacted}"
        if following is None:
            return text
        start = following.end()


def _last_encoded_at(text: str) -> int:
    """Return where the last percent-encoded `@` of `text` is, or -1."""
    return max((at.start() for at in _ENCODED_AT.finditer(text)), default=-1)


def _redact_split_password(segment: str, at: int) -> str:
    """Mask an encoded URL whose password a raw `=`, `?`, `#` or `&` splits.

    `at` is where the last encoded `@` is, from the start of `segment` and
    maybe past its end. The password goes on up to it.
    """
    nested = _NESTED_USERNAME.search(segment)
    if nested is None or nested.end() > at:
        return segment
    assignment = _ASSIGNMENT_SEPARATOR.search(segment, 0, nested.start())
    if assignment is None:
        return MASK
    return _masked(segment[: assignment.start()])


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
        return _masked(key)
    if inspect_nested and _nested_url_has_credentials(key):
        return MASK
    encoded = _ASSIGNMENT_SEPARATOR.search(segment)
    if encoded is not None and encoded.group() != "=":
        redacted = _redact_encoded_assignment(
            segment,
            encoded,
            inspect_nested=inspect_nested,
        )
        if redacted is not None:
            return redacted
    return _redact_embedded_assignment(segment)


def _redact_embedded_assignment(segment: str) -> str:
    """Mask the first credential after an encoded or `;` delimiter."""
    key, separator, _value = segment.partition("=")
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
            before = segment[: boundary.end()]
            if _NESTED_USERNAME.search(before) is not None:
                return MASK
            if assignment.group(0) != "=" and separator:
                return f"{key}={MASK}"
            return f"{before}{_masked(embedded_key)}"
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
    return _masked(key)


def _masked(key: str) -> str:
    """Return the parameter `key` with its value masked.

    The name is decoded once and encoded again. One that holds the start of
    an encoded URL can hold a part of its password, so it is masked too.
    """
    if _NESTED_USERNAME.search(key) is not None:
        return MASK
    shown = quote_plus(unquote_plus(key), safe="*", errors="replace")
    return f"{shown}={MASK}"


def _nested_url_has_credentials(value: str) -> bool:
    """Return whether a bounded decoding reveals credentials or leaves an escape."""
    candidate = value
    for _depth in range(_MAX_NESTED_URL_DECODE_DEPTH):
        if _has_password(candidate):
            return True
        if (
            _NESTED_URL.match(candidate)
            and _redact_parameters(candidate, inspect_nested=False) != candidate
        ):
            return True
        decoded = unquote_plus(candidate)
        if decoded == candidate:
            return False
        candidate = decoded
    return (
        _PERCENT_ESCAPE.search(candidate) is not None
        or _has_password(candidate)
        or _redact_parameters(candidate, inspect_nested=False) != candidate
    )


def _userinfo_start(text: str) -> int:
    """Return where the username of the URL `text` starts."""
    start = _URL_START.match(text)
    return 0 if start is None else start.end()


def _has_password(text: str) -> bool:
    """Return whether a `:` comes before the last `@` of `text`, past any scheme."""
    at = text.rfind("@")
    return (
        at >= 0
        and _PASSWORD_START.search(text, _userinfo_start(text), at) is not None
    )


def _lists_hosts(authority: str) -> bool:
    """Return whether `authority` is only hosts, each with a valid port or none."""
    for item in authority.split(","):
        host = _HOST.fullmatch(item)
        if host is None:
            return False
        port = (host.group(1) or "").lstrip("0")
        if len(port) > _MAX_PORT_DIGITS or int(port or "0") > _MAX_PORT:
            return False
    return True


def _redact_hosts(text: str, start: int) -> str:
    """Mask from the first `:` when the hosts at `start` are not all hosts.

    `redis://app:secret` and `redis://app:secret%40host` name no host after
    the password, so what looks like a port is one.
    """
    end = _AUTHORITY_END.search(text, start)
    stop = len(text) if end is None else end.start()
    begin = max(start, text.rfind("@", start, stop) + 1)
    if _lists_hosts(text[begin:stop]):
        return text
    return _mask_from(text, _PASSWORD_START.search(text, begin), begin)


def _redact_path(text: str, start: int) -> str:
    """Mask from the first `:` of a path that holds an encoded URL with a password.

    Text with no scheme can be such a URL as a whole.
    """
    query = _QUERY_OR_FRAGMENT_START.search(text, start)
    stop = len(text) if query is None else query.start()
    slash = text.find("/", start, stop) if start else 0
    if slash < 0:
        return text
    # The `/` that starts a path is shown, so the mask cannot join the host.
    slash += text.startswith("/", slash)
    path = text[slash:stop]
    if _last_encoded_at(text) > stop and _NESTED_USERNAME.search(path):
        return _mask_from(
            text, _PASSWORD_START.search(text, slash, stop), slash
        )
    for _depth in range(_MAX_NESTED_URL_DECODE_DEPTH):
        decoded = unquote_plus(path)
        if decoded == path:
            return text
        path = decoded
        if _has_password(path) or _redact_parameters(path) != path:
            break
    else:
        if _PERCENT_ESCAPE.search(path) is None:
            return text
    return _mask_from(text, _PASSWORD_START.search(text, slash, stop), slash)


def _mask_from(text: str, mark: re.Match[str] | None, start: int) -> str:
    """Return `text` masked from `mark` to the end, or from `start` without one.

    A raw `:` is kept before the mask.
    """
    if mark is None:
        return f"{text[:start]}{MASK}"
    colon = ":" if mark.group() == ":" else ""
    return f"{text[: mark.start()]}{colon}{MASK}"


def redact_url(url: str, *, rewritten: bool = False) -> str:
    """Return `url` with its password and credential parameters shown as `***`.

    Reads `url` as the text somebody wrote, never as a parser would: a
    password with an unescaped `/`, `?`, `#`, `,` or `@` in it splits into
    a host, a path or a fragment for a parser. Everything from the first `:`
    after the scheme to the last `@` is the password. A URL with a `:` and
    no `@` has to name hosts and ports, or all after the `:` is masked.

    A query or fragment is masked from the value of the first parameter
    whose name reads as a credential to the end, and so is one that holds
    an encoded URL with a password, even when a raw `=`, `?`, `#` or `&`
    splits that password. An encoded value is decoded at most
    twice, and one that still holds an escape then is masked.

    A URL with nothing to mask is returned as it came in. A username with
    no password is shown.

    Pass `rewritten=True` for a URL a parser wrote back. It may have dropped
    the `:` with an empty or default port, so the password then starts at
    the first character that cannot be in a username.
    """
    text = _URL_STRIPPED.sub("", url)
    start = _userinfo_start(text)
    at = text.rfind("@", start)
    username_end = _USERNAME_END if rewritten else _PASSWORD_START
    mark = username_end.search(text, start, at) if at >= 0 else None
    if mark is None:
        masked = _redact_rest(_redact_hosts(text, start), start)
        return url if masked == text else masked
    # An empty password hides nothing before the `@`.
    empty = mark.group() == ":" and mark.end() == at
    head = text[:at] if empty else _mask_from(text, mark, start)
    # Read as a correct URL, the text may end the password earlier and hold
    # a credential after it. Only what is public both ways is shown.
    correct = _redact_rest(text, start)
    if not correct.startswith(text[: mark.start()]):
        pairs = zip(text[: mark.start()], correct, strict=False)
        same = takewhile(lambda pair: pair[0] == pair[1], pairs)
        return f"{''.join(character for character, _ in same)}{MASK}"
    if correct.count("@") != text.count("@"):
        return head
    tail = _redact_rest(_redact_hosts(correct.rpartition("@")[2], 0), 0)
    masked = f"{head}@{tail}"
    return url if masked == text else masked


def _redact_rest(text: str, start: int) -> str:
    """Mask what the path, query and fragment of `text` hold."""
    return _redact_parameters(_redact_path(text, start))
