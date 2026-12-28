"""The config values `describe()` shows, and the one rule that decides them.

A config is written by pydantic, and what it writes can be changed by the
model's own serializers, by a type's serializer or schema, by a
`model_dump` override and by `json_encoders`. None of them is trusted: a
written value shows only when it equals the plain dump of the declared,
non-secret field it is written under. Anything else is masked.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from ipaddress import (
    IPv4Address,
    IPv4Interface,
    IPv4Network,
    IPv6Address,
    IPv6Interface,
    IPv6Network,
)
from pathlib import PurePath
from re import Pattern
from types import UnionType
from typing import Any, Final, Literal, Union, cast, get_args, get_origin
from uuid import UUID

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    Secret,
    SecretBytes,
    SecretStr,
    TypeAdapter,
)
from pydantic.networks import _BaseMultiHostUrl, _BaseUrl
from pydantic_core import MultiHostUrl, PydanticSerializationError, Url

from grelmicro._duration import _to_text
from grelmicro._redact import MASK, PUBLIC, is_credential_name, redact_text

SECRET_MASK: Final = "**********"  # noqa: S105
"""How pydantic writes a value of a secret type."""

_SECRET_TYPES: Final = (Secret, SecretBytes, SecretStr)
"""Pydantic types that hold a credential."""

_URL_TYPES: Final = (Url, MultiHostUrl, _BaseUrl, _BaseMultiHostUrl)
"""Pydantic URL types, each written as its text."""

_STANDARD_TYPES: Final = (
    datetime,
    date,
    time,
    Decimal,
    UUID,
    PurePath,
    IPv4Interface,
    IPv6Interface,
    IPv4Address,
    IPv6Address,
    IPv4Network,
    IPv6Network,
    bytes,
)
"""Types pydantic writes by its own serializer, a subclass before its base."""


_ABSENT: Final = object()
"""Marks a written key that no declared field writes."""

_UNPROVEN: Final = object()
"""Marks a written key whose source is not one declared, stored field."""


def mask_by_name(name: str, value: Any) -> Any:  # noqa: ANN401
    """Return `value` masked by its name and by the credentials text holds.

    For a value whose source is not known: nothing is proven about it, so
    only a credential name and a credential in text are masked.
    """
    if is_credential_name(name):
        return MASK
    if isinstance(value, dict):
        return {
            _shown_key(key): mask_by_name(str(key), item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_by_name(name, item) for item in value]
    return _shown_text(value)


def mask_config(config: object, written: object) -> dict[str, Any]:
    """Return the dump `written` of `config` with every unproven value masked."""
    masked = mask_written("", written, config)
    return masked if isinstance(masked, dict) else {}


def mask_written(name: str, written: Any, source: object) -> Any:  # noqa: ANN401, PLR0911
    """Return `written` where it is the plain dump of `source`, masked elsewhere.

    `name` is the field or key it is written under. A credential name masks
    the value whatever it holds.
    """
    if is_credential_name(name):
        return MASK
    if isinstance(source, _SECRET_TYPES):
        return written if _is_any(written, _secret_forms(source)) else MASK
    if isinstance(source, BaseModel) or _is_dataclass(source):
        return (
            _mask_fields(source, written) if isinstance(written, dict) else MASK
        )
    if isinstance(source, Mapping):
        return (
            _mask_mapping(written, source)
            if isinstance(written, dict)
            else MASK
        )
    if isinstance(source, (list, tuple)):
        if not isinstance(written, list) or len(written) != len(source):
            return MASK
        return [
            mask_written(name, item, held)
            for item, held in zip(written, source, strict=True)
        ]
    if isinstance(source, (set, frozenset)):
        return (
            _mask_members(written, source)
            if isinstance(written, list)
            else MASK
        )
    forms = _forms(source)
    if forms is None or not _is_any(written, forms):
        return MASK
    return _shown_text(written)


def _is_dataclass(source: object) -> bool:
    """Return whether `source` is a dataclass instance."""
    return is_dataclass(source) and not isinstance(source, type)


def _written_keys(model: object) -> dict[str, object]:
    """Return the field each key of `model`'s dump is written for.

    A field may be written under its name or its alias. A key two fields
    could write, or a computed field writes, ties to no stored field.
    """
    keys: dict[str, object] = {}

    def claim(key: str | None, field_name: object) -> None:
        if key is None:
            return
        held = keys.setdefault(key, field_name)
        if held is not field_name:
            keys[key] = _UNPROVEN

    if isinstance(model, BaseModel):
        for field_name, info in type(model).model_fields.items():
            for key in {field_name, info.alias, info.serialization_alias}:
                claim(key, field_name)
        for field_name, computed in type(model).model_computed_fields.items():
            for key in {field_name, computed.alias}:
                claim(key, _UNPROVEN)
    else:
        for each in fields(cast("Any", model)):
            claim(each.name, each.name)
    return keys


def _mask_fields(model: object, written: dict[str, Any]) -> dict[str, Any]:
    """Return the written fields of `model`, each tied to the field that writes it.

    A key that ties to no stored field is masked, and so is the name of a
    key no field writes. A field named like a credential is masked unless
    it is marked `PUBLIC`, or is a `bool` or a `Literal`, which hold none.
    """
    keys = _written_keys(model)
    public = _public_fields(model)
    masked: dict[str, Any] = {}
    for key, item in written.items():
        field_name = keys.get(key, _ABSENT)
        if field_name is _ABSENT:
            masked[MASK] = MASK
        elif not isinstance(field_name, str) or (
            field_name not in public
            and _named_as_credential(model, field_name, key)
        ):
            masked[key] = MASK
        else:
            masked[key] = mask_written("", item, getattr(model, field_name))
    return masked


def _named_as_credential(model: object, field_name: str, key: object) -> bool:
    """Return whether the field, its key or a name it is read from names a credential.

    The names a field is read from are its alias and its validation alias,
    with every name in an alias path or an alias choice. A field whose type
    cannot hold text, such as an `int`, is read by the looser rule:
    `max_tokens` and `token_ttl` show, and `pin` does not.
    """
    info = getattr(type(model), "model_fields", {}).get(field_name)
    holds_text = info is None or not _numeric(info.annotation)
    names = {field_name, key}
    if info is not None:
        names |= set(_input_names(info.alias)) | set(
            _input_names(info.validation_alias)
        )
    return any(
        isinstance(name, str)
        and is_credential_name(name, holds_text=holds_text)
        for name in names
    )


def _input_names(alias: object) -> list[str]:
    """Return every name in an alias, an alias path or an alias choice."""
    if isinstance(alias, str):
        return [alias]
    if isinstance(alias, AliasPath):
        return [step for step in alias.path if isinstance(step, str)]
    if isinstance(alias, AliasChoices):
        return [
            name for choice in alias.choices for name in _input_names(choice)
        ]
    return []


def _numeric(annotation: object) -> bool:
    """Return whether `annotation` is `int` or `float`, optional or not."""
    members = [arg for arg in get_args(annotation) if arg is not type(None)]
    if get_origin(annotation) in {Union, UnionType} and members:
        return all(member in {int, float} for member in members)
    return annotation in {int, float}


def _public_fields(model: object) -> frozenset[str]:
    """Return the fields of `model` that the name rule leaves alone.

    A field marked `PUBLIC`, and a `bool` or `Literal` field: neither can
    hold a credential, whatever its name.
    """
    if not isinstance(model, BaseModel):
        return frozenset()
    return frozenset(
        field_name
        for field_name, info in type(model).model_fields.items()
        if any(each is PUBLIC for each in info.metadata)
        or _holds_no_text(info.annotation)
    )


def _holds_no_text(annotation: object) -> bool:
    """Return whether `annotation` is a `bool` or a `Literal`, optional or not."""
    if get_origin(annotation) in {Union, UnionType}:
        members = [arg for arg in get_args(annotation) if arg is not type(None)]
        return bool(members) and all(_holds_no_text(arg) for arg in members)
    return annotation is bool or get_origin(annotation) is Literal


def _mask_mapping(
    written: dict[Any, Any], source: Mapping[Any, Any]
) -> dict[Any, Any]:
    """Return a written mapping, each item tied to its source by key."""
    held: dict[Any, object] = {}
    for key, item in source.items():
        form = _key_form(key)
        if form is None:
            continue
        held[form] = _UNPROVEN if form in held else item
    masked: dict[Any, Any] = {}
    for key, item in written.items():
        source_item = held.get(key, _UNPROVEN)
        if source_item is _UNPROVEN:
            masked[MASK] = MASK
        else:
            masked[_shown_key(key)] = mask_written(str(key), item, source_item)
    return masked


def _mask_members(
    written: list[Any], source: frozenset[Any] | set[Any]
) -> list[Any]:
    """Return a written set, each item shown only when it is a member's dump."""
    forms = [form for member in source for form in _forms(member) or ()]
    return [
        _shown_text(item) if _is_any(item, forms) else MASK for item in written
    ]


