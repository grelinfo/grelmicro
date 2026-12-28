"""Tests that `describe()` masks every credential a component config holds.

A credential is found by the name of its field, by its secret type and by
the shape of a URL. Each holds when the field is written under an alias,
inside a nested config, list or mapping, and when a serializer writes a
secret type out in clear.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    GetCoreSchemaHandler,
    Secret,
    SecretBytes,
    SecretStr,
    computed_field,
    create_model,
    field_serializer,
    model_serializer,
)
from pydantic_core import CoreSchema, core_schema

from grelmicro._describe import _config_of, _mask
from grelmicro._duration import Duration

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


def _revealed(value: Any) -> Any:  # noqa: ANN401
    """Return `value` with each secret type written in clear."""
    return value.get_secret_value() if isinstance(value, SecretStr) else value


class _Reordered(BaseModel):
    held: dict[str, str | SecretStr] = {"a": "plain", "b": SecretStr(_SECRET)}

    @field_serializer("held", when_used="json")
    def _reverse(self, value: dict[str, Any]) -> dict[str, Any]:
        return {key: _revealed(item) for key, item in reversed(value.items())}


class _Renamed(BaseModel):
    held: dict[str, SecretStr] = {"a": SecretStr(_SECRET)}

    @field_serializer("held", when_used="json")
    def _rename(self, value: dict[str, Any]) -> dict[str, Any]:
        return {f"x-{key}": _revealed(item) for key, item in value.items()}


class _ReorderedList(BaseModel):
    held: tuple[str | SecretStr, ...] = ("plain", SecretStr(_SECRET))

    @field_serializer("held", when_used="json")
    def _reverse(self, value: tuple[Any, ...]) -> list[Any]:
        return [_revealed(item) for item in reversed(value)]


class _Grown(BaseModel):
    held: frozenset[str] = frozenset({"plain"})

    @field_serializer("held", when_used="json")
    def _grow(self, value: frozenset[str]) -> list[str]:
        return [*sorted(value), _SECRET]


class _Undeclared(BaseModel):
    host: str = "db"

    @model_serializer(mode="wrap")
    def _write(self, handler: Any) -> dict[str, Any]:  # noqa: ANN401
        written = handler(self)
        written["extra"] = _SECRET
        return written


class _Computed(BaseModel):
    host: str = "db"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def dsn(self) -> str:
        return f"db://app:{_SECRET}@{self.host}"


class _Derived(BaseModel):
    host: str = "db"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def note(self) -> str:
        return _SECRET


class _Rewritten(BaseModel):
    host: str = "db"

    @field_serializer("host", when_used="json")
    def _swap(self, value: str) -> str:  # noqa: ARG002
        return _SECRET


class _NestedReordered(BaseModel):
    inner: _Reordered = _Reordered()
    listed: list[_ReorderedList] = [_ReorderedList()]


@pytest.mark.parametrize(
    "config",
    [
        _Aliased(),
        _Generated(),
        _Nested(),
        _NestedAliased(),
        _Revealed(),
        _HoldsFreeForm(),
        _Reordered(),
        _Renamed(),
        _ReorderedList(),
        _Grown(),
        _Undeclared(),
        _Computed(),
        _Derived(),
        _Rewritten(),
        _NestedReordered(),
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


def test_describe_masks_a_value_no_declared_field_holds() -> None:
    """A key a model serializer adds is masked, its name included."""
    # Act
    described = _config_of(SimpleNamespace(_config=_Undeclared()))

    # Assert
    assert described == {"host": "db", "***": "***"}


@dataclass
class _Point:
    """A dataclass a config field may hold."""

    x: int


_URL = "https://app:pw@h1/tenant"
"""A URL with a credential in it."""

_URL_SHOWN = "https://app:***@h1/tenant"
"""The same URL with the credential redacted."""


@pytest.mark.parametrize(
    ("value", "source", "expected"),
    [
        (_URL, _URL, _URL_SHOWN),
        ({_URL: 1}, {_URL: 1}, {_URL_SHOWN: 1}),
        ({"a": {"b": 1}}, {}, {"***": "***"}),
        ({"a": [1]}, {"a": [1]}, {"a": [1]}),
        ({"a": [1], "b": None}, {"a": [1], "b": None}, {"a": [1], "b": None}),
        ({"a": [1], "b": None}, {"a": [1]}, {"a": [1], "***": "***"}),
        ({"x": 1, "y": 2}, _Point(1), {"x": 1, "***": "***"}),
        ({"x": 1}, _Point(1), {"x": 1}),
        ([1, 2], (1,), "***"),
        ([1, 2], (1, 2), [1, 2]),
        (["a", "b"], frozenset({"a"}), ["a", "***"]),
        (["a"], frozenset({SecretStr("a")}), ["***"]),
        ([_URL], _LIMIT, "***"),
        (None, None, None),
    ],
)
def test_mask_ties_a_written_value_to_its_source(
    value: object, source: object, expected: object
) -> None:
    """A written value shows only where its declared source holds it."""
    # Act
    masked = _mask("field", value, source)

    # Assert
    assert masked == expected


class _Color(Enum):
    """An enum a config field may hold."""

    RED = "red"


class _Opaque:
    """A custom class that writes itself through its own serializer."""

    def __init__(self, text: str = "opaque") -> None:
        self.text = text

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.is_instance_schema(
            cls,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda value: value.text
            ),
        )


class _Inner(BaseModel):
    """A nested config."""

    size: int = _LIMIT


_TYPES: list[tuple[str, Any, Any]] = [
    ("str", str, "a"),
    ("int", int, _LIMIT),
    ("float", float, 1.5),
    ("bool", bool, True),
    ("bytes", bytes, b"ab"),
    ("duration", Duration, timedelta(seconds=5)),
    ("datetime", datetime, datetime(2026, 1, 1, tzinfo=UTC)),
    ("path", Path, Path("/srv")),
    ("enum", _Color, _Color.RED),
    ("set", set[str], {"a"}),
    ("frozenset", frozenset[int], frozenset({1})),
    ("tuple", tuple[int, str], (1, "a")),
    ("list", list[str], ["a"]),
    ("mapping", dict[str, int], {"a": 1}),
    ("nested", _Inner, _Inner()),
    ("dataclass", _Point, _Point(1)),
    ("none", type(None), None),
    ("union", int | str, "a"),
]
"""Each supported field type, with an ordinary value of it."""

_LEAKS: list[Any] = [_SECRET, [_SECRET], {"k": _SECRET}, {_SECRET: 1}]
"""The shapes a serializer may write a credential in."""


def _leaking(how: str, annotation: Any, default: Any, leak: Any) -> BaseModel:  # noqa: ANN401
    """Return a config whose own serializer writes `leak` for its field."""
    if how == "field":

        class Base(BaseModel):
            model_config = ConfigDict(arbitrary_types_allowed=True)

            token: SecretStr = SecretStr(_SECRET)

            @field_serializer("field", check_fields=False)
            def _leak(self, value: Any) -> Any:  # noqa: ANN401, ARG002
                return leak

    else:

        class Base(BaseModel):  # type: ignore[no-redef]
            model_config = ConfigDict(arbitrary_types_allowed=True)

            token: SecretStr = SecretStr(_SECRET)

            @model_serializer(mode="wrap")
            def _leak(self, handler: Any) -> dict[str, Any]:  # noqa: ANN401
                written = handler(self)
                written["field"] = leak
                written[f"x-{_SECRET}"] = leak
                return written

    return create_model("Leaky", __base__=Base, field=(annotation, default))()


@pytest.mark.parametrize("how", ["field", "model"])
@pytest.mark.parametrize("leak", _LEAKS, ids=["text", "list", "value", "key"])
@pytest.mark.parametrize(
    ("annotation", "default"),
    [(annotation, default) for _, annotation, default in _TYPES],
    ids=[name for name, _, _ in _TYPES],
)
def test_describe_never_shows_what_a_config_serializer_writes(
    how: str,
    leak: object,
    annotation: Any,  # noqa: ANN401
    default: object,
) -> None:
    """A credential a config's own serializer writes never reaches the report."""
    # Arrange
    config = _leaking(how, annotation, default, leak)

    # Act
    described = _config_of(SimpleNamespace(_config=config))

    # Assert
    assert _SECRET not in repr(described)


@pytest.mark.parametrize(
    ("annotation", "default"),
    [(annotation, default) for _, annotation, default in _TYPES],
    ids=[name for name, _, _ in _TYPES],
)
def test_describe_shows_an_ordinary_value_of_each_type(
    annotation: Any,  # noqa: ANN401
    default: object,
) -> None:
    """A value pydantic writes by its type shows as pydantic writes it."""
    # Arrange
    config = create_model(
        "Plain",
        __config__=ConfigDict(arbitrary_types_allowed=True),
        field=(annotation, default),
    )()

    # Act
    described = _config_of(SimpleNamespace(_config=config))

    # Assert
    assert described == config.model_dump(mode="json")


def test_describe_shows_a_plain_value_a_serializer_writes_unchanged() -> None:
    """A plain value a field serializer writes as it is still shows."""

    # Arrange
    class Kept(BaseModel):
        host: str = "db"
        size: int = _LIMIT

        @field_serializer("host", "size")
        def _keep(self, value: Any) -> Any:  # noqa: ANN401
            return value

    # Act
    described = _config_of(SimpleNamespace(_config=Kept()))

    # Assert
    assert described == {"host": "db", "size": _LIMIT}
