"""Tests that a config holding a secret never carries it in a validation error.

`hide_input_in_errors` hides the input from `str()` only. `errors()` and
`json()` still carry it, so every config that holds a secret is checked here
through every way it is built.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Final, Literal

import pytest
from pydantic import BaseModel, ValidationError, create_model

from grelmicro._config import _build_settings_cls, resolve_config_from_mapping
from grelmicro._hidden_input import HIDDEN_INPUT
from grelmicro.errors import SettingsValidationError
from grelmicro.metrics.config import MetricsConfig
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import RedisConfig, RedisProvider
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from grelmicro.security.oauth import OAuthClientConfig
from grelmicro.trace.config import TraceConfig

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = [pytest.mark.timeout(5)]

SECRET: Final = "live-secret-do-not-log"
"""A credential that must never appear in any rendering of an error."""

DSN: Final = f"redis://app:{SECRET}@cache:6379/0"
"""A URL carrying the secret, passed where a mapping is expected."""

TELEMETRY: Final = (MetricsConfig, TraceConfig)
PROVIDERS: Final = (PostgresConfig, RedisConfig, ValkeyConfig)
ALL: Final = (*TELEMETRY, OAuthClientConfig, *PROVIDERS)


def _secret_free(error: ValidationError) -> None:
    """Assert no rendering of `error` carries the secret."""
    for rendered in (
        str(error),
        repr(error),
        repr(error.errors()),
        error.json(),
    ):
        assert SECRET not in rendered


def _cases() -> list[Any]:
    """Return every refused build, one per model and entry point."""
    cases: list[Any] = []

    def add(name: str, build: Callable[[], object]) -> None:
        cases.append(pytest.param(build, id=name))

    for model in ALL:
        name = model.__name__
        add(f"{name}-not-a-mapping", lambda m=model: m.model_validate(DSN))
        add(
            f"{name}-malformed-json",
            lambda m=model: m.model_validate_json(f'{{"password": "{SECRET}"'),
        )
    for model in TELEMETRY:
        name = model.__name__
        data: dict[str, Any] = {"basic_auth_password": SECRET}
        add(f"{name}-init", lambda m=model, d=data: m(**d))
        add(
            f"{name}-model_validate",
            lambda m=model, d=data: m.model_validate(d),
        )
        add(
            f"{name}-model_validate_json",
            lambda m=model, d=data: m.model_validate_json(json.dumps(d)),
        )
        add(
            f"{name}-model_validate_strings",
            lambda m=model, d=data: m.model_validate_strings(d),
        )
        add(
            f"{name}-header-conflict",
            lambda m=model: m(
                headers={"Authorization": SECRET},
                basic_auth_username="app",
                basic_auth_password="password",
            ),
        )
    oauth: dict[str, Any] = {"client_id": "app", "client_secret": SECRET}
    add("OAuthClientConfig-init", lambda: OAuthClientConfig(**oauth))
    add(
        "OAuthClientConfig-model_validate",
        lambda: OAuthClientConfig.model_validate(oauth),
    )
    add(
        "OAuthClientConfig-model_validate_json",
        lambda: OAuthClientConfig.model_validate_json(json.dumps(oauth)),
    )
    add(
        "OAuthClientConfig-model_validate_strings",
        lambda: OAuthClientConfig.model_validate_strings(oauth),
    )
    add(
        "OAuthClientConfig-missing-client-id",
        lambda: OAuthClientConfig.model_validate({"client_secret": SECRET}),
    )
    for model in PROVIDERS:
        add(
            f"{model.__name__}-nested",
            lambda m=model: _nesting(m).model_validate({"config": DSN}),  # type: ignore[valid-type]
        )
    return cases


def _nesting(model: type[BaseModel]) -> type[BaseModel]:
    """Return a user model that nests `model`, as a settings class does."""
    return create_model("Nesting", config=(model, ...))


@pytest.mark.parametrize("build", _cases())
def test_refused_config_keeps_its_secret_out_of_the_error(
    build: Callable[[], object],
) -> None:
    """No rendering of the error carries the secret the config was given."""
    with pytest.raises(ValidationError) as caught:
        build()
    _secret_free(caught.value)


@pytest.mark.parametrize("model", TELEMETRY)
def test_refused_config_keeps_type_loc_msg_and_ctx(
    model: type[MetricsConfig | TraceConfig],
) -> None:
    """The redacted error still says what was wrong, and where."""
    with pytest.raises(ValidationError) as caught:
        model(basic_auth_password=SECRET)
    (error,) = caught.value.errors(include_url=False)
    assert error["type"] == "value_error"
    assert error["loc"] == ()
    assert "set together" in error["msg"]
    assert isinstance(error["ctx"]["error"], ValueError)
    assert error["input"] == HIDDEN_INPUT
    assert caught.value.title == model.__name__


@pytest.mark.parametrize("model", PROVIDERS)
def test_refused_field_keeps_its_loc(model: type[BaseModel]) -> None:
    """A field error keeps its own location and pydantic type."""
    with pytest.raises(ValidationError) as caught:
        model.model_validate({"password": SECRET, "port": "not-a-port"})
    (error,) = caught.value.errors(include_url=False)
    assert error["type"] == "int_parsing"
    assert error["loc"] == ("port",)
    _secret_free(caught.value)


@pytest.mark.parametrize(
    ("model", "prefix"),
    [
        (MetricsConfig, "GREL_METRICS_"),
        (TraceConfig, "GREL_TRACE_"),
        (OAuthClientConfig, "GREL_OAUTHCLIENT_"),
    ],
)
def test_env_settings_keep_the_secret_out_of_the_error(
    monkeypatch: pytest.MonkeyPatch, model: type[BaseModel], prefix: str
) -> None:
    """A config read from the environment is refused without its secret."""
    monkeypatch.setenv(f"{prefix}BASIC_AUTH_PASSWORD", SECRET)
    monkeypatch.setenv(f"{prefix}CLIENT_ID", "app")
    monkeypatch.setenv(f"{prefix}CLIENT_SECRET", SECRET)
    settings_cls = _build_settings_cls(model, prefix)
    with pytest.raises(ValidationError) as caught:
        settings_cls()
    (error,) = caught.value.errors(include_url=False)
    assert error["type"] == "value_error"
    assert error["loc"] == ()
    _secret_free(caught.value)


@pytest.mark.parametrize("model", TELEMETRY)
def test_reload_keeps_the_secret_out_of_the_error(
    model: type[BaseModel],
) -> None:
    """A reload mapping that is refused carries no secret in the error."""
    with pytest.raises(ValidationError) as caught:
        resolve_config_from_mapping(
            model(),
            env_prefix="GREL_X_",
            mapping={"GREL_X_BASIC_AUTH_PASSWORD": SECRET},
        )
    _secret_free(caught.value)


@pytest.mark.parametrize(
    ("provider", "prefix"),
    [
        (PostgresProvider, "POSTGRES_"),
        (RedisProvider, "REDIS_"),
        (ValkeyProvider, "VALKEY_"),
    ],
)
def test_provider_env_keeps_the_secret_out_of_the_error(
    monkeypatch: pytest.MonkeyPatch, provider: type[Any], prefix: str
) -> None:
    """A provider refusing its environment never names the password."""
    monkeypatch.setenv(f"{prefix}HOST", "db")
    monkeypatch.setenv(f"{prefix}PASSWORD", SECRET)
    monkeypatch.setenv(f"{prefix}PORT", "not-a-port")
    with pytest.raises(SettingsValidationError) as caught:
        provider(env_prefix=prefix)
    assert SECRET not in f"{caught.value!s} {caught.value!r}"


VALID: Final[list[Any]] = [
    pytest.param(
        MetricsConfig,
        {"basic_auth_username": "app", "basic_auth_password": SECRET},
        id="MetricsConfig",
    ),
    pytest.param(
        TraceConfig,
        {"basic_auth_username": "app", "basic_auth_password": SECRET},
        id="TraceConfig",
    ),
    pytest.param(
        OAuthClientConfig,
        {
            "client_id": "app",
            "client_secret": SECRET,
            "issuer": "https://auth.grel.info",
        },
        id="OAuthClientConfig",
    ),
    pytest.param(
        PostgresConfig,
        {"host": "db", "password": SECRET, "port": "5433"},
        id="PostgresConfig",
    ),
    pytest.param(
        RedisConfig,
        {"url": DSN, "sentinel_password": SECRET},
        id="RedisConfig",
    ),
    pytest.param(
        ValkeyConfig,
        {"url": f"valkey://app:{SECRET}@cache:6379/0"},
        id="ValkeyConfig",
    ),
]


@pytest.mark.parametrize(("model", "data"), VALID)
def test_valid_config_still_builds_from_every_entry_point(
    model: type[BaseModel], data: dict[str, str]
) -> None:
    """A valid config builds the same from keywords, data, JSON and strings."""
    built = model(**data)
    assert model.model_validate(data) == built
    assert model.model_validate_json(json.dumps(data)) == built
    assert model.model_validate_strings(data) == built
    assert model.model_validate(built) is built
    assert (
        _nesting(model).model_validate({"config": data}).model_dump()["config"]
        == built.model_dump()
    )


def _twin(model: type[BaseModel]) -> type[BaseModel]:
    """Return a subclass of `model` built with pydantic's own default schema."""

    @classmethod  # type: ignore[misc]
    def schema(cls: type[BaseModel], source: Any, handler: Any) -> Any:  # noqa: ANN401, ARG001
        return handler(source)

    namespace = {
        "__doc__": model.__doc__,
        "__get_pydantic_core_schema__": schema,
    }
    return type(model.__name__, (model,), namespace)


@pytest.mark.parametrize("model", ALL)
@pytest.mark.parametrize("mode", ["validation", "serialization"])
def test_json_schema_is_unchanged(
    model: type[BaseModel], mode: Literal["validation", "serialization"]
) -> None:
    """Hiding the input leaves the JSON schema exactly as pydantic writes it."""
    twin = _twin(model)
    assert model.model_json_schema(mode=mode) == twin.model_json_schema(
        mode=mode
    )
    nested = _nesting(model).model_json_schema(mode=mode)
    assert nested == _nesting(twin).model_json_schema(mode=mode)
