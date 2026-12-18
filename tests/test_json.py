"""Tests for shared JSON serialization utilities."""

from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import Enum
from typing import TYPE_CHECKING, Any
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from grelmicro._json import (
    json_default,
    json_dumps_bytes,
    json_dumps_plain_bytes,
    json_dumps_str,
    json_loads,
    json_loads_document,
)
from grelmicro.cache.serializers import JsonSerializer

if TYPE_CHECKING:
    from collections.abc import Callable

    from grelmicro._json import JSONEncodable


@dataclass
class _Point:
    x: int


@dataclass
class _Order:
    id: int
    _lock: object = field(default_factory=threading.Lock)


@dataclass
class _Ratio:
    value: float


class _Odd(Enum):
    NAN = math.nan


class _Colour(Enum):
    RED = "red"


class _Size(Enum):
    LARGE = 3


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
    def test_a_non_finite_token_reads_as_a_float(self, token: str) -> None:
        """A value an earlier release stored as `NaN` still reads back."""
        value = json_loads(f'{{"ratio": {token}}}')

        assert isinstance(value, dict)
        assert not math.isfinite(value["ratio"])

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            (
                UUID("0d8e5c3a-1f2b-4c5d-8e9f-0a1b2c3d4e5f"),
                '"0d8e5c3a-1f2b-4c5d-8e9f-0a1b2c3d4e5f"',
            ),
            (_Colour.RED, '"red"'),
            (_Size.LARGE, "3"),
            (date(2026, 12, 16), '"2026-12-16"'),
            (time(9, 30), '"09:30:00"'),
            (_Point(1), '{"x":1}'),
        ],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_value_orjson_wrote_is_written_the_same_way(
        self,
        dumps: Callable[[Any], bytes | str],
        value: object,
        written: str,
    ) -> None:
        """A UUID, an Enum, a date, a time and a dataclass are written as orjson wrote them."""
        result = dumps({"v": value})

        text = result.decode() if isinstance(result, bytes) else result
        assert text == f'{{"v":{written}}}'

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            (
                UUID("0d8e5c3a-1f2b-4c5d-8e9f-0a1b2c3d4e5f"),
                b'"0d8e5c3a-1f2b-4c5d-8e9f-0a1b2c3d4e5f"',
            ),
            (_Colour.RED, b'"red"'),
        ],
    )
    def test_plain_writes_a_uuid_and_an_enum(
        self, value: object, written: bytes
    ) -> None:
        """Plain JSON writes a UUID and an Enum as orjson did, and still refuses a datetime."""
        assert json_dumps_plain_bytes([value]) == b"[" + written + b"]"

    def test_a_non_finite_float_inside_a_dataclass_or_enum_is_null(
        self,
    ) -> None:
        """A non-finite float the default handler reaches is written as `null` too."""
        written = json_dumps_bytes({"p": _Ratio(math.nan), "e": _Odd.NAN})  # ty: ignore[invalid-argument-type]

        assert json_loads(written) == {"p": {"value": None}, "e": None}

    def test_plain_writes_an_enum_holding_nan_as_null(self) -> None:
        """Plain JSON writes an `Enum` holding a non-finite float as `null`."""
        assert json_dumps_plain_bytes([_Odd.NAN]) == b"[null]"

    def test_a_private_dataclass_field_is_left_out(self) -> None:
        """A field whose name starts with `_` is not written, as orjson left it out."""
        written = json_dumps_bytes({"order": _Order(1)})  # ty: ignore[invalid-argument-type]

        assert json_loads(written) == {"order": {"id": 1}}

    @pytest.mark.parametrize("first", [1, math.nan], ids=["number", "nan"])
    def test_a_circular_value_raises_type_error(self, first: float) -> None:
        """A value that holds itself raises `TypeError`, as orjson did, with or without a NaN."""
        looped: list[object] = [first]
        looped.append(looped)

        with pytest.raises(TypeError):
            json_dumps_str({"a": looped})  # ty: ignore[invalid-argument-type]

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


_STORED_TEXT = st.text(max_size=12) | st.sampled_from(
    ["\ud800", "a\udfffb", "\ud83d\ude00", "\ud800\ud800", "\u00e9", "\x00"]
)
"""Text that includes a lone surrogate, which an earlier release could store."""

_STORED = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | _STORED_TEXT,
    lambda inner: (
        st.lists(inner, max_size=4)
        | st.dictionaries(_STORED_TEXT, inner, max_size=4)
    ),
    max_leaves=12,
)
"""Values the standard library writes, as grelmicro stored them before."""


