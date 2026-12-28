"""A name an earlier release masked stays masked, wherever it is read.

Names are generated from credential words, prefixes and suffixes, joined
every way a name is written. Each one 0.45.10 masked, in `describe()` for a
text field or as a URL parameter, must still be masked, except the names
listed in `_REVIEWED_SHOWN`.
"""

from __future__ import annotations

import re
from itertools import product
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from pydantic import BaseModel

from grelmicro._describe import _config_of
from grelmicro._redact import redact_url

if TYPE_CHECKING:
    from collections.abc import Callable

_SECRET = "hunter2SECRET"

_WORDS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "key",
    "auth",
    "authorization",
    "credential",
    "signature",
    "sig",
    "apikey",
    "api_key",
    "access_token",
    "client_secret",
    "code",
)
_PREFIXES = (
    "",
    "db",
    "api",
    "client",
    "proxy",
    "access",
    "refresh",
    "signing",
    "x",
    "is",
    "use",
    "allow",
    "has",
    "max",
    "enable",
)
_SUFFIXES = (
    "",
    "id",
    "name",
    "user",
    "url",
    "uri",
    "param",
    "header",
    "file",
    "path",
    "type",
    "endpoint",
    "value",
    "prefix",
    "enabled",
    "s",
    "2",
)


def _camel(words: list[str]) -> str:
    return words[0] + "".join(word[:1].upper() + word[1:] for word in words[1:])


def _names() -> list[str]:
    found: set[str] = set()
    for prefix, word, suffix in product(_PREFIXES, _WORDS, _SUFFIXES):
        if suffix in {"s", "2"}:
            middle = [f"{word}{suffix}"]
        else:
            middle = [word, suffix] if suffix else [word]
        parts = [prefix, *middle] if prefix else middle
        found |= {
            "_".join(parts),
            "-".join(parts),
            _camel(parts),
            "".join(parts),
        }
    return sorted(found)


_DESCRIBE_HINTS = ("password", "secret", "token", "key", "auth")
"""What 0.45.10 masked in a field name, as a substring in any case."""

_EXACT_045 = frozenset(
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
_PATTERN_045 = re.compile(
    r"(?:^|[_-])(?:credential|key|password|secret|signature|token)(?:$|[_-])",
    re.IGNORECASE,
)
_BENIGN_045 = frozenset(
    {"cache_key", "partition_key", "routing_key", "shard_key", "sort_key"}
)


def _masked_by_045_describe(name: str) -> bool:
    return any(hint in name.lower() for hint in _DESCRIBE_HINTS)


def _masked_by_045_url(name: str) -> bool:
    normalized = re.sub(
        r"[.\-]", "_", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    )
    if normalized.lower() in _BENIGN_045:
        return False
    return (
        name.lower() in _EXACT_045
        or _PATTERN_045.search(normalized) is not None
    )


_REVIEWED_SHOWN = frozenset({"primary_key", "foreign_key", "primaryKey"})
"""Names 0.45.10 masked and this release shows: each names a row, never a secret."""

_NAMES = _names()
_FEWEST_NAMES = 5000
"""Fewer generated names than this means the generator lost a part."""


def test_the_generated_list_is_wide() -> None:
    """The list mixes every word, prefix, suffix and way of joining them."""
    assert len(_NAMES) > _FEWEST_NAMES


def _describe_shows(name: str) -> bool:
    model = type(
        "C", (BaseModel,), {"__annotations__": {name: str}, name: _SECRET}
    )
    return _SECRET in repr(_config_of(SimpleNamespace(_config=model())))


def _url_shows(name: str) -> bool:
    url = f"https://vault.example/v1/login?{name}={_SECRET}"
    return _SECRET in redact_url(url, rewritten=True)


@pytest.mark.parametrize(
    ("surface", "masked_before", "shows"),
    [
        ("describe", _masked_by_045_describe, _describe_shows),
        ("url", _masked_by_045_url, _url_shows),
    ],
)
def test_no_name_masked_before_shows_now(
    surface: str,  # noqa: ARG001
    masked_before: Callable[[str], bool],
    shows: Callable[[str], bool],
) -> None:
    """Every generated name 0.45.10 masked stays masked, bar the reviewed few."""
    regressed = [
        name
        for name in _NAMES
        if name not in _REVIEWED_SHOWN and masked_before(name) and shows(name)
    ]

    assert regressed == []


_WIDE_WORDS = (
    "password",
    "passwd",
    "pwd",
    "pass",
    "secret",
    "token",
    "key",
    "auth",
    "credential",
    "signature",
    "sig",
    "apikey",
    "code",
    "jwt",
    "bearer",
    "cookie",
    "otp",
    "pin",
    "seed",
    "hmac",
    "private",
    "authorization",
    "authentication",
    "oauth",
    "author",
    "monkey",
    "keyboard",
    "passport",
    "compass",
    "tokenizer",
    "secretary",
    "keycloak",
    "authn",
    "authz",
    "keyring",
    "keystore",
    "passkey",
    "turnkey",
    "authenticity",
)
_WIDE_PREFIXES = (
    "",
    "db_",
    "client_",
    "is_",
    "max_",
    "use_",
    "x_",
    "my",
    "oauth_",
    "api_",
    "num_",
    "has_",
)
_WIDE_SUFFIXES = (
    "",
    "_id",
    "_name",
    "_url",
    "_ttl",
    "_type",
    "_file",
    "_path",
    "_user",
    "_header",
    "_prefix",
    "s",
    "_value",
    "_hash",
    "Id",
    "Url",
    "_endpoint",
    "_template",
    "_mode",
    "_count",
    "_number",
    "_size",
    "_length",
    "_data",
    "_private",
    "_private_value",
)
_WORDS_THAT_MAY_SHOW = (
    "author",
    "monkey",
    "keyboard",
    "tokenizer",
    "passport",
    "compass",
)
"""Whole words that hold a credential stem and name none.

A name may show where 0.45.10 masked it only when the stem it matched sits
inside one of these words.
"""

_REVIEWED_OAUTH_SHOWN = frozenset(
    {
        "oauth_issuer",
        "oauth_endpoint",
        "oauth_scope",
        "oauth_scopes",
        "oauth_audience",
    }
)
"""OAuth names that say where a credential comes from, never the credential."""


def _may_show(name: str) -> bool:
    if name in _REVIEWED_OAUTH_SHOWN:
        return True
    rest = name.lower()
    for word in _WORDS_THAT_MAY_SHOW:
        rest = rest.replace(word, " ")
    return not _masked_by_045_describe(rest)


def test_a_wider_name_set_masks_as_before_in_text_fields() -> None:
    """Every text field name 0.45.10 masked stays masked, bar the reviewed words."""
    names = sorted(
        {
            f"{prefix}{word}{suffix}"
            for prefix, word, suffix in product(
                _WIDE_PREFIXES, _WIDE_WORDS, _WIDE_SUFFIXES
            )
        }
        | _REVIEWED_OAUTH_SHOWN
        | {"oauth"}
    )
    regressed = [
        name
        for name in names
        if _masked_by_045_describe(name)
        and not _may_show(name)
        and _describe_shows(name)
    ]

    assert regressed == []


def test_reviewed_oauth_names_show() -> None:
    """An OAuth issuer or endpoint name shows its value."""
    assert all(_describe_shows(name) for name in _REVIEWED_OAUTH_SHOWN)