def _forms(value: object) -> tuple[Any, ...] | None:
    """Return each plain dump of `value`, or `None` when none is known.

    Only grelmicro's and pydantic's own serializers are read: a value of
    any other type is masked.
    """
    if value is None or isinstance(value, bool):
        return (value,)
    if isinstance(value, Enum):
        return _forms(value.value)
    if isinstance(value, int):
        return (int(value),)
    if isinstance(value, float):
        return (float(value),)
    if isinstance(value, str):
        return (str.__str__(value),)
    return _standard_forms(value)


def _standard_forms(value: object) -> tuple[Any, ...] | None:
    """Return the dumps of a standard type, or of an outcome filter."""
    if isinstance(value, timedelta):
        return tuple(_dumps(value, _to_text, timedelta))
    if isinstance(value, Pattern):
        return (value.pattern,)
    if isinstance(value, _URL_TYPES):
        return (str(value),)
    for kind in _STANDARD_TYPES:
        if isinstance(value, kind):
            return tuple(_dumps(value, None, kind))
    return _outcome_filter_forms(value)


def _dumps(
    value: object,
    own: Callable[[Any], Any] | None,
    kind: type[Any],
) -> list[Any]:
    """Return grelmicro's own dump of `value` and pydantic's for `kind`."""
    found = []
    for dump in (
        own,
        lambda held: _adapter(kind).dump_python(held, mode="json"),
    ):
        if dump is None:
            continue
        try:
            found.append(dump(value))
        except PydanticSerializationError, TypeError, ValueError:
            continue
    return found


