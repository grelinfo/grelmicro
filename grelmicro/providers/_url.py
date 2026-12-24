"""URL validation shared by the providers that take a URL."""

from __future__ import annotations

import re
from functools import lru_cache
from types import NoneType
from typing import TYPE_CHECKING, Any, NamedTuple, get_args
from urllib.parse import quote

from pydantic import ConfigDict, Secret, ValidationError, create_model

from grelmicro._redact import redact_url
from grelmicro.errors import SettingsValidationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel
    from pydantic_core import MultiHostUrl, Url
    from pydantic_settings import BaseSettings

    from grelmicro.types import SecretUrl


@lru_cache
def _url_model(settings_cls: type[BaseSettings]) -> type[BaseModel]:
    """Build a one-field model that validates a URL as `settings_cls` does.

    The field type is read from the `url` field of the environment
    settings, so every provider has exactly one URL type. The field is
    optional there and required here, since a URL reaches this model only
    once a caller has passed one.
    """
    annotation = settings_cls.model_fields["url"].annotation
    arguments = get_args(annotation)
    url_type: Any = (
        next(argument for argument in arguments if argument is not NoneType)
        if NoneType in arguments
        else annotation
    )
    name = settings_cls.__name__.removeprefix("_").removesuffix("EnvSettings")
    return create_model(
        f"{name}Url",
        __config__=ConfigDict(hide_input_in_errors=True),
        url=(url_type, ...),
    )


def validate_url(
    url: str | Secret[Any], *, settings_cls: type[BaseSettings]
) -> SecretUrl[Any]:
    """Validate a URL against the type the environment path uses.

    Returns the URL as pydantic writes it back, with the scheme lowercased
    and everything else as it was given. It shows the URL as it was given,
    redacted.

    Raises:
        ValidationError: If the URL is malformed, or carries a scheme the
            provider does not understand.
    """
    validated = _url_model(settings_cls).model_validate({"url": url})
    # The model is built at runtime, so a static checker sees `BaseModel` and
    # rejects `validated.url`. `model_dump()` hands back the same `SecretUrl`,
    # since a python-mode dump keeps the wrapper.
    return validated.model_dump()["url"]


_AUTHORITY = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/?#]*)")
_PASSWORD_ESCAPE = re.compile(r"(%[0-9A-Fa-f]{2})")
_STRIPPED = re.compile(r"[\t\r\n]")
_LEADING = "".join(map(chr, range(0x21)))
"""The control characters and the space a URL parser drops at the start."""


class ResolvedUrl(NamedTuple):
    """The URL a provider connects to, and the text it shows for it."""

    url: str
    shown: str


def resolve_url(
    url: object, *, settings_cls: type[BaseSettings]
) -> ResolvedUrl:
    """Validate a URL given as text, a URL object or a `SecretUrl`.

    Raises:
        ValidationError: If the URL is malformed, or carries a scheme the
            provider does not understand.
    """
    if isinstance(url, str | Secret):
        return resolved(validate_url(url, settings_cls=settings_cls))
    text = str(url)
    validated = validate_url(text, settings_cls=settings_cls)
    return ResolvedUrl(
        validated.get_secret_value().unicode_string(),
        redact_url(text, rewritten=True),
    )


def resolved(url: SecretUrl[Any]) -> ResolvedUrl:
    """Return the validated `url` and the text it shows."""
    return ResolvedUrl(url.get_secret_value().unicode_string(), str(url))


def composed(build: Callable[[], Url | MultiHostUrl]) -> ResolvedUrl:
    """Return the URL `build` puts together from separate settings.

    Raises:
        SettingsValidationError: If they make no valid URL. The error
            carries neither the URL nor a setting.
    """
    refused: SettingsValidationError
    try:
        url = build().unicode_string()
    except ValidationError as error:
        refused = SettingsValidationError(error)
    else:
        return ResolvedUrl(url, redact_url(url))
    # Raised out of the handler, so the refused URL is not its context.
    raise refused


def escape_commas(url: object) -> object:
    """Percent-encode each comma in the userinfo of `url`, up to the last `@`.

    A comma there is part of the username or the password. Read as the end
    of a host, it splits the password, or drops the `:` before it.
    """
    if not isinstance(url, str):
        return url
    text = _parsed_text(url)
    match = _AUTHORITY.match(text)
    if match is None or "@" not in match.group(2):
        return url
    scheme, authority = match.groups()
    userinfo, _, hosts = authority.rpartition("@")
    escaped = userinfo.replace(",", "%2C")
    return f"{scheme}{escaped}@{hosts}{text[match.end() :]}"


def _parsed_text(url: str) -> str:
    """Return `url` without the characters every URL parser drops."""
    return _STRIPPED.sub("", url).lstrip(_LEADING)


def escape_postgres_commas(url: object) -> object:
    """Percent-encode as `escape_commas` does, for a URL with one `@`.

    With a second one, a comma can also separate two hosts that each have
    a username.
    """
    if not isinstance(url, str):
        return url
    match = _AUTHORITY.match(_parsed_text(url))
    if match is None or match.group(2).count("@") != 1:
        return url
    return escape_commas(url)


def quote_literal(value: str) -> str:
    """Percent-encode every reserved character of `value`, a `%` too.

    Raises:
        SettingsValidationError: If UTF-8 cannot encode it. The error never
            carries it.
    """
    try:
        return quote(value, safe="")
    except UnicodeEncodeError:
        msg = "a username or a password must be text that UTF-8 can encode"
    # Raised out of the handler, so the value is not in its context.
    raise SettingsValidationError(msg)


def quote_credential(value: str | None) -> str | None:
    """Percent-encode a username or password set on its own, for a URL.

    A valid escape in it, such as `%40`, is kept and decoded when the URL
    is read. A tab, a carriage return and a line feed are dropped, such as
    the one at the end of a file.
    """
    if value is None:
        return None
    parts = _PASSWORD_ESCAPE.split(_STRIPPED.sub("", value))
    # `split` puts each escape at an odd index.
    return "".join(
        part if index % 2 else quote_literal(part)
        for index, part in enumerate(parts)
    )
