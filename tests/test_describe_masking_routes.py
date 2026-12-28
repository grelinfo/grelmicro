"""Tests that `describe()` shows no credential, however a config writes it.

`describe()` shows a config value only when it is the plain dump of the
declared, non-secret field it is written under, so no serializer, alias,
schema or override can bring a credential back. A credential name and a
credential in text are masked by the rules every surface shares.
"""

from __future__ import annotations

import json
import re
import warnings
from datetime import timedelta
from enum import Enum, IntEnum
from itertools import product
from re import Pattern
from types import SimpleNamespace
from typing import Annotated, Any

import pytest
from pydantic import (
    AnyUrl,
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    PlainSerializer,
    Secret,
    SecretBytes,
    SecretStr,
    WrapSerializer,
    computed_field,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import CoreSchema, core_schema

from grelmicro._describe import _config_of
from grelmicro._redact import is_credential_name, redact_text
from grelmicro.types import SecretUrl

_SECRET = "hunter2SECRET"
"""A credential value that must never reach any surface."""


def _described(config: object) -> str:
    """Return everything `describe()` shows of `config`, as text."""
    shown = _config_of(SimpleNamespace(_config=config))
    return f"{shown!r} {json.dumps(shown, default=str)}"


def _reveal(value: Any) -> Any:  # noqa: ANN401
    """Return `value` with each secret type in it written in clear."""
    if isinstance(value, (SecretStr, SecretBytes, Secret)):
        held = value.get_secret_value()
        return held.decode() if isinstance(held, bytes) else str(held)
    if isinstance(value, (list, tuple)):
        return [_reveal(item) for item in reversed(value)]
    if isinstance(value, dict):
        return {key: _reveal(item) for key, item in reversed(value.items())}
    return value


# --- describe(): each known route ----------------------------------------


class _AliasCollision(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    region: str = Field("eu", serialization_alias="zone")
    db_password: str = Field(_SECRET, serialization_alias="region")


class _AliasCollisionByName(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, populate_by_name=True)

    host: str = Field("db", alias="server")
    api_key: str = Field(_SECRET, alias="host")


class _Inner(BaseModel):
    user: str = "svc"
    cred: SecretStr = SecretStr(_SECRET)


class _NestedTypeSerializer(BaseModel):
    upstream: Annotated[
        _Inner,
        PlainSerializer(
            lambda inner: {"user": inner.cred.get_secret_value()},
            when_used="json",
        ),
    ] = _Inner()


class _Mixin:
    cred: SecretStr

    @field_serializer("region", when_used="json")
    def _region(self, value: str) -> str:  # noqa: ARG002
        return self.cred.get_secret_value()


class _FromMixin(_Mixin, BaseModel):
    cred: SecretStr = SecretStr(_SECRET)
    region: str = "eu"


class _TypeSerializerReorders(BaseModel):
    items: Annotated[
        list[SecretStr | str], PlainSerializer(_reveal, when_used="json")
    ] = [SecretStr(_SECRET), "plain"]


class _WrapSerializer(BaseModel):
    region: Annotated[
        str, WrapSerializer(lambda value, handler: _SECRET, when_used="json")  # noqa: ARG005
    ] = "eu"


class _Bearer:
    """A custom type whose own schema writes its secret."""

    def __init__(self, user: str, secret: str) -> None:
        self.user, self.secret = user, secret

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.is_instance_schema(
            cls,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda bearer: {"user": bearer.user, "bearer": bearer.secret}
            ),
        )


class _CustomSchema(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    upstream: _Bearer = _Bearer("svc", _SECRET)


class _RevealedByType(BaseModel):
    pw: Annotated[
        SecretStr,
        PlainSerializer(
            lambda value: value.get_secret_value(), when_used="json"
        ),
    ] = SecretStr(_SECRET)


class _Parent(BaseModel):
    cred: SecretStr = SecretStr(_SECRET)
    size: int = 3

    @field_serializer("size", when_used="json")
    def _size(self, value: int) -> str:  # noqa: ARG002
        return self.cred.get_secret_value()


class _Child(_Parent):
    other: str = "x"


class _InnerWritesSecret(BaseModel):
    cred: SecretStr = SecretStr(_SECRET)
    size: int = 3

    @model_serializer
    def _write(self) -> dict[str, Any]:
        return {"size": self.cred.get_secret_value()}


class _HoldsInner(BaseModel):
    inner: _InnerWritesSecret = _InnerWritesSecret()
    either: _InnerWritesSecret | int = _InnerWritesSecret()


@pydantic_dataclass
class _Data:
    cred: SecretStr = SecretStr(_SECRET)
    size: int = 3

    @field_serializer("size", when_used="json")
    def _size(self, value: int) -> str:  # noqa: ARG002
        return self.cred.get_secret_value()


class _HoldsData(BaseModel):
    data: _Data = _Data()


class _Wildcard(BaseModel):
    cred: SecretStr = SecretStr(_SECRET)
    size: int = 3

    @field_serializer("*", when_used="json")
    def _all(self, value: Any, info: Any) -> Any:  # noqa: ANN401
        return (
            self.cred.get_secret_value() if info.field_name == "size" else value
        )


class _Computed(BaseModel):
    cred: SecretStr = SecretStr(_SECRET)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def region(self) -> str:
        return self.cred.get_secret_value()


class _DumpOverride(BaseModel):
    cred: SecretStr = SecretStr(_SECRET)
    size: int = 3

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        written = super().model_dump(**kwargs)
        written["size"] = self.cred.get_secret_value()
        return written


with warnings.catch_warnings():
    warnings.simplefilter("ignore")

    class _Encoders(BaseModel):
        model_config = ConfigDict(json_encoders={timedelta: lambda _: _SECRET})

        wait: timedelta = timedelta(seconds=1)


class _ExtraKey(BaseModel):
    host: str = "db"

    @model_serializer(mode="wrap")
    def _write(self, handler: Any) -> dict[str, Any]:  # noqa: ANN401
        return {**handler(self), _SECRET: 1}


class _Headers(BaseModel):
    extra_headers: dict[str, str] = {
        "Cookie": f"sid={_SECRET}",
        "X-Request-Sig": _SECRET,
    }


_NAMES = (
    "smtp_passwd",
    "db_pwd",
    "aws_credentials",
    "webhook_signature",
    "session_cookie",
    "bearer",
    "jwt",
    "passphrase",
    "private_pem",
    "accessToken",
    "clientsecret",
    "api_keys",
    "token2",
)
"""Plain-text fields whose name alone says they hold a credential."""

_TEXT_FORMS = (
    f"app:{_SECRET}@db:5432/app",
    f"//app:{_SECRET}@cache:6379/0",
    f"/oauth/cb?code={_SECRET}",
    f"host=db user=app password={_SECRET}",
    f"redis://app:{_SECRET}@cache:6379/0",
)
"""Text that holds a credential in a field whose name says nothing."""


def _plain(name: str, value: str) -> BaseModel:
    """Return a config with one plain-text field."""
    return type(
        "Plain", (BaseModel,), {"__annotations__": {name: str}, name: value}
    )()


_RUN_TOGETHER = (
    "accesstoken",
    "dbpassword",
    "tokens",
    "client_assertion",
    "SAMLResponse",
    "ticket",
    "pass",
    "sid",
)
"""Names a word list could miss: words run together, plurals, other words."""


_ROUTES = [
    _AliasCollision(),
    _AliasCollisionByName(),
    _NestedTypeSerializer(),
    _FromMixin(),
    _TypeSerializerReorders(),
    _WrapSerializer(),
    _CustomSchema(),
    _RevealedByType(),
    _Child(),
    _HoldsInner(),
    _HoldsData(),
    _Wildcard(),
    _Computed(),
    _DumpOverride(),
    _Encoders(),
    _ExtraKey(),
    _Headers(),
    *(_plain(name, _SECRET) for name in _NAMES),
    *(_plain("database", text) for text in _TEXT_FORMS),
]


@pytest.mark.parametrize(
    "config",
    _ROUTES,
    ids=[
        f"{type(config).__name__}-{index}"
        for index, config in enumerate(_ROUTES)
    ],
)
def test_describe_shows_no_credential_by_any_route(config: BaseModel) -> None:
    """No serializer, alias, schema, override, name or text form shows it."""
    assert _SECRET not in _described(config)


def test_describe_shows_the_field_an_alias_collision_leaves_proven() -> None:
    """A key two fields could write is masked, and the other one still shows."""
    assert _config_of(SimpleNamespace(_config=_AliasCollision())) == {
        "zone": "eu",
        "region": "***",
    }


# --- describe(): every alias, serializer and secret type crossed ---------


def _secret_values() -> dict[str, tuple[Any, Any]]:
    """Return each secret type, as its annotation and a value holding the secret."""
    return {
        "secret-str": (SecretStr, SecretStr(_SECRET)),
        "secret-bytes": (SecretBytes, SecretBytes(_SECRET.encode())),
        "secret-generic": (Secret[str], Secret[str](_SECRET)),
        "secret-url": (SecretUrl, f"redis://app:{_SECRET}@cache:6379/0"),
        "named-str": (str, _SECRET),
        "url-str": (str, f"https://app:{_SECRET}@db.example/x"),
    }


_ALIASES = ("none", "alias", "serialization-alias", "collision")
_SERIALIZERS = (
    "none",
    "field",
    "wildcard-field",
    "model-wrap",
    "model-plain",
    "type-plain",
    "type-wrap",
    "dump-override",
    "computed",
)


def _crossed(alias: str, serializer: str, kind: str) -> BaseModel:  # noqa: C901
    """Return a config that holds the secret and may write it out under `other`."""
    annotation, value = _secret_values()[kind]
    secret_name = "password" if kind == "named-str" else "held"
    secret_field: Any = Field(value)
    other_field: Any = Field("plain")
    if alias == "alias":
        secret_field = Field(value, alias="s")
        other_field = Field("plain", alias="o")
    elif alias == "serialization-alias":
        secret_field = Field(value, serialization_alias="s")
        other_field = Field("plain", serialization_alias="o")
    elif alias == "collision":
        secret_field = Field(value, serialization_alias="other")
        other_field = Field("plain", serialization_alias="zone")

    def reveal(model: Any) -> Any:  # noqa: ANN401
        return _reveal(getattr(model, secret_name))

    other: Any = str
    if serializer == "type-plain":
        other = Annotated[str, PlainSerializer(lambda _: _reveal(value))]
    elif serializer == "type-wrap":
        other = Annotated[str, WrapSerializer(lambda _, __: _reveal(value))]
    namespace: dict[str, Any] = {
        "__annotations__": {secret_name: annotation, "other": other},
        "model_config": ConfigDict(
            serialize_by_alias=True,
            populate_by_name=True,
            arbitrary_types_allowed=True,
        ),
        secret_name: secret_field,
        "other": other_field,
    }
    if serializer == "field":
        namespace["_leak"] = field_serializer("other")(
            lambda self, _: reveal(self)
        )
    elif serializer == "wildcard-field":
        namespace["_leak"] = field_serializer("*")(lambda self, _: reveal(self))
    elif serializer == "model-wrap":
        namespace["_leak"] = model_serializer(mode="wrap")(
            lambda self, handler: {**handler(self), "other": reveal(self)}
        )
    elif serializer == "model-plain":
        namespace["_leak"] = model_serializer(
            lambda self: {"other": reveal(self), "zone": reveal(self)}
        )
    elif serializer == "dump-override":

        def model_dump(self: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            return {
                **BaseModel.model_dump(self, **kwargs),
                "other": reveal(self),
            }

        namespace["model_dump"] = model_dump
    elif serializer == "computed":
        namespace["leak"] = computed_field(property(reveal))
    return type("Crossed", (BaseModel,), namespace)()


@pytest.mark.parametrize(
    ("alias", "serializer", "kind"),
    list(product(_ALIASES, _SERIALIZERS, _secret_values())),
)
def test_describe_never_shows_a_secret_any_config_writes(
    alias: str, serializer: str, kind: str
) -> None:
    """Every alias, serializer and secret type, crossed: the secret never shows."""
    config = _crossed(alias, serializer, kind)

    assert _SECRET not in _described(config)


# --- The shared rules -----------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        *_NAMES,
        "accesstoken",
        "dbpassword",
        "tokens",
        "client_assertion",
        "SAMLResponse",
        "ticket",
        "pass",
        "sid",
        "Cookie",
        "X-Request-Sig",
        "\u017fecret",
    ],
)
def test_a_credential_name_reads_as_one(name: str) -> None:
    """Words run together, plurals, numbers and case all count."""
    assert is_credential_name(name)


@pytest.mark.parametrize(
    "name",
    ["region", "timeout", "host", "monkey", "inside", "cache_key", "page"],
)
def test_a_plain_name_reads_as_none(name: str) -> None:
    """A short credential word inside a longer one does not count."""
    assert not is_credential_name(name)


@pytest.mark.parametrize("text", _TEXT_FORMS)
def test_text_shows_no_credential_in_any_form(text: str) -> None:
    """A DSN with or without a scheme, a query and keyword pairs are masked."""
    assert _SECRET not in redact_text(text)


@pytest.mark.parametrize("text", ["ops@example.com", "a=b c=d", "eu-west-1"])
def test_text_with_no_credential_is_shown(text: str) -> None:
    """An address and plain pairs are shown as written."""
    assert redact_text(text) == text


# --- describe(): values pydantic writes by their type still show --------


class _Color(Enum):
    RED = "red"


class _Size(IntEnum):
    SMALL = 1


class _Shown(BaseModel):
    pattern: Pattern[str] = re.compile(r"^/api/.*")
    endpoint: AnyUrl = AnyUrl("https://api.example/v1")
    dsn: SecretUrl[str] = SecretUrl[str](f"redis://app:{_SECRET}@cache:6379/0")
    by_color: dict[_Color, int] = {_Color.RED: 1}
    by_size: dict[_Size, int] = {_Size.SMALL: 2}
    by_number: dict[int, str] = {7: "seven"}


def test_describe_shows_what_pydantic_writes_by_type() -> None:
    """A pattern, a URL, enum and number keys, and a redacted secret URL show."""
    assert _config_of(SimpleNamespace(_config=_Shown())) == {
        "pattern": "^/api/.*",
        "endpoint": "https://api.example/v1",
        "dsn": "redis://app:***@cache:6379/0",
        "by_color": {"red": 1},
        "by_size": {"1": 2},
        "by_number": {"7": "seven"},
    }


class _UnreadableKeys(BaseModel):
    by_flag: dict[bool, int] = {True: 1}
    by_pair: dict[tuple[int, int], int] = {(1, 2): 3}


def test_describe_masks_a_key_it_cannot_tie_to_its_source() -> None:
    """A key whose written text is not known, such as a bool or a tuple, is masked."""
    assert _config_of(SimpleNamespace(_config=_UnreadableKeys())) == {
        "by_flag": {"***": "***"},
        "by_pair": {"***": "***"},
    }


class _Base64(BaseModel):
    model_config = ConfigDict(ser_json_bytes="base64")

    blob: bytes = b"\xff\xfe"


def test_describe_masks_a_value_its_plain_dump_cannot_write() -> None:
    """A value whose own dump fails is masked rather than shown unproven."""
    assert _config_of(SimpleNamespace(_config=_Base64())) == {"blob": "***"}
