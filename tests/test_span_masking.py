"""Tests for the span URL masking every request span passes through."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind
from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    SecretStr,
    ValidationError,
    field_validator,
)

from grelmicro.errors import _WITHHELD, settings_error
from grelmicro.integrations._fastapi_internals import mask_spans_of
from grelmicro.integrations._span_masking import (
    masked_tracer,
    redact_span_attributes,
)

_SECRET = "s3cr3t"


@pytest.mark.parametrize(
    ("attributes", "masked"),
    [
        (None, None),
        ({"http.status_code": 200}, {"http.status_code": 200}),
        (
            {"url.full": f"https://h/p?token={_SECRET}&page=2#frag"},
            {"url.full": "https://h/p?token=REDACTED&page=REDACTED#REDACTED"},
        ),
        (
            {"http.url": f"https://app:{_SECRET}@h/p"},
            {"http.url": "https://app:***@h/p"},
        ),
        (
            {"http.target": f"/p?jwt={_SECRET}"},
            {"http.target": "/p?jwt=REDACTED"},
        ),
        ({"url.query": ""}, {"url.query": ""}),
    ],
    ids=["none", "other", "full", "old-full", "target", "empty-query"],
)
def test_redact_span_attributes_masks_every_url_attribute(
    attributes: dict[str, Any] | None, masked: dict[str, Any] | None
) -> None:
    """`url.full`, `http.url` and `http.target` are masked as `url.query` is."""
    assert redact_span_attributes(attributes) == masked


def _tracer() -> tuple[Any, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return masked_tracer(provider.get_tracer("probe")), exporter


def test_masked_tracer_masks_attributes_passed_by_position() -> None:
    """A span start that passes the attributes by position is masked too."""
    tracer, exporter = _tracer()

    tracer.start_span(
        "GET", None, SpanKind.SERVER, {"url.query": f"jwt={_SECRET}"}
    ).end()
    with tracer.start_as_current_span(
        "op", attributes={"url.query": f"a={_SECRET}"}
    ):
        pass

    shown = [
        dict(span.attributes or {}) for span in exporter.get_finished_spans()
    ]
    assert shown == [{"url.query": "jwt=REDACTED"}, {"url.query": "a=REDACTED"}]


def test_masked_tracer_wraps_once() -> None:
    """A tracer already masked is handed back as it is."""
    tracer, _ = _tracer()

    assert masked_tracer(tracer) is tracer


def test_mask_spans_of_refuses_a_fastapi_without_its_tracer_lookup() -> None:
    """A FastAPI release that picks its tracer elsewhere fails install."""
    with pytest.raises(RuntimeError, match="_get_tracer"):
        mask_spans_of(
            SimpleNamespace(_native_telemetry=object()), masked_tracer
        )


def test_mask_spans_of_sets_the_lookup_once() -> None:
    """A second call keeps the lookup the first one set."""
    native = SimpleNamespace(_get_tracer=lambda *, provider: provider)
    app = SimpleNamespace(_native_telemetry=native)

    mask_spans_of(app, lambda tracer: ("masked", tracer))
    first = native._get_tracer
    mask_spans_of(app, lambda tracer: ("again", tracer))

    assert native._get_tracer is first
    assert native._get_tracer(provider="p") == ("masked", "p")


class _Inner(BaseModel):
    v: SecretStr
    w: str = ""


class _Outer(BaseModel):
    items: list[_Inner] = []
    opts: dict[str, str] = {}
    name: str = ""


def _error_for(**values: Any) -> str:  # noqa: ANN401
    class Checked(_Outer):
        @field_validator("name", mode="before")
        @classmethod
        def _echo(cls, value: object) -> object:
            msg = f"bad {value!r}"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Checked.model_validate(values)
    return str(settings_error(caught.value, Checked))


def test_a_secret_typed_field_inside_a_list_withholds_its_message() -> None:
    """The walk reads through list indexes and nested models to the type."""

    class Checked(_Outer):
        @field_validator("items", mode="after")
        @classmethod
        def _echo(cls, value: list[_Inner]) -> list[_Inner]:
            msg = f"bad {value[0].v.get_secret_value()}"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Checked.model_validate({"items": [{"v": _SECRET}]})
    shown = str(settings_error(caught.value, Checked))

    assert f"- items: {_WITHHELD}" in shown


class _Plain(BaseModel):
    w: str = ""


class _PlainOuter(BaseModel):
    items: list[_Plain] = []
    opts: dict[str, str] = {}


def test_a_nested_plain_field_keeps_its_message() -> None:
    """A plain field under a model, a list or a mapping keeps its message."""
    with pytest.raises(ValidationError) as caught:
        _PlainOuter.model_validate({"items": [{"w": 1}], "opts": {"k": 1}})
    shown = str(settings_error(caught.value, _PlainOuter))

    assert "- items.0.w: Input should be a valid string" in shown
    assert "- opts.k: Input should be a valid string" in shown


def test_a_field_under_a_secret_holding_field_withholds_its_message() -> None:
    """A location under a field whose type nests a secret withholds it."""

    class Checked(_Outer):
        @field_validator("items", mode="before")
        @classmethod
        def _echo(cls, value: object) -> object:
            msg = f"bad {value!r}"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Checked.model_validate({"items": [{"v": _SECRET, "w": "x"}]})

    assert _SECRET not in str(settings_error(caught.value, Checked))


def test_a_model_level_error_keeps_the_scrubbed_message() -> None:
    """An error of the whole model, with no field, falls back to the scrub."""
    from pydantic import model_validator  # noqa: PLC0415

    class Whole(BaseModel):
        a: int = 1

        @model_validator(mode="after")
        def _check(self) -> Whole:
            msg = "a and b disagree"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Whole()

    assert "- (config): Value error, a and b disagree" in str(
        settings_error(caught.value, Whole)
    )


def test_a_secret_input_withholds_the_message() -> None:
    """A value passed as a secret type withholds the message on any field."""
    shown = _error_for(name=SecretStr(_SECRET))

    assert f"- name: {_WITHHELD}" in shown


def test_a_field_reached_by_alias_is_read_by_its_type() -> None:
    """A location that names a field by its alias still finds its type."""
    from pydantic import Field  # noqa: PLC0415

    class Aliased(BaseModel):
        hidden: SecretStr = Field(alias="h")

        @field_validator("hidden", mode="before")
        @classmethod
        def _echo(cls, value: object) -> object:
            msg = f"bad {value!r}"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Aliased.model_validate({"h": f"x{_SECRET}"})
    shown = str(settings_error(caught.value, Aliased))

    assert _SECRET not in shown
    assert f"- h: {_WITHHELD}" in shown


def test_an_unknown_location_keeps_the_scrubbed_message() -> None:
    """A location no field declares falls back to the scrub."""
    with pytest.raises(ValidationError) as caught:
        _Outer.model_validate({"name": object()})
    shown = str(settings_error(caught.value, _Outer))

    assert "- name: Input should be a valid string" in shown


def test_a_literal_field_keeps_the_scrubbed_message() -> None:
    """A field of literal values holds no secret type, so its message shows."""
    from typing import Literal  # noqa: PLC0415

    class Choice(BaseModel):
        mode: Literal["a", "b"] = "a"

        @field_validator("mode", mode="before")
        @classmethod
        def _echo(cls, value: object) -> object:  # noqa: ARG003
            msg = "pick a or b"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Choice(mode="c")

    assert "- mode: Value error, pick a or b" in str(
        settings_error(caught.value, Choice)
    )


def _error_with_alias(alias: Any, data: dict[str, Any]) -> str:  # noqa: ANN401
    from pydantic import Field  # noqa: PLC0415

    class Aliased(BaseModel):
        pw: SecretStr = Field(validation_alias=alias)

        @field_validator("pw", mode="before")
        @classmethod
        def _echo(cls, value: str) -> str:
            msg = f"bad: {value[1:]}"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Aliased.model_validate(data)
    return str(settings_error(caught.value, Aliased))


@pytest.mark.parametrize(
    ("alias", "data", "loc"),
    [
        ("conn", {"conn": f"x{_SECRET}"}, "conn"),
        (AliasPath("db", "conn"), {"db": {"conn": f"x{_SECRET}"}}, "db.conn"),
        (
            AliasChoices("dsn", AliasPath("db", "conn")),
            {"db": {"conn": f"x{_SECRET}"}},
            "db.conn",
        ),
    ],
    ids=["validation-alias", "alias-path", "alias-choices"],
)
def test_a_secret_field_read_by_any_alias_withholds_its_message(
    alias: Any,  # noqa: ANN401
    data: dict[str, Any],
    loc: str,
) -> None:
    """A validation alias, alias path or alias choice still names the field."""
    shown = _error_with_alias(alias, data)

    assert _SECRET not in shown
    assert f"- {loc}: {_WITHHELD}" in shown


def test_a_public_field_keeps_its_message() -> None:
    """A field marked public is not read by its name."""
    from typing import Annotated  # noqa: PLC0415

    from grelmicro._redact import PUBLIC  # noqa: PLC0415

    class Marked(BaseModel):
        key_template: Annotated[str, PUBLIC]

        @field_validator("key_template", mode="before")
        @classmethod
        def _check(cls, value: object) -> object:  # noqa: ARG003
            msg = "has a positional field"
            raise ValueError(msg)

    with pytest.raises(ValidationError) as caught:
        Marked(key_template="{0}")

    assert "has a positional field" in str(settings_error(caught.value, Marked))
