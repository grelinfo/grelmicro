"""Internal JSON helpers: reads with ``pydantic_core``, writes with the standard library."""

from __future__ import annotations

import builtins
import json
import math
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import TYPE_CHECKING, Any, Final, TypeAlias, cast
from uuid import UUID

from pydantic_core import from_json

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

# Recursive aliases stay on `TypeAlias`, not PEP 695 `type`: the `type`
# keyword breaks recursive expansion in `ty`.
JSONEncodable: TypeAlias = (  # noqa: UP040
    str
    | int
    | float
    | bool
    | datetime
    | Mapping[str, "JSONEncodable"]
    | list["JSONEncodable"]
    | tuple["JSONEncodable", ...]
    | None
)
"""Recursive JSON-encodable value (``datetime`` becomes an ISO 8601 string)."""


JSONDecodable: TypeAlias = (  # noqa: UP040
    dict[str, Any] | list[Any] | str | int | float | bool | None
)
"""Value returned by ``json_loads``."""


def _plain_default(obj: object) -> object:
    """Encode a ``UUID`` as its text and an ``Enum`` as its value, else raise ``TypeError``."""
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    msg = f"Type is not JSON serializable: {type(obj).__name__}"
    raise TypeError(msg)


_CIRCULAR: Final = "Circular reference"
"""The start of the error the standard library raises for a value that holds itself."""


def public_fields(obj: DataclassInstance) -> dict[str, object]:
    """Return the fields of a dataclass instance, without those named with a leading ``_``.

    orjson leaves those out, so a private field such as a lock or a token is
    never written.
    """
    return {
        field.name: getattr(obj, field.name)
        for field in fields(obj)
        if not field.name.startswith("_")
    }


def _finite_plain_default(obj: object) -> object:
    """Encode a ``UUID`` or an ``Enum``, writing a non-finite float as ``None``."""
    return finite(_plain_default(obj))


def json_default(obj: object) -> object:
    """Encode the values orjson writes natively, else raise ``TypeError``.

    A ``datetime``, ``date`` or ``time`` becomes ISO 8601, a ``UUID`` its
    text, an ``Enum`` its value, and a dataclass instance its fields.
    """
    if isinstance(obj, datetime | date | time):
        return obj.isoformat()
    if is_dataclass(obj) and not isinstance(obj, type):
        return finite(public_fields(obj))
    return finite(_plain_default(obj))


_FROZENDICT: Final[type | None] = getattr(builtins, "frozendict", None)
"""The builtin `frozendict`, or None on a Python that has none."""

DICTS: Final[tuple[type, ...]] = (
    (dict,) if _FROZENDICT is None else (dict, _FROZENDICT)
)
"""The mappings written as a dict: `dict`, and `frozendict` where Python has it."""


def is_dict(obj: object) -> bool:
    """Return whether `obj` is written as a dict.

    A `frozendict` is found by its real type, never its `__class__`.
    """
    return isinstance(obj, dict) or issubclass(type(obj), DICTS)


def finite(obj: object, _seen: frozenset[int] = frozenset()) -> object:
    """Return `obj` with every non-finite float replaced by `None`.

    Lists, tuples, dicts and frozendicts are rebuilt, and every other value
    is kept.

    Raises:
        TypeError: `obj` holds itself, which JSON cannot write.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if is_dict(obj) or isinstance(obj, list | tuple):
        if id(obj) in _seen:
            msg = f"{_CIRCULAR} detected"
            raise TypeError(msg)
        seen = _seen | {id(obj)}
        if is_dict(obj):
            items = list(cast("Mapping[object, object]", obj).items())
            return {key: finite(value, seen) for key, value in items}
        return [
            finite(value, seen)
            for value in cast("list[object] | tuple[object, ...]", obj)
        ]
    return obj


def elided(obj: object) -> str:
    """Return the text `repr` writes for a container met again inside itself.

    `{...}` for a dict or a `frozendict` and `[...]` for a list or a tuple.
    """
    return "{...}" if is_dict(obj) else "[...]"


def _dumps(obj: object, **options: Any) -> str:  # noqa: ANN401
    """Serialize to compact JSON, writing a non-finite float as `null`.

    JSON has no NaN or infinity, so the value is rewritten only when the
    first attempt finds one.
    """
    try:
        return json.dumps(
            obj, separators=(",", ":"), allow_nan=False, **options
        )
    except ValueError as error:
        if _CIRCULAR in str(error):
            raise TypeError(str(error)) from error
        return json.dumps(
            finite(obj), separators=(",", ":"), allow_nan=False, **options
        )


def json_dumps_bytes(obj: JSONEncodable) -> bytes:
    """Serialize object to compact JSON bytes."""
    return _dumps(obj, default=json_default).encode("utf-8")


def json_dumps_plain_bytes(obj: object) -> bytes:
    """Serialize JSON types to compact JSON bytes.

    A ``UUID`` is written as its text and an ``Enum`` as its value. A
    ``datetime`` or a dataclass raises ``TypeError`` instead of turning
    into a string or a dict.
    """
    return _dumps(obj, default=_finite_plain_default).encode("utf-8")


def json_dumps_str(obj: JSONEncodable) -> str:
    """Serialize object to a compact JSON string."""
    return _dumps(obj, default=json_default)


def json_loads(data: bytes | str) -> JSONDecodable:
    """Deserialize JSON bytes or string, read by ``pydantic_core``.

    ``NaN`` and ``Infinity`` read back as floats, as an earlier release
    could write them. A lone surrogate escape, which an earlier release
    wrote and ``pydantic_core`` refuses, reads back as the standard
    library reads it. A document that is not JSON raises
    ``ValueError``.
    """
    try:
        return from_json(data, cache_strings=False)
    except ValueError, TypeError:
        return json.loads(data)


def json_loads_document(data: bytes) -> JSONDecodable:
    """Deserialize a JSON document fetched from the network.

    The bytes are read as UTF-8, UTF-16 or UTF-32, with or without a byte
    order mark, as RFC 8259 and the standard library allow. A document
    ``pydantic_core`` refuses, such as one holding a lone surrogate escape
    or nested deeper than it reads, reads as the standard library reads it.

    Raises:
        ValueError: `data` is not a JSON document.
    """
    try:
        return from_json(
            data.decode(json.detect_encoding(data)), cache_strings=False
        )
    except ValueError, TypeError:
        return json.loads(data)
