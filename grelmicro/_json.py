"""Internal JSON helpers, on the standard library `json` module."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, NoReturn, TypeAlias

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


def json_default(obj: object) -> str:
    """Encode ``datetime`` as ISO 8601 for stdlib json, else raise ``TypeError``."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    msg = f"Type is not JSON serializable: {type(obj).__name__}"
    raise TypeError(msg)


def _finite(obj: object) -> object:
    """Return `obj` with every non-finite float replaced by `None`.

    Lists, tuples and dicts are rebuilt, and every other value is kept.
    """
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {key: _finite(value) for key, value in obj.items()}
    if isinstance(obj, list | tuple):
        return [_finite(value) for value in obj]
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
            _finite(obj), separators=(",", ":"), allow_nan=False, **options
        )


def _refuse_constant(name: str) -> NoReturn:
    """Refuse `NaN`, `Infinity` and `-Infinity`, which JSON does not define."""
    msg = f"Invalid JSON constant: {name}"
    raise ValueError(msg)


def json_dumps_bytes(obj: JSONEncodable) -> bytes:
    """Serialize object to compact JSON bytes."""
    return _dumps(obj, default=json_default).encode("utf-8")


def json_dumps_plain_bytes(obj: object) -> bytes:
    """Serialize JSON types to compact JSON bytes.

    A `datetime` or a dataclass raises `TypeError` instead of turning
    into a string or a dict.
    """
    return _dumps(obj).encode("utf-8")


def json_dumps_str(obj: JSONEncodable) -> str:
    """Serialize object to a compact JSON string."""
    return _dumps(obj, default=json_default)


def json_loads(data: bytes | str) -> JSONDecodable:
    """Deserialize JSON bytes or string.

    Raises:
        ValueError: The document is not JSON, or holds `NaN` or `Infinity`.
    """
    return json.loads(data, parse_constant=_refuse_constant)
