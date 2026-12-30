"""Credential redaction shared by URL-carrying settings and providers."""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from itertools import takewhile
from typing import Final
from urllib.parse import quote_plus, unquote, unquote_plus, urlsplit

MASK = "***"


class _Public:
    """Marks a config field whose name reads as a credential's and holds none."""


PUBLIC: Final = _Public()
"""Put in a field's `Annotated[...]` to show it in `describe()` by name.

Only for a field that never holds a credential, such as `key_header`, the
name of a header. Its value is still shown only where the proof holds.
"""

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
        "awsaccesskeyid",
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
        "foreign_key",
        "partition_key",
        "primary_key",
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


_CREDENTIAL_STEMS = (
    "auth",
    "credential",
    "hmac",
    "key",
    "kubeconfig",
    "passphrase",
    "passwd",
    "password",
    "pepper",
    "saml",
    "secret",
    "signature",
    "token",
)
"""Stems that name credential material anywhere in a word.

A word holding one is read as a credential's, as in `dbpassword`,
`clientsecret`, `SAMLResponse`, `apikey` or `authtoken`, unless it is one of
`_HARMLESS_WORDS`.
"""

_CREDENTIAL_ENDINGS = (
    "assertion",
    "bearer",
    "cookie",
    "jwt",
    "ticket",
)
"""Stems that name credential material at the end of a word, as in `sessioncookie`."""

_CREDENTIAL_WORDS = frozenset(
    {
        "csrf",
        "otp",
        "pass",
        "pem",
        "pin",
        "pwd",
        "seed",
        "session",
        "sid",
        "sig",
        "xsrf",
    }
)
"""Short words that name credential material only as a whole word.

Within a longer word they are too common to mean one: `compass`, `spin`
and `inside` hold them.
"""

_HARMLESS_WORDS = frozenset(
    {
        "author",
        "authored",
        "authoring",
        "authorities",
        "authority",
        "authors",
        "authorship",
        "keyboard",
        "keyboards",
        "keyspace",
        "keyspaces",
        "monkey",
        "tokenizer",
        "tokenizers",
    }
)
"""Whole words that hold a stem and never name a credential.

A name made of them and other plain words shows, as `author_name` does.
One that also holds a credential word, such as `author_token`, is still
masked.
"""

_OAUTH_PUBLIC_ENDINGS: Final = (
    ["audience"],
    ["endpoint"],
    ["issuer"],
    ["scope"],
    ["scopes"],
)
"""The one word after `oauth` that makes the name say where a credential comes from.

`oauth_issuer` shows. `oauth` alone, `oauth_data`, `oauth_header` and
`db_oauth_issuer` are masked.
"""

_CREDENTIAL_PHRASES = (
    "accesscode",
    "activationcode",
    "authcode",
    "backupcode",
    "codeverifier",
    "confirmationcode",
    "connectionstring",
    "connstring",
    "devicecode",
    "invitecode",
    "invitelink",
    "logincode",
    "loginlink",
    "magiclink",
    "mfacode",
    "otpcode",
    "pairingcode",
    "recoverycode",
    "resetcode",
    "resetlink",
    "securitycode",
    "serviceaccount",
    "signinlink",
    "smscode",
    "totpcode",
    "usercode",
    "verificationcode",
    "webhook",
)
"""Words that name a credential only together, read with the words run together.

A one-time code, a sign-in link, a webhook URL and a service account key are
the capability itself, and a connection string carries the password:
`device_code`, `magic_link`, `slack_webhook_url` and
`service_account_json` hold one.
"""

_PUBLIC_ENDINGS = frozenset(
    {
        "age",
        "alg",
        "algorithm",
        "audience",
        "claim",
        "claims",
        "count",
        "description",
        "dir",
        "directory",
        "endpoint",
        "enabled",
        "expiry",
        "field",
        "file",
        "format",
        "id",
        "interval",
        "issuer",
        "kind",
        "label",
        "length",
        "lifetime",
        "limit",
        "location",
        "method",
        "mode",
        "name",
        "names",
        "param",
        "parameter",
        "path",
        "policy",
        "prefix",
        "scheme",
        "scope",
        "scopes",
        "secure",
        "server",
        "servers",
        "size",
        "strategy",
        "suffix",
        "template",
        "through",
        "timeout",
        "ttl",
        "type",
        "uri",
        "url",
        "user",
        "username",
        "version",
    }
)
"""Last words that name something about a credential, never the credential.

`token_endpoint`, `cookie_name`, `key_id` and `secrets_dir` say where a
credential is or what kind it is. A name that ends in a credential word,
such as `client_secret`, is still one.
"""

