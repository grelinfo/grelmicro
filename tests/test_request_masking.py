"""Tests that no request record and no settings error shows a credential.

The request span and the uvicorn lines mask every query value and any
credential URL in the path. The settings error removes a rejected value in
any case or spacing, and the credential parts of it.
"""

from __future__ import annotations

import logging
import traceback
from typing import Any
from urllib.parse import quote, urlsplit

import pytest
from pydantic import (
    BaseModel,
    SecretStr,
    ValidationError,
    field_validator,
)

from grelmicro.errors import _WITHHELD, SettingsValidationError, settings_error
from grelmicro.integrations._request_telemetry import _span_attributes
from grelmicro.log.uvicorn import (
    UvicornAccessFormatter,
    UvicornFormatter,
    _with_masked_path,
)

_SECRET = "hunter2SECRET"
"""A credential value that must never reach any surface."""


# --- Request span, access line, WebSocket lines ---------------------------


def _span(path: str, query: str) -> str:
    scope = {
        "type": "http",
        "path": path,
        "query_string": query.encode("latin-1"),
        "headers": [],
        "server": ("probe", 80),
    }
    attributes = _span_attributes(
        scope,
        {"http.request.method": "GET", "url.scheme": "http"},
        original_method="GET",
    )
    return repr({k: v for k, v in attributes.items() if k.startswith("url.")})


def _uvicorn_lines(target: str) -> str:
    access = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", target, "1.1", 200),
        None,
    )
    websocket = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "",
        0,
        '%s - "WebSocket %s" [accepted]',
        ("1.2.3.4:5", target),
        None,
    )
    return "\n".join(
        (
            UvicornAccessFormatter({"format": "json"}, env_load=False).format(
                access
            ),
            UvicornFormatter({"format": "json"}, env_load=False).format(
                websocket
            ),
        )
    )


_QUERY_NAMES = (
    "access_token",
    "accesstoken",
    "apitoken",
    "authtoken",
    "clientsecret",
    "secretkey",
    "dbpassword",
    "tokens",
    "token2",
    "passwords",
    "jwt",
    "client_assertion",
    "SAMLResponse",
    "ticket",
    "pass",
    "passphrase",
    "sid",
    "page",
    "q",
)
"""Credential names a list could miss, and plain ones: every value is masked."""

_QUERIES = (
    *(f"{name}={_SECRET}" for name in _QUERY_NAMES),
    f"EIO=4&transport=websocket&sid={_SECRET}",
    _SECRET,
    f"a=1&{_SECRET}",
    f"next=https://u:{_SECRET}@h/",
    f"a=1&&token={_SECRET}",
)


@pytest.mark.parametrize("query", _QUERIES)
def test_no_request_record_shows_a_query_value(query: str) -> None:
    """The span, the access line and the WebSocket lines mask every value."""
    shown = f"{_span('/api', query)}\n{_uvicorn_lines(f'/api?{query}')}"

    assert _SECRET not in shown


@pytest.mark.parametrize(
    "path",
    [
        f"/proxy/https://app:{_SECRET}@db.example/x",
        f"/proxy//app:{_SECRET}@cache/0",
    ],
)
def test_no_request_record_shows_a_credential_url_in_the_path(
    path: str,
) -> None:
    """A credential URL inside the path is redacted on every surface."""
    shown = f"{_span(path, '')}\n{_uvicorn_lines(quote(path))}"

    assert _SECRET not in shown


def test_a_websocket_line_with_nothing_to_mask_is_left_as_it_came() -> None:
    """A handshake line with no query and no credential is the record uvicorn wrote."""
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        "",
        0,
        '%s - "WebSocket %s" [accepted]',
        ("1.2.3.4:5", "/ws"),
        None,
    )

    assert _with_masked_path(record) is record


# --- Settings errors ------------------------------------------------------


def _error_text(validator: Any, value: str) -> str:  # noqa: ANN401
    """Return the full text a settings error built from `validator` shows."""
    model = type(
        "Settings",
        (BaseModel,),
        {
            "__annotations__": {"url": str},
            "check": field_validator("url")(validator),
        },
    )
    with pytest.raises(ValidationError) as caught:
        model(url=value)
    error = SettingsValidationError(caught.value)
    return "".join(traceback.format_exception(error))


