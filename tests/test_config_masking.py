"""The one masking rule `describe()` and `describe_config()` share (#664).

By type, then any URL in the value, and never by name. A contract test swept
over every field of every grelmicro config keeps each credential typed as a
secret, so a new field is checked the day it ships.
"""

from __future__ import annotations

import importlib
import json
import re
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import (
    AmqpDsn,
    AnyHttpUrl,
    AnyUrl,
    AnyWebsocketUrl,
    BaseModel,
    ClickHouseDsn,
    CockroachDsn,
    FtpUrl,
    HttpUrl,
    KafkaDsn,
    MariaDBDsn,
    MongoDsn,
    MySQLDsn,
    NatsDsn,
    PostgresDsn,
    RedisDsn,
    Secret,
    SecretBytes,
    SecretStr,
    SnowflakeDsn,
    ValidationError,
    WebsocketUrl,
)
from pydantic_core import MultiHostUrl, Url

from grelmicro._config_report import instance_report
from grelmicro._describe import _config_of
from grelmicro._redact import CONFIG_CLASSES, MASK, mask_setting
from grelmicro.metrics import MetricsConfig
from grelmicro.types import SecretUrl, TimeZoneName

if TYPE_CHECKING:
    from collections.abc import Callable

_TIMEOUT = 5.0

FIELDS_FILE = Path(__file__).parent / "config_fields.json"
"""Every field each `*Config` class has shipped, keyed by its import path."""

_CREDENTIAL_HINT = re.compile(
    r"password|secret|token|credential|certificate|key|auth|header",
)
"""Words that make a field name look like it holds a credential.

Used only by the contract test below, never at runtime: the report masks
by type, and this list checks that every such field has the right one.
"""

_NOT_A_CREDENTIAL = {
    "authorization_servers": "issuer URLs, public, and redacted if one carries userinfo",
    "basic_auth_username": "a user name, the password beside it is a SecretStr",
    "cache_key": "the name a key set is cached under, or the function that builds a cache key",
    "key_header": "the name of the idempotency header, not its value",
    "key_mode": "how log records are grouped, a choice",
    "key_template": "the template a shield key is rendered from",
    "legacy_headers": "a switch",
    "max_keys": "a count",
    "replay_header": "the name of a response header",
    "require_key": "a switch",
    "token_endpoint": "a URL, redacted if it carries userinfo",
    "token_type": "a JWT type, a choice",
    "vary_by_headers": "header names, not values",
}
"""Fields whose name looks like a credential and which hold none, and why."""


def _config_fields() -> list[tuple[str, str, Any]]:
    """Return each shipped config field with its class path and annotation."""
    rows: list[tuple[str, str, Any]] = []
    for path, names in json.loads(FIELDS_FILE.read_text()).items():
        module, _, name = path.rpartition(".")
        cls = getattr(importlib.import_module(module), name)
        rows.extend(
            (path, field, cls.model_fields[field].annotation)
            for field in names
            if field in cls.model_fields
        )
    return rows


_FIELDS = _config_fields()
_MANY = 100
_MANY_CONFIGS = 20


def test_the_sweep_finds_config_fields() -> None:
    """The sweep reads the shipped fields, so an empty scan cannot pass."""
    assert len(_FIELDS) > _MANY


def _holds_secret_type(annotation: object) -> bool:
    """Return whether a secret type appears anywhere in `annotation`."""
    if isinstance(annotation, type):
        if issubclass(annotation, (Secret, SecretStr, SecretBytes)):
            return True
        if issubclass(annotation, BaseModel):
            return any(
                _holds_secret_type(info.annotation)
                for info in annotation.model_fields.values()
            )
    return any(_holds_secret_type(arg) for arg in typing.get_args(annotation))


@pytest.mark.parametrize(
    ("path", "field", "annotation"),
    [row for row in _FIELDS if _CREDENTIAL_HINT.search(row[1])],
)
def test_a_field_named_like_a_credential_is_typed_as_a_secret(
    path: str, field: str, annotation: object
) -> None:
    """A field named like a credential is a secret type, or listed as none.

    The report masks by type and never by name, so this is the check that
    keeps a credential from shipping as a plain `str`. A new field named
    like one fails here until it is typed as a secret or listed above with
    the reason it holds none.
    """
    if field in _NOT_A_CREDENTIAL:
        assert not _holds_secret_type(annotation), (
            f"{path}.{field} is a secret type, drop it from the allow-list"
        )
        return
    assert _holds_secret_type(annotation), f"{path}.{field}"