_FLAG_PREFIXES = frozenset(
    {
        "allow",
        "disable",
        "enable",
        "has",
        "is",
        "max",
        "min",
        "num",
        "require",
        "use",
    }
)
"""First words that make a name a count or a switch, such as `max_tokens`."""

_NAME_WORD = re.compile(r"[a-z]+")

_SHORTEST_PLURAL = 3
"""A word this short or shorter ending in `s` is no plural, as in `sms`."""


def _is_credential_word(word: str) -> bool:
    """Return whether one word of a name names credential material."""
    bare = (
        word[:-1]
        if word.endswith("s") and len(word) > _SHORTEST_PLURAL
        else word
    )
    if word in _HARMLESS_WORDS:
        return False
    return (
        word in _CREDENTIAL_WORDS
        or bare in _CREDENTIAL_WORDS
        or any(stem in word for stem in _CREDENTIAL_STEMS)
        or any(bare.endswith(ending) for ending in _CREDENTIAL_ENDINGS)
    )


def is_credential_name(name: str, *, holds_text: bool = True) -> bool:
    """Return whether `name`, of a field, a key or a parameter, names a credential.

    The one rule every surface masks a value by its name with: a config
    field or mapping key in `describe()`, and a parameter of a URL. Words
    run together, plurals, numbers and any case count. A name that holds a
    credential word is one, whatever word comes before or after it.

    Pass `holds_text=False` for a field whose type cannot hold text, such
    as an `int`. Its name is then no credential when its last word says
    what the credential is, such as `token_ttl`, or its first word makes it
    a count or a switch, such as `max_tokens`. A PIN is a number, so `pin`
    stays one.
    """
    text = unicodedata.normalize("NFKC", unquote_plus(name))
    words = _NAME_WORD.findall(_CAMEL_CASE_BOUNDARY.sub("_", text).casefold())
    if not words or "_".join(words) in _BENIGN_QUERY_KEYS:
        return False
    if text.casefold() in _EXACT_CREDENTIAL_QUERY_KEYS:
        return True
    joined = "".join(words)
    phrase = any(phrase in joined for phrase in _CREDENTIAL_PHRASES)
    found = {word for word in words if _is_credential_word(word)}
    if not phrase and (
        not found
        or (words[0] == "oauth" and words[1:] in _OAUTH_PUBLIC_ENDINGS)
    ):
        return False
    if holds_text or len(words) == 1:
        return True
    if words[0] in _FLAG_PREFIXES:
        return False
    return _is_credential_word(words[-1]) or words[-1] not in _PUBLIC_ENDINGS


def is_count_name(name: str, unit: str) -> bool:
    """Return whether `name` counts `unit`, such as `prompt_tokens` for `tokens`.

    Its last word is `unit`, and no word before it names credential
    material, so `secret_tokens` is no count. Words are read as
    `is_credential_name` reads them.
    """
    text = unicodedata.normalize("NFKC", unquote_plus(name))
    words = _NAME_WORD.findall(_CAMEL_CASE_BOUNDARY.sub("_", text).casefold())
    if not words or words[-1] != unit:
        return False
    before = words[:-1]
    joined = "".join(before)
    return not any(_is_credential_word(word) for word in before) and not any(
        phrase in joined for phrase in _CREDENTIAL_PHRASES
    )


def _is_credential_query_key(key: str) -> bool:
    """Return whether the parameter name `key` names credential material.

    A name that holds an encoded `=` holds a value too, which the encoded
    assignment rule masks from its own `=`.
    """
    return _ASSIGNMENT_SEPARATOR.search(key) is None and is_credential_name(key)


