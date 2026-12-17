"""Internal JSON helpers, on the standard library `json` module."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import Any, TypeAlias
from uuid import UUID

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
        return finite(
            {field.name: getattr(obj, field.name) for field in fields(obj)}
        )
    return finite(_plain_default(obj))


def finite(obj: object) -> object:
    """Return `obj` with every non-finite float replaced by `None`.

    Lists, tuples and dicts are rebuilt, and every other value is kept.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {key: finite(value) for key, value in obj.items()}
    if isinstance(obj, list | tuple):
        return [finite(value) for value in obj]
    return obj


def _dumps(obj: object, **options: Any) -> str:  # noqa: ANN401
    """Serialize to compact JSON, writing a non-finite float as `null`.

    JSON has no NaN or infinity, so the value is rewritten only when the
    first attempt finds one.
    """
    try:
        return json.dumps(
            obj, separators=(",", ":"), allow_nan=False, **options
        )
    except ValueError:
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
    """Deserialize JSON bytes or string.

    ``NaN`` and ``Infinity`` read back as floats, as an earlier release
    could write them.
    """
    return json.loads(data)