def _declared_models(annotation: object) -> set[type]:
    """Return the grelmicro models named anywhere in `annotation`."""
    if isinstance(annotation, typing.TypeAliasType):
        annotation = annotation.__value__
    if isinstance(annotation, type):
        own = annotation.__module__.split(".", 1)[0] == "grelmicro"
        return (
            {annotation} if own and issubclass(annotation, BaseModel) else set()
        )
    return {
        model
        for argument in typing.get_args(annotation)
        for model in _declared_models(argument)
    }


def test_the_config_classes_a_report_opens_are_the_shipped_ones() -> None:
    """A report opens the shipped configs and the models their fields hold."""
    # Arrange
    pending = []
    for path in json.loads(FIELDS_FILE.read_text()):
        module, _, name = path.rpartition(".")
        pending.append(getattr(importlib.import_module(module), name))
    found: set[type] = set()
    while pending:
        cls = pending.pop()
        if cls not in found:
            found.add(cls)
            for info in cls.model_fields.values():
                pending.extend(_declared_models(info.annotation))

    # Act
    expected = {f"{cls.__module__}.{cls.__qualname__}" for cls in found}

    # Assert
    assert set(CONFIG_CLASSES) == expected


def test_the_allow_list_names_only_shipped_fields() -> None:
    """An allow-list entry no field carries any more is removed."""
    shipped = {field for _, field, _ in _FIELDS}
    assert set(_NOT_A_CREDENTIAL) <= shipped


_VISIBLE = [
    pytest.param("authorization_servers", ("https://issuer",), id="auth-word"),
    pytest.param("key_header", "Idempotency-Key", id="key-first"),
    pytest.param("key_template", "charge:{id}", id="key-template"),
    pytest.param("key_mode", "logger", id="key-mode"),
    pytest.param("max_keys", 20, id="plural-keys"),
    pytest.param("cache_key", "jwks", id="benign-key"),
    pytest.param("token_type", "at+jwt", id="token-first"),
    pytest.param("token_endpoint", "https://issuer/token", id="token-url"),
    pytest.param("basic_auth_username", "bob", id="auth-username"),
    pytest.param("require_key", True, id="bool"),
    pytest.param("timeout", 5.0, id="plain"),
    pytest.param("api_token", "abc", id="name-alone-masks-nothing"),
]


@pytest.mark.parametrize(("name", "value"), _VISIBLE)
def test_a_value_that_names_no_credential_is_shown(
    name: str, value: object
) -> None:
    """A name never masks: only the type does."""
    assert mask_setting(value) == (value, False), name


_MASKED = [
    pytest.param(SecretStr("x"), MASK, id="secret-str"),
    pytest.param(SecretBytes(b"x"), MASK, id="secret-bytes"),
    pytest.param({"X-Api": SecretStr("x")}, {"X-Api": MASK}, id="mapping"),
    pytest.param([{"inner": SecretStr("x")}], [{"inner": MASK}], id="nested"),
]


@pytest.mark.parametrize(("value", "shown"), _MASKED)
def test_a_credential_is_masked(value: object, shown: object) -> None:
    """A secret type, anywhere in plain data, reads `***` in its place."""
    assert mask_setting(value) == (shown, True)


def test_a_secret_url_shows_its_safe_form() -> None:
    """A `SecretUrl` keeps its host and hides its credentials."""
    # Act
    shown, sensitive = mask_setting(
        SecretUrl("https://user:hunter2@collector:4318")
    )

    # Assert
    assert sensitive
    assert shown == "https://user:***@collector:4318"


def test_a_url_in_plain_text_is_redacted() -> None:
    """A URL under an ordinary name still has its credentials masked."""
    # Act
    shown, sensitive = mask_setting(
        ("https://user:hunter2@issuer", "https://other")
    )

    # Assert
    assert sensitive
    assert shown == ("https://user:***@issuer", "https://other")


def test_describe_and_describe_config_mask_the_same_fields() -> None:
    """Both reports apply the one rule, so neither shows what the other hides."""
    # Arrange
    config = MetricsConfig(
        exporter="none",
        basic_auth_username="bob",
        basic_auth_password="hunter2",
        headers={"X-Api": "tok-do-not-print"},
        endpoint="https://user:urlpass@collector:4318",
    )
    component = SimpleNamespace(_config=config)

    # Act
    described = _config_of(component)
    reported = instance_report("metrics", "default", config, None)

    # Assert
    assert described["basic_auth_password"] == MASK
    assert described["headers"] == {"X-Api": MASK}
    assert reported["headers"].value == {"X-Api": MASK}
    assert described["basic_auth_username"] == "bob"
    for name in ("basic_auth_password", "basic_auth_username", "endpoint"):
        assert reported[name].value == described[name]
    text = json.dumps(described) + reported.render()
    for secret in ("hunter2", "tok-do-not-print", "urlpass"):
        assert secret not in text