def _redact_query_values(query: str | None, mask: str = MASK) -> str | None:
    """Return a query with every value masked and parameter names retained.

    A part with no `=` can be a value of its own, such as a capability
    link's token, so it is masked whole. So is a part with an empty value,
    whose name may be that token, and a part whose name holds anything but
    letters, digits, `_`, `.`, `-` and brackets: an encoded `=`, a `;` or a
    control character can carry a value inside the name.
    """
    if not query:
        return query
    parts = []
    for part in query.split("&"):
        if not part:
            continue
        name, _separator, value = part.partition("=")
        parts.append(
            f"{name}={mask}"
            if value and _PLAIN_QUERY_NAME.fullmatch(name)
            else mask
        )
    return "&".join(parts)


_PLAIN_QUERY_NAME = re.compile(r"[A-Za-z0-9_.\-\[\]]+")
"""A query parameter name shown as written: nothing in it can hide a value."""


_KEY_START = r"(?<![\w.-])(?P<lead>(?:[^\W_A-Za-z]|[.-])*)"
"""Where a name in free text starts: at the start of its word.

A name is read only from the start of a word, so a long word is read once.
Digits, `.`, `-` and letters outside ASCII before it show as written.
"""

_ASSIGNMENT_IN_TEXT = re.compile(
    rf"(?P<start>[?&;]?){_KEY_START}(?P<key>[A-Za-z_][\w.-]*)"
    r"(?P<separator>\s*=\s*)(?=\S)"
)
"""The name of a `name=value` pair in free text, as a libpq keyword DSN or a
query writes it."""

_ASSIGNED_VALUE = re.compile(
    r"'(?:[^'\\]|\\.)*(?:'|$)|\"(?:[^\"\\]|\\.)*(?:\"|$)"
    r"|(?i:(?:bearer|basic|digest|token)[ \t]+)?\S+"
)
"""The value of a `name=value` pair in free text.

A quoted value runs to its closing quote, past escaped quotes, or to the end
of the text when it has none. An unquoted value runs to the next whitespace:
libpq reads `,`, `;` and `&` as part of it.
"""

_COLON_IN_TEXT = re.compile(
    rf"(?P<quote>[\"']?){_KEY_START}(?P<key>[A-Za-z_][\w.-]*)(?P=quote)"
    r"(?P<separator>[ \t]*:[ \t]*)(?=[^\s,}\]])"
)
"""The name of a `name: value` pair in free text, as JSON, YAML or an HTTP
header writes it."""

_COLON_VALUE = re.compile(
    r"\"(?:[^\"\\]|\\.)*(?:\"|$)|'(?:[^'\\]|\\.)*(?:'|$)"
    r"|(?i:(?:bearer|basic|digest|token)[ \t]+)?[^\s,}\]]+"
)
"""The value of a `name: value` pair in free text.

An unquoted value stops at whitespace, `,`, `}` or `]`, after the scheme of
an `Authorization` value such as `Bearer`.
"""

_FLAG_IN_TEXT = re.compile(
    r"(?<![\w-])--(?P<key>[A-Za-z][\w.-]*)(?P<separator>[ \t]+)"
    r"(?P<value>'(?:[^'\\]|\\.)*(?:'|$)|\"(?:[^\"\\]|\\.)*(?:\"|$)|-?[^\s-]\S*)"
)
"""A command-line flag and the value after it, as in `--password ...`.

The key may be dotted, as `--spring.datasource.password`. A value may
start with one `-`. One that starts with `--` is the next flag.
"""

_QUOTED_OR_WORD = r"(?:'(?:[^'\\]|\\.)*(?:'|$)|\"(?:[^\"\\]|\\.)*(?:\"|$)|\S+)"

_GLUED = r"(?=\S)"
_SPACED = r"[ \t]+"
_SPACED_OR_GLUED = r"[ \t]*(?=\S)"

