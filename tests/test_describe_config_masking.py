"""Tests that `describe()` masks every credential a component config holds.

A credential is found by the name of its field, by its secret type and by
the shape of a URL. Each holds when the field is written under an alias,
inside a nested config, list or mapping, and when a serializer writes a
secret type out in clear.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    Secret,
    SecretBytes,
    SecretStr,
    field_serializer,
    model_serializer,
)

from grelmicro._describe import _config_of

_SECRET = "Zq9-not-for-reports"
"""A credential value that must never reach the report."""

_LIMIT = 3
"""A plain value that must reach the report unchanged."""


class _Aliased(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, populate_by_name=True)

    password: str = Field(default=_SECRET, alias="pw")
    max_size: int = Field(default=_LIMIT, alias="maxSize")


class _Generated(BaseModel):
    model_config = ConfigDict(
        serialize_by_alias=True, alias_generator=lambda name: name[:2]
    )

    password: str = _SECRET


class _Nested(BaseModel):
    inner: _Aliased = _Aliased()


class _NestedAliased(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    inner: _Aliased = Field(default=_Aliased(), alias="i")
    items: list[_Aliased] = Field(default=[_Aliased()], alias="l")
    by_name: dict[str, _Aliased] = Field(default={"a": _Aliased()}, alias="m")


class _Revealed(BaseModel):
    credentials: SecretStr = SecretStr(_SECRET)
    held: dict[str, SecretStr] = {"x-header": SecretStr(_SECRET)}
    listed: list[Secret[str]] = [Secret[str](_SECRET)]

    @field_serializer("credentials", "held", "listed", when_used="json")
    def _reveal(self, value: Any) -> Any:  # noqa: ANN401
        if isinstance(value, dict):
            return {key: item.get_secret_value() for key, item in value.items()}
        if isinstance(value, list):
            return [item.get_secret_value() for item in value]
        return value.get_secret_value()


class _FreeForm(BaseModel):
    password: str = _SECRET

    @model_serializer
    def _write(self) -> str:
        return f"pw={self.password}"


class _HoldsFreeForm(BaseModel):
    inner: _FreeForm = _FreeForm()


@pytest.mark.parametrize(
    "config",
    [
        _Aliased(),
        _Generated(),
        _Nested(),
        _NestedAliased(),
        _Revealed(),
        _HoldsFreeForm(),
    ],
    ids=lambda config: type(config).__name__,
)
def test_describe_never_shows_a_credential_of_a_config(
    config: BaseModel,
) -> None:
    """No credential reaches the report, however the config writes it."""
    # Act
    described = _config_of(SimpleNamespace(_config=config))

    # Assert
    assert described
    assert _SECRET not in repr(described)


def test_describe_keeps_the_alias_and_the_plain_values() -> None:
    """A field keeps the key it is written under, and a plain value shows."""
    # Act
    described = _config_of(SimpleNamespace(_config=_NestedAliased()))

    # Assert
    shown = {"pw": "***", "maxSize": _LIMIT}
    assert described == {"i": shown, "l": [shown], "m": {"a": shown}}


def test_describe_keeps_the_mask_pydantic_writes_for_a_secret_type() -> None:
    """A secret type written masked by pydantic shows as it always has."""

    # Arrange
    class Held(BaseModel):
        value: SecretStr = SecretStr(_SECRET)
        raw: SecretBytes = SecretBytes(_SECRET.encode())

    # Act
    described = _config_of(SimpleNamespace(_config=Held()))

    # Assert
    assert described == {"value": "**********", "raw": "**********"}


def test_describe_reports_no_config_for_a_config_not_written_as_a_mapping() -> (
    None
):
    """A config whose serializer writes text reports nothing, and never raises."""
    # Act
    described = _config_of(SimpleNamespace(_config=_FreeForm()))

    # Assert
    assert described == {}