def _names_the_password(cls: Any, value: str) -> str:  # noqa: ANN401, ARG001
    msg = f"password {urlsplit(value).password} is too short"
    raise ValueError(msg)


def _normalizes(cls: Any, value: str) -> str:  # noqa: ANN401, ARG001
    msg = f"unreachable: {value.strip().lower()}"
    raise ValueError(msg)


def _respaces(cls: Any, value: str) -> str:  # noqa: ANN401, ARG001
    msg = f"bad value {' '.join(value.split())}"
    raise ValueError(msg)


@pytest.mark.parametrize(
    ("validator", "value"),
    [
        (_names_the_password, f"redis://app:{_SECRET}@cache:6379"),
        (_normalizes, f"  REDIS://app:{_SECRET.upper()}@Cache  "),
        (_respaces, f"token   {_SECRET}   end"),
        (_normalizes, f"https://[{_SECRET}"),
    ],
    ids=["password-part", "lowercased-and-stripped", "respaced", "unparsable"],
)
def test_a_settings_error_shows_no_part_or_variant_of_the_value(
    validator: Any,  # noqa: ANN401
    value: str,
) -> None:
    """The password part, a case variant and a spacing variant are removed."""
    text = _error_text(validator, value).casefold()

    assert _SECRET.casefold() not in text


# --- A field that holds a credential withholds the validator's message -----


def _rejects(echo: Any) -> Any:  # noqa: ANN401
    def check(cls: Any, value: str) -> str:  # noqa: ANN401, ARG001
        raise ValueError(echo(value))

    return check


_ECHOES = {
    "repr": lambda value: f"bad value {value!r}",
    "percent-encoded": lambda value: f"cannot reach {quote(value, safe='')}",
    "sliced": lambda value: f"bad {value[1:]}",
    "edited": lambda value: f"bad host in {value.replace('redis', 'rediss')}",
    "prefix": lambda value: f"cannot reach {value[:24]}",
}


def _error_of(field: str, annotation: Any, value: str, echo: Any) -> str:  # noqa: ANN401
    model = type(
        "Settings",
        (BaseModel,),
        {
            "__annotations__": {field: annotation},
            "check": field_validator(field, mode="before")(_rejects(echo)),
        },
    )
    with pytest.raises(ValidationError) as caught:
        model(**{field: value})
    error = settings_error(caught.value, model)
    return "".join(traceback.format_exception(error))


@pytest.mark.parametrize("echo", _ECHOES.values(), ids=_ECHOES.keys())
@pytest.mark.parametrize(
    ("field", "annotation", "value"),
    [
        ("password", str, f"pa\\ss{_SECRET}"),
        (
            "private_key",
            str,
            f"-----BEGIN KEY-----\n{_SECRET}\n-----END KEY-----",
        ),
        ("v", SecretStr, f"x{_SECRET}"),
        ("url", str, f"redis://app:{_SECRET}longer@cache"),
        ("conninfo", str, f"host=db password={_SECRET}"),
        ("v", str, f"-----BEGIN KEY-----\n{_SECRET}\n-----END KEY-----"),
    ],
    ids=[
        "by-name",
        "pem-by-name",
        "by-type",
        "url-value",
        "pair-value",
        "pem-value",
    ],
)
def test_a_credential_field_withholds_the_validator_message(
    field: str,
    annotation: Any,  # noqa: ANN401
    value: str,
    echo: Any,  # noqa: ANN401
) -> None:
    """The field and a fixed reason show, never the validator's text."""
    text = _error_of(field, annotation, value, echo)

    assert _SECRET.casefold() not in text.casefold()
    assert f"- {field}: {_WITHHELD}" in text


def test_a_plain_field_keeps_the_validator_message() -> None:
    """A field holding no credential still says what the validator said."""
    text = _error_of(
        "region",
        str,
        "mars",
        lambda value: f"{value} is unknown, pick eu or us",
    )

    assert "[redacted] is unknown, pick eu or us" in text


def test_the_error_type_alone_withholds_a_credential_named_field() -> None:
    """Without the model, a credential name still withholds the message."""
    model = type(
        "Settings",
        (BaseModel,),
        {
            "__annotations__": {"token": str},
            "check": field_validator("token")(_rejects(lambda v: f"bad {v!r}")),
        },
    )
    with pytest.raises(ValidationError) as caught:
        model(token=f"x{_SECRET}")

    assert _SECRET not in str(SettingsValidationError(caught.value))