_PASSWORD_ARGUMENTS: Final = {
    "mysql": (("-p", _GLUED),),
    "mysqldump": (("-p", _GLUED),),
    "mysqladmin": (("-p", _GLUED),),
    "mysqlimport": (("-p", _GLUED),),
    "mariadb": (("-p", _GLUED),),
    "mariadb-dump": (("-p", _GLUED),),
    "redis-cli": (("-a", _SPACED_OR_GLUED),),
    "valkey-cli": (("-a", _SPACED_OR_GLUED),),
    "keydb-cli": (("-a", _SPACED_OR_GLUED),),
    "requirepass": (("", _SPACED),),
    "masterauth": (("", _SPACED),),
    "sshpass": (("-p", _SPACED_OR_GLUED),),
    "mongosh": (("-p", _SPACED),),
    "mongo": (("-p", _SPACED),),
    "docker login": (("-p", _SPACED),),
    "podman login": (("-p", _SPACED),),
    "sqlcmd": (("-P", _SPACED),),
    "az login": (("-p", _SPACED),),
    "lftp": (("-u", r"[ \t]+[^\s,]*,"),),
    "smbclient": (("-U", r"[ \t]+[^\s%]*%"),),
    "ldapsearch": (("-w", _SPACED),),
    "ldapadd": (("-w", _SPACED),),
    "ldapmodify": (("-w", _SPACED),),
    "ldapdelete": (("-w", _SPACED),),
    "ldapwhoami": (("-w", _SPACED),),
    "ldappasswd": (("-w", _SPACED),),
    "htpasswd": ((r"-[A-Za-z]*b[A-Za-z]*", r"(?:[ \t]+[^\s;|&]+)*?[ \t]+"),),
}
"""Each command that takes a password after a flag, with the flag and what
separates it from the password.

A flag is read only inside its own command, up to the next `;`, `|`, `&`
or line end: `-p` is a port to `ssh` and a password to `sshpass`. An
empty flag reads the password right after the command where a directive
starts, as a Redis config line writes `requirepass ...`, a flag
`--requirepass ...` and a command `CONFIG SET requirepass ...`. `htpasswd -b` takes it as its last
argument.
"""

_DIRECTIVE_START = (
    r"(?:(?m:^)[ \t]*|(?<![\w-])--|(?<![\w-])(?i:config)[ \t]+(?i:set)[ \t]+)"
)
"""Where a config directive starts: a line, a `--` flag or `CONFIG SET`."""

_COMMAND_END = {"htpasswd": r"(?=[ \t]*(?:$|[\n;|&]))"}
"""Commands whose password must end their arguments."""


def _password_argument(
    command: str, flag: str, separator: str
) -> re.Pattern[str]:
    words = r"[ \t]+".join(re.escape(word) for word in command.split())
    if flag:
        named = rf"(?<![\w-]){words}(?![\w-])"
        # The flag is read up to the next same command, so each is read once.
        head = rf"{named}(?:(?!{named})[^\n;|&])*?[ \t]{flag}"
    else:
        head = rf"{_DIRECTIVE_START}{words}(?![\w-])"
    return re.compile(
        rf"({head}{separator}){_QUOTED_OR_WORD}{_COMMAND_END.get(command, '')}"
    )


_PASSWORD_ARGUMENT_PATTERNS: Final = tuple(
    _password_argument(command, flag, separator)
    for command, flags in _PASSWORD_ARGUMENTS.items()
    for flag, separator in flags
)


_BEARER_IN_TEXT = re.compile(r"(?i)\b(bearer)[ \t]+[A-Za-z0-9._~+/=-]+")
"""A bearer token written on its own, as `Bearer ...`."""

_QUERY_VALUE_END = re.compile(r"[&#;]")
"""Where a value ends in a URL query, after a `?`, `&` or `;`."""


def redact_text(text: str) -> str:
    """Return free text with every credential it can be read to hold masked.

    The value of a `name=value` or `name: value` pair whose name reads as a
    credential is masked, as in `host=db password=...`, `/callback?code=...`,
    `{"api_key": "..."}` or `Authorization: Bearer ...`, and so is a bearer
    token on its own. Each URL in the text is redacted as `redact_url` does,
    from where it starts, so a plain URL in a sentence shows as written. A
    webhook URL with no scheme is read in any word, and so is
    `user:password@host` written with no `//`.
    """
    masked = _redact_pairs(text, _ASSIGNMENT_IN_TEXT, _ASSIGNED_VALUE)
    masked = _redact_pairs(masked, _COLON_IN_TEXT, _COLON_VALUE)
    masked = _BEARER_IN_TEXT.sub(rf"\g<1> {MASK}", masked)
    masked = _FLAG_IN_TEXT.sub(
        lambda flag: (
            f"--{flag['key']}{flag['separator']}{MASK}"
            if is_credential_name(flag["key"])
            else flag.group()
        ),
        masked,
    )
    for pattern in _PASSWORD_ARGUMENT_PATTERNS:
        masked = pattern.sub(rf"\g<1>{MASK}", masked)
    masked = _redact_capability_path(masked)
    masked = _TEXT_WORD.sub(
        lambda word: (
            _redact_capability_path(word.group())
            if "/" in word.group() or "\\" in word.group()
            else word.group()
        ),
        masked,
    )
    starts = [url.start() for url in _URL_IN_TEXT.finditer(masked)]
    if masked.lstrip().startswith("//") and starts[:1] != [0]:
        starts.insert(0, 0)
    if starts:
        return _redact_urls_in(masked, starts)
    if "://" in masked:
        return redact_url(masked, rewritten=True)
    return _redact_userinfo_in(masked)