class TestReadsWhatAnEarlierReleaseWrote:
    """`json_loads` reads every document the standard library wrote."""

    @given(_STORED, st.booleans(), st.booleans())
    def test_a_stored_document_reads_as_the_standard_library_reads_it(
        self,
        value: object,
        ascii_only: bool,  # noqa: FBT001
        compact: bool,  # noqa: FBT001
    ) -> None:
        """Escaped or raw text, compact or spaced, NaN included."""
        written = json.dumps(
            value,
            ensure_ascii=ascii_only,
            separators=(",", ":") if compact else None,
        )
        if not ascii_only and _has_lone_surrogate(written):
            return
        expected = json.loads(written)

        assert _same(json_loads(written), expected)
        assert _same(json_loads(written.encode()), expected)

    def test_a_lone_surrogate_escape_reads_back(self) -> None:
        """An earlier release wrote a lone surrogate as an escape."""
        assert json_loads('{"name":"\\ud800"}') == {"name": "\ud800"}

    @pytest.mark.parametrize("document", ["", "{", '{"a":1}x', "[1,]", "﻿{}"])
    def test_a_document_that_is_not_json_raises_value_error(
        self, document: str
    ) -> None:
        """Every reader catches `ValueError`."""
        with pytest.raises(ValueError):  # noqa: PT011
            json_loads(document)


def _has_lone_surrogate(text: str) -> bool:
    """Whether `text` holds a lone surrogate, which UTF-8 cannot encode."""
    return any("\ud800" <= char <= "\udfff" for char in text)


def _same(found: object, expected: object) -> bool:
    """Compare JSON values, with NaN equal to NaN and ints and floats apart."""
    if isinstance(expected, float) and math.isnan(expected):
        return isinstance(found, float) and math.isnan(found)
    if type(found) is not type(expected):
        return False
    if isinstance(expected, dict) and isinstance(found, dict):
        return found.keys() == expected.keys() and all(
            _same(found[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list) and isinstance(found, list):
        return len(found) == len(expected) and all(
            _same(a, b) for a, b in zip(found, expected, strict=True)
        )
    return found == expected


class TestReadsARawLoneSurrogate:
    """A str can hold a lone surrogate, such as an environment value."""

    def test_a_str_with_a_raw_lone_surrogate_reads_back(self) -> None:
        """Python decodes an undecodable byte in `os.environ` this way."""
        assert json_loads('{"a":"\udcff"}') == {"a": "\udcff"}


class TestReadsAFetchedDocument:
    """`json_loads_document` reads a document fetched from the network."""

    @pytest.mark.parametrize(
        "encoded",
        [
            b'{"keys":[]}',
            b'\xef\xbb\xbf{"keys":[]}',
            '{"keys":[]}'.encode("utf-16"),
            '{"keys":[]}'.encode("utf-16-le"),
            '{"keys":[]}'.encode("utf-16-be"),
            '{"keys":[]}'.encode("utf-32"),
        ],
        ids=[
            "utf-8",
            "utf-8-bom",
            "utf-16",
            "utf-16-le",
            "utf-16-be",
            "utf-32",
        ],
    )
    def test_every_encoding_json_allows_reads(self, encoded: bytes) -> None:
        """RFC 8259 text, with a BOM or in UTF-16 or UTF-32, as before."""
        assert json_loads_document(encoded) == {"keys": []}

    @pytest.mark.parametrize(
        "document",
        [
            b'{"keys":[],"x":"\\ud800"}',
            b'{"keys":[],"x":' + b"[" * 300 + b"]" * 300 + b"}",
            b'{"keys":[],"x":"\xed\xa0\x80"}',
        ],
        ids=["lone-surrogate", "deep", "raw-surrogate-bytes"],
    )
    def test_a_document_pydantic_core_refuses_reads_as_before(
        self, document: bytes
    ) -> None:
        """A lone surrogate escape or deep nesting reads as 0.45.7 read it."""
        assert json_loads_document(document) == json.loads(document)

    @pytest.mark.parametrize(
        "document",
        [b'{"a":1}x', b"\xff\xfe\xfd"],
        ids=["trailing", "not-text"],
    )
    def test_a_document_that_is_not_json_raises_value_error(
        self, document: bytes
    ) -> None:
        """Text that is not one JSON document is refused."""
        with pytest.raises(ValueError):  # noqa: PT011
            json_loads_document(document)
