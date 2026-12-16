"""Tests for shared JSON serialization utilities."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import pytest

from grelmicro._json import (
    json_default,
    json_dumps_bytes,
    json_dumps_plain_bytes,
    json_dumps_str,
    json_loads,
)
from grelmicro.cache.serializers import JsonSerializer

if TYPE_CHECKING:
    from collections.abc import Callable

    from grelmicro._json import JSONEncodable


class TestStandardLibrary:
    """The helpers write and read through the standard library `json` module."""

    def test_non_string_key_is_coerced(self) -> None:
        """A non-string key is written as a string, as the standard library does."""
        assert (
            json_dumps_bytes({"counts": {1: "a"}})  # ty: ignore[invalid-argument-type]
            == b'{"counts":{"1":"a"}}'
        )

    @pytest.mark.parametrize("number", [math.nan, math.inf, -math.inf])
    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_non_finite_float_is_written_as_null(
        self, dumps: Callable[[Any], bytes | str], number: float
    ) -> None:
        """JSON has no non-finite number, so one is written as `null`."""
        written = dumps({"ratio": number, "seen": [1.5, number]})

        assert json_loads(written) == {"ratio": None, "seen": [1.5, None]}

    @pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
    def test_a_non_finite_token_is_refused(self, token: str) -> None:
        """A token JSON does not define is refused, not read as a float."""
        with pytest.raises(ValueError, match=token):
            json_loads(f'{{"timeout": {token}}}')

    def test_a_cached_nan_reads_back_as_none(self) -> None:
        """A cached non-finite float reads back as `None`."""
        serializer = JsonSerializer()

        assert serializer.loads(serializer.dumps(math.nan)) is None

    @pytest.mark.parametrize(
        ("obj", "expected_fragment"),
        [
            ({"key": "value"}, b'"key"'),
            ([1, 2, 3], b"[1,2,3]"),
            ("hello", b'"hello"'),
            (42, b"42"),
            (True, b"true"),
            (None, b"null"),
        ],
    )
    def test_dumps_bytes(
        self, obj: JSONEncodable, expected_fragment: bytes
    ) -> None:
        """Test json_dumps_bytes serializes various types."""
        result = json_dumps_bytes(obj)

        assert isinstance(result, bytes)
        assert expected_fragment in result

    def test_dumps_str(self) -> None:
        """Test json_dumps_str returns a string."""
        result = json_dumps_str({"key": "value"})

        assert isinstance(result, str)
        assert '"key"' in result

    def test_loads_bytes(self) -> None:
        """Test json_loads deserializes bytes."""
        result = json_loads(b'{"key":"value"}')

        assert result == {"key": "value"}

    def test_loads_str(self) -> None:
        """Test json_loads also accepts str input."""
        result = json_loads('{"key":"value"}')

        assert result == {"key": "value"}

    @pytest.mark.parametrize(
        "obj",
        [
            {"id": 42, "name": "alice", "tags": [1, 2, 3]},
            [1, "two", None, True],
            "simple string",
        ],
    )
    def test_roundtrip(self, obj: JSONEncodable) -> None:
        """Test dumps/loads roundtrip preserves data."""
        result = json_loads(json_dumps_bytes(obj))

        assert result == obj


@dataclass
class _Point:
    x: int


class TestPlainDumps:
    """Tests for `json_dumps_plain_bytes`, which refuses non-JSON types."""

    def test_plain_values(self) -> None:
        """JSON types serialize to compact JSON, a tuple as an array."""
        obj = {"a": [1, 2.5, "x", None, True], "b": (1, 2)}

        assert (
            json_dumps_plain_bytes(obj)
            == b'{"a":[1,2.5,"x",null,true],"b":[1,2]}'
        )

    @pytest.mark.parametrize(
        "obj",
        [datetime(2025, 1, 1), _Point(1), {"at": datetime(2025, 1, 1)}],  # noqa: DTZ001
    )
    def test_refuses_non_json_types(self, obj: object) -> None:
        """A datetime or a dataclass raises instead of changing type."""
        with pytest.raises(TypeError):
            json_dumps_plain_bytes(obj)


class TestJsonDefault:
    """Tests for json_default (stdlib json fallback handler)."""

    def test_datetime_serialization(self) -> None:
        """Test datetime is serialized to ISO 8601."""
        dt = datetime(2025, 1, 1, 12, 0, 0)  # noqa: DTZ001

        result = json_default(dt)

        assert result == "2025-01-01T12:00:00"

    def test_unsupported_type_raises(self) -> None:
        """Test non-serializable types raise TypeError."""
        with pytest.raises(TypeError, match="not JSON serializable"):
            json_default(object())


class TestDatetimeSerialization:
    """Tests for datetime handling through the full serialization path."""

    def test_dumps_bytes_with_datetime_value(self) -> None:
        """Test that a dict containing datetime is serialized correctly."""
        dt = datetime(2025, 6, 15, 10, 30, 0)  # noqa: DTZ001
        obj = {"created_at": dt, "name": "alice"}

        result = json_dumps_bytes(obj)

        assert b"2025-06-15T10:30:00" in result
        assert b"alice" in result