def _redact_pairs(
    text: str, names: re.Pattern[str], values: re.Pattern[str]
) -> str:
    """Return `text` with the value of each pair whose name is a credential masked.

    `names` finds the name of a pair and `values` reads its value. In a URL
    query, after a `?`, `&` or `;`, the value stops at the next separator,
    so the other parameters still show. A plain value is read on, as its
    own pairs, as `a=1;token=...` and `Note: password: ...` hold one.
    """
    shown: list[str] = []
    at = 0
    while (pair := names.search(text, at)) is not None:
        start = end = pair.end()
        quoted = text[start] in {"'", '"'}
        credential = is_credential_name(pair["key"])
        # A plain value is read only when masked, so each word is read once.
        if credential or quoted:
            value = values.match(text, start)
            end = start if value is None else value.end()
        if credential:
            stop = _QUERY_VALUE_END.search(text, start, end)
            if (
                pair.groupdict().get("start")
                and not quoted
                and stop is not None
            ):
                end = stop.start()
            shown.append(f"{text[at:start]}{MASK}")
        else:
            shown.append(text[at:end])
        at = end
    shown.append(text[at:])
    return "".join(shown)


_TEXT_WORD = re.compile(r"[^\s\"',;=|\[\](){}<>]+")
"""A word of free text that can be a URL with no scheme, as in a list."""

_URL_IN_TEXT = re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z0-9+.-]+://")
"""Where a URL with a scheme starts in free text: at the start of its scheme
word, which may start with a digit."""


def _redact_urls_in(text: str, starts: list[int]) -> str:
    """Return `text` with each URL from `starts` on redacted as `redact_url` does.

    A URL runs to the next one, so one after another URL or inside its
    query is read on its own, and the text before the first shows. A
    password that no `@` ends runs on to the next `@`.
    """
    bounds = [*starts, len(text)]
    ats = [index for index, character in enumerate(text) if character == "@"]
    shown = [_redact_userinfo_in(text[: starts[0]])]
    index = 0
    while index < len(starts):
        end = index + 1
        segment = text[bounds[index] : bounds[end]]
        masked = redact_url(segment, rewritten=True)
        later = bisect_left(ats, bounds[end])
        if masked.endswith(MASK) and "@" not in segment and later < len(ats):
            end = bisect_right(bounds, ats[later])
            segment = text[bounds[index] : bounds[end]]
            masked = redact_url(segment, rewritten=True)
        shown.append(masked)
        index = end
    return "".join(shown)


def _redact_userinfo_in(text: str) -> str:
    """Return `text` with a password written as `user:password@host` masked.

    The password starts at the first `:` between two characters before the
    last `@`, and runs to that `@`, so it can hold spaces and `@`. The
    words before its user show, and so does each address before it, as an
    email with no password does.
    """
    words = list(_AT_WORD.finditer(text))
    if not words:
        return text
    colon = _PASSWORD_COLON.search(text, 0, words[-1].end("user"))
    start = len(text) + 1
    if colon is not None:
        # The user of a password starts at the word its colon is in.
        start = (
            max(text.rfind(space, 0, colon.start()) for space in " \t\r\n") + 1
        )
    shown: list[str] = []
    at = 0
    for word in words:
        if word.end() > start:
            break
        shown.append(text[at : word.start()])
        shown.append(_redact_address(text[word.start() : word.end()]))
        at = word.end()
    if colon is None:
        shown.append(text[at:])
        return "".join(shown)
    shown.append(text[at:start])
    shown.append(_redact_address(text[start : words[-1].end()]))
    shown.append(text[words[-1].end() :])
    return "".join(shown)