_ADAPTERS: Final[dict[type[Any], TypeAdapter[Any]]] = {}
"""Pydantic's own adapter for each standard type, built once."""


def _adapter(kind: type[Any]) -> TypeAdapter[Any]:
    """Return pydantic's own adapter for one standard type."""
    adapter = _ADAPTERS.get(kind)
    if adapter is None:
        adapter = _ADAPTERS[kind] = TypeAdapter(kind)
    return adapter


def _outcome_filter_forms(value: object) -> tuple[Any, ...] | None:
    """Return the dump of an outcome filter, the one grelmicro type written its own way."""
    from grelmicro.resilience._match import Match  # noqa: PLC0415
    from grelmicro.resilience._when import dump_when  # noqa: PLC0415

    if not isinstance(value, Match):
        return None
    return (dump_when(value),)


def _secret_forms(source: object) -> tuple[str, ...]:
    """Return what a secret type writes: pydantic's mask, or a redacted URL."""
    from grelmicro.types import SecretUrl  # noqa: PLC0415

    if isinstance(source, SecretUrl):
        return (SECRET_MASK, SecretUrl._display(source))  # noqa: SLF001
    return (SECRET_MASK,)


def _key_form(key: object) -> str | None:
    """Return the text a mapping key is written as, or `None` when unknown."""
    if isinstance(key, Enum):
        key = key.value
    if isinstance(key, bool):
        return None
    if isinstance(key, str):
        return str.__str__(key)
    if isinstance(key, int):
        return str(int(key))
    return None


def _is_any(written: object, forms: tuple[Any, ...] | list[Any]) -> bool:
    """Return whether `written` is exactly one of `forms`, type for type."""
    return any(_same(written, form) for form in forms)


def _same(written: object, form: object) -> bool:
    """Return whether `written` and `form` are equal and of the same types."""
    if type(written) is not type(form):
        return False
    if isinstance(written, list) and isinstance(form, list):
        return len(written) == len(form) and all(
            _same(item, other)
            for item, other in zip(written, form, strict=True)
        )
    return written == form


def _shown_key(key: object) -> object:
    """Return a mapping key as written, with a credential in its text masked."""
    return redact_text(key) if isinstance(key, str) else key


def _shown_text(value: Any) -> Any:  # noqa: ANN401
    """Return a proven value with any credential its text holds masked."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [_shown_text(item) for item in value]
    return value