# --- URL types --------------------------------------------------------------

_URL_PASSWORD = "urlpass-do-not-print"

_URL_TYPES = [
    pytest.param(AnyUrl, "https", id="AnyUrl"),
    pytest.param(AnyHttpUrl, "https", id="AnyHttpUrl"),
    pytest.param(HttpUrl, "https", id="HttpUrl"),
    pytest.param(AnyWebsocketUrl, "wss", id="AnyWebsocketUrl"),
    pytest.param(WebsocketUrl, "wss", id="WebsocketUrl"),
    pytest.param(FtpUrl, "ftp", id="FtpUrl"),
    pytest.param(PostgresDsn, "postgresql", id="PostgresDsn"),
    pytest.param(CockroachDsn, "cockroachdb", id="CockroachDsn"),
    pytest.param(AmqpDsn, "amqp", id="AmqpDsn"),
    pytest.param(RedisDsn, "redis", id="RedisDsn"),
    pytest.param(MongoDsn, "mongodb", id="MongoDsn"),
    pytest.param(KafkaDsn, "kafka", id="KafkaDsn"),
    pytest.param(NatsDsn, "nats", id="NatsDsn"),
    pytest.param(MySQLDsn, "mysql", id="MySQLDsn"),
    pytest.param(MariaDBDsn, "mariadb", id="MariaDBDsn"),
    pytest.param(ClickHouseDsn, "clickhouse+native", id="ClickHouseDsn"),
    pytest.param(SnowflakeDsn, "snowflake", id="SnowflakeDsn"),
    pytest.param(Url, "https", id="pydantic_core.Url"),
    pytest.param(MultiHostUrl, "postgresql", id="pydantic_core.MultiHostUrl"),
]


@pytest.mark.parametrize(("url_type", "scheme"), _URL_TYPES)
def test_every_pydantic_url_type_hides_its_password(
    url_type: Callable[[str], object], scheme: str
) -> None:
    """A URL typed by pydantic is redacted like one held as text."""
    # Arrange
    url = url_type(f"{scheme}://user:{_URL_PASSWORD}@host:1234/path")

    # Act
    shown, sensitive = mask_setting(url)

    # Assert
    assert sensitive
    assert _URL_PASSWORD not in str(shown)
    assert "host" in str(shown)


@pytest.mark.parametrize(("url_type", "scheme"), _URL_TYPES)
def test_a_url_type_holding_no_credential_is_kept(
    url_type: Callable[[str], object], scheme: str
) -> None:
    """A URL with nothing to hide comes back as the very object it was."""
    # Arrange
    url = url_type(f"{scheme}://host:1234/path")

    # Act
    shown, sensitive = mask_setting(url)

    # Assert
    assert not sensitive
    assert shown is url


class _UrlConfig(BaseModel, frozen=True):
    """A config that types its endpoint as a pydantic URL."""

    endpoint: HttpUrl = HttpUrl(f"https://user:{_URL_PASSWORD}@collector")


def test_both_reports_hide_the_password_of_a_typed_url() -> None:
    """`describe()` and `describe_config()` hide it alike."""
    # Arrange
    config = _UrlConfig()

    # Act
    described = _config_of(SimpleNamespace(_config=config))
    reported = instance_report("custom", "default", config, None)

    # Assert
    assert _URL_PASSWORD not in json.dumps(described)
    assert _URL_PASSWORD not in reported.render() + repr(reported)


# --- Configs grelmicro does not own -----------------------------------------


class _ThirdPartyConfig(BaseModel, frozen=True):
    """A user's own config, with credentials typed as plain text."""

    api_key: str = "user-api-key-do-not-print"
    password: str = "user-password-do-not-print"
    key_template: str = "user-template-do-not-print"
    timeout: float = 5.0


@pytest.mark.parametrize("field", ["api_key", "password", "key_template"])
def test_a_config_grelmicro_does_not_own_keeps_name_masking(field: str) -> None:
    """A user config is masked by name as well, since no test checks its types."""
    # Arrange
    config = _ThirdPartyConfig()
    secret = getattr(config, field)

    # Act
    described = _config_of(SimpleNamespace(_config=config))
    reported = instance_report("custom", "default", config, None)

    # Assert
    assert described[field] == MASK
    assert reported[field].value == MASK
    assert reported[field].sensitive
    assert secret not in reported.render() + json.dumps(described)


def test_a_config_grelmicro_does_not_own_shows_ordinary_fields() -> None:
    """A field whose name holds no credential word stays visible."""
    # Act
    reported = instance_report("custom", "default", _ThirdPartyConfig(), None)

    # Assert
    assert reported["timeout"].value == _TIMEOUT
    assert not reported["timeout"].sensitive