def _redact_address(text: str) -> str:
    """Return one `user:password@host` with its password masked."""
    probe = redact_url(f"//{text}", rewritten=True)
    return probe[2:] if probe.startswith("//") else MASK


_AT_WORD = re.compile(r"(?<!\S)(?P<user>\S*)@\S*")
"""A word with an `@` in free text, and what comes before its last `@`."""

_PASSWORD_COLON = re.compile(r"(?<=\S)(?::|%(?:25)*3a)(?=\S)", re.IGNORECASE)
"""A `:` that can start a password: between two characters, not after a word."""


def redact_target(target: str, mask: str = MASK) -> str:
    """Return a request target, a path and its query, safe to log.

    A URL with a password inside the path is redacted as `redact_url`
    reads it, and every query value is masked, as the access log masks it.
    """
    path, separator, query = target.partition("?")
    shown = redact_url(path)
    if not separator:
        return shown
    return f"{shown}?{_redact_query_values(query, mask)}"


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
    return _redact_parameters(
        _redact_capability_path(_redact_path(text, start))
    )


def _redact_capability_path(text: str) -> str:
    """Mask the path of a webhook or bot URL, whose path is the credential.

    The host is read as a parser reads it: in any case, with a port or a
    trailing dot, in fullwidth letters or with encoded dots. The path is
    read decoded, in any case, with no empty or dot segments, and when it
    only matches so, all of it is masked. The URL may have no scheme, or
    use backslashes. Slack, Discord, Microsoft Teams
    and Telegram are read.
    """
    lead = len(text) - len(text.lstrip())
    body = text.strip().replace("\\", "/")
    shift = 0
    if not _URL_SCHEME.match(body) and not body.startswith("//"):
        body, shift = f"//{body}", 2
    try:
        parts = urlsplit(body)
        host = parts.hostname or ""
    except ValueError:
        return text
    host = unicodedata.normalize("NFKC", unquote(host)).casefold().rstrip(".")
    path = parts.path
    readable = unicodedata.normalize("NFKC", path)
    keep = _capability_prefix(
        host, readable if len(readable) == len(path) else path
    )
    if keep is None and _capability_prefix(host, _normal_path(path)):
        keep = 1
    if keep is None or keep >= len(path):
        return text
    at = lead + body.find(parts.netloc) + len(parts.netloc) - shift
    return f"{text[: at + keep]}{MASK}{text[at + len(path) :]}"


def _normal_path(path: str) -> str:
    """Return `path` decoded, in lower case, with no empty or dot segments."""
    decoded = unicodedata.normalize("NFKC", unquote(path)).casefold()
    segments: list[str] = []
    for segment in decoded.split("/"):
        if segment == "..":
            segments = segments[:-1]
        elif segment not in {"", "."}:
            segments.append(segment)
    return "/" + "/".join(segments) + "/"


_URL_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
"""The scheme a URL starts with, as `https:`."""


def _capability_prefix(host: str, path: str) -> int | None:
    """Return how much of `path` shows before its credential, or `None`."""
    for domains, prefix in _CAPABILITY_PATHS:
        if any(host == each or host.endswith(f".{each}") for each in domains):
            found = prefix.match(path)
            if found is not None:
                return found.end()
    return None


_CAPABILITY_PATHS: Final = (
    (("hooks.slack.com",), re.compile(r"/(?:services|triggers|workflows)/")),
    (
        ("discord.com", "discordapp.com"),
        re.compile(r"/api(?:/v\d+)?/webhooks/"),
    ),
    (
        ("webhook.office.com", "outlook.office.com", "outlook.office365.com"),
        re.compile(r"/webhook(?:b2)?/"),
    ),
    (("api.telegram.org",), re.compile(r"/(?:file/)?bot")),
)
"""Domains whose URL path holds the credential, and the path before it.

A subdomain counts, as Teams' `<tenant>.webhook.office.com` and Discord's
`canary.discord.com` do.
"""