def test_a_grelmicro_config_is_masked_by_type_only() -> None:
    """Grelmicro's own fields are typed, so a name alone masks nothing."""
    # Arrange
    config = MetricsConfig(
        exporter="none", basic_auth_username="bob", basic_auth_password="pw"
    )

    # Act
    reported = instance_report("metrics", "default", config, None)

    # Assert
    assert reported["basic_auth_username"].value == "bob"


# --- Values that compare oddly or do not serialize ---------------------------


class _ArrayLike:
    """Compares element-wise like a numpy array, so `==` is no bool."""

    def __eq__(self, other: object) -> Any:  # noqa: ANN401
        return _Ambiguous()

    def __ne__(self, other: object) -> Any:  # noqa: ANN401
        return _Ambiguous()

    __hash__ = None  # type: ignore[assignment]


class _Ambiguous:
    """Raises when asked for a truth value, as a numpy array does."""

    def __bool__(self) -> bool:
        msg = "The truth value of an array is ambiguous"
        raise ValueError(msg)


def test_a_value_with_an_odd_equality_is_shown_as_its_type() -> None:
    """An object no rule knows is never compared nor opened: its type shows."""
    # Arrange
    value = _ArrayLike()

    # Act
    shown, sensitive = mask_setting(value)

    # Assert
    assert shown == "<_ArrayLike>"
    assert sensitive


class _OddValues(BaseModel, frozen=True, arbitrary_types_allowed=True):
    """A config holding a value no serializer can write."""

    array: Any = None
    raw: bytes = b"\xff\xfe-not-utf8"
    limit: int = 10


def test_one_field_that_cannot_render_does_not_break_the_report() -> None:
    """A value no rule shows renders as its type, the rest as usual."""
    # Arrange
    config = _OddValues(array=_ArrayLike())

    # Act
    text = instance_report("custom", "default", config, None).render()

    # Assert
    assert "<bytes>" in text
    assert "limit" in text
    assert "_ArrayLike" in text


_FOREIGN_CREDENTIALS = [
    "api_keys",
    "refresh_tokens",
    "apikey",
    "authorization",
    "privatekey",
    "passwords",
    "secrets",
    "tokens",
    "keys",
    "credentials",
    "certificates",
    "auth_header",
    "db_password",
]


@pytest.mark.parametrize("name", _FOREIGN_CREDENTIALS)
def test_a_foreign_config_masks_at_least_what_0_45_masked(name: str) -> None:
    """A config grelmicro does not own is never masked less than in 0.45.

    0.45 matched the hint words anywhere in the name, so plural and joined
    forms such as `api_keys` and `apikey` stay masked.
    """
    assert mask_setting("value", name=name, own=False) == (MASK, True)


def _default_configs() -> list[tuple[str, BaseModel]]:
    """Return each config class of `CONFIG_CLASSES` built with its defaults.

    A class that needs an argument has no defaults to sweep and is left out.
    """
    built: list[tuple[str, BaseModel]] = []
    for path in CONFIG_CLASSES:
        module, _, name = path.rpartition(".")
        cls = getattr(importlib.import_module(module), name)
        try:
            built.append((path, cls()))
        except ValidationError:
            continue
    return built


_DEFAULT_CONFIGS = _default_configs()


def test_no_default_that_is_not_secret_shows_as_its_type() -> None:
    """Every default of every config reads as its value, unless it is a secret."""
    # Act
    hidden = [
        (path, field, shown)
        for path, config in _DEFAULT_CONFIGS
        for field in type(config).model_fields
        if not _holds_secret_type(type(config).model_fields[field].annotation)
        for shown, masked in [mask_setting(getattr(config, field), name=field)]
        if masked
    ]

    # Assert
    assert len(_DEFAULT_CONFIGS) > _MANY_CONFIGS
    assert hidden == []


def test_a_time_zone_name_is_shown_as_it_is() -> None:
    """A `TimeZoneName` is validated text, so a report shows the name."""
    # Arrange
    name = TimeZoneName("Europe/Zurich")

    # Act
    shown = mask_setting(name, name="timezone")

    # Assert
    assert shown == (name, False)


def test_a_url_inside_a_set_is_redacted() -> None:
    """A set or a frozenset of URLs has each password masked too."""
    # Act
    shown, sensitive = mask_setting(
        frozenset({f"https://user:{_URL_PASSWORD}@issuer"})
    )
    plain_set, _ = mask_setting({f"https://user:{_URL_PASSWORD}@issuer"})

    # Assert
    assert sensitive
    assert _URL_PASSWORD not in repr(shown) + repr(plain_set)
