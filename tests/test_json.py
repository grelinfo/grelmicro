"""Tests for shared JSON serialization utilities."""

from __future__ import annotations

import collections.abc
import contextvars
import functools
import gc
import json
import math
import operator
import sys
import threading
import time as time_module
import warnings
import weakref
from collections import (
    Counter,
    OrderedDict,
    UserDict,
    defaultdict,
    deque,
    namedtuple,
)
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, is_dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from decimal import Decimal
from enum import Enum, EnumType, IntEnum, StrEnum
from fractions import Fraction
from ipaddress import IPv4Address
from pathlib import Path
from re import Pattern
from types import GenericAlias, MappingProxyType, SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    NamedTuple,
    Self,
    TextIO,
    cast,
    overload,
)
from unittest.mock import patch
from uuid import UUID

import pytest
from annotated_types import BaseMetadata, Gt
from hypothesis import given
from hypothesis import strategies as st
from pydantic import (
    AnyUrl,
    Base64Bytes,
    BaseModel,
    ByteSize,
    ConfigDict,
    Field,
    Json,
    PlainSerializer,
    RootModel,
    SecretStr,
    SerializeAsAny,
    WrapSerializer,
    computed_field,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic.dataclasses import rebuild_dataclass
from pydantic_core import (
    CoreSchema,
    SchemaSerializer,
    core_schema,
    from_json,
    to_json,
)

from grelmicro import _json
from grelmicro._deprecation import json_write
from grelmicro._json import (
    CIRCULAR,
    finite,
    json_default,
    json_dumps_bytes,
    json_dumps_plain_bytes,
    json_dumps_str,
    json_loads,
    json_loads_document,
    public_view,
    runs_user_code,
    types_in,
)
from grelmicro.cache.serializers import JsonSerializer
from grelmicro.errors import Grelmicro047Warning
from grelmicro.task._protocol import JOB_LOST, JOB_NOT_STARTED, JOB_TIMED_OUT
from grelmicro.task.redis import _LUA_JOB
from tests._future import assert_future_warning
from tests._warnings import (
    first_warning,
    recorded_warnings,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import GetCoreSchemaHandler

    from grelmicro._json import JSONEncodable


@dataclass
class _Point:
    x: int


_SHARED_LIST: Final = [1]
"""A list held twice by one value."""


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


def _released_dumps(obj: object, default: Callable[[object], object]) -> str:
    """Write `obj` exactly as the 0.45.7 helpers wrote it."""
    try:
        return json.dumps(
            obj, separators=(",", ":"), allow_nan=False, default=default
        )
    except ValueError as error:
        if "Circular reference" in str(error):
            raise TypeError(str(error)) from error
        return json.dumps(
            finite(obj), separators=(",", ":"), allow_nan=False, default=default
        )


def _released_plain_default(obj: object) -> object:
    """Encode a UUID and an Enum, as 0.45.7 plain JSON did, else raise."""
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return finite(obj.value)
    msg = f"Type is not JSON serializable: {type(obj).__name__}"
    raise TypeError(msg)


class _Flag(IntEnum):
    ON = 1


class _Word(StrEnum):
    YES = "yes"


@dataclass
class _Box:
    value: object
    _secret: object = None


@dataclass
class _Secret:
    id: int
    _token: str = "hunter2"


@pydantic_dataclass
class _Computed:
    x: int
    _hidden: int = 3

    @computed_field
    @property
    def doubled(self) -> int:
        """Twice `x`."""
        return self.x * 2


@pydantic_dataclass(
    config=ConfigDict(serialize_by_alias=True, validate_by_name=True)
)
class _Aliased:
    full_name: str = Field(alias="fullName")


@pydantic_dataclass(config=ConfigDict(validate_by_name=True))
class _Named:
    full_name: str = Field(alias="fullName")


class _Model(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True)

    full_name: str = Field(alias="fullName")


_REFUSED = st.sampled_from(
    [{1}, frozenset({2}), b"x", bytearray(b"y"), Decimal("1.5"), 1j]
)
"""Values 0.45.7 refused to write."""

_WRITERS: dict[
    str, tuple[Callable[[Any], bytes | str], Callable[[object], object]]
] = {
    "bytes": (json_dumps_bytes, json_default),
    "plain": (json_dumps_plain_bytes, _released_plain_default),
    "str": (json_dumps_str, json_default),
}
"""Each writer, with the default 0.45.7 gave it."""


_TEXT = st.text(max_size=8) | st.sampled_from(
    ["\ud800", "a\udfffb", "\ud83d\ude00", "\u00e9", "\x00", "\u2028"]
)
"""Text with a lone surrogate, raw non-ASCII and control characters."""

_KEYS = (
    _TEXT
    | st.none()
    | st.booleans()
    | st.integers()
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.sampled_from([_Flag.ON, _Word.YES])
)
"""Every key type the standard library writes."""

_PLAIN_LEAVES = (
    st.none()
    | st.booleans()
    | st.integers()
    | st.integers(min_value=2**63, max_value=2**200)
    | st.floats()
    | _TEXT
    | st.uuids()
    | st.sampled_from([_Colour.RED, _Size.LARGE, _Odd.NAN, _Flag.ON, _Word.YES])
)
"""Values `json_dumps_plain_bytes` writes in 0.45.7."""

_TIMEZONES = st.none() | st.sampled_from(
    [UTC, timezone(timedelta(hours=2)), timezone(timedelta(minutes=-90))]
)


@pydantic_dataclass
class _Mixed:
    x: int = 0


def _mixed(value: object) -> _Mixed:
    """Return a `_Mixed` whose `x` was set to `value` after it was built."""
    mixed = _Mixed()
    mixed.x = value  # ty: ignore[invalid-assignment]
    return mixed


_MIXED = st.builds(
    _mixed,
    st.booleans()
    | st.integers(-3, 3)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.none(),
)
"""A pydantic dataclass whose int field holds a bool, an int, a float or None."""

_LEAVES = (
    _PLAIN_LEAVES
    | st.dates()
    | st.times(timezones=_TIMEZONES)
    | st.datetimes(timezones=_TIMEZONES)
    | _MIXED
)
"""Values `json_dumps_bytes` and `json_dumps_str` write in 0.45.7."""


def _nested(leaves: st.SearchStrategy[object], *, boxes: bool) -> Any:  # noqa: ANN401
    """Nest `leaves` in lists, tuples, dicts and, with `boxes`, dataclasses."""

    def extend(inner: st.SearchStrategy[object]) -> st.SearchStrategy[object]:
        containers = (
            st.lists(inner, max_size=3)
            | st.lists(inner, max_size=3).map(tuple)
            | st.dictionaries(_KEYS, inner, max_size=3)
        )
        if boxes:
            containers |= st.builds(_Box, inner, inner)
        return containers

    return st.recursive(leaves, extend, max_leaves=10)


def _quiet[T](write: Callable[[], T]) -> T:
    """Return what `write` returns, with `Grelmicro047Warning` ignored."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Grelmicro047Warning)
        return write()


def _warned(write: Callable[[], object]) -> list[str]:
    """Return the message of each `Grelmicro047Warning` `write` emits."""
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        write()
    return [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, Grelmicro047Warning)
    ]


_KINDS: tuple[str, ...] = (
    "utc",
    "offset-seconds",
    "none-key",
    "pydantic-dataclass",
)
"""Every kind of value whose JSON changes in 0.47.0."""


def _neutral_time(value: datetime | time, kind: str) -> object:
    """Return `value`, or its 0.45.7 text when its offset is of `kind`."""
    offset = value.utcoffset()
    utc = offset is not None and not offset
    seconds = offset is not None and bool(offset % timedelta(minutes=1))
    if (kind == "utc" and utc) or (kind == "offset-seconds" and seconds):
        return value.isoformat()
    return value


def _neutral(value: object, kind: str) -> object:
    """Return `value` with each value of `kind` replaced by what 0.45.7 wrote for it."""
    if isinstance(value, datetime | time):
        return _neutral_time(value, kind)
    if isinstance(value, dict):
        return {
            ("null" if key is None and kind == "none-key" else key): _neutral(
                item, kind
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [_neutral(item, kind) for item in value]
    if isinstance(value, _Box):
        return _Box(_neutral(value.value, kind), value._secret)
    if isinstance(value, _Mixed) and kind == "pydantic-dataclass":
        return {"x": value.x}
    return value


def _kinds_that_change(value: object) -> set[str]:
    """Return each kind whose values make 0.47.0 write `value` differently.

    A kind counts when writing `value` with that kind put back in its 0.45.7
    form changes what 0.47.0 writes. None of them when `to_json` cannot
    write it, such as a lone surrogate, which keeps the standard library.
    """

    def written(item: object) -> object:
        return json.loads(
            to_json(public_view(item, quiet=True), inf_nan_mode="null")
        )

    try:
        after = written(value)
    except ValueError:
        return set()
    return {
        kind
        for kind in _KINDS
        if not _same(written(_neutral(value, kind)), after)
    }


class TestWritesWhatAnEarlierReleaseWrote:
    """Every value 0.45.7 wrote reads back equal, warning where 0.47.0 differs.

    Transitional: removed in 0.48.0 with the transitional section of `grelmicro._json`, along
    with the helpers above it in this file that only it uses.
    """

    @given(_nested(_LEAVES, boxes=True))
    def test_json_dumps_bytes(self, value: object) -> None:
        """The writer of cached values, health and error bodies."""
        expected = json.loads(_released_dumps(value, json_default))

        written = _quiet(lambda: json_dumps_bytes(value))  # ty: ignore[invalid-argument-type]

        assert _same(json_loads(written), expected)

    @given(_nested(_LEAVES, boxes=True))
    def test_json_dumps_str(self, value: object) -> None:
        """The writer of outbox payloads, job data and config values."""
        expected = json.loads(_released_dumps(value, json_default))

        written = _quiet(lambda: json_dumps_str(value))  # ty: ignore[invalid-argument-type]

        assert _same(json_loads(written), expected)
        assert written.isascii()

    @given(_nested(_PLAIN_LEAVES, boxes=False))
    def test_json_dumps_plain_bytes(self, value: object) -> None:
        """The writer of values a `TTLCache` stores with no serializer."""
        expected = json.loads(_released_dumps(value, _released_plain_default))

        written = _quiet(lambda: json_dumps_plain_bytes(value))

        assert _same(json_loads(written), expected)

    @given(_nested(_LEAVES, boxes=True))
    def test_warns_exactly_when_0_47_reads_back_differently(
        self, value: object
    ) -> None:
        """The warned kinds are exactly the kinds whose JSON changes in 0.47.0."""
        messages = {json_write(kind).message: kind for kind in _KINDS}

        warned = _warned(lambda: json_dumps_bytes(value))  # ty: ignore[invalid-argument-type]

        assert {messages[message] for message in warned} == (
            _kinds_that_change(value)
        )

    @given(
        _nested(_LEAVES | _REFUSED, boxes=True),
        st.sampled_from(["bytes", "plain", "str"]),
    )
    def test_refuses_exactly_what_0_45_7_refused(
        self, value: object, writer: str
    ) -> None:
        """A value 0.45.7 refused raises the same error, and any other is written."""
        dumps, default = _WRITERS[writer]
        try:
            _released_dumps(value, default)
        except (TypeError, ValueError) as error:
            with pytest.raises(type(error)):
                _quiet(lambda: dumps(value))
        else:
            _quiet(lambda: dumps(value))

    @pytest.mark.parametrize(
        "value",
        [
            {1, 2},
            frozenset({3}),
            b"raw",
            bytearray(b"raw"),
            timedelta(days=1),
            Decimal("1.5"),
            Path("/srv/x"),
            1 + 2j,
            _Model(fullName="x"),
            {(1, 2): 3},
        ],
        ids=repr,
    )
    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_value_0_45_7_refused_still_raises(
        self, dumps: Callable[[Any], bytes | str], value: object
    ) -> None:
        """A set, bytes, a Decimal, a model or a tuple key raises `TypeError`, as before."""
        with pytest.raises(TypeError):
            dumps({"v": value})

    @pytest.mark.parametrize("first", ["set", "nan"])
    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_non_finite_key_raises_whatever_comes_first(
        self, dumps: Callable[[Any], bytes | str], first: str
    ) -> None:
        """A NaN key next to a set raises what comes first, as in 0.45.7."""
        items: list[tuple[object, object]] = [("s", {1}), (math.nan, 1)]
        value = dict(items if first == "set" else items[::-1])

        with pytest.raises(TypeError if first == "set" else ValueError):
            dumps(value)

    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_value_with_no_json_form_still_raises(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """A value `pydantic_core` cannot write raises `TypeError`, as before."""
        with pytest.raises(TypeError, match="not JSON serializable"):
            dumps({"v": object()})

    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_non_finite_float_key_still_raises(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """JSON has no form for a NaN key, so it raises `ValueError`, as before."""
        with pytest.raises(ValueError):  # noqa: PT011
            dumps({math.nan: 1})

    def test_written_by_pydantic_core(self) -> None:
        """Bytes hold raw UTF-8, as `pydantic_core` writes it."""
        value = {"name": "Zoë", "at": datetime(2026, 1, 2)}  # noqa: DTZ001

        assert json_dumps_bytes(value) == (
            '{"name":"Zoë","at":"2026-01-02T00:00:00"}'.encode()
        )

    def test_a_str_is_written_in_ascii(self) -> None:
        """The str a SQL column stores escapes text outside ASCII, as 0.45.7 did."""
        assert json_dumps_str({"name": "Zoë 😀"}) == (
            '{"name":"Zo\\u00eb \\ud83d\\ude00"}'
        )

    def test_written_with_pydantic_core(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every helper hands the value to `pydantic_core.to_json`."""
        seen: list[object] = []

        def spy(value: object, **options: Any) -> bytes:  # noqa: ANN401
            seen.append(value)
            return to_json(value, **options)

        monkeypatch.setattr(_json, "to_json", spy)

        json_dumps_bytes([1])
        json_dumps_plain_bytes([2])
        json_dumps_str([3])

        assert seen == [[1], [2], [3]]

    def test_a_lone_surrogate_is_written_as_before(self) -> None:
        """`pydantic_core` cannot write a lone surrogate, so the standard library does, silently."""
        assert json_dumps_str({"name": "\ud800é"}) == (
            '{"name":"\\ud800\\u00e9"}'
        )

    @pytest.mark.parametrize(
        ("kind", "value", "kept", "plain"),
        [
            (
                "utc",
                datetime(2026, 1, 2, tzinfo=UTC),
                '"2026-01-02T00:00:00+00:00"',
                datetime(2026, 1, 2, tzinfo=UTC).isoformat(),
            ),
            ("utc", time(9, 30, tzinfo=UTC), '"09:30:00+00:00"', "09:30:00Z"),
            (
                "offset-seconds",
                datetime(2026, 1, 2, tzinfo=timezone(timedelta(seconds=30))),
                '"2026-01-02T00:00:00+00:00:30"',
                "2026-01-02T00:00:00+00:00:30",
            ),
            ("none-key", {None: 1}, '{"null":1}', {"null": 1}),
            (
                "pydantic-dataclass",
                _Computed(1),
                '{"x":1}',
                {"x": 1, "doubled": 2},
            ),
            (
                "pydantic-dataclass",
                _Aliased(fullName="x"),
                '{"full_name":"x"}',
                {"fullName": "x"},
            ),
        ],
    )
    def test_a_value_that_reads_back_differently_in_0_47_warns(
        self, kind: str, value: object, kept: str, plain: object
    ) -> None:
        """The value keeps its 0.45.7 form and warns, and plain JSON data does not warn."""
        entry = json_write(kind)
        written: list[str] = []

        assert_future_warning(
            entry,
            default=lambda: written.append(json_dumps_str([value])),  # ty: ignore[invalid-argument-type]
            explicit=lambda: json_dumps_str([plain]),  # ty: ignore[invalid-argument-type]
        )
        assert written == [f"[{kept}]"]
        assert entry.category is Grelmicro047Warning

    def test_the_warning_reports_the_callers_line(self) -> None:
        """The warning points at the line that asked for the write."""
        with pytest.warns(Grelmicro047Warning) as caught:
            json_dumps_str({None: 1})  # ty: ignore[invalid-argument-type]

        assert first_warning(caught, Grelmicro047Warning).filename == __file__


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


class TestIdentityBytes:
    """Bytes compared across replicas stay what 0.45.7 wrote."""

    def test_the_redis_job_script_quotes_its_errors_as_before(self) -> None:
        """The job script, and so its SHA, holds the same error strings."""
        for error in (JOB_LOST, JOB_NOT_STARTED, JOB_TIMED_OUT):
            assert f"= {json.dumps(error)}" in _LUA_JOB


class TestNeverWritesAPrivateField:
    """A dataclass field named with a leading `_` is never written."""

    @pytest.mark.parametrize(
        "neighbour",
        [1, datetime(2026, 1, 2, tzinfo=UTC), UUID(int=1), "\ud800"],
        ids=["number", "utc", "uuid", "surrogate"],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_token_field_stays_out(
        self, dumps: Callable[[Any], bytes | str], neighbour: object
    ) -> None:
        """The token stays out whatever sits next to it."""
        written = _quiet(lambda: dumps({"n": neighbour, "s": _Secret(1)}))

        text = written.decode() if isinstance(written, bytes) else written
        assert "_token" not in text
        assert "hunter2" not in text

    def test_a_pydantic_dataclass_leaves_its_private_field_out(self) -> None:
        """The view 0.47.0 writes leaves the `_` field out too."""
        assert public_view([_Computed(1)]) == [{"x": 1, "doubled": 2}]

    def test_a_plain_dataclass_reads_as_its_public_fields(self) -> None:
        """The view a plain dataclass gets holds its public fields only."""
        assert public_view({"s": _Secret(1)}) == {"s": {"id": 1}}


class TestModelAliases:
    """A pydantic object is viewed as its own `model_dump_json()` writes it."""

    def test_serialize_by_alias_decides(self) -> None:
        """`serialize_by_alias=True` writes the alias, the default the name."""
        assert public_view(_Aliased(fullName="x")) == {"fullName": "x"}
        assert public_view(_Named(fullName="x")) == {"full_name": "x"}

    def test_matches_model_dump_json(self) -> None:
        """A model reads as its own `model_dump_json()`."""
        model = _Model(fullName="x")

        assert public_view(model) == json.loads(model.model_dump_json())


@dataclass
class _Holder:
    inner: object


@pydantic_dataclass
class _PydanticHolder:
    inner: Any


@pydantic_dataclass
class _TypedHolder:
    inner: _Secret


class _ModelHolder(BaseModel):
    inner: Any


class _ComputedHolder(BaseModel):
    held: Any = Field(exclude=True)

    @computed_field
    @property
    def inner(self) -> Any:  # noqa: ANN401
        """The held value, written as a computed field."""
        return self.held


class _SerializedHolder(BaseModel):
    shown: int = 0
    held: Any = Field(default=None, exclude=True)

    @field_serializer("shown")
    def show(self, _value: int) -> Any:  # noqa: ANN401
        """Write the held value in place of `shown`."""
        return self.held


class _AnnotatedHolder(BaseModel):
    inner: Annotated[Any, PlainSerializer(lambda value: value)]


class _AliasedComputed(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    id: int = Field(serialization_alias="_id")

    @computed_field
    @property
    def twice(self) -> int:
        """Twice `id`."""
        return self.id * 2


class _MadeUpKey(BaseModel):
    x: int

    @model_serializer
    def show(self) -> dict[str, int]:
        """Write `x` under a made up `_x` key."""
        return {"_x": self.x}


class _WrappedHolder(BaseModel):
    inner: Annotated[Any, WrapSerializer(lambda value, _handler: value)]


class _ModelSerializedHolder(BaseModel):
    held: Any

    @model_serializer
    def show(self) -> dict[str, Any]:
        """Write the held value under `inner`."""
        return {"inner": self.held}


@pydantic_dataclass
class _ComputedDataclass:
    held: Any

    @computed_field
    @property
    def inner(self) -> Any:  # noqa: ANN401
        """The held value, written as a computed field."""
        return self.held


@pydantic_dataclass
class _SerializedDataclass:
    held: Any

    @field_serializer("held")
    def show(self, value: Any) -> Any:  # noqa: ANN401
        """Write the held value as it is."""
        return value


@dataclass(eq=False)
class _Hashed:
    inner: object


@dataclass(frozen=True)
class _FrozenSecret:
    id: int
    _token: str = "hunter2"


class _ReadOnly(Mapping[str, object]):
    """A `Mapping` that is not a dict."""

    def __init__(self, items: dict[str, object]) -> None:
        self._items = items

    def __getitem__(self, key: str) -> object:
        return self._items[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)


class _Row(Sequence[object]):
    """A `Sequence` that is not a list."""

    def __init__(self, items: list[object]) -> None:
        self._items = items

    @overload
    def __getitem__(self, index: int) -> object: ...
    @overload
    def __getitem__(self, index: slice) -> Sequence[object]: ...
    def __getitem__(self, index: int | slice) -> object:
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)


def _wrappers() -> list[Callable[[object], object]]:
    """Every way grelmicro builds the view of a value that holds another."""
    return [
        _Holder,
        lambda inner: _PydanticHolder(inner=inner),
        lambda inner: _ModelHolder(inner=inner),
        lambda inner: {"k": inner},
        lambda inner: [inner],
        lambda inner: (inner,),
        lambda inner: Enum("_Held", {"VALUE": inner}).VALUE,
        lambda inner: {_Hashed(inner)},
        lambda inner: frozenset({_Hashed(inner)}),
        lambda inner: _ReadOnly({"k": inner}),
        lambda inner: _Row([inner]),
        lambda inner: deque([inner]),
        lambda inner: {"k": inner}.values(),
        lambda inner: {"k": inner}.items(),
        lambda inner: SimpleNamespace(k=inner),
    ]


def _all_wrappers() -> list[Callable[[object], object]]:
    """Every way a value can hold another, code of its own included."""
    return [
        *_wrappers(),
        lambda inner: _ComputedHolder(held=inner),
        lambda inner: _SerializedHolder(held=inner),
        lambda inner: _AnnotatedHolder(inner=inner),
        lambda inner: _ComputedDataclass(held=inner),
        lambda inner: _SerializedDataclass(held=inner),
        lambda inner: _ModelSerializedHolder(held=inner),
        lambda inner: _WrappedHolder(inner=inner),
    ]


_NESTINGS = [
    pytest.param(outer, inner, id=f"{i}-{j}")
    for i, outer in enumerate(_wrappers())
    for j, inner in enumerate(_wrappers())
]

_ALL_NESTINGS = [
    pytest.param(outer, inner, id=f"{i}-{j}")
    for i, outer in enumerate(_all_wrappers())
    for j, inner in enumerate(_all_wrappers())
]


class TestNeverWritesAPrivateFieldAtAnyDepth:
    """No `_` field of any dataclass is written, however deep it sits."""

    @pytest.mark.parametrize(("outer", "inner"), _NESTINGS)
    def test_the_0_47_view_leaves_every_token_out(
        self,
        outer: Callable[[object], object],
        inner: Callable[[object], object],
    ) -> None:
        """The view 0.47.0 writes holds no token, or refuses, through any two wrappers."""
        value = outer(inner(_Secret(1)))
        try:
            written = to_json(public_view(value))
        except TypeError, ValueError:
            return

        assert b"_token" not in written
        assert b"hunter2" not in written

    @pytest.mark.parametrize(("outer", "inner"), _ALL_NESTINGS)
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_the_0_46_writer_leaves_every_token_out(
        self,
        dumps: Callable[[Any], bytes | str],
        outer: Callable[[object], object],
        inner: Callable[[object], object],
    ) -> None:
        """What 0.46 writes holds no token, or the value is refused as before."""
        value = outer(inner(_Secret(1)))
        try:
            written = _quiet(lambda: dumps(value))
        except TypeError:
            return

        text = written.decode() if isinstance(written, bytes) else written
        assert "_token" not in text
        assert "hunter2" not in text

    @pytest.mark.parametrize(
        "holder",
        [
            lambda: _ComputedHolder(held={"id": 1}),
            lambda: _SerializedHolder(held=[{"id": 1}]),
            lambda: _ModelSerializedHolder(held={"id": 1}),
        ],
    )
    def test_the_0_47_view_writes_what_code_returns_without_a_private_key(
        self, holder: Callable[[], BaseModel]
    ) -> None:
        """What a computed field or a serializer returns is written when it holds no `_` key."""
        assert b'"id":1' in to_json(public_view(holder()))

    @pytest.mark.parametrize(
        "holder",
        [
            lambda: _ComputedHolder(held=_Secret(1)),
            lambda: _SerializedHolder(held=[_Secret(1)]),
            lambda: _ModelSerializedHolder(held=_Secret(1)),
            lambda: _WrappedHolder(inner=_Secret(1)),
            lambda: _MadeUpKey(x=1),
        ],
    )
    def test_the_0_47_view_writes_what_pydantic_writes_for_code_of_its_own(
        self, holder: Callable[[], BaseModel]
    ) -> None:
        """What a computed field or a serializer returns is written as pydantic writes it."""
        model = holder()

        assert public_view(model) == json.loads(model.model_dump_json())

    def test_the_0_47_view_keeps_an_alias_with_a_leading_underscore(
        self,
    ) -> None:
        """A field aliased `_id` on a model with a computed field is written."""
        assert public_view(_AliasedComputed(id=1)) == {"_id": 1, "twice": 2}

    def test_the_0_47_view_leaves_a_deep_token_out(self) -> None:
        """A plain dataclass deep outside any pydantic object loses its `_` field."""
        value = {"k": _deep(_Holder(_Secret(1)), 50)}

        assert b"hunter2" not in to_json(public_view(value))

    def test_a_typed_pydantic_field_leaves_the_token_out(self) -> None:
        """A field typed as the dataclass leaves its token out too."""
        assert public_view(_TypedHolder(inner=_Secret(1))) == {
            "inner": {"id": 1}
        }


class TestRefusesWhat0457RefusedInsideADataclass:
    """A dataclass holding what 0.45.7 refused still raises.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize(
        "value", [_Model(fullName="x"), Decimal("1.5"), {1}], ids=repr
    )
    def test_a_refused_value_in_a_dataclass_raises(self, value: object) -> None:
        """A model, a Decimal or a set inside a dataclass raises `TypeError`."""
        with pytest.raises(TypeError):
            json_dumps_bytes(_Holder(value))  # ty: ignore[invalid-argument-type]

    def test_a_pydantic_dataclass_in_a_dataclass_is_written_as_before(
        self,
    ) -> None:
        """0.45.7 wrote it as its fields, and so does 0.46."""
        written = _quiet(lambda: json_dumps_str(_Holder(_Computed(1))))  # ty: ignore[invalid-argument-type]

        assert written == '{"inner":{"x":1}}'

    @pytest.mark.parametrize(
        "key",
        [
            UUID(int=1),
            date(2026, 1, 2),
            datetime(2026, 1, 2),  # noqa: DTZ001
            time(9),
            _Colour.RED,
        ],
        ids=repr,
    )
    @pytest.mark.parametrize(
        "dumps", [json_dumps_bytes, json_dumps_plain_bytes, json_dumps_str]
    )
    def test_a_key_0_45_7_refused_still_raises(
        self, dumps: Callable[[Any], bytes | str], key: object
    ) -> None:
        """A UUID, date, time or plain `Enum` key raises `TypeError`, as before."""
        with pytest.raises(TypeError):
            dumps({key: 1, "id": UUID(int=2)})

    @pytest.mark.parametrize("key", [_Flag.ON, _Word.YES], ids=repr)
    def test_a_str_or_int_enum_key_is_written(self, key: Enum) -> None:
        """A str or int `Enum` key is written as its value, as before."""
        value: dict[Any, Any] = {key: UUID(int=2)}

        assert json_dumps_str(value) == (
            f'{{"{key.value}":"00000000-0000-0000-0000-000000000002"}}'
        )


class TestKeepsAPrivateKeyThePydanticSerializerDidNotTouch:
    """A `_` key a model holds as data stays."""

    def test_a_data_key_under_a_serializer_of_its_own_stays(self) -> None:
        """A model with a serializer of its own keeps an `_id` data key."""
        assert public_view(_SerializedHolder(shown=1, held={"_id": 7})) == {
            "shown": {"_id": 7}
        }

    def test_a_dict_field_keeps_its_underscore_key(self) -> None:
        """A dict field with an `_id` key is written whole."""
        assert public_view(_ModelHolder(inner={"_id": 1})) == {
            "inner": {"_id": 1}
        }


_CALLS: list[int] = []
"""Each call of `_Counted.doubled`."""


@pydantic_dataclass
class _Counted:
    x: int

    @computed_field
    @property
    def doubled(self) -> int:
        """Twice `x`, counting each call."""
        _CALLS.append(self.x)
        return self.x * 2


@pydantic_dataclass
class _Raising:
    x: int

    @computed_field
    @property
    def broken(self) -> int:
        """Raise, as a computed field may."""
        msg = "broken"
        raise RuntimeError(msg)


class TestRunsNoUserCodeIn046:
    """0.46 never runs a computed field or a serializer of its own.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_computed_field_is_not_called(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """Writing a pydantic dataclass calls none of its computed fields."""
        _CALLS.clear()

        with pytest.warns(Grelmicro047Warning):
            written = dumps({"v": _Counted(2)})

        text = written.decode() if isinstance(written, bytes) else written
        assert text == '{"v":{"x":2}}'
        assert _CALLS == []

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_computed_field_that_raises_is_written_as_before(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """0.45.7 never read it, so the value is written and warns."""
        with pytest.warns(Grelmicro047Warning):
            written = dumps({"v": _Raising(3)})

        text = written.decode() if isinstance(written, bytes) else written
        assert text == '{"v":{"x":3}}'

    def test_a_0_47_form_that_raises_is_written_as_before(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An error while building the 0.47.0 form writes the 0.45.7 bytes."""

        def broken(_value: object) -> object:
            msg = "broken"
            raise RuntimeError(msg)

        monkeypatch.setattr(_json, "public_view", broken)

        with pytest.warns(Grelmicro047Warning):
            written = json_dumps_str({"v": _Named(fullName="x")})  # ty: ignore[invalid-argument-type]

        assert written == '{"v":{"full_name":"x"}}'


@dataclass
class _Lazy:
    x: int
    _cache: int = field(init=False)


class _Text(str):
    __slots__ = ()


class _Pair(NamedTuple):
    left: object
    right: object


def _deep(value: object, depth: int = 600) -> object:
    """Return `value` inside `depth` lists, deeper than the fast walk looks."""
    for _ in range(depth):
        value = [value]
    return value


class TestAnUnsetPrivateFieldOnTheSlowPath:
    """A dataclass with an unset `_` field is written as 0.45.7 wrote it.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize(
        "value",
        [
            {"s": "\ud800", "v": _Lazy(1)},
            {_Text("k"): _Lazy(1)},
            {"v": _Text("t"), "w": _Lazy(1)},
            OrderedDict(v=_Lazy(1)),
            _Pair(_Lazy(1), 2),
            _deep(_Lazy(1)),
        ],
        ids=[
            "surrogate",
            "str-key",
            "str-value",
            "dict-subclass",
            "namedtuple",
            "deep",
        ],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_writes_it(
        self, dumps: Callable[[Any], bytes | str], value: object
    ) -> None:
        """It is written, and reads back as 0.45.7 wrote it."""
        expected = json.loads(_released_dumps(value, json_default))

        written = _quiet(lambda: dumps(value))

        assert json.loads(written) == expected


class TestAnEnumIsItsValue:
    """An `Enum` is looked at as its value."""

    def test_the_0_47_view_leaves_the_token_out(self) -> None:
        """A dataclass held in an `Enum` loses its `_` field."""
        held = Enum("_Held", {"SECRET": _Secret(1)})

        assert public_view({"v": held.SECRET}) == {"v": {"id": 1}}

    def test_a_computed_field_in_an_enum_is_not_called(self) -> None:
        """0.46 never calls a computed field, even inside an `Enum`."""
        _CALLS.clear()
        held = Enum("_Held", {"COUNTED": _Counted(2)})

        with pytest.warns(Grelmicro047Warning):
            written = json_dumps_str({"v": held.COUNTED})  # ty: ignore[invalid-argument-type]

        assert written == '{"v":{"x":2}}'
        assert _CALLS == []


class TestWritesADeepValueAs0457:
    """A value nested far deeper than the checks look is written as 0.45.7 wrote it.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("depth", [1_500, 10_000])
    @pytest.mark.parametrize("writer", ["bytes", "plain", "str"])
    def test_the_bytes_match(self, writer: str, depth: int) -> None:
        """The bytes equal what 0.45.7 wrote, and nothing warns."""
        dumps, default = _WRITERS[writer]
        value = _deep({"name": "Zoë", "at": UUID(int=1)}, depth)

        written = dumps(value)

        text = written.decode() if isinstance(written, bytes) else written
        assert text == _released_dumps(value, default)


class TestWalksEveryContainerByProtocol:
    """The private-field rule looks inside any mapping, set or sequence."""

    @pytest.mark.parametrize(
        ("value", "view"),
        [
            ({"a": frozenset({_FrozenSecret(1)})}, {"a": [{"id": 1}]}),
            ({_FrozenSecret(1)}, [{"id": 1}]),
            (_ReadOnly({"a": _Secret(1)}), {"a": {"id": 1}}),
            (_Row([_Secret(1)]), [{"id": 1}]),
            (deque([_Secret(1)]), [{"id": 1}]),
            ({"a": _Secret(1)}.values(), [{"id": 1}]),
            ({"a": _Secret(1)}.items(), [["a", {"id": 1}]]),
            (SimpleNamespace(a=_Secret(1)), {"a": {"id": 1}}),
        ],
        ids=[
            "frozenset",
            "set",
            "mapping",
            "sequence",
            "deque",
            "values",
            "items",
            "namespace",
        ],
    )
    def test_the_view_holds_public_fields_only(
        self, value: object, view: object
    ) -> None:
        """Each container becomes a dict or a list of public fields."""
        assert public_view(value) == view

    @pytest.mark.parametrize(
        "value",
        [
            _ModelHolder(inner={_Hashed(_Secret(1))}),
            _ModelHolder(inner=frozenset({_FrozenSecret(1)})),
            _ModelHolder(inner=deque([_Secret(1)])),
            {_FrozenSecret(1): 1},
            {(1, _FrozenSecret(1)): 1},
            (item for item in [_Secret(1)]),
            [iter([_Secret(1)])],
        ],
        ids=[
            "model-set",
            "model-frozenset",
            "model-deque",
            "key",
            "tuple-key",
            "generator",
            "iterator",
        ],
    )
    def test_what_nobody_can_vouch_for_is_refused(self, value: object) -> None:
        """A set in a model, a dataclass key or an iterator raises `TypeError`."""
        with pytest.raises(TypeError, match="Cannot tell"):
            public_view(value)

    @pytest.mark.parametrize(
        "value",
        [
            _ModelHolder(inner={_Hashed(_Secret(1))}),
            {_FrozenSecret(1): 1},
            {"a": frozenset({_FrozenSecret(1)})},
        ],
        ids=["model-set", "key", "frozenset"],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_0_46_still_refuses_them(
        self, dumps: Callable[[Any], bytes | str], value: object
    ) -> None:
        """0.45.7 refused each of them with `TypeError`, and so does 0.46."""
        with pytest.raises(TypeError):
            dumps(value)


@pydantic_dataclass
class _PlainPydantic:
    x: int


class TestWarnsOnlyForWhatChanges:
    """A value warns for a kind only when that kind's own JSON changes.

    Transitional: removed in 0.48.0.
    """

    def test_a_pydantic_dataclass_that_reads_the_same_warns_nothing(
        self,
    ) -> None:
        """Beside a UTC datetime, only the datetime warns."""
        value = {"p": _PlainPydantic(1), "at": datetime(2026, 1, 2, tzinfo=UTC)}

        warned = _warned(lambda: json_dumps_str(value))  # ty: ignore[invalid-argument-type]

        assert warned == [json_write("utc").message]

    def test_a_lone_surrogate_value_warns_nothing(self) -> None:
        """The standard library keeps writing it in 0.47.0, so nothing changes."""
        value = {"s": "\ud800", "at": datetime(2026, 1, 2, tzinfo=UTC)}

        assert _warned(lambda: json_dumps_str(value)) == []

    def test_a_pydantic_dataclass_that_changes_still_warns(self) -> None:
        """An alias it writes in 0.47.0 still warns."""
        warned = _warned(lambda: json_dumps_str({"p": _Aliased(fullName="x")}))  # ty: ignore[invalid-argument-type]

        assert warned == [json_write("pydantic-dataclass").message]

    def test_the_pydantic_dataclass_warning_says_how_it_is_written(
        self,
    ) -> None:
        """The warning says 0.47.0 writes it as its own serializer writes it."""
        message = json_write("pydantic-dataclass").message

        assert "is written as JSON as its own serializer writes it" in message


class TestKeepsDataAPydanticExcludeWouldMisread:
    """A dict key `__all__` in a pydantic object never costs a sibling its data."""

    def test_the_0_47_view_refuses_it(self) -> None:
        """An `exclude=` would read the key as every entry, so it is refused."""
        value = _ModelHolder(
            inner={"__all__": _Secret(1), "sib": {"_token": "data"}}
        )

        with pytest.raises(TypeError, match="Cannot tell"):
            public_view(value)

    def test_0_46_writes_it_as_0_45_7_did(self) -> None:
        """With nothing to leave out, every data key is kept, with no warning."""
        value = _PydanticHolder(inner={"__all__": 1, "sib": {"_token": "data"}})

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = json_dumps_str(value)  # ty: ignore[invalid-argument-type]

        assert written == '{"inner":{"__all__":1,"sib":{"_token":"data"}}}'

    def test_a_plain_dict_with_the_key_warns_nothing(self) -> None:
        """Outside a pydantic object the key is plain data."""
        assert json_dumps_str({"__all__": 1, "sib": {"_token": "x"}}) == (
            '{"__all__":1,"sib":{"_token":"x"}}'
        )


class TestComparesTypeByType:
    """A bool, an int and a float never pass for one another.

    Transitional: removed in 0.48.0.
    """

    def test_a_bool_in_an_int_field_warns(self) -> None:
        """0.47.0 writes `1` where 0.45.7 wrote `true`, so it warns."""
        with pytest.warns(Grelmicro047Warning):
            written = json_dumps_str({"m": _mixed(value=True)})  # ty: ignore[invalid-argument-type]

        assert written == '{"m":{"x":true}}'

    def test_a_float_in_an_int_field_warns_nothing(self) -> None:
        """Both write `1.5`, and the pydantic serializer stays quiet."""
        assert json_dumps_str({"m": _mixed(1.5)}) == '{"m":{"x":1.5}}'  # ty: ignore[invalid-argument-type]


@pydantic_dataclass
class _PydanticOwnTypes:
    items: Sequence[int]
    tags: list[str]
    where: Path
    amount: Decimal
    ref: UUID
    day: date
    at: datetime
    colour: _Colour
    small: Annotated[int, Field(gt=0, le=10)]
    name: Annotated[str, Field(min_length=1, max_length=8)]


@pydantic_dataclass
class _Writable:
    items: Sequence[int]
    ref: UUID
    day: date
    at: datetime
    colour: _Colour
    small: Annotated[int, Field(gt=0, le=10)]
    name: Annotated[str, Field(min_length=1, max_length=8)]


class _WithFieldSerializer(BaseModel):
    x: int

    @field_serializer("x")
    def show(self, value: int) -> int:
        """Write `x` as it is."""
        return value


class _WithModelSerializer(BaseModel):
    x: int

    @model_serializer
    def show(self) -> dict[str, int]:
        """Write the model as a dict."""
        return {"x": self.x}


class _WithNestedWrap(BaseModel):
    items: list[
        Annotated[int, WrapSerializer(lambda value, handler: handler(value))]
    ]


class _DeclaresAnother(BaseModel):
    inner: _WithFieldSerializer


class TestUserCodeIsWhatTheAuthorDeclared:
    """Only code a class's author declared counts as running user code."""

    @pytest.mark.parametrize("kind", [_PydanticOwnTypes, _Writable, _Named])
    def test_pydantic_own_types_do_not_count(self, kind: type) -> None:
        """A `Sequence`, a `Path`, a `Decimal`, a constrained type and the like do not count."""
        assert not runs_user_code(kind)

    @pytest.mark.parametrize(
        "kind",
        [
            _Computed,
            _WithFieldSerializer,
            _WithModelSerializer,
            _AnnotatedHolder,
            _WithNestedWrap,
            _DeclaresAnother,
        ],
    )
    def test_declared_code_counts(self, kind: type) -> None:
        """A computed field, a serializer and a model declaring one all count."""
        assert runs_user_code(kind)

    def test_a_pydantic_dataclass_of_own_types_warns_nothing(self) -> None:
        """Its JSON does not change, so writing it warns nothing."""
        value = _Writable(
            items=[1, 2],
            ref=UUID(int=1),
            day=date(2026, 1, 2),
            at=datetime(2026, 1, 2, 3, 4),  # noqa: DTZ001
            colour=_Colour.RED,
            small=3,
            name="ab",
        )

        assert json_dumps_str({"v": value}) == (  # ty: ignore[invalid-argument-type]
            '{"v":{"items":[1,2],'
            '"ref":"00000000-0000-0000-0000-000000000001",'
            '"day":"2026-01-02","at":"2026-01-02T03:04:00",'
            '"colour":"red","small":3,"name":"ab"}}'
        )


def _holds_itself_twice_list() -> list[object]:
    value: list[object] = []
    value.extend([value, value])
    return value


def _holds_itself_twice_dict() -> dict[str, object]:
    value: dict[str, object] = {}
    value.update(a=value, b=value)
    return value


_EVERY_WRITER: dict[str, Callable[[Any], object]] = {
    "bytes": json_dumps_bytes,
    "str": json_dumps_str,
    "cache": JsonSerializer().dumps,
}


class TestRefusesAValueThatHoldsItselfAtOnce:
    """A value held twice inside itself raises TypeError, as in 0.45.7.

    The type scan looks inside each container once, so it ends at once
    instead of doubling its work on every level.
    """

    @pytest.mark.parametrize(
        "make", [_holds_itself_twice_list, _holds_itself_twice_dict]
    )
    @pytest.mark.parametrize("writer", list(_EVERY_WRITER))
    def test_raises_type_error_fast(
        self, make: Callable[[], object], writer: str
    ) -> None:
        """Every writer raises within a second."""
        value = make()
        start = time_module.perf_counter()
        with pytest.raises(TypeError, match="Circular reference"):
            _EVERY_WRITER[writer](value)
        assert time_module.perf_counter() - start < 1

    def test_writes_a_shared_value_fast(self) -> None:
        """One value held many times is written within a second."""
        shared = {"k": [1, 2, {"z": "v"}]}
        many = [shared] * 10_000
        value: Any = [many, {"a": many, "b": [[shared]]}]
        start = time_module.perf_counter()
        written = json_dumps_bytes(value)
        assert time_module.perf_counter() - start < 1
        assert json.loads(written) == json.loads(json.dumps(value))

    def test_scans_a_shared_value_once(self) -> None:
        """A value held on every level is looked inside once."""
        shared: list[object] = [1]
        value: object = shared
        for _ in range(64):
            value = [value, value]
        assert types_in(value) == {list, int}


@dataclass(init=False)
class _Label(str):
    __slots__ = ()


@dataclass(init=False)
class _Count(int):
    unit: str = "item"


@dataclass(init=False)
class _Share(float):
    unit: str = "share"


@dataclass(init=False)
class _Moment(datetime):
    zone: str = "local"


@dataclass(init=False)
class _Day(date):
    zone: str = "local"


@dataclass(init=False)
class _Clock(time):
    zone: str = "local"


@dataclass(init=False)
class _Id(UUID):
    kind: str = "id"


@dataclass(init=False)
class _Amount(Decimal):
    unit: str = "chf"


@dataclass(init=False)
class _Bag(dict[str, int]):
    kind: str = "bag"


@dataclass(init=False)
class _Items(list[int]):
    kind: str = "items"


@dataclass(init=False)
class _Blob(bytes):
    id: int = 1
    _token: str = "hunter2"


_SCALAR_DATACLASSES = [
    pytest.param(lambda: _Blob(b"raw"), id="bytes"),
    pytest.param(lambda: _Label("hello"), id="str"),
    pytest.param(lambda: _Count(5), id="int"),
    pytest.param(lambda: _Share(1.5), id="float"),
    pytest.param(lambda: _Moment(2026, 1, 2, 3), id="datetime"),
    pytest.param(lambda: _Day(2026, 1, 2), id="date"),
    pytest.param(lambda: _Clock(9), id="time"),
    pytest.param(lambda: _Id(int=1), id="uuid"),
    pytest.param(lambda: _Amount("1.5"), id="decimal"),
    pytest.param(lambda: _Bag(a=1), id="dict"),
    pytest.param(lambda: _Items([1, 2]), id="list"),
]
"""A dataclass of each type 0.45.7 checked before or after the dataclass rule."""

_AROUND: list[Callable[[object], object]] = [
    lambda value: value,
    lambda value: [value],
    lambda value: {"k": value},
    lambda value: [{"k": (value,)}, value],
]
"""Where such a dataclass sits in the value written."""


class TestWritesADataclassScalarAsItsValue:
    """A dataclass that subclasses a JSON scalar is written as that scalar, as in 0.45.7."""

    @pytest.mark.parametrize("writer", list(_EVERY_WRITER))
    def test_a_str_dataclass_is_its_text(self, writer: str) -> None:
        """It is written as its text, not as an empty object."""
        written = _quiet(lambda: _EVERY_WRITER[writer]({"v": _Label("hello")}))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == '{"v":"hello"}'

    @pytest.mark.parametrize("make", _SCALAR_DATACLASSES)
    @pytest.mark.parametrize("around", _AROUND)
    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_0_46_writes_the_bytes_0_45_7_wrote(
        self,
        writer: str,
        around: Callable[[object], object],
        make: Callable[[], object],
    ) -> None:
        """A scalar or container base is checked before the dataclass rule, in 0.45.7 order."""
        dumps, default = _WRITERS[writer]
        value = around(make())
        try:
            expected: str | type[Exception] = _released_dumps(value, default)
        except TypeError:
            expected = TypeError

        try:
            written = _quiet(lambda: dumps(value))
        except TypeError:
            assert expected is TypeError
            return
        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected

    @pytest.mark.parametrize(
        ("make", "expected"),
        [
            (lambda: _Moment(2026, 1, 2, 3), '"2026-01-02T03:00:00"'),
            (lambda: _Day(2026, 1, 2), '"2026-01-02"'),
            (lambda: _Clock(9), '"09:00:00"'),
            (lambda: _Count(5), "5"),
            (lambda: _Share(1.5), "1.5"),
            (lambda: _Label("hello"), '"hello"'),
            (lambda: _Bag(a=1), '{"a":1}'),
            (lambda: _Items([1, 2]), "[1,2]"),
        ],
    )
    def test_the_0_47_view_keeps_the_scalar(
        self, make: Callable[[], object], expected: str
    ) -> None:
        """The 0.47.0 view checks the same bases first."""
        assert to_json(public_view(make())).decode() == expected

    def test_the_0_47_view_leaves_the_token_of_a_bytes_dataclass_out(
        self,
    ) -> None:
        """A dataclass that is also bytes is written as its fields, as in 0.45.7."""
        assert public_view(_Blob(b"raw")) == {"id": 1}

    def test_warns_nothing_for_a_date_dataclass(self) -> None:
        """A date that is a dataclass reads back the same, so nothing warns."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert json_dumps_str([_Day(2026, 1, 2)]) == '["2026-01-02"]'  # ty: ignore[invalid-argument-type]


class TestStaysLinearInDistinctValues:
    """The fast path looks inside each value once, as 0.45.7 refused at once."""

    def test_a_cycle_beside_a_shared_tree_and_a_dataclass_raises_fast(
        self,
    ) -> None:
        """A list holding itself, a tree shared 2^40 times and a dataclass raise TypeError."""
        cycle: list[object] = []
        cycle.append(cycle)
        tree: object = [1]
        for _ in range(40):
            tree = [tree, tree]
        value = [cycle, tree, _Secret(1)]
        start = time_module.perf_counter()
        with pytest.raises(TypeError, match="Circular reference"):
            json_dumps_bytes(value)  # ty: ignore[invalid-argument-type]
        assert time_module.perf_counter() - start < 1

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize(
        "leaf",
        [
            pytest.param(lambda: _Secret(1), id="dataclass"),
            pytest.param(lambda: 1, id="int"),
        ],
    )
    @pytest.mark.parametrize(
        "place",
        [
            pytest.param(lambda tree, bad: [bad, tree], id="before"),
            pytest.param(lambda tree, bad: [tree, bad], id="after"),
            pytest.param(
                lambda tree, bad: {"t": tree, "b": [bad]}, id="dict-after"
            ),
            pytest.param(
                lambda tree, bad: [tree, [tree, bad], tree], id="between"
            ),
        ],
    )
    @pytest.mark.parametrize(
        "bad",
        [
            pytest.param(object, id="object"),
            pytest.param(lambda: {1}, id="set"),
        ],
    )
    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_a_value_0_45_7_refused_beside_a_shared_tree_raises_fast(
        self,
        writer: str,
        bad: Callable[[], object],
        place: Callable[[object, object], object],
        leaf: Callable[[], object],
    ) -> None:
        """A tree shared 2^40 times next to a value 0.45.7 refused raises TypeError at once."""
        dumps, _default = _WRITERS[writer]
        tree: object = leaf()
        for _ in range(40):
            tree = [tree, tree]
        value = place(tree, bad())
        start = time_module.perf_counter()
        with pytest.raises(TypeError):
            dumps(value)
        assert time_module.perf_counter() - start < 1

    def test_a_shared_dataclass_is_written_fast(self) -> None:
        """A dataclass held on every level of a shared tree is written fast."""
        tree: object = _Secret(1)
        for _ in range(12):
            tree = [tree, tree]
        start = time_module.perf_counter()
        written = json_dumps_bytes(tree)
        assert time_module.perf_counter() - start < 1
        assert b"hunter2" not in written


class TestKeepsTheErrorBesideANonFiniteKey:
    """A NaN key next to a `"nan"` key raises what 0.45.7 raised."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param({"nan": object(), math.nan: 1}, id="text-first"),
            pytest.param({math.nan: 1, "nan": object()}, id="nan-first"),
            pytest.param({"inf": object(), math.inf: 1}, id="inf"),
        ],
    )
    def test_raises_the_0_45_7_error(
        self, writer: str, value: dict[object, object]
    ) -> None:
        """The same exception type, whichever key comes first."""
        dumps, default = _WRITERS[writer]
        with pytest.raises(Exception) as released:  # noqa: PT011
            _released_dumps(value, default)
        with pytest.raises(released.type):
            dumps(value)


def _serialize_counted(value: int) -> int:
    _CALLS.append(value)
    return value


type _CountedAmount = Annotated[int, PlainSerializer(_serialize_counted)]


@pydantic_dataclass
class _AliasedSerializer:
    amount: _CountedAmount


class TestSeesASerializerBehindATypeAlias:
    """A serializer declared through a `type` alias counts as user code."""

    def test_it_counts(self) -> None:
        """`runs_user_code` looks through the alias."""
        assert runs_user_code(_AliasedSerializer)

    def test_it_is_not_called(self) -> None:
        """Writing it calls none of its serializers and warns."""
        _CALLS.clear()

        with pytest.warns(Grelmicro047Warning):
            written = json_dumps_str({"v": _AliasedSerializer(2)})  # ty: ignore[invalid-argument-type]

        assert written == '{"v":{"amount":2}}'
        assert _CALLS == []


class TestKeepsNoClassItWrote:
    """Writing a value of a class made on the fly keeps no hold on that class."""

    def test_a_namedtuple_class_is_released(self) -> None:
        """The class is freed once nothing else holds it."""
        kind = namedtuple("_Made", ["x"])  # noqa: PYI024
        json_dumps_bytes(kind(1))
        ref = weakref.ref(kind)
        del kind
        gc.collect()

        assert ref() is None


def _counted_text(value: int) -> str:
    _CALLS.append(value)
    return str(value)


def _excluded_when(value: int) -> bool:
    _CALLS.append(value)
    return False


@pydantic_dataclass
class _ExcludedIf:
    x: int = Field(default=0, exclude_if=_excluded_when)


with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)

    @pydantic_dataclass(config=ConfigDict(json_encoders={int: _counted_text}))
    class _Encoded:
        x: int


class _CustomSchema(str):
    """A type that declares its own pydantic serializer."""

    __slots__ = ()

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _source: object, _handler: object
    ) -> CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls,
            serialization=core_schema.plain_serializer_function_ser_schema(
                _counted_upper
            ),
        )


def _counted_upper(value: str) -> str:
    _CALLS.append(len(value))
    return value.upper()


@pydantic_dataclass
class _WithCustomSchema:
    x: _CustomSchema


class TestCountsEveryCallableSerializationRuns:
    """A callable pydantic runs while writing counts as user code.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize(
        "kind", [_ExcludedIf, _Encoded, _WithCustomSchema], ids=repr
    )
    def test_runs_user_code(self, kind: type) -> None:
        """`exclude_if`, `json_encoders` and a type's own serializer count."""
        assert runs_user_code(kind)

    @pytest.mark.parametrize(
        ("make", "expected"),
        [
            (lambda: _ExcludedIf(x=2), '{"v":{"x":2}}'),
            (
                lambda: _WithCustomSchema(x=_CustomSchema("ab")),
                '{"v":{"x":"ab"}}',
            ),
        ],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_0_46_never_calls_it(
        self,
        dumps: Callable[[Any], bytes | str],
        make: Callable[[], object],
        expected: str,
    ) -> None:
        """The value is written as 0.45.7 wrote it, and nothing is called."""
        value = make()
        _CALLS.clear()

        with pytest.warns(Grelmicro047Warning):
            written = dumps({"v": value})

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected
        assert _CALLS == []


class _Raises:
    """A descriptor that raises when read from an instance."""

    def __get__(self, obj: object, _owner: type) -> object:
        if obj is None:
            return "unset"
        msg = "never read"
        raise RuntimeError(msg)

    def __set__(self, _obj: object, _value: object) -> None:
        return


@dataclass
class _Guarded:
    x: int
    _token: Any = _Raises()


class _PydanticTypesOnly(BaseModel):
    path: Path
    numbers: Sequence[int]
    queue: deque[int]
    amount: Decimal
    address: IPv4Address
    pattern: Pattern[str]
    wait: timedelta
    url: AnyUrl
    secret: SecretStr
    size: ByteSize
    blob: Base64Bytes
    rate: Fraction
    tags: frozenset[str]
    raw: Json[Any]


class TestCountsNoSerializerPydanticBuilds:
    """pydantic's own types run no code of the author.

    Transitional: removed in 0.48.0.
    """

    def test_runs_no_user_code(self) -> None:
        """A model of pydantic and standard library types runs none."""
        assert not runs_user_code(_PydanticTypesOnly)


class TestNeverReadsAPrivateField:
    """A field with a leading `_` is never read, as `public_fields` never read it."""

    @pytest.mark.parametrize(
        "around",
        [
            lambda value: value,
            lambda value: [value],
            lambda value: _PydanticHolder(inner=value),
            lambda value: {"k": _PydanticHolder(inner=[value])},
        ],
    )
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_writes_what_0_45_7_wrote(
        self,
        dumps: Callable[[Any], bytes | str],
        around: Callable[[object], object],
    ) -> None:
        """The other fields are written, and the private one is never read."""
        value = around(_Guarded(1))
        expected = _released_dumps(value, json_default)

        written = _quiet(lambda: dumps(value))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected


class _Unhashable(type):
    """A metaclass whose classes cannot be hashed."""

    def __eq__(cls, other: object) -> bool:
        return cls is other

    __hash__ = None


class _OddText(str, metaclass=_Unhashable):
    __slots__ = ()


class TestWritesAValueOfAnUnhashableClass:
    """A value whose class cannot be hashed takes the slow path."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_writes_what_0_45_7_wrote(self, writer: str) -> None:
        """A str subclass with an unhashable metaclass is written as its text."""
        dumps, default = _WRITERS[writer]
        value = {"v": [_OddText("a")]}

        written = _quiet(lambda: dumps(value))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == _released_dumps(value, default)


class TestWarnsNothingWhenThe047ViewMatches:
    """A private field in a plain dataclass inside a pydantic `Any` field.

    0.45.7 left it out, and so does the 0.47.0 view, so the bytes match.
    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_writes_the_same_bytes_and_warns_nothing(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """The 0.45.7 bytes and the 0.47.0 bytes are the same."""
        value = _PydanticHolder(inner=_Secret(1))
        assert to_json(public_view(value)) == b'{"inner":{"id":1}}'

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = dumps(value)

        text = written.decode() if isinstance(written, bytes) else written
        assert text == _released_dumps(value, json_default)


class TestKeepsAnAllKeyWithNothingToLeaveOut:
    """A data key `__all__` matters only when an `exclude=` names it."""

    def test_the_0_47_view_writes_it(self) -> None:
        """Nothing is left out, so the key is plain data."""
        value = _PydanticHolder(inner={"__all__": 1, "id": 2})

        assert public_view(value) == {"inner": {"__all__": 1, "id": 2}}

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_0_46_warns_nothing(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """The 0.45.7 bytes are written, with no warning."""
        value = _PydanticHolder(inner={"__all__": 1, "id": 2})

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = dumps(value)

        text = written.decode() if isinstance(written, bytes) else written
        assert text == '{"inner":{"__all__":1,"id":2}}'

    def test_the_0_47_view_refuses_it_with_a_private_field_below(self) -> None:
        """An `exclude=` that names `__all__` would reach every entry."""
        value = _PydanticHolder(inner={"__all__": _Secret(1), "id": 2})

        with pytest.raises(TypeError, match="leading `_`"):
            public_view(value)


class _Once:
    """A descriptor that gives the next item each time it is read."""

    def __get__(self, obj: object, _owner: type) -> object:
        if obj is None:
            return "unset"
        reads = vars(obj).setdefault("reads", iter(["first", "second"]))
        return next(reads)

    def __set__(self, _obj: object, _value: object) -> None:
        return


@dataclass
class _Consumed:
    x: Any = _Once()


class TestReadsEachFieldOnce:
    """Each dataclass field is read once per write, as 0.45.7 read it."""

    @pytest.mark.parametrize(
        "around",
        [
            lambda value: value,
            lambda value: [value],
            lambda value: [value, datetime(2026, 1, 2, tzinfo=UTC)],
            lambda value: _PydanticHolder(inner=value),
            lambda value: {"k": value, "s": {1}},
        ],
    )
    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_writes_the_first_read(
        self, writer: str, around: Callable[[object], object]
    ) -> None:
        """What is written holds the first item, never the second."""
        dumps, _default = _WRITERS[writer]
        value = around(_Consumed())

        try:
            written = _quiet(lambda: dumps(value))
        except TypeError:
            return

        text = written.decode() if isinstance(written, bytes) else written
        assert "second" not in text
        assert '"first"' in text


@pydantic_dataclass
class _WithClassVar:
    x: int
    kinds: ClassVar[frozenset[object]] = frozenset({_FrozenSecret(1)})


class TestPassesOverAClassVar:
    """A `ClassVar` is not a field, so it is never looked at."""

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_warns_nothing(self, dumps: Callable[[Any], bytes | str]) -> None:
        """A class value nobody writes costs no warning."""
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = dumps({"v": _WithClassVar(1)})

        text = written.decode() if isinstance(written, bytes) else written
        assert text == '{"v":{"x":1}}'


def test_a_class_made_per_write_is_freed() -> None:
    """An `Enum` or a model class built at run time is not kept by the writer."""
    from enum import Enum  # noqa: PLC0415

    from pydantic import create_model  # noqa: PLC0415

    from grelmicro._json import runs_user_code  # noqa: PLC0415

    status = Enum("Status", {"OK": 1})
    model = create_model("Row", x=(int, 1))
    json_dumps_bytes(cast("Any", [status.OK]))
    runs_user_code(model)
    status_ref = weakref.ref(status)
    model_ref = weakref.ref(model)

    del status, model
    gc.collect()

    assert status_ref() is None
    assert model_ref() is None


class _Itself(StrEnum):
    """A str `Enum` whose value is the member itself."""

    A = "a"

    @property
    def value(self) -> str:
        """The member itself."""
        return self


class TestEndsAnEnumWhoseValueIsItself:
    """An `Enum` whose value is itself is written as its text, as in 0.45.7."""

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize(
        "around",
        [
            pytest.param(lambda value: [value], id="list"),
            pytest.param(lambda value: {value: 1}, id="key"),
            pytest.param(
                lambda value: _PydanticHolder(inner=value), id="pydantic"
            ),
            pytest.param(
                lambda value: [_Secret(1), value], id="beside-dataclass"
            ),
        ],
    )
    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_writes_what_0_45_7_wrote(
        self, writer: str, around: Callable[[object], object]
    ) -> None:
        """It ends, with the bytes 0.45.7 wrote or the error it raised."""
        dumps, default = _WRITERS[writer]
        value = around(_Itself.A)
        try:
            expected: str | None = _released_dumps(value, default)
        except TypeError:
            expected = None

        try:
            written = _quiet(lambda: dumps(value))
        except TypeError:
            assert expected is None
            return
        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected

    @pytest.mark.timeout(10)
    def test_the_0_47_view_is_its_text(self) -> None:
        """The 0.47.0 view writes it as its text."""
        assert to_json(public_view([_Itself.A])) == b'["a"]'


class TestWarnsAfterTheWrite:
    """A warning is emitted only once the write has cleared its own state."""

    def test_a_context_copied_by_a_warning_handler_reads_fresh_fields(
        self,
    ) -> None:
        """A write run in that context sees the field as it is then."""
        box = _Box(1)
        copied: list[contextvars.Context] = []

        def capture(
            message: Warning | str,
            category: type[Warning],
            filename: str,
            lineno: int,
            file: TextIO | None = None,
            line: str | None = None,
        ) -> None:
            del message, category, filename, lineno, file, line
            copied.append(contextvars.copy_context())

        with (
            warnings.catch_warnings(),
            patch.object(warnings, "showwarning", capture),
        ):
            warnings.simplefilter("always")
            json_dumps_bytes([box, datetime(2026, 1, 2, tzinfo=UTC)])  # ty: ignore[invalid-argument-type]

        assert copied
        box.value = 2
        written = copied[0].run(json_dumps_bytes, [box])  # ty: ignore[invalid-argument-type]

        assert written == b'[{"value":2}]'


@pydantic_dataclass(config=ConfigDict(ser_json_temporal="seconds"))
class _InSeconds:
    at: datetime


class TestClaimsACauseOnlyWhenItExplainsTheChange:
    """A specific warning is given only when it accounts for the whole difference."""

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_pydantic_dataclass_writing_seconds_warns_for_itself(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """The UTC warning alone would not explain a number in place of the text."""
        value = {"v": _InSeconds(at=datetime(2026, 1, 2, tzinfo=UTC))}

        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            dumps(value)

        messages = [str(warning.message) for warning in caught]
        assert any("pydantic dataclass" in message for message in messages)

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_utc_datetime_warns_only_for_utc(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """The UTC change explains the whole difference, so it is the only warning."""
        value = {
            "at": datetime(2026, 1, 2, tzinfo=UTC),
            "t": time(9, tzinfo=UTC),
        }

        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            dumps(value)

        assert [str(warning.message) for warning in caught] == [
            json_write("utc").message
        ]


_DEPTH = 100
"""The smaller of the two depths a linear-time check is measured at."""

_LINEAR = 2.5
"""How many times more work twice the depth may take: 2 when linear, 4 when quadratic."""


@pydantic_dataclass
class _Nest:
    inner: Any


def _nest_in(leaf: object, depth: int) -> object:
    """Return `leaf` inside `depth` pydantic dataclasses."""
    value = leaf
    for _ in range(depth):
        value = _Nest(inner=value)
    return value


_FAN_DEPTH = 6
"""The smaller depth of a nest that holds the one below twice at each level.

Viewed once per reference, such a nest takes work that doubles with each
level, so twice the depth takes 64 times more work at this depth.
"""


def _fan_out(leaf: object, depth: int) -> object:
    """Return `leaf` inside `depth` pydantic dataclasses, each holding the one below twice."""
    value = leaf
    for _ in range(depth):
        value = _Nest(inner=[value, value])
    return value


def _messages(dumps: Callable[[Any], object], value: object) -> list[str]:
    """Return the warnings writing `value` gave."""
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        dumps(value)
    return [str(warning.message) for warning in caught]


def _calls(write: Callable[[], object]) -> int:
    """Return how many Python and C functions `write` calls.

    The count is the work done, so it does not move with the speed of the
    machine the way a time does.
    """
    count = 0

    def profile(_frame: object, event: str, _arg: object) -> None:
        nonlocal count
        if event in {"call", "c_call"}:
            count += 1

    sys.setprofile(profile)
    try:
        write()
    finally:
        sys.setprofile(None)
    return count


def _assert_linear(
    build: Callable[[int], object],
    write: Callable[[object], object],
    depth: int = _DEPTH,
) -> None:
    """Assert writing `build(depth)` takes work in line with `depth`."""

    def at(depth: int) -> Callable[[], object]:
        value = build(depth)

        def run() -> object:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                try:
                    return write(value)
                except TypeError as error:
                    return error

        return run

    at(depth)()
    small = _calls(at(depth))
    large = _calls(at(2 * depth))

    assert large <= _LINEAR * small, (
        f"{large} calls at depth {2 * depth}, {small} at depth {depth}"
    )


class TestChecksNestingInLinearTime:
    """Each value is checked once, however deep it sits."""

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_utc_datetime_inside_pydantic_dataclasses_warns_fast(
        self, dumps: Callable[[Any], bytes | str], depth: int
    ) -> None:
        """The UTC warning comes, and only it, in time in line with its depth."""
        value = _nest_in(datetime(2026, 1, 2, tzinfo=UTC), depth)

        messages = _messages(dumps, value)

        assert messages == [json_write("utc").message]
        _assert_linear(
            lambda d: _nest_in(datetime(2026, 1, 2, tzinfo=UTC), d), dumps
        )

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_pydantic_dataclass_deep_inside_others_warns_fast(
        self, dumps: Callable[[Any], bytes | str], depth: int
    ) -> None:
        """One that writes a number in place of text warns for pydantic dataclasses."""
        value = _nest_in(_InSeconds(at=datetime(2026, 1, 2, tzinfo=UTC)), depth)

        messages = _messages(dumps, value)

        assert json_write("pydantic-dataclass").message in messages
        _assert_linear(
            lambda d: _nest_in(
                _InSeconds(at=datetime(2026, 1, 2, tzinfo=UTC)), d
            ),
            dumps,
        )

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_shared_nest_met_again_warns_fast(
        self, dumps: Callable[[Any], bytes | str], depth: int
    ) -> None:
        """The same nest, alone and inside another, is checked once as a whole."""
        shared = _nest_in(datetime(2026, 1, 2, tzinfo=UTC), depth)
        value = [_Nest(inner=shared), shared, shared]

        messages = _messages(dumps, value)

        assert messages == [json_write("utc").message]

        def shared_nests(d: int) -> object:
            inner = _nest_in(datetime(2026, 1, 2, tzinfo=UTC), d)
            return [_Nest(inner=inner), inner, inner]

        _assert_linear(shared_nests, dumps)

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_plain_dataclass_shared_at_every_level_is_viewed_once(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """A plain dataclass reached twice at every level is viewed once."""
        written = dumps(_fan_out(_Order(1), _FAN_DEPTH))

        text = written.decode() if isinstance(written, bytes) else written
        assert "_lock" not in text
        _assert_linear(lambda d: _fan_out(_Order(1), d), dumps, _FAN_DEPTH)

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_private_field_deep_inside_pydantic_dataclasses_stays_out(
        self, dumps: Callable[[Any], bytes | str], depth: int
    ) -> None:
        """A plain dataclass at the bottom keeps its `_` field out, in linear time."""
        value = _nest_in(_Order(1), depth)

        written = dumps(value)

        text = written.decode() if isinstance(written, bytes) else written
        assert "_lock" not in text
        assert text.endswith('{"id":1}' + "}" * depth)
        _assert_linear(lambda d: _nest_in(_Order(1), d), dumps)

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    def test_a_none_key_deep_inside_dicts_warns_fast_in_plain(
        self, depth: int
    ) -> None:
        """The plain writer warns for a `None` key at the bottom, in time in line with its depth."""
        value: object = {None: 1}
        for _ in range(depth):
            value = {"inner": value}

        messages = _messages(json_dumps_plain_bytes, value)

        assert messages == [json_write("none-key").message]

        def none_key_nest(d: int) -> object:
            nest: object = {None: 1}
            for _ in range(d):
                nest = {"inner": nest}
            return nest

        _assert_linear(none_key_nest, json_dumps_plain_bytes)

    @pytest.mark.timeout(10)
    @pytest.mark.parametrize("depth", [25, 200])
    def test_pydantic_dataclasses_raise_fast_in_plain(self, depth: int) -> None:
        """The plain writer refuses them at once, as 0.45.7 did."""
        value = _nest_in(datetime(2026, 1, 2, tzinfo=UTC), depth)

        with pytest.raises(TypeError, match="not JSON serializable"):
            json_dumps_plain_bytes(value)
        _assert_linear(
            lambda d: _nest_in(datetime(2026, 1, 2, tzinfo=UTC), d),
            json_dumps_plain_bytes,
        )


class _OddChoice(Enum):
    A = _OddText("a")


class TestWritesAnEnumOfAnUnhashableClassValue:
    """An `Enum` whose value's class cannot be hashed is written as its value."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: {"v": _OddChoice.A}, id="in-dict"),
            pytest.param(lambda: [_OddChoice.A], id="in-list"),
            pytest.param(lambda: _Box(_OddChoice.A), id="in-dataclass"),
        ],
    )
    def test_writes_what_0_45_7_wrote(
        self, writer: str, value: Callable[[], object]
    ) -> None:
        """The text of the value, as 0.45.7 wrote it, or the same refusal."""
        dumps, default = _WRITERS[writer]
        try:
            expected: str | type[Exception] = _released_dumps(value(), default)
        except TypeError:
            expected = TypeError

        if expected is TypeError:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps(value()))
            return
        written = _quiet(lambda: dumps(value()))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected


class _UnhashableEnumType(EnumType):
    """An `Enum` metaclass whose classes cannot be hashed."""

    def __eq__(cls, other: object) -> bool:
        return cls is other

    __hash__ = None  # type: ignore[assignment]


class _OddEnum(Enum, metaclass=_UnhashableEnumType):
    A = "a"


class TestWritesAnEnumOfAnUnhashableClass:
    """An `Enum` class that cannot be hashed is written as 0.45.7 wrote it."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: [_OddEnum.A], id="in-list"),
            pytest.param(lambda: [_Box(_OddEnum.A)], id="in-dataclass"),
        ],
    )
    def test_writes_what_0_45_7_wrote(
        self, writer: str, value: Callable[[], object]
    ) -> None:
        """Its value, as 0.45.7 wrote it."""
        dumps, default = _WRITERS[writer]
        try:
            expected: str | None = _released_dumps(value(), default)
        except TypeError:
            expected = None

        if expected is None:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps(value()))
            return
        written = _quiet(lambda: dumps(value()))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected

    def test_its_plain_values_are_told_without_a_cache(self) -> None:
        """The class is looked at each time, never kept."""
        assert _json._plain_enum(_OddEnum)
        assert _json._plain_enum(_OddEnum)


_SER_JSON: Final[dict[str, tuple[str, ...]]] = {
    "ser_json_timedelta": ("iso8601", "float"),
    "ser_json_temporal": ("iso8601", "seconds", "milliseconds"),
    "ser_json_bytes": ("utf8", "base64", "hex"),
    "ser_json_inf_nan": ("null", "constants", "strings"),
}
"""Each pydantic `ser_json_*` setting, with every value it takes."""

_SER_JSON_VALUES: Final[dict[str, tuple[type, object]]] = {
    "inf": (float, math.inf),
    "minus-inf": (float, -math.inf),
    "nan": (float, math.nan),
    "any-inf": (Any, [math.inf]),
    "bytes": (bytes, b"ab"),
    "timedelta": (timedelta, timedelta(seconds=1.5)),
    "datetime": (datetime, datetime(2026, 1, 2, 3, 4, 5)),  # noqa: DTZ001
    "date": (date, date(2026, 1, 2)),
    "time": (time, time(3, 4, 5)),
}
"""A field type and a value of it for each kind a `ser_json_*` setting writes."""


def _configured(setting: str, choice: str, kind: object) -> type:
    """Return a pydantic dataclass with one field of `kind`, `setting` set to `choice`."""

    @pydantic_dataclass(config=ConfigDict(**{setting: choice}))  # type: ignore[misc]
    class _Configured:
        field: kind  # type: ignore[valid-type]  # ty: ignore[invalid-type-form]

    return _Configured


class TestWarnsForEveryPydanticJsonSetting:
    """A pydantic dataclass that reads back differently in 0.47.0 warns, whatever its settings."""

    @pytest.mark.parametrize("name", list(_SER_JSON_VALUES))
    @pytest.mark.parametrize(
        ("setting", "choice"),
        [
            (setting, choice)
            for setting, choices in _SER_JSON.items()
            for choice in choices
        ],
    )
    def test_warns_when_pydantic_writes_it_differently(
        self, setting: str, choice: str, name: str
    ) -> None:
        """Warned when pydantic's own bytes read back differently from what 0.45.7 wrote."""
        kind, sample = _SER_JSON_VALUES[name]
        value = _configured(setting, choice, kind)(sample)
        real = from_json(type(value).__pydantic_serializer__.to_json(value))
        try:
            released: object = json.loads(_released_dumps(value, json_default))
        except TypeError:
            released = TypeError

        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            if released is TypeError:
                with pytest.raises(TypeError):
                    json_dumps_bytes(value)
                return
            written = json_dumps_bytes(value)

        assert json.loads(written) == released
        assert bool(caught) is not _same_read_back(real, released)

    @pytest.mark.parametrize("name", list(_SER_JSON_VALUES))
    @pytest.mark.parametrize(
        ("setting", "choice"),
        [
            (setting, choice)
            for setting, choices in _SER_JSON.items()
            for choice in choices
        ],
    )
    def test_the_0_47_view_writes_pydantic_bytes(
        self, setting: str, choice: str, name: str
    ) -> None:
        """The 0.47.0 view writes what pydantic writes, or refuses a bare constant."""
        kind, sample = _SER_JSON_VALUES[name]
        value = _configured(setting, choice, kind)(sample)
        real = type(value).__pydantic_serializer__.to_json(value)

        if _holds_a_bare_constant(real):
            with pytest.raises(TypeError, match="bare"):
                public_view(value)
            return

        assert to_json(public_view(value), inf_nan_mode="null") == real


def _holds_a_bare_constant(written: bytes) -> bool:
    """Return whether `written` holds a bare `Infinity`, `-Infinity` or `NaN`."""
    found: list[str] = []
    json.loads(written, parse_constant=found.append)
    return bool(found)


def _same_read_back(first: object, second: object) -> bool:
    """Return whether two read-back values are equal, NaN equal to NaN."""
    return json.dumps(first, sort_keys=True) == json.dumps(
        second, sort_keys=True
    )


class _RaisingHash(type):
    """A metaclass whose classes raise `RuntimeError` when hashed."""

    def __eq__(cls, other: object) -> bool:
        return cls is other

    def __hash__(cls) -> int:
        msg = "no hash"
        raise RuntimeError(msg)


class _HashlessText(str, metaclass=_RaisingHash):
    __slots__ = ()


class TestWritesAValueWhoseClassHashRaises:
    """A value whose class raises when hashed is written as 0.45.7 wrote it."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    def test_writes_what_0_45_7_wrote(self, writer: str) -> None:
        """A str subclass whose metaclass hash raises is written as its text."""
        dumps, default = _WRITERS[writer]
        value = {"v": [_HashlessText("a")]}

        written = _quiet(lambda: dumps(value))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == _released_dumps(value, default)


class _HashlessChoice(Enum):
    A = _HashlessText("a")


@pydantic_dataclass
class _AnyField:
    value: Any


_HASHLESS_PLACES: Final[dict[str, Callable[[], object]]] = {
    "alone": lambda: _HashlessText("a"),
    "dict-value": lambda: {"v": _HashlessText("a")},
    "dict-key": lambda: {_HashlessText("k"): 1},
    "list": lambda: [_HashlessText("a")],
    "tuple": lambda: (_HashlessText("a"),),
    "dataclass-field": lambda: _Box(_HashlessText("a")),
    "dataclass-in-list": lambda: [_Box(_HashlessText("a"))],
    "dataclass-dict-key": lambda: _Box({_HashlessText("k"): 1}),
    "dataclass-list": lambda: _Box([_HashlessText("a")]),
    "pydantic-field": lambda: _AnyField(_HashlessText("a")),
    "pydantic-in-dataclass": lambda: _Box(_AnyField(_HashlessText("a"))),
    "enum-value": lambda: [_HashlessChoice.A],
    "enum-in-dataclass": lambda: _Box(_HashlessChoice.A),
    "beside-utc": lambda: [
        _Box(_HashlessText("a")),
        datetime(2026, 1, 2, tzinfo=UTC),
    ],
}
"""Each place a value whose class raises when hashed may sit."""


class TestWritesAHashlessClassAnywhere:
    """A value whose class raises when hashed is written as 0.45.7 wrote it, wherever it sits."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize("place", list(_HASHLESS_PLACES))
    def test_writes_what_0_45_7_wrote(self, writer: str, place: str) -> None:
        """The same text, or the same refusal."""
        dumps, default = _WRITERS[writer]
        value = _HASHLESS_PLACES[place]
        try:
            expected: str | None = _released_dumps(value(), default)
        except TypeError:
            expected = None

        if expected is None:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps(value()))
            return
        written = _quiet(lambda: dumps(value()))

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected


class _HoldsARoot(BaseModel):
    inner: RootModel[_Secret]


def _without_private(value: object) -> object:
    """Return the read-back `value` with every key named with a leading ``_`` left out."""
    if isinstance(value, dict):
        return {
            key: _without_private(item)
            for key, item in value.items()
            if not key.startswith("_")
        }
    if isinstance(value, list):
        return [_without_private(item) for item in value]
    return value


_ROOTS: Final[dict[str, Callable[[], object]]] = {
    "dataclass": lambda: RootModel[_Secret](_Secret(1)),
    "list": lambda: RootModel[list[_Secret]]([_Secret(1), _Secret(2)]),
    "dict": lambda: RootModel[dict[str, _Secret]]({"a": _Secret(1)}),
    "nested-root": lambda: RootModel[RootModel[_Secret]](
        RootModel[_Secret](_Secret(1))
    ),
    "in-a-model": lambda: _HoldsARoot(inner=RootModel[_Secret](_Secret(1))),
    "in-a-list": lambda: [RootModel[_Secret](_Secret(1))],
}
"""A `RootModel` around a dataclass with a private field, in each shape."""


class TestLeavesPrivateFieldsOutOfARootModel:
    """A `RootModel` holding a dataclass keeps its private fields out of the 0.47.0 view."""

    @pytest.mark.parametrize("shape", list(_ROOTS))
    def test_the_0_47_view_is_pydantic_bytes_without_private_fields(
        self, shape: str
    ) -> None:
        """What pydantic writes, each `_` field left out."""
        value = _ROOTS[shape]()
        real = json.loads(to_json(value))

        written = to_json(public_view(value), inf_nan_mode="null")

        assert b"_token" not in written
        assert json.loads(written) == _without_private(real)


class _WithExtras(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: int = 1


class _ModelExcluded(BaseModel):
    id: int = 1
    hidden: Any = Field(default=None, exclude=True)


class _ModelExcludedIf(BaseModel):
    id: int = 1
    maybe: Any = Field(default=None, exclude_if=lambda value: value is None)


class _ModelComputed(BaseModel):
    id: int = 1

    @computed_field  # type: ignore[prop-decorator]
    @property
    def double(self) -> int:
        """Twice the id."""
        return self.id * 2


@pydantic_dataclass
class _DataclassExcluded:
    id: int = 1
    hidden: Any = Field(default=None, exclude=True)


def _shadowing_extras() -> _WithExtras:
    """Return a model whose extras are named like `BaseModel` attributes."""
    return _WithExtras(
        model_dump=_Secret(1),
        dict=_Secret(2),
        copy=[_Secret(3)],
        schema={"s": _Secret(4)},
        model_fields=_Secret(5),
        json=RootModel[_Secret](_Secret(6)),
    )


_PYDANTIC_VIEWS: Final[dict[str, Callable[[], object]]] = {
    "extras-shadowing": _shadowing_extras,
    "extras-plain": lambda: _WithExtras(note=_Secret(1)),
    "excluded-iterator": lambda: _ModelExcluded(hidden=iter([1])),
    "excluded-dataclass": lambda: _ModelExcluded(hidden=_Secret(1)),
    "dataclass-excluded-iterator": lambda: _DataclassExcluded(hidden=iter([1])),
    "excluded-if-kept": lambda: _ModelExcludedIf(maybe=_Secret(1)),
    "excluded-if-dropped": _ModelExcludedIf,
    "computed": lambda: _ModelComputed(id=2),
    "nested-roots": lambda: RootModel[RootModel[list[_Secret]]](
        RootModel[list[_Secret]]([_Secret(1)])
    ),
    "root-of-extras": lambda: RootModel[_WithExtras](_shadowing_extras()),
    "extras-in-dataclass": lambda: _Box(_shadowing_extras()),
}
"""Models whose fields pydantic reads its own way: extras, exclusions, computed fields, roots."""


class TestFollowsPydanticsViewOfAModel:
    """The 0.47.0 view is what pydantic writes, each private field left out."""

    @pytest.mark.parametrize("shape", list(_PYDANTIC_VIEWS))
    def test_the_0_47_view_is_pydantic_bytes_without_private_fields(
        self, shape: str
    ) -> None:
        """Extras, excluded and computed fields, and roots, as pydantic writes them."""
        value = _PYDANTIC_VIEWS[shape]()
        real = json.loads(to_json(value))

        written = to_json(public_view(value), inf_nan_mode="null")

        assert b"_token" not in written
        assert json.loads(written) == _without_private(real)

    def test_a_root_model_holding_itself_raises_as_pydantic_does(self) -> None:
        """Pydantic refuses the cycle, and so does the view, at once."""
        value = RootModel[Any](1)
        object.__setattr__(value, "root", value)
        with pytest.raises(ValueError, match="Circular reference") as expected:
            to_json(value)

        with pytest.raises(type(expected.value), match="Circular reference"):
            public_view(value)


class _FastRow(NamedTuple):
    id: int
    name: str


class _FastText(str):
    __slots__ = ()


class _FastNumber(int):
    __slots__ = ()


class _FastReal(float):
    __slots__ = ()


class _FastRows(list[object]):
    __slots__ = ()


@pydantic_dataclass
class _FastPydantic:
    id: int
    name: str
    tags: list[str]


_FAST_VALUES: Final[dict[str, Callable[[], object]]] = {
    "utc-text": lambda: {"id": 1, "at": "2026-01-02T03:04:05Z"},
    "offset-text": lambda: [{"at": "2026-01-02T03:04:05+00:00"}] * 3,
    "clock-text": lambda: {"t": "at 10:30:05", "d": -1},
    "none-text-key": lambda: {"None": 1, "v": None},
    "naive-datetime": lambda: {"at": datetime(2026, 1, 2)},  # noqa: DTZ001
    "ordered-dict": lambda: [OrderedDict(id=1, name="n")],
    "default-dict": lambda: defaultdict(list, {"a": [1]}),
    "named-tuple": lambda: [_FastRow(1, "n")],
    "str-subclass": lambda: [_FastText("x")],
    "int-subclass": lambda: {"n": _FastNumber(3)},
    "float-subclass": lambda: [_FastReal(1.5)],
    "list-subclass": lambda: _FastRows([1, "a"]),
    "pydantic-dataclass": lambda: [_FastPydantic(1, "n", ["a"])],
    "uuid": lambda: {"u": UUID(int=3)},
    "tuple-beside-dict": lambda: [({"a": 1},)],
}
"""Values 0.45.7 wrote that read back the same, which never take the slow path."""


class TestWritesCommonValuesOnTheFastPath:
    """A value that reads back the same in 0.47.0 is written without the 0.45.7 check."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize("name", list(_FAST_VALUES))
    def test_never_runs_the_check(self, writer: str, name: str) -> None:
        """The value is written as 0.45.7 wrote it, never by the slow path."""
        dumps, default = _WRITERS[writer]
        value = _FAST_VALUES[name]
        try:
            expected: str | None = _released_dumps(value(), default)
        except TypeError:
            expected = None
        if expected is None:
            pytest.skip("0.45.7 refused it")

        with (
            patch.object(_json, "_slow", side_effect=AssertionError("slow")),
            patch.object(
                _json, "_released", side_effect=AssertionError("released")
            ),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("error")
            written = dumps(value())

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected


class _RenamedEnum(StrEnum):
    A = "Alpha"

    def __new__(cls, value: str) -> Self:
        member = str.__new__(cls, "a")
        member._value_ = value
        return member


class _CountedEnum(IntEnum):
    ONE = 10

    def __new__(cls, value: int) -> Self:
        member = int.__new__(cls, 1)
        member._value_ = value
        return member


class TestWritesAnEnumWhoseValueIsNotItsContent:
    """A str or int `Enum` whose value differs from its own content is written as its content."""

    @pytest.mark.parametrize("writer", list(_WRITERS))
    @pytest.mark.parametrize(
        ("value", "changed"),
        [
            pytest.param(lambda: [_RenamedEnum.A], b'["Alpha"]', id="str"),
            pytest.param(
                lambda: {"n": _CountedEnum.ONE}, b'{"n":10}', id="int"
            ),
            pytest.param(
                lambda: {_RenamedEnum.A: 1}, b'{"Alpha":1}', id="str-key"
            ),
            pytest.param(
                lambda: _Box(_RenamedEnum.A), b'{"value":"Alpha"}', id="field"
            ),
        ],
    )
    def test_writes_what_0_45_7_wrote_and_warns(
        self, writer: str, value: Callable[[], object], changed: bytes
    ) -> None:
        """0.45.7 wrote the content. 0.47.0 writes the value, so it warns."""
        dumps, default = _WRITERS[writer]
        try:
            expected = _released_dumps(value(), default)
        except TypeError:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps(value()))
            return

        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            written = dumps(value())

        text = written.decode() if isinstance(written, bytes) else written
        assert text == expected
        assert first_warning(caught, Grelmicro047Warning)
        assert to_json(public_view(value())) == changed


class TestWarnsForAnAllKeyOnlyInsidePydantic:
    """A dict key ``__all__`` outside any pydantic object is plain data."""

    @pytest.mark.parametrize("dumps", [json_dumps_bytes, json_dumps_str])
    def test_a_key_all_beside_a_dataclass_warns_nothing(
        self, dumps: Callable[[Any], bytes | str]
    ) -> None:
        """Written as 0.45.7 wrote it, with no warning, on the slow path too."""
        value = {"__all__": _Secret(1), "x": "\ud800"}

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = dumps(value)

        text = written.decode() if isinstance(written, bytes) else written
        assert text == _released_dumps(value, json_default)


class _FastHolder(dict[str, object]):
    __slots__ = ()


class TestThePlainWriterRefusesADateInsideASubclass:
    """The writer that refused a date still refuses one held by a subclass of a container."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: _FastRow(cast("int", datetime(2026, 1, 2)), "n"),  # noqa: DTZ001
                id="named-tuple",
            ),
            pytest.param(
                lambda: _FastHolder(at=time(1, 2, 3)), id="dict-subclass"
            ),
            pytest.param(
                lambda: _FastRows([date(2026, 1, 2)]), id="list-subclass"
            ),
            pytest.param(
                lambda: [OrderedDict(at=datetime(2026, 1, 2))],  # noqa: DTZ001
                id="ordered-dict",
            ),
        ],
    )
    def test_raises_as_0_45_7_did(self, value: Callable[[], object]) -> None:
        """TypeError, as 0.45.7 raised."""
        with pytest.raises(TypeError):
            _released_dumps(value(), _released_plain_default)

        with pytest.raises(TypeError, match="not JSON serializable"):
            json_dumps_plain_bytes(value())


class TestWarnsForAPydanticDataclassFieldItsTypeTurns:
    """A field holding a value its type writes differently takes the 0.45.7 form and warns."""

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            pytest.param("id", True, id="bool-in-int"),
            pytest.param("id", 1.5, id="float-in-int"),
            pytest.param("tags", ("a", "b"), id="tuple-in-list"),
            pytest.param("tags", [1], id="int-in-list-of-str"),
            pytest.param("name", 3, id="int-in-str"),
        ],
    )
    def test_writes_0_45_7_form_and_warns(
        self, field: str, value: object
    ) -> None:
        """The 0.45.7 bytes, and a warning exactly when pydantic writes another value."""
        item = _FastPydantic(1, "n", ["a"])
        object.__setattr__(item, field, value)
        before = _released_dumps(item, json_default)
        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            written = json_dumps_str(cast("Any", item))
            after = to_json(item, fallback=str)
        warned = [w for w in caught if w.category is Grelmicro047Warning]

        def reread(text: str | bytes) -> str:
            return json.dumps(json.loads(text), sort_keys=True)

        assert written == before
        assert bool(warned) == (reread(after) != reread(before))

    def test_writes_a_matching_one_quietly(self) -> None:
        """Every field of its own type: written as 0.45.7 did, with no warning."""
        item = _FastPydantic(1, "n", ["a"])
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = json_dumps_str(cast("Any", item))

        assert written == _released_dumps(item, json_default)


def _text(written: str | bytes) -> str:
    """Return what a writer wrote, as text."""
    return written.decode() if isinstance(written, bytes) else written


class _FreshLists(dict[str, object]):
    """Hands out a new list for each value, and an empty `OrderedDict` last."""

    def items(self) -> Any:  # noqa: ANN401
        return [(key, [value]) for key, value in dict.items(self)] + [
            ("z", OrderedDict())
        ]


class _FreshDicts(dict[str, object]):
    """Hands out a new `OrderedDict` for each value, and an empty list last."""

    def items(self) -> Any:  # noqa: ANN401
        return [
            (key, OrderedDict(v=value)) for key, value in dict.items(self)
        ] + [("z", [])]


class _Snapshot(dict[str, object]):
    """Hands out a copy of each list value."""

    def items(self) -> Any:  # noqa: ANN401
        return [
            (key, list(value) if isinstance(value, list) else value)
            for key, value in dict.items(self)
        ]


class _Doubled(list[int]):
    """Yields each item twice its value."""

    def __iter__(self) -> Any:  # noqa: ANN401
        return (item * 2 for item in list.__iter__(self))


class _CustomPoint(NamedTuple):
    x: int
    y: int

    def __iter__(self) -> Any:  # noqa: ANN401
        yield "custom"


def _forced_slow[T](write: Callable[[], T]) -> T:
    """Return what `write` returns with the fast path turned off."""
    with patch.object(_json, "_fast", lambda *_: None):
        return write()


class TestWritesEachValueAnItemsMethodHandsOut:
    """Values a dict subclass makes in `items` are never mixed up, though they die."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: [_FreshLists(a=i) for i in range(50)], id="lists"
            ),
            pytest.param(
                lambda: [_FreshDicts(a=i) for i in range(50)], id="dicts"
            ),
            pytest.param(
                lambda: [_Snapshot(name=f"n{i}", tags=[i]) for i in range(6)],
                id="snapshot",
            ),
        ],
    )
    @pytest.mark.parametrize("writer", ["bytes", "plain", "str"])
    def test_writes_as_0_45_7_did(
        self, value: Callable[[], object], writer: str
    ) -> None:
        """Each record keeps its own data."""
        dumps, default = _WRITERS[writer]
        expected = _released_dumps(value(), default)

        written = _quiet(lambda: dumps(value()))

        assert _text(written) == expected


class TestWritesWhatAnOverriddenIterYields:
    """A list or tuple subclass with its own `__iter__` is written from it."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: _Doubled([1, 2]), id="list"),
            pytest.param(lambda: {"a": _Doubled([1])}, id="list-in-dict"),
            pytest.param(lambda: _CustomPoint(1, 2), id="named-tuple"),
            pytest.param(
                lambda: [_CustomPoint(1, 2)], id="named-tuple-in-list"
            ),
        ],
    )
    @pytest.mark.parametrize("writer", ["bytes", "plain", "str"])
    def test_writes_as_0_45_7_did(
        self, value: Callable[[], object], writer: str
    ) -> None:
        """What `__iter__` yields, as 0.45.7 wrote."""
        dumps, default = _WRITERS[writer]

        written = _quiet(lambda: dumps(value()))

        assert _text(written) == _released_dumps(value(), default)


def _overriding(base: type, name: str, result: object) -> type:
    """Return a subclass of `base` whose method `name` returns `result`."""

    def method(*_: object, **__: object) -> object:
        return iter(["X"]) if result is _YIELDS_X else result

    return type(f"_{base.__name__}_{name}", (base,), {name: method})


_YIELDS_X: Final = object()
"""Stands for a new iterator over ``["X"]`` at each call."""


class _POINT(NamedTuple):
    x: int
    y: str


_OVERRIDES: Final[list[tuple[type, object, str, object]]] = [
    *(
        (base, made, name, result)
        for base, made in [
            (list, [1, "a"]),
            (tuple, (1, "a")),
            (_POINT, (1, "a")),
        ]
        for name, result in [
            ("__iter__", _YIELDS_X),
            ("__getitem__", "X"),
            ("__len__", 0),
            ("__reversed__", _YIELDS_X),
            ("__contains__", False),
            ("__bool__", False),
            ("__repr__", "X"),
            ("__str__", "X"),
        ]
    ),
    *(
        (dict, {"a": 1, "b": "c"}, name, result)
        for name, result in [
            ("items", [("X", 1)]),
            ("keys", ["X"]),
            ("values", ["X"]),
            ("__iter__", _YIELDS_X),
            ("__getitem__", "X"),
            ("get", "X"),
            ("__len__", 0),
            ("__contains__", False),
            ("__bool__", False),
            ("__repr__", "X"),
        ]
    ),
    *(
        (base, made, name, result)
        for base, made in [(str, "ab"), (int, 7), (float, 2.5)]
        for name, result in [
            ("__str__", "X"),
            ("__repr__", "X"),
            ("__format__", "X"),
            ("__int__", 3),
            ("__index__", 3),
            ("__float__", 3.5),
            ("__iter__", _YIELDS_X),
            ("__len__", 0),
            ("__getitem__", "X"),
            ("__bool__", False),
            ("__hash__", 0),
            ("__eq__", True),
        ]
    ),
]
"""Each base, a value of it, a method a subclass overrides, and what it returns."""


class TestWritesASubclassThatOverridesAMethod:
    """The fast path never writes a subclass whose own method could change it."""

    @pytest.mark.parametrize(
        ("base", "made", "name", "result"),
        _OVERRIDES,
        ids=[f"{base.__name__}-{name}" for base, _, name, _ in _OVERRIDES],
    )
    @pytest.mark.parametrize("writer", ["bytes", "plain", "str"])
    def test_writes_as_the_slow_path_and_0_45_7(
        self, base: type, made: object, name: str, result: object, writer: str
    ) -> None:
        """The same text, or the same error, three ways."""
        kind = _overriding(base, name, result)

        def value() -> object:
            if issubclass(base, tuple) and base is not tuple:
                return {"v": kind(*cast("tuple[object, ...]", made))}
            return {"v": kind(made)}

        dumps, default = _WRITERS[writer]
        outcomes = []
        for write in (
            lambda: _released_dumps(value(), default),
            lambda: _text(_quiet(lambda: dumps(value()))),
            lambda: _text(_forced_slow(lambda: _quiet(lambda: dumps(value())))),
        ):
            try:
                outcomes.append(("written", write()))
            except (TypeError, ValueError) as error:
                outcomes.append(("raised", type(error).__name__))

        assert outcomes[1] == outcomes[2]
        assert outcomes[1] == outcomes[0]


class TestKeepsTheReleasedFormWhenTwoKeysWriteAlike:
    """Two keys written as the same text never hide a change in the first one."""

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_writes_as_0_45_7_did_and_warns(self, writer: str) -> None:
        """The offset seconds stay, and a warning names the change."""
        thirty = timezone(timedelta(seconds=30))
        value = {"1": time(3, 21, 50, tzinfo=thirty), 1: -5}
        dumps, default = _WRITERS[writer]

        warned = _warned(lambda: dumps(cast("Any", value)))

        assert _text(_quiet(lambda: dumps(cast("Any", value)))) == (
            _released_dumps(value, default)
        )
        assert warned

    def test_writes_alike_keys_quietly_when_nothing_changes(self) -> None:
        """The same pairs, in the same order: no warning."""
        value = {"1": 1, 1: 2}

        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = json_dumps_str(cast("Any", value))

        assert written == _released_dumps(value, json_default)


class _Shade(Enum):
    DARK = "dark"


@dataclass
class _PlainInner:
    x: int
    label: str | None = None
    _secret: str = "hidden"


@pydantic_dataclass
class _TypedInner:
    x: int


@pydantic_dataclass
class _Typed:
    id: UUID
    day: date
    at: datetime
    clock: time
    shade: _Shade
    tags: dict[str, str]
    counts: list[int]
    pair: tuple[int, str]
    many: tuple[float, ...]
    inner: _TypedInner
    plain: _PlainInner
    level: Literal["low", "high"]
    bounded: Annotated[int, Gt(0)]
    maybe: _TypedInner | None = None


def _typed(**changes: object) -> _Typed:
    """Return a `_Typed` whose fields hold `changes`, unchecked."""
    value = _Typed(
        id=UUID(int=7),
        day=date(2026, 1, 2),
        at=datetime(2026, 1, 2, 3, 4, 5),  # noqa: DTZ001
        clock=time(3, 4, 5),
        shade=_Shade.DARK,
        tags={"a": "b"},
        counts=[1, 2],
        pair=(1, "a"),
        many=(1.5, 2.5),
        inner=_TypedInner(1),
        plain=_PlainInner(1),
        level="low",
        bounded=3,
    )
    for name, item in changes.items():
        object.__setattr__(value, name, item)
    return value


_TRUE: Final = True
"""A bool, held where an int is typed."""

_TYPED_CHANGES: Final[dict[str, Callable[[], dict[str, object]]]] = {
    "as-made": dict,
    "aware-utc": lambda: {"at": datetime(2026, 1, 2, tzinfo=UTC)},
    "aware-seconds": lambda: {
        "clock": time(3, 4, tzinfo=timezone(timedelta(seconds=30)))
    },
    "uuid-as-text": lambda: {"id": "00000000-0000-0000-0000-000000000007"},
    "datetime-in-date": lambda: {"day": datetime(2026, 1, 2)},  # noqa: DTZ001
    "text-in-enum": lambda: {"shade": "dark"},
    "int-value-in-dict": lambda: {"tags": {"a": 1}},
    "int-key-in-dict": lambda: {"tags": {1: "b"}},
    "bool-in-list": lambda: {"counts": [True]},
    "list-in-tuple": lambda: {"pair": [1, "a"]},
    "int-in-many": lambda: {"many": (1,)},
    "plain-in-inner": lambda: {"inner": _PlainInner(1)},
    "bool-in-plain": lambda: {"plain": _PlainInner(x=cast("int", _TRUE))},
    "int-in-plain-label": lambda: {"plain": _PlainInner(1, cast("str", 2))},
    "other-literal": lambda: {"level": "mid"},
    "bool-in-bounded": lambda: {"bounded": True},
    "none-maybe": lambda: {"maybe": None},
    "inner-maybe": lambda: {"maybe": _TypedInner(2)},
    "bool-inside-inner": lambda: {"inner": _typed_inner(x=True)},
    "list-in-dict": lambda: {"tags": ["a"]},
    "pydantic-in-plain": lambda: {"plain": _TypedInner(1)},
}
"""Field values of a typed pydantic dataclass, some its types would turn."""


def _typed_inner(**changes: object) -> _TypedInner:
    """Return a `_TypedInner` whose fields hold `changes`, unchecked."""
    value = _TypedInner(1)
    for name, item in changes.items():
        object.__setattr__(value, name, item)
    return value


class TestWritesATypedPydanticDataclass:
    """A pydantic dataclass with common field types writes as 0.45.7 did, fast or slow."""

    @pytest.mark.parametrize("change", list(_TYPED_CHANGES))
    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_writes_as_the_slow_path_and_0_45_7(
        self, change: str, writer: str
    ) -> None:
        """The same text and the same warnings, fast or slow, and 0.45.7's text."""
        dumps, default = _WRITERS[writer]

        def value() -> object:
            return [_typed(**_TYPED_CHANGES[change]())]

        fast = _text(_quiet(lambda: dumps(value())))
        slow = _text(_forced_slow(lambda: _quiet(lambda: dumps(value()))))

        assert fast == slow
        assert fast == _released_dumps(value(), default)
        assert _warned(lambda: dumps(value())) == _forced_slow(
            lambda: _warned(lambda: dumps(value()))
        )

    def test_writes_one_as_made_on_the_fast_path(self) -> None:
        """No slow path for values each field writes as it is."""
        value = [_typed(), _typed(maybe=_TypedInner(2))]
        expected = _released_dumps(value, json_default)

        with (
            patch.object(_json, "_slow", side_effect=AssertionError),
            patch.object(_json, "_released", side_effect=AssertionError),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("error")
            written = json_dumps_str(cast("Any", value))

        assert written == expected


@dataclass(frozen=True)
class _AsText(BaseMetadata):
    """Metadata whose own pydantic schema writes the field as text."""

    def __get_pydantic_core_schema__(
        self, source: type, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        schema = handler(source)
        schema["serialization"] = core_schema.to_string_ser_schema()
        return schema


class _TextShade(Enum):
    """An `Enum` whose own pydantic schema writes a member as text."""

    DARK = 1

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _source: type, _handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_plain_validator_function(
            lambda value: value,
            serialization=core_schema.to_string_ser_schema(),
        )


@pydantic_dataclass
class _TextMetadata:
    n: Annotated[int, _AsText()]


@pydantic_dataclass
class _TextAnnotation:
    shade: _TextShade


@pydantic_dataclass
class _AddedSerialization:
    n: int


def _add_serialization(kind: Any) -> None:  # noqa: ANN401
    """Make the pydantic dataclass `kind` write its first field as text."""
    schema = kind.__pydantic_core_schema__
    field = schema["schema"]["fields"][0]["schema"]
    field["serialization"] = core_schema.to_string_ser_schema()
    del kind.__pydantic_serializer__
    kind.__pydantic_serializer__ = SchemaSerializer(schema)


_add_serialization(_AddedSerialization)


@dataclass
class _ExcludedHint:
    x: int
    hint: str = Field(default="", exclude=True)


@pydantic_dataclass
class _HoldsExcludedHint:
    inner: _ExcludedHint


_OWN_SCHEMAS: Final[dict[str, Callable[[], object]]] = {
    "metadata": lambda: _TextMetadata(n=5),
    "annotation": lambda: _TextAnnotation(shade=_TextShade.DARK),
    "core-schema": lambda: _AddedSerialization(n=5),
    "excluded-field": lambda: _HoldsExcludedHint(_ExcludedHint(1, "h")),
}
"""Pydantic dataclasses whose field serializer is not a function of the author."""


class TestWarnsForASerializerInAnOwnSchema:
    """A serializer a type or a class schema declares warns, fast or slow.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("make", list(_OWN_SCHEMAS))
    def test_takes_the_slow_path(self, make: str) -> None:
        """The class is never written on the fast path."""
        assert _json._pydantic_plain(type(_OWN_SCHEMAS[make]())) is None

    @pytest.mark.parametrize("make", list(_OWN_SCHEMAS))
    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_warns_as_the_slow_path_and_writes_0_45_7(
        self, make: str, writer: str
    ) -> None:
        """The same warnings as the slow path, and 0.45.7's text."""
        dumps, default = _WRITERS[writer]

        def value() -> object:
            return [_OWN_SCHEMAS[make]()]

        slow = _forced_slow(lambda: _warned(lambda: dumps(value())))

        assert slow
        assert _warned(lambda: dumps(value())) == slow
        assert _text(_quiet(lambda: dumps(value()))) == _released_dumps(
            value(), default
        )


class TestLooksForAnOffsetOnlyBesideAZonedValue:
    """Text that looks like an offset costs nothing beside a naive date and time."""

    def test_skips_the_slow_path(self) -> None:
        """A naive datetime beside text ending in Z or an offset."""
        value = [
            {
                "at": datetime(2026, 1, 2, 3, 4, 5),  # noqa: DTZ001
                "s": "XYZ",
                "t": "10:30+01:00",
            }
        ]
        expected = _released_dumps(value, json_default)

        with patch.object(_json, "_released", side_effect=AssertionError):
            written = json_dumps_str(cast("Any", value))

        assert written == expected


@pydantic_dataclass
class _Linked:
    name: str
    next: _Linked | None = None


class TestWritesLinkedTypedPydanticDataclasses:
    """A typed pydantic dataclass that holds another, shared or in a loop."""

    def test_writes_a_shared_one_each_time(self) -> None:
        """The same object held twice is written twice."""
        tail = _Linked("tail")
        value = [_Linked("a", tail), _Linked("b", tail)]

        written = json_dumps_str(cast("Any", value))

        assert written == _released_dumps(value, json_default)

    def test_refuses_a_loop_as_0_45_7_did(self) -> None:
        """One that holds itself raises a TypeError."""
        head = _Linked("head")
        object.__setattr__(head, "next", head)

        with pytest.raises(TypeError):
            _released_dumps([head], json_default)

        with pytest.raises(TypeError):
            json_dumps_str(cast("Any", [head]))

    def test_writes_one_missing_a_field_as_0_45_7_did(self) -> None:
        """A field that is not set: the same outcome as 0.45.7."""
        value = _Linked("a")
        object.__delattr__(value, "next")

        def outcome(write: Callable[[], object]) -> object:
            try:
                return _text(cast("str | bytes", write()))
            except (TypeError, AttributeError) as error:
                return type(error).__name__

        assert outcome(lambda: json_dumps_str(cast("Any", [value]))) == outcome(
            lambda: _released_dumps([value], json_default)
        )


def _outcome(write: Callable[[], str | bytes]) -> object:
    """Return the text `write` writes, or the name of the error it raises."""
    try:
        return _text(write())
    except (TypeError, ValueError, AttributeError) as error:
        return type(error).__name__


def _released_outcome(
    value: object, default: Callable[[object], object]
) -> object:
    """Return `_outcome` for 0.45.7 writing `value`."""
    return _outcome(lambda: _released_dumps(value, default))


@pydantic_dataclass
class _Base:
    x: int


@dataclass
class _AddsAField(_Base):
    y: int = 2


@pydantic_dataclass
class _AliasedField:
    x: int = Field(alias="y")


@pydantic_dataclass
class _HoldsPrivate:
    _x: int = 1


@pydantic_dataclass
class _HoldsBytes:
    b: bytes


@pydantic_dataclass
class _Unbuilt:
    x: _NeverDefined  # noqa: F821  # ty: ignore[unresolved-reference]


def _unbuilt() -> _Unbuilt:
    """Return an `_Unbuilt` whose field is set, though pydantic never built it."""
    value = object.__new__(_Unbuilt)
    object.__setattr__(value, "x", 1)
    return value


@dataclass
class _Configured:
    __pydantic_config__ = ConfigDict(ser_json_timedelta="float")
    x: int


@pydantic_dataclass
class _HoldsConfigured:
    inner: _Configured


@pydantic_dataclass
class _ManyFieldTypes:
    positive: list[Annotated[int, Gt(0)]]
    items: list


@pydantic_dataclass
class _LiteralEnum:
    shade: Literal[_Shade.DARK]


@pydantic_dataclass
class _Either:
    x: int | str


@pydantic_dataclass
class _MaybeAny:
    x: Any | None = None


@pydantic_dataclass
class _MaybeBytes:
    x: bytes | None = None


@pydantic_dataclass
class _PairWithBytes:
    pair: tuple[int, bytes]


@dataclass
class _PlainBytes:
    b: bytes


@pydantic_dataclass
class _HoldsPlainBytes:
    plain: _PlainBytes


@pydantic_dataclass
class _IntKeyed:
    names: dict[int, str]


@dataclass(frozen=True)
class _Passthrough(BaseMetadata):
    """Metadata whose own pydantic schema is the one pydantic builds."""

    def __get_pydantic_core_schema__(
        self, source: type, handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return handler(source)


class _OwnSchemaShade(Enum):
    """An `Enum` whose own pydantic schema takes any value and declares no serializer."""

    DARK = "dark"

    @classmethod
    def __get_pydantic_core_schema__(
        cls, _source: type, _handler: GetCoreSchemaHandler
    ) -> CoreSchema:
        return core_schema.no_info_plain_validator_function(lambda value: value)


@pydantic_dataclass
class _PassthroughMetadata:
    n: Annotated[int, _Passthrough()]


@pydantic_dataclass
class _PassthroughAnnotation:
    shade: _OwnSchemaShade


@pydantic_dataclass
class _NoFields:
    pass


@dataclass
class _NoPublicFields:
    _x: int = 1


@dataclass
class _Point2:
    x: int
    y: int = 0


def _unset_point() -> _Point2:
    """Return a `_Point2` whose field `x` is not set."""
    value = _Point2(1)
    del value.x
    return value


class _HidesItems(tuple[int, ...]):
    """A tuple that iterates as empty, though it holds items."""

    __slots__ = ()

    def __iter__(self) -> Iterator[int]:
        return iter(())


@pydantic_dataclass
class _HoldsAny:
    value: Any


_PATH_VALUES: Final[dict[str, Callable[[], object]]] = {
    "dataclass-adds-a-field": lambda: [_AddsAField(1, 3)],
    "aliased-field": lambda: [_AliasedField(y=1)],
    "private-field": lambda: [_HoldsPrivate()],
    "bytes-field": lambda: [_HoldsBytes(b"a")],
    "never-built": lambda: [_unbuilt()],
    "configured-dataclass-field": lambda: [_HoldsConfigured(_Configured(1))],
    "annotated-and-bare-list": lambda: [_ManyFieldTypes([1], [2])],
    "literal-of-an-enum": lambda: [_LiteralEnum(_Shade.DARK)],
    "union": lambda: [_Either(1)],
    "optional-any": lambda: [_MaybeAny(1)],
    "optional-bytes": lambda: [_MaybeBytes(None)],
    "tuple-with-bytes": lambda: [_PairWithBytes((1, b"a"))],
    "int-keyed-dict": lambda: [_IntKeyed({1: "a"})],
    "dataclass-with-bytes": lambda: [_HoldsPlainBytes(_PlainBytes(b"a"))],
    "metadata-with-own-schema": lambda: [_PassthroughMetadata(1)],
    "type-with-own-schema": lambda: [
        _PassthroughAnnotation(_OwnSchemaShade.DARK)
    ],
    "pydantic-without-fields": lambda: [_NoFields(), _NoFields()],
    "dataclass-without-public-fields": lambda: [
        _NoPublicFields(),
        _NoPublicFields(),
    ],
    "unset-field": lambda: [_unset_point()],
    "unset-field-in-a-batch": lambda: [_Point2(1), _unset_point()],
    "unset-field-in-pydantic": lambda: [_HoldsAny(_unset_point())],
    "tuple-hiding-items-in-pydantic": lambda: [_HoldsAny(_HidesItems((1, 2)))],
}
"""Values that take each way through the writer."""


class TestWritesEachPathAsTheSlowPathAnd0457:
    """Each way through the writer, fast or slow, writes what 0.45.7 wrote.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("make", list(_PATH_VALUES))
    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_writes_as_the_slow_path_and_0_45_7(
        self, make: str, writer: str
    ) -> None:
        """The same outcome and warnings as the slow path, and 0.45.7's outcome."""
        dumps, default = _WRITERS[writer]

        def write() -> str | bytes:
            return dumps(_PATH_VALUES[make]())

        fast = _quiet(lambda: _outcome(write))

        assert fast == _forced_slow(lambda: _quiet(lambda: _outcome(write)))
        assert fast == _released_outcome(_PATH_VALUES[make](), default)
        assert _warned(lambda: _outcome(write)) == _forced_slow(
            lambda: _warned(lambda: _outcome(write))
        )

    def test_reads_a_type_only_its_pydantic_class_resolves(self) -> None:
        """A dataclass field type that only pydantic resolves takes the slow path."""

        @dataclass
        class Local:
            x: int

        @dataclass
        class Plain:
            inner: Local

        @pydantic_dataclass
        class Holder:
            plain: Plain

        value = [Holder(Plain(Local(1)))]

        assert _text(json_dumps_str(cast("Any", value))) == _released_dumps(
            value, json_default
        )

    @pytest.mark.parametrize(
        ("make", "expected"),
        [
            (lambda: _PassthroughMetadata(1), None),
            (lambda: _PassthroughAnnotation(_OwnSchemaShade.DARK), None),
            (lambda: _ManyFieldTypes([1], [2]), "checks"),
        ],
    )
    def test_refuses_a_type_with_its_own_schema(
        self, make: Callable[[], object], expected: str | None
    ) -> None:
        """A type or metadata with its own pydantic schema never takes the fast path."""
        checks = _json._pydantic_plain(type(make()))

        assert (checks is None) == (expected is None)


class _SelfValued(Enum):
    """An `Enum` whose member is made to hold itself as its value."""

    ONE = 1


object.__setattr__(_SelfValued.ONE, "_value_", _SelfValued.ONE)


@dataclass(frozen=True)
class _FrozenKey:
    x: int


class _ShownRoot(RootModel[int]):
    @model_serializer
    def show(self) -> int:
        """Write the root as it is."""
        return self.root


class TestPublicViewWalksEveryShape:
    """`public_view` turns or refuses each shape a value may take."""

    def test_refuses_an_enum_that_holds_itself(self) -> None:
        """Its value leads back to itself, so it has no JSON form."""
        with pytest.raises(TypeError, match=CIRCULAR):
            public_view(_SelfValued.ONE)

    def test_refuses_an_enum_key_that_holds_itself(self) -> None:
        """Nobody can tell what such a key holds."""
        with pytest.raises(TypeError, match="Cannot tell"):
            public_view({_SelfValued.ONE: 1})

    def test_keeps_a_dataclass_class_as_it_is(self) -> None:
        """A dataclass itself, not an instance, has no fields to turn."""
        assert public_view(_Point2) is _Point2

    def test_writes_a_root_model_with_its_own_serializer(self) -> None:
        """Its serializer decides what it writes."""
        assert public_view(_ShownRoot(3)) == _ShownRoot(3).root

    def test_passes_over_an_unset_field_in_a_pydantic_object(self) -> None:
        """The field is left to the pydantic serializer, which refuses it."""
        with pytest.raises(Exception, match="has no attribute 'x'"):
            public_view(_HoldsAny(_unset_point()))

    def test_refuses_a_dict_key_holding_a_dataclass_in_a_pydantic_object(
        self,
    ) -> None:
        """The serializer cannot be told to leave out a field of a key."""
        with pytest.raises(TypeError, match="Cannot tell"):
            public_view(_HoldsAny({_FrozenKey(1): 1}))

    def test_refuses_a_mapping_key_holding_a_dataclass_in_a_pydantic_object(
        self,
    ) -> None:
        """A `Mapping` that is not a dict is looked through too."""
        with pytest.raises(TypeError, match="Cannot tell"):
            public_view(_HoldsAny(MappingProxyType({_FrozenKey(1): 1})))

    def test_writes_a_sequence_of_single_values_in_a_pydantic_object(
        self,
    ) -> None:
        """A list held twice, an `Enum` and an int: nothing to leave out."""
        shared = [1]

        assert public_view(_HoldsAny((shared, shared, _Shade.DARK, 2))) == {
            "value": [[1], [1], "dark", 2]
        }


class TestTypesInGivesUpOnTooManyValues:
    """`types_in` stops past its item limit."""

    def test_returns_none(self) -> None:
        """A value holding more items than the limit is not looked through."""
        with patch.object(_json, "_MAX_ITEMS", 3):
            assert types_in([[[1], [2]], [[3], [4]]]) is None


class TestUnknownRefusesAnyValue:
    """`unknown` is the fallback for a value with no JSON form."""

    def test_raises_type_error(self) -> None:
        """The error names the type."""
        with pytest.raises(
            TypeError, match="Type is not JSON serializable: object"
        ):
            _json.unknown(object())


class _NoOffset(tzinfo):
    """A time zone that gives no UTC offset."""

    def utcoffset(self, _dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, _dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, _dt: datetime | None) -> str | None:
        return None


_NO_OFFSET_VALUES: Final[dict[str, Callable[[], object]]] = {
    "short-time": lambda: [time(3, 4, 5, tzinfo=_NoOffset())],
    "long-time": lambda: [time(3, 4, 5, tzinfo=_NoOffset()), "a" * 600],
    "long-datetime": lambda: [
        datetime(2026, 1, 2, 3, 4, 5, tzinfo=_NoOffset()),
        "a" * 600,
    ],
}
"""Values whose time zone gives no UTC offset, so none is written."""


class TestWritesATimeZoneWithoutOffset:
    """A time zone that gives no offset writes as 0.45.7 did, with no warning."""

    @pytest.mark.parametrize("make", list(_NO_OFFSET_VALUES))
    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_writes_as_0_45_7(self, make: str, writer: str) -> None:
        """No offset is written and nothing warns."""
        dumps, default = _WRITERS[writer]
        value = _NO_OFFSET_VALUES[make]()

        assert _warned(lambda: dumps(value)) == []
        assert _text(dumps(value)) == _released_dumps(value, default)


class TestWeakCacheFreesAClassCachedTwice:
    """A function that caches the same class again while it runs."""

    def test_frees_the_class(self) -> None:
        """The class is freed, and the cache still answers for others."""
        entered: list[bool] = []

        @_json._weak_cache
        def again(kind: type) -> str:
            if not entered:
                entered.append(True)
                again(kind)
            return kind.__name__

        kind = type("Made", (), {})
        reference = weakref.ref(kind)

        assert again(kind) == "Made"
        assert again(kind) == "Made"

        del kind
        gc.collect()

        assert reference() is None
        assert again(int) == "int"


@dataclass
class _WritesWhenRead:
    """A dataclass whose unset field `x` writes JSON when read."""

    x: str

    def __getattr__(self, name: str) -> str:
        if name != "x":
            raise AttributeError(name)
        return json_dumps_str([datetime(2026, 1, 2, tzinfo=UTC)])


def _writes_when_read() -> _WritesWhenRead:
    """Return a `_WritesWhenRead` whose field `x` is not set."""
    value = _WritesWhenRead("")
    del value.x
    return value


class TestWritesInsideAWrite:
    """A write that runs while another is under way."""

    def test_warns_each_kind_once_after_the_outer_write(self) -> None:
        """Both writes keep the 0.45.7 form, and their warnings come once, at the end."""

        def value() -> Any:  # noqa: ANN401
            return [_writes_when_read(), datetime(2026, 1, 2, tzinfo=UTC)]

        written = _forced_slow(lambda: _quiet(lambda: json_dumps_str(value())))
        warned = _forced_slow(lambda: _warned(lambda: json_dumps_str(value())))

        assert written == _quiet(lambda: _released_dumps(value(), json_default))
        assert len(warned) == 1


class TestRefusesAValueNestedTooDeep:
    """A value nested deeper than 0.45.7 wrote raises as 0.45.7 did."""

    def test_raises_recursion_error(self) -> None:
        """Too deep for the standard library, so too deep here."""
        value: object = datetime(2026, 1, 2, tzinfo=UTC)
        for _ in range(200_000):
            value = [value]

        with pytest.raises(RecursionError):
            _released_dumps(value, json_default)

        with pytest.raises(RecursionError):
            json_dumps_str(cast("Any", value))


@dataclass
class _Point:
    x: int


class TestHeldLooksThroughOtherShapes:
    """`_held` reads what an `exclude=` can reach in any other shape.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(SimpleNamespace(point=_Point(1)), id="namespace"),
            pytest.param(MappingProxyType({_FrozenKey(1): 1}), id="field-key"),
            pytest.param(iter([1]), id="iterator"),
        ],
    )
    def test_is_unsure_of_what_no_exclude_reaches(self, value: object) -> None:
        """A dataclass, a key holding more than a value or an iterator is unsure."""
        unsure: list[bool] = []

        held, _ = _json._held(value, [], unsure, None, _json._Met())

        assert held is None
        assert unsure == [True]

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(frozenset({1, "a"}), id="set"),
            pytest.param(frozenset({_Shade.DARK}), id="enum-in-set"),
            pytest.param(SimpleNamespace(n=1, s="a"), id="namespace"),
            pytest.param(MappingProxyType({"k": [1]}), id="mapping"),
            pytest.param(
                SimpleNamespace(a=_SHARED_LIST, b=_SHARED_LIST), id="held-twice"
            ),
        ],
    )
    def test_is_sure_of_single_values(self, value: object) -> None:
        """Single values hold nothing an `exclude=` can reach."""
        unsure: list[bool] = []

        held, _ = _json._held(value, [], unsure, None, _json._Met())

        assert held is None
        assert unsure == []


@dataclass
class _OtherPart:
    a: int


@pydantic_dataclass
class _Part:
    u: int


@pydantic_dataclass
class _HoldsPart:
    part: _Part


def _holds_the_wrong_part() -> object:
    """Return a pydantic dataclass whose field was reassigned to another type."""
    held = _HoldsPart(_Part(1))
    held.part = cast("Any", _OtherPart(2))
    return held


@pydantic_dataclass
class _HoldsText:
    text: str


class TestWarnsForAFormThatRaises:
    """A value its own pydantic serializer refuses keeps its text and warns.

    Transitional: removed in 0.48.0.
    """

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_warns_when_a_field_holds_another_type(self, writer: str) -> None:
        """The 0.45.7 text is written, with a warning."""
        dumps, default = _WRITERS[writer]

        warned = _warned(lambda: dumps(_holds_the_wrong_part()))
        written = _text(_quiet(lambda: dumps(_holds_the_wrong_part())))

        assert warned
        assert written == _released_dumps(_holds_the_wrong_part(), default)

    @pytest.mark.parametrize("text", ["\ud800", "\ud83d\ude00"])
    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_stays_silent_for_a_surrogate(self, writer: str, text: str) -> None:
        """A surrogate, alone or in a pair, keeps the standard library."""
        dumps, _ = _WRITERS[writer]

        assert not _warned(lambda: dumps(_HoldsText(text)))

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_warns_beside_a_surrogate(self, writer: str) -> None:
        """A surrogate elsewhere does not hide a form that raises."""
        dumps, _ = _WRITERS[writer]

        assert _warned(lambda: dumps([_holds_the_wrong_part(), "\ud800"]))


type _Unresolved = dict[str, _OnlyForTypeChecking]  # noqa: F821  # ty: ignore[unresolved-reference]  # type: ignore[name-defined]


@pydantic_dataclass
class _CallsBack:
    x: int
    on_done: collections.abc.Callable[[int], _Unresolved] | None = None


class _PublicEntries(dict[str, object]):
    """A dict that writes only the entries without a leading `_`."""

    def items(self) -> Any:  # noqa: ANN401
        return [
            (key, value)
            for key, value in super().items()
            if not key.startswith("_")
        ]


@pydantic_dataclass
class _HoldsAnything:
    value: Any = None


class TestNeverFailsWhereAnEarlierReleaseWrote:
    """The checks behind the warnings never fail a write."""

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_an_alias_that_cannot_be_evaluated(self, writer: str) -> None:
        """A `type` alias naming a type-checking import is passed over."""
        dumps, _ = _WRITERS[writer]

        assert _text(_quiet(lambda: dumps([_CallsBack(1)]))) == (
            '[{"x":1,"on_done":null}]'
        )
        assert public_view(_CallsBack(1)) == {"x": 1, "on_done": None}

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_an_entry_a_dict_never_writes(self, writer: str) -> None:
        """Only what `items` gives is looked into for the warning."""
        dumps, default = _WRITERS[writer]
        value = {
            "ctx": _PublicEntries(
                a=1, _hidden=_HoldsAnything(_Model(fullName="x"))
            ),
            "at": datetime(2026, 1, 1, tzinfo=UTC),
        }

        written = _text(_quiet(lambda: dumps(value)))

        assert written == _released_dumps(value, default)


def test_an_ordinary_offset_beside_a_change_warns_nothing_of_its_own() -> None:
    """A `+02:00` time reads back the same, so only the UTC one warns."""
    zone = timezone(timedelta(hours=2))
    value = [
        datetime(2026, 1, 1, tzinfo=zone),
        datetime(2026, 1, 1, tzinfo=UTC),
    ]

    warned = _warned(lambda: json_dumps_bytes(value))  # ty: ignore[invalid-argument-type]

    assert warned == [json_write("utc").message]


def _also(base: Any, *args: object) -> Any:  # noqa: ANN401
    """Return a `base` value that is a dataclass with a private field too."""

    @dataclass(init=False, eq=False, repr=True)
    class _Also(base):
        label: str
        _token: str

    value = _Also.__new__(_Also, *args)
    if base in {dict, list}:
        base.__init__(value, *args)
    value.label = "shown"
    value._token = "PRIVATE"
    return value


@dataclass
class _Labelled:
    label: str
    _token: str


class _LabelledState(_Labelled, Enum):
    """An `Enum` of text values whose members are a dataclass too."""

    OK = "ok", "shown", "PRIVATE"

    def __new__(cls, code: str, *_: object) -> Self:
        member = object.__new__(cls)
        member._value_ = code
        return member

    def __init__(self, _code: str, label: str, token: str) -> None:
        _Labelled.__init__(self, label, token)

    __hash__ = Enum.__hash__


class _LabelledMixin(_Labelled, Enum):
    """An `Enum` whose values are the dataclass it comes from."""

    OK = "shown", "PRIVATE"


class _HoldsState(Enum):
    """An `Enum` whose value is a member of `_LabelledState`."""

    OUTER = _LabelledState.OK


_ALSO_DATACLASS: list[Any] = [
    pytest.param(_also(str, "x"), id="str"),
    pytest.param(_also(int, 1), id="int"),
    pytest.param(_also(float, 1.5), id="float"),
    pytest.param(_also(tuple, (1,)), id="tuple"),
    pytest.param(_also(date, 2026, 1, 1), id="date"),
    pytest.param(_also(datetime, 2026, 1, 1), id="datetime"),
    pytest.param(_also(time, 1), id="time"),
    pytest.param(_LabelledState.OK, id="enum"),
    pytest.param(_HoldsState.OUTER, id="enum-of-enum"),
]
"""Values that are a dataclass and a plain type at once, and can be hashed."""


class _AnyModel(BaseModel):
    value: Any


class _AnyRoot(RootModel[Any]):
    pass


class TestNeverWritesAPrivateFieldOfAMixedClass:
    """A dataclass that is also a plain type never shows a `_` field."""

    @pytest.mark.parametrize(
        "value",
        [
            *_ALSO_DATACLASS,
            pytest.param(_also(dict, {"a": 1}), id="dict"),
            pytest.param(_also(list, [1]), id="list"),
        ],
    )
    @pytest.mark.parametrize(
        "hold",
        [
            _HoldsAnything,
            lambda value: _AnyModel(value=value),
            _AnyRoot,
            lambda value: _HoldsAnything([{"k": value}]),
        ],
        ids=["dataclass", "model", "root", "nested"],
    )
    def test_inside_a_pydantic_object(
        self, value: object, hold: Callable[[object], object]
    ) -> None:
        """The 0.47 form is refused, and until then the 0.45.7 text is kept."""
        held = hold(value)

        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(held, quiet=True)
        if is_dataclass(held):
            assert "PRIVATE" not in _text(
                _quiet(lambda: json_dumps_bytes(cast("Any", held)))
            )

    @pytest.mark.parametrize("value", _ALSO_DATACLASS)
    def test_in_a_set_or_as_a_key(self, value: object) -> None:
        """A set or a key inside a pydantic object, or a key anywhere, is refused."""
        for held in (
            _HoldsAnything({value}),
            _HoldsAnything({value: 1}),
            {value: 1},
            {(value,): 1},
        ):
            with pytest.raises(TypeError, match="Cannot tell whether"):
                public_view(held, quiet=True)

    @pytest.mark.parametrize("value", _ALSO_DATACLASS)
    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_on_its_own(self, value: object, writer: str) -> None:
        """Outside a pydantic object it is written as 0.45.7 wrote it."""
        dumps, default = _WRITERS[writer]
        try:
            released = _released_dumps({"v": value}, default)
        except TypeError:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps({"v": value}))
            return

        written = _text(_quiet(lambda: dumps({"v": value})))

        assert written == released
        assert "PRIVATE" not in written

    def test_an_enum_of_dataclass_values_leaves_the_field_out(self) -> None:
        """An `Enum` whose values are its own dataclass shows the other fields."""
        view = public_view(_HoldsAnything(_LabelledMixin.OK), quiet=True)

        assert view == {"value": {"label": "shown"}}


@dataclass  # noqa: RUF049
class _MarkedText(str, Enum):  # noqa: UP042  # ty: ignore[invalid-dataclass]
    """A text `Enum` marked as a dataclass by mistake."""

    OK = "ok"


@dataclass  # noqa: RUF049
class _MarkedPlain(Enum):  # ty: ignore[invalid-dataclass]
    """An `Enum` marked as a dataclass by mistake."""

    OK = "ok"


class _OpenText(str, Enum):  # noqa: UP042
    """A text `Enum` that makes a member whose value is not its text."""

    A = "a"

    @classmethod
    def _missing_(cls, value: object) -> Self:
        member = str.__new__(cls, "unknown")
        member._name_ = "UNKNOWN"
        member._value_ = value
        return member


class _DayCode(date, Enum):
    """A `date` `Enum` whose value is a code."""

    NEW_YEAR = "ny", 2026, 1, 1

    def __new__(cls, code: str, *day: int) -> Self:
        member = date.__new__(cls, *cast("tuple[int, int, int]", day))
        member._value_ = code
        return member


class _Folded(dict[str, object]):
    """A dict that finds a key in any case."""

    def __contains__(self, key: object) -> bool:
        return super().__contains__(cast("str", key).lower())


class TestWritesAnOddEnumAsAnEarlierReleaseDid:
    """An `Enum` `to_json` reads another way takes the checked path."""

    @pytest.mark.parametrize(
        "member",
        [
            _MarkedText.OK,
            _MarkedPlain.OK,
            _OpenText("other"),
            _DayCode.NEW_YEAR,
        ],
        ids=["marked-text", "marked", "made-later", "date"],
    )
    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_keeps_the_text(self, member: Enum, writer: str) -> None:
        """The text is the one 0.45.7 wrote."""
        dumps, default = _WRITERS[writer]

        assert _text(_quiet(lambda: dumps({"s": member}))) == (
            _released_dumps({"s": member}, default)
        )

    def test_a_dict_that_folds_its_keys_beside_a_change(self) -> None:
        """Its own `in` is never called to look for a `None` key."""
        value = {
            "headers": _Folded(etag="x"),
            "at": datetime(2026, 1, 1, tzinfo=UTC),
        }

        assert _text(_quiet(lambda: json_dumps_bytes(cast("Any", value)))) == (
            '{"headers":{"etag":"x"},"at":"2026-01-01T00:00:00+00:00"}'
        )


@dataclass
class _Login:
    user: str
    _password: str = "PRIVATE"


class _HeldLogin(Enum):
    """An `Enum` whose value is a dataclass with a private field."""

    ADMIN = _Login("bob")


class _LoginOrMany(BaseModel):
    to: Sequence[_Login] | _Login


class _TextsOrLogin(BaseModel):
    to: Sequence[str] | _Login


class _NumbersOrLoginsByName(BaseModel):
    to: Sequence[int] | dict[str, _Login]


class _NumbersOrHeldLogin(BaseModel):
    to: Sequence[int] | _HeldLogin


class _Logins(BaseModel):
    to: Sequence[_Login]


@pydantic_dataclass
class _LoginOrManyRecord:
    to: Sequence[_Login] | _Login


class _QueueOrLogin(BaseModel):
    to: deque[int] | _Login


def _reassigned_logins() -> object:
    """Return a model whose sequence field was reassigned to one dataclass."""
    held = _Logins(to=[])
    held.to = cast("Any", _Login("bob"))
    return held


class TestNeverShowsAPrivateFieldAnExcludeMisses:
    """A field pydantic writes without the `exclude=` it was given is refused."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: _LoginOrMany(to=_Login("bob")), id="same"),
            pytest.param(lambda: _TextsOrLogin(to=_Login("bob")), id="texts"),
            pytest.param(
                lambda: _NumbersOrLoginsByName(to={"a": _Login("bob")}),
                id="dict",
            ),
            pytest.param(
                lambda: _NumbersOrHeldLogin(to=_HeldLogin.ADMIN), id="enum"
            ),
            pytest.param(_reassigned_logins, id="reassigned"),
            pytest.param(
                lambda: _LoginOrManyRecord(_Login("bob")), id="dataclass"
            ),
            pytest.param(
                lambda: {"rows": [_LoginOrMany(to=_Login("bob"))]}, id="nested"
            ),
        ],
    )
    def test_a_sequence_beside_a_dataclass(
        self, value: Callable[[], object]
    ) -> None:
        """Nobody can tell what the field writes, so the value is refused."""
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(value(), quiet=True)

    def test_a_queue_beside_a_dataclass(self) -> None:
        """The field is left out or the value is refused."""
        try:
            view = public_view(_QueueOrLogin(to=_Login("bob")), quiet=True)
        except TypeError:
            return

        assert view == {"to": {"user": "bob"}}

    def test_a_sequence_of_dataclasses_leaves_the_field_out(self) -> None:
        """The same field holding a sequence is written."""
        view = public_view(_LoginOrMany(to=[_Login("bob")]), quiet=True)

        assert view == {"to": [{"user": "bob"}]}

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    def test_keeps_the_released_text_and_warns(self, writer: str) -> None:
        """Until 0.47 the 0.45.7 text is written, with a warning."""
        dumps, default = _WRITERS[writer]
        value = _LoginOrManyRecord(_Login("bob"))

        assert _warned(lambda: dumps(value))
        assert _text(_quiet(lambda: dumps(value))) == (
            _released_dumps(value, default)
        )
        assert _released_dumps(value, default) == '{"to":{"user":"bob"}}'


@dataclass
class _Notes:
    login: _Login
    notes: dict[str, object]


class _HoldsNotes(BaseModel):
    held: _Notes
    rows: list[object] = []


class _OpenModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    login: _Login


class _NamedByAlias(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True)

    login: _Login
    hint: str = Field(serialization_alias="_password")


class _TwoWritePassword(BaseModel):
    model_config = ConfigDict(serialize_by_alias=True, extra="allow")

    login: _Login
    hint: str = Field(serialization_alias="_password")


class _ComputesPassword(BaseModel):
    login: _Login

    @computed_field
    @property
    def summary(self) -> dict[str, str]:
        return {"_password": "shown"}


class _SerializesAll(BaseModel):
    login: _Login

    @model_serializer
    def _write(self) -> dict[str, object]:
        return {"user": self.login.user, "kept": {"_password": "shown"}}


class _SerializesAField(BaseModel):
    login: _Login
    notes: int = 0

    @field_serializer("notes")
    def _write_notes(self, _value: int) -> dict[str, str]:
        return {"_password": "shown"}


class _SerializesEveryField(BaseModel):
    login: _Login

    @field_serializer("*", mode="wrap")
    def _write_each(self, value: object, handler: Any) -> object:  # noqa: ANN401
        return {"field": handler(value), "_password": "shown"}


class _AnnotatedSerializer(BaseModel):
    login: _Login
    notes: Annotated[int, PlainSerializer(lambda _: {"_password": "shown"})] = 0


class _NotesRoot(RootModel[dict[str, Any]]):
    pass


class _SerializedRoot(RootModel[dict[str, Any]]):
    @field_serializer("root")
    def _write_root(self, value: dict[str, Any]) -> dict[str, Any]:
        return {"keys": sorted(value), "_password": "shown"}


@pydantic_dataclass
class _PrivateRecord:
    name: str = "n"
    _password: str = "PRIVATE"


class _TextsOrRecord(BaseModel):
    to: Sequence[str] | _PrivateRecord


class _CamelLogin(BaseModel):
    model_config = ConfigDict(
        serialize_by_alias=True,
        alias_generator=lambda name: name.strip("_").title(),
    )

    to: Sequence[str] | _Login
    notes: dict[str, str] = {}


class _PasswordKey(Enum):
    KEY = "_password"


_PUBLIC_KEYS: dict[str, tuple[Callable[[], object], object]] = {
    "dict": (
        lambda: _HoldsNotes(held=_Notes(_Login("bob"), {"_password": "x"})),
        {
            "held": {"login": {"user": "bob"}, "notes": {"_password": "x"}},
            "rows": [],
        },
    ),
    "list": (
        lambda: _HoldsNotes(
            held=_Notes(_Login("bob"), {}), rows=[1, ({"_password": "x"},)]
        ),
        {
            "held": {"login": {"user": "bob"}, "notes": {}},
            "rows": [1, [{"_password": "x"}]],
        },
    ),
    "extra": (
        lambda: _OpenModel.model_validate(
            {"login": _Login("bob"), "_password": {"_password": "x"}}
        ),
        {"login": {"user": "bob"}, "_password": {"_password": "x"}},
    ),
    "alias": (
        lambda: _NamedByAlias(login=_Login("bob"), hint="x"),
        {"login": {"user": "bob"}, "_password": "x"},
    ),
    "computed": (
        lambda: _ComputesPassword(login=_Login("bob")),
        {"login": {"user": "bob"}, "summary": {"_password": "shown"}},
    ),
    "model-serializer": (
        lambda: _SerializesAll(login=_Login("bob")),
        {"user": "bob", "kept": {"_password": "shown"}},
    ),
    "field-serializer": (
        lambda: _SerializesAField(login=_Login("bob")),
        {"login": {"user": "bob"}, "notes": {"_password": "shown"}},
    ),
    "every-field-serializer": (
        lambda: _SerializesEveryField(login=_Login("bob")),
        {"login": {"field": {"user": "bob"}, "_password": "shown"}},
    ),
    "annotated-serializer": (
        lambda: _AnnotatedSerializer(login=_Login("bob")),
        {"login": {"user": "bob"}, "notes": {"_password": "shown"}},
    ),
    "root": (
        lambda: _NotesRoot({"login": _Login("bob"), "_password": "x"}),
        {"login": {"user": "bob"}, "_password": "x"},
    ),
    "root-in-list": (
        lambda: _HoldsNotes(
            held=_Notes(_Login("bob"), {}),
            rows=[_NotesRoot({"_password": "x"})],
        ),
        {
            "held": {"login": {"user": "bob"}, "notes": {}},
            "rows": [{"_password": "x"}],
        },
    ),
    "root-serializer": (
        lambda: _SerializedRoot({"login": _Login("bob")}),
        {"keys": ["login"], "_password": "shown"},
    ),
    "alias-of-a-private-field": (
        lambda: _CamelLogin.model_construct(to=["a"], notes={"Password": "x"}),
        {"To": ["a"], "Notes": {"Password": "x"}},
    ),
}
"""Values that hold a private field and public data under the same name, with their view."""


class TestKeepsPublicDataNamedLikeAPrivateField:
    """A key that public data or the object's own code writes is kept."""

    @pytest.mark.parametrize("name", sorted(_PUBLIC_KEYS))
    def test_writes_the_key(self, name: str) -> None:
        """The private field is left out and the public key is written."""
        value, view = _PUBLIC_KEYS[name]

        assert public_view(value(), quiet=True) == view

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: _HoldsNotes(
                    held=_Notes(_Login("bob"), {}),
                    rows=[{1: 1, "_password": "x"}],
                ),
                id="other-keys",
            ),
            pytest.param(
                lambda: _HoldsNotes(
                    held=_Notes(_Login("bob"), {}),
                    rows=[{_PasswordKey.KEY: "x"}],
                ),
                id="enum-key",
            ),
            pytest.param(
                lambda: _TwoWritePassword.model_validate(
                    {"login": _Login("bob"), "hint": "x", "_password": "y"}
                ),
                id="two-sources",
            ),
            pytest.param(
                lambda: _TextsOrRecord(to=_PrivateRecord()), id="pydantic-field"
            ),
            pytest.param(
                lambda: _CamelLogin.model_construct(to=_Login("bob")),
                id="private-alias",
            ),
        ],
    )
    def test_refuses_a_key_nobody_can_place(
        self, value: Callable[[], object]
    ) -> None:
        """A key that more than plain text keys could write is refused."""
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(value(), quiet=True)


@dataclass
class _Server:
    code: int
    options: dict[str, object] = field(default_factory=dict)


class _Database(_Server, Enum):
    """An `Enum` of dataclass values whose member got more state later."""

    MAIN = (1,)


_Database.MAIN.options["login"] = _Login("bob")


class _HoldsServer(BaseModel):
    value: _Server


@dataclass(frozen=True)
class _Titled:
    title: str


@dataclass(frozen=True)
class _TitledToken(_Titled):
    _token: str = "PRIVATE"


class _ParentValued(_TitledToken, Enum):
    """An `Enum` whose value is the parent dataclass of its members."""

    A = "a"

    def __new__(cls, title: str) -> Self:
        member = object.__new__(cls)
        member._value_ = _Titled(title)
        return member


class _HoldsDatabase(Enum):
    """An `Enum` whose value is a member of `_Database`."""

    OUTER = _Database.MAIN


class _HoldsMember(BaseModel):
    value: _Server | _TitledToken


class TestNeverShowsAPrivateFieldOfAnEnumMember:
    """An `Enum` member that is a dataclass shows no `_` field of its own."""

    @pytest.mark.parametrize(
        "hold",
        [
            _HoldsAnything,
            lambda value: _AnyModel(value=value),
            lambda value: _HoldsMember.model_construct(value=value),
            lambda value: _AnyModel(value=[{"k": value}]),
            _AnyRoot,
            lambda value: _AnyRoot(_HoldsDatabase.OUTER if value else None),
        ],
        ids=["dataclass", "model", "typed", "nested", "root", "enum-in-root"],
    )
    @pytest.mark.parametrize(
        "member",
        [_Database.MAIN, _ParentValued.A, _HoldsDatabase.OUTER],
        ids=["state", "parent-value", "enum-of-enum"],
    )
    def test_inside_a_pydantic_object(
        self, member: Enum, hold: Callable[[object], object]
    ) -> None:
        """What the member holds is written without its private fields."""
        assert "PRIVATE" not in repr(public_view(hold(member), quiet=True))

    def test_writes_the_state_of_the_member(self) -> None:
        """The other fields the member holds are written."""
        view = public_view(_AnyModel(value=_Database.MAIN), quiet=True)

        assert view == {
            "value": {"code": 1, "options": {"login": {"user": "bob"}}}
        }

    @pytest.mark.parametrize("writer", ["bytes", "str"])
    @pytest.mark.parametrize(
        "member",
        [_Database.MAIN, _ParentValued.A],
        ids=["state", "parent-value"],
    )
    def test_keeps_the_released_text(self, member: Enum, writer: str) -> None:
        """Until 0.47 the 0.45.7 text is written."""
        dumps, default = _WRITERS[writer]
        value = _HoldsAnything(member)

        written = _text(_quiet(lambda: dumps(value)))

        assert written == _released_dumps(value, default)
        assert "PRIVATE" not in written


class _Forwards:
    """An object that hands out the attributes of another one."""

    def __init__(self, target: object) -> None:
        self._target = target

    def __getattr__(self, name: str) -> object:
        return getattr(self._target, name)


class _FailsToForward:
    """An object whose attribute lookup raises."""

    def __getattr__(self, name: str) -> object:
        raise RuntimeError(name)


class _Profile(BaseModel):
    name: str = "ann"
    secret: str = "PRIVATE"


class TestRefusesAnObjectThatPassesForAnother:
    """An object that shows the fields of another class is never opened."""

    @pytest.mark.parametrize(
        "hold",
        [
            lambda value: value,
            lambda value: [value],
            lambda value: {"a": value},
            lambda value: {1: (value,)},
            _HoldsAnything,
            lambda value: _AnyModel(value=value),
            lambda value: _HoldsAnything({"k": [value]}),
            lambda value: _HoldsServer.model_construct(value=value),
        ],
        ids=[
            "alone",
            "list",
            "dict",
            "tuple",
            "dataclass",
            "model",
            "nested",
            "typed",
        ],
    )
    @pytest.mark.parametrize(
        "target",
        [lambda: _Forwards(_Login("bob")), lambda: _Forwards(_Profile())],
        ids=["dataclass", "model"],
    )
    def test_refuses_the_view(
        self, target: Callable[[], object], hold: Callable[[object], object]
    ) -> None:
        """Nobody can tell what it holds, so it is refused."""
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(hold(target()), quiet=True)

    def test_refuses_an_object_whose_lookup_raises(self) -> None:
        """A lookup that fails tells nothing, so it is refused."""
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view([_FailsToForward()], quiet=True)

    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_the_writers_refuse_it(self, writer: str) -> None:
        """Each writer raises as 0.45.7 did."""
        dumps, _ = _WRITERS[writer]

        with pytest.raises(TypeError, match="not JSON serializable"):
            dumps({"a": _Forwards(_Login("bob"))})


@pydantic_dataclass(frozen=True)
class _Tag:
    label: str


class _TagMember(_Tag, Enum):
    """An `Enum` of pydantic dataclass values, whose `value` cannot be read."""

    A = ("a",)


class _NoValue(str, Enum):  # noqa: UP042
    """A text `Enum` whose `value` raises."""

    A = "a"

    @property
    def value(self) -> str:
        raise RuntimeError


class _NoValueCode(Enum):
    """An `Enum` whose `value` raises."""

    A = 1

    @property
    def value(self) -> int:
        raise RuntimeError


class TestWritesAnEnumWhoseValueCannotBeRead:
    """An `Enum` whose `value` raises is written as 0.45.7 wrote it."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: {"e": _TagMember.A}, id="pydantic-dataclass"),
            pytest.param(lambda: [_NoValue.A], id="text"),
            pytest.param(lambda: _NoValue.A, id="text-alone"),
            pytest.param(lambda: _Box(_NoValue.A), id="in-dataclass"),
            pytest.param(lambda: {_NoValue.A: 1}, id="key"),
            pytest.param(lambda: _HoldsAnything(_NoValue.A), id="in-pydantic"),
            pytest.param(lambda: [_NoValueCode.A], id="code"),
        ],
    )
    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_keeps_the_text_or_the_error(
        self, value: Callable[[], object], writer: str
    ) -> None:
        """The text 0.45.7 wrote, or the error it raised."""
        dumps, default = _WRITERS[writer]
        try:
            released = _released_dumps(value(), default)
        except Exception as error:  # noqa: BLE001
            with pytest.raises(type(error)):
                _quiet(lambda: dumps(value()))
            return

        assert _text(_quiet(lambda: dumps(value()))) == released

    @pytest.mark.parametrize("name", ["_TagMember", "_NoValue"])
    def test_warns_and_refuses_the_view(self, name: str) -> None:
        """The 0.47 form cannot be told, so the write warns."""
        member = globals()[name].A

        assert _warned(lambda: json_dumps_bytes(cast("Any", [member])))
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view({"e": member}, quiet=True)
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(_HoldsAnything({1: {member}}), quiet=True)


class _AnyCase(StrEnum):
    """A text `Enum` that finds a member in any case."""

    RED = "red"
    BLUE = "blue"

    @classmethod
    def _missing_(cls, value: object) -> _AnyCase | None:
        return next(
            (member for member in cls if member.value == str(value).lower()),
            None,
        )


@dataclass
class _Painted:
    shade: object


class TestWritesAnEnumThatLooksUpMembersItself:
    """An `Enum` with its own `_missing_` is written fast, a member it made is checked."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: _AnyCase("RED"), id="alone"),
            pytest.param(
                lambda: [{"s": _AnyCase("Blue"), "n": 1}, (_AnyCase.RED,)],
                id="rows",
            ),
            pytest.param(lambda: {_AnyCase.RED: _OpenText.A}, id="key"),
            pytest.param(
                lambda: [_Painted(_AnyCase.RED), _Painted([_OpenText.A])],
                id="in-dataclass",
            ),
            pytest.param(
                lambda: [_Painted({_AnyCase.RED: 1}), 1], id="key-in-dataclass"
            ),
            pytest.param(
                lambda: [_Painted(1), _AnyCase.RED], id="beside-a-dataclass"
            ),
            pytest.param(lambda: [_AnyCase.RED, {1}], id="beside-a-set"),
            pytest.param(lambda: {(1, 2): _AnyCase.RED}, id="tuple-key"),
        ],
    )
    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_writes_a_listed_member_fast(
        self, value: Callable[[], object], writer: str
    ) -> None:
        """A member the class lists never takes the slow path."""
        dumps, default = _WRITERS[writer]
        try:
            released = _released_dumps(value(), default)
        except TypeError:
            with pytest.raises(TypeError):
                dumps(value())
            return

        with patch.object(_json, "_slow", side_effect=AssertionError("slow")):
            written = _text(dumps(value()))

        assert written == released

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: _OpenText("other"), id="alone"),
            pytest.param(
                lambda: [{"s": _OpenText({"a": 1})}, _AnyCase.RED], id="rows"
            ),
            pytest.param(lambda: [_Painted(_OpenText(1.5))], id="in-dataclass"),
            pytest.param(
                lambda: [_Painted(1), _Painted(_OpenText(1.5))], id="in-column"
            ),
            pytest.param(lambda: {_OpenText("k"): 1}, id="key"),
        ],
    )
    @pytest.mark.parametrize("writer", sorted(_WRITERS))
    def test_checks_a_member_made_later(
        self, value: Callable[[], object], writer: str
    ) -> None:
        """A member `_missing_` made is written as 0.45.7 wrote it."""
        dumps, default = _WRITERS[writer]
        try:
            released = _released_dumps(value(), default)
        except TypeError:
            with pytest.raises(TypeError):
                _quiet(lambda: dumps(value()))
            return

        assert _json._fast(value(), _json._FAST, {}) is None
        assert _text(_quiet(lambda: dumps(value()))) == released


class _TokenKeyed(_Labelled, Enum):
    """An `Enum` of dataclass members whose value is a dict with a `_token` key."""

    A = "shown", "PRIVATE"

    def __new__(cls, *_: object) -> Self:
        member = object.__new__(cls)
        member._value_ = {"_token": [1]}
        return member

    __hash__ = Enum.__hash__


class _OnlySerializer:
    """A class with a pydantic serializer and nothing else of pydantic."""

    __pydantic_serializer__ = SchemaSerializer(core_schema.any_schema())


class TestPlacesAKeyInWhatAValueHolds:
    """The helpers behind the check of what a pydantic object wrote."""

    def test_a_dataclass_that_is_a_dict_too_places_nothing(self) -> None:
        """Nobody can tell how it was written."""
        assert _json._children(_also(dict, {"a": 1}), {}) == {}

    def test_a_class_with_only_a_serializer_writes_no_key(self) -> None:
        """It declares no field and no code."""
        assert _json._own_sources(_OnlySerializer) == {}

    def test_a_private_field_of_a_member_wins_over_a_key_of_its_value(
        self,
    ) -> None:
        """The name is left out, whichever of the two is written."""
        exclude = _json._private({"m": _TokenKeyed.A}, [], [])

        assert exclude == {"m": {"_token": True}}
        assert _names_in({"m": _TokenKeyed.A}) == {"_token"}


class _OtherRows(list[object]):
    """A list that gives other items than it holds."""

    def __iter__(self) -> Iterator[object]:
        return iter([1])


class _OtherPair(tuple[object, ...]):
    """A tuple that gives other items than it holds."""

    __slots__ = ()

    def __iter__(self) -> Iterator[object]:
        return iter([1])


class _OtherEntries(dict[str, object]):
    """A dict that gives other keys than it holds."""

    def keys(self) -> Any:  # noqa: ANN401
        return ["k"]

    def __iter__(self) -> Iterator[str]:
        return iter(["k"])

    def __getitem__(self, key: str) -> object:
        return 1


@dataclass(frozen=True)
class _FrozenLogin:
    user: str
    _password: str = "PRIVATE"


class _OtherMembers(frozenset[object]):
    """A set that gives other members than it holds."""

    def __iter__(self) -> Iterator[object]:
        return iter([1])


class _ShowsALogin(dict[str, object]):
    """A dict whose `items` gives a dataclass it does not hold."""

    def items(self) -> Any:  # noqa: ANN401
        return [("login", _Login("bob"))]


class _ShowsLogins(list[object]):
    """A list that gives a dataclass it does not hold."""

    def __iter__(self) -> Iterator[object]:
        return iter([_Login("bob")])


class TestNeverShowsAPrivateFieldASubclassHolds:
    """A container is walked as a pydantic object reads it, whatever it overrides."""

    @pytest.mark.parametrize(
        "hold",
        [_HoldsAnything, lambda value: _AnyModel(value=[{"k": value}])],
        ids=["dataclass", "nested"],
    )
    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(lambda: _OtherRows([_Login("bob")]), id="list"),
            pytest.param(lambda: _OtherPair([_Login("bob")]), id="tuple"),
            pytest.param(lambda: _OtherEntries(a=_Login("bob")), id="dict"),
        ],
    )
    def test_leaves_the_field_out(
        self, value: Callable[[], object], hold: Callable[[object], object]
    ) -> None:
        """What the container holds itself is written without its private fields."""
        view = public_view(hold(value()), quiet=True)

        assert "PRIVATE" not in repr(view)
        assert "bob" in repr(view)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: _OtherMembers([_FrozenLogin("bob")]), id="held"
            ),
            pytest.param(lambda: _ShowsALogin(a=1), id="shown-by-items"),
            pytest.param(lambda: _ShowsLogins([1]), id="shown-when-iterated"),
            pytest.param(
                lambda: OrderedDict({_FrozenLogin("bob"): 1}), id="key"
            ),
        ],
    )
    def test_refuses_what_no_exclude_reaches(
        self, value: Callable[[], object]
    ) -> None:
        """A set, a key, or a dataclass the container only shows, is refused."""
        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(_HoldsAnything(value()), quiet=True)


class _HoldsLogin(BaseModel):
    login: _Login


class _HidesLogin(_HoldsLogin):
    login: _Login = Field(exclude=True)


@pydantic_dataclass
class _LoginRecord:
    login: _Login


@pydantic_dataclass
class _HiddenLoginRecord(_LoginRecord):
    login: Annotated[_Login, Field(exclude=True)]


@dataclass
class _PlainHolder:
    login: object = None


@dataclass
class _ClassLevelHolder(_PlainHolder):
    login: ClassVar[object] = _Login("bob")  # type: ignore[misc]  # ty: ignore[incompatible-attribute-override]


class _DeclaresBases(BaseModel):
    model: _HoldsLogin | None = None
    models: list[_HoldsLogin] = []
    record: _LoginRecord | None = None
    plain: _PlainHolder | None = None


class _LoginKey(Enum):
    A = _Login("bob")


class _SerializesLogin(_HoldsLogin):
    @field_serializer("login")
    def _write_login(self, _: object) -> dict[str, str]:
        return {"_password": "shown"}


class _SerializesItself(_HoldsLogin):
    @model_serializer
    def _write(self) -> dict[str, str]:
        return {"_password": "shown"}


class _HoldsInAttributes:
    def __init__(self, held: object) -> None:
        self.held = held


class _AliasedOpen(BaseModel):
    model_config = ConfigDict(extra="allow")

    x: int = Field(0, alias="y")


class _AliasedOpenByAlias(BaseModel):
    model_config = ConfigDict(extra="allow", serialize_by_alias=True)

    x: int = Field(0, alias="y")


class _ReadByAnotherName(BaseModel):
    model_config = ConfigDict(extra="allow")

    x: int = Field(0, validation_alias="X-Id")


_Stamp = Annotated[datetime, PlainSerializer(lambda _: {"_password": "shown"})]


class _LoginAndStamp(BaseModel):
    pair: tuple[Sequence[_Login] | _Login, _Stamp]


class _LoginOrStamp(BaseModel):
    to: Sequence[_Login] | _Login | _Stamp


class _LoginsOrStamps(BaseModel):
    to: dict[str, Sequence[_Login] | _Login | _Stamp]


class _StreamsRows(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    login: _Login
    rows: Any = Field(default=None, exclude=True)


class TestLooksForEveryPrivateFieldAValueHolds:
    """The names looked for come from all a value holds, written or not."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: _DeclaresBases(model=_HidesLogin(login=_Login("bob"))),
                id="excluded-in-a-subclass",
            ),
            pytest.param(
                lambda: _DeclaresBases(
                    models=[_HidesLogin(login=_Login("bob"))]
                ),
                id="excluded-in-a-list",
            ),
            pytest.param(
                lambda: _DeclaresBases(
                    record=_HiddenLoginRecord(_Login("bob"))
                ),
                id="excluded-in-a-dataclass",
            ),
            pytest.param(
                lambda: _DeclaresBases(plain=_ClassLevelHolder()),
                id="class-level",
            ),
            pytest.param(
                lambda: _DeclaresBases(
                    model=_HidesLogin.model_construct(login={_LoginKey.A: 1})
                ),
                id="excluded-in-a-subclass-as-a-key",
            ),
            pytest.param(
                lambda: _AliasedOpenByAlias.model_validate(
                    {"y": 1, "x": _Forwards(_Login("bob"))}
                ),
                id="extra-that-passes-for-another",
            ),
            pytest.param(
                lambda: _AliasedOpen.model_validate(
                    {"y": 1, "x": _Login("bob")}
                ),
                id="extra-named-as-a-field",
            ),
            pytest.param(
                lambda: _AliasedOpen.model_validate(
                    {"y": 1, "x": [{"k": _Login("bob")}]}
                ),
                id="extra-deep",
            ),
            pytest.param(
                lambda: _AliasedOpenByAlias.model_validate(
                    {"y": 1, "x": _Login("bob")}
                ),
                id="extra-beside-an-alias",
            ),
            pytest.param(
                lambda: _ReadByAnotherName.model_validate(
                    {"X-Id": 1, "x": _Login("bob")}
                ),
                id="extra-beside-a-validation-alias",
            ),
            pytest.param(
                lambda: _LoginAndStamp(
                    pair=(_Login("bob"), datetime(2026, 1, 1, tzinfo=UTC))
                ),
                id="serializer-beside-in-a-tuple",
            ),
            pytest.param(
                lambda: _LoginOrStamp(to=_Login("bob")),
                id="serializer-in-a-union",
            ),
            pytest.param(
                lambda: _LoginsOrStamps(
                    to={
                        "a": _Login("bob"),
                        "b": datetime(2026, 1, 1, tzinfo=UTC),
                    }
                ),
                id="serializer-in-a-dict",
            ),
        ],
    )
    def test_never_shows_the_field(self, value: Callable[[], object]) -> None:
        """The field is left out, or the value is refused."""
        try:
            view = public_view(value(), quiet=True)
        except TypeError as error:
            assert "Cannot tell whether" in str(error)  # noqa: PT017
            return

        assert "PRIVATE" not in repr(view)

    def test_names_a_field_any_container_holds(self) -> None:
        """A container is looked inside once, whatever kind it is."""
        held = SimpleNamespace(held=UserDict(a=deque([_Login("bob")])))
        held.itself = held

        assert _names_in([held, held]) == {"_password"}

    def test_never_looks_inside_an_object_it_cannot_write(self) -> None:
        """A class, a module or an object such as a client is passed over."""
        client = _HoldsInAttributes(_Login("bob"))

        assert _names_in([_Login, json, client, Enum]) == set()

    def test_never_reads_an_excluded_iterator(self) -> None:
        """A field the model leaves out is neither refused nor consumed."""
        rows = iter([1, 2])
        value = _StreamsRows(login=_Login("bob"), rows=rows)

        assert public_view(value, quiet=True) == {"login": {"user": "bob"}}
        assert next(rows) == 1

    def test_a_serializer_beside_a_dataclass_keeps_its_key(self) -> None:
        """What a serializer wrote in its own place is written as it is."""
        value = _LoginAndStamp(
            pair=([_Login("bob")], datetime(2026, 1, 1, tzinfo=UTC))
        )

        assert public_view(value, quiet=True) == {
            "pair": [[{"user": "bob"}], {"_password": "shown"}]
        }

    def test_places_many_keys_in_one_pass(self) -> None:
        """Each container is read once, however many keys it holds."""
        rows = [{"_password": str(index)} for index in range(200)]
        value = _HoldsNotes(held=_Notes(_Login("bob"), {}), rows=rows)

        with patch.object(
            _json, "_children", wraps=_json._children
        ) as children:
            view = cast("dict[str, object]", public_view(value, quiet=True))

        assert view["rows"] == rows
        assert children.call_count == len(rows) + 2


_OneOrMoreLogins = Sequence[_Login] | _Login
"""A union for which pydantic leaves nothing out of what it holds."""

_MASK = PlainSerializer(lambda _: {"_password": "masked"})


class _MaskedLogins(RootModel[_OneOrMoreLogins]):
    @field_serializer("root")
    def _write_root(self, _: object) -> str:
        return "masked"


class _HoldsLogins(BaseModel):
    held: RootModel[_OneOrMoreLogins]


class _ShowsLogin(BaseModel):
    held: _OneOrMoreLogins


class _MasksLogin(BaseModel):
    held: Annotated[_OneOrMoreLogins, _MASK]


class _MasksAndHidesLogin(BaseModel):
    held: Annotated[_Login, _MASK] = Field(exclude=True)


class _WritesMasked(BaseModel):
    held: _Login

    @model_serializer
    def _write(self) -> str:
        return "masked"


class _DeclaresShown(BaseModel):
    shown: _ShowsLogin | None = None


@pydantic_dataclass
class _ShownRecord:
    held: _OneOrMoreLogins


@pydantic_dataclass
class _HiddenRecord:
    held: Annotated[_Login, _MASK, Field(exclude=True)]


@pydantic_dataclass
class _DeclaresShownRecord:
    shown: _ShownRecord | None = None


@dataclass
class _ReadsALogin:
    held: _OneOrMoreLogins

    @property  # type: ignore[no-redef]
    def held(self) -> _Login:
        return _Login("bob")

    @held.setter
    def held(self, value: object) -> None:
        pass


class _HoldsAReader(BaseModel):
    reader: _ReadsALogin


class _Document(BaseModel):
    id: str = "1"
    login: _Login = _Login("bob")


class _WritesItself(_Document):
    @model_serializer
    def _write(self) -> dict[str, str]:
        return {"_password": "masked"}


class _WritesItsLogin(_Document):
    @field_serializer("login")
    def _write_login(self, _: object) -> dict[str, str]:
        return {"_password": "masked"}


class _HoldsAWriter(BaseModel):
    held: _WritesItsLogin


class _HoldsADocumentTwice(BaseModel):
    writer: _WritesItsLogin
    document: _Document


class _HoldsDocuments(BaseModel):
    documents: deque[dict[str, Any]]
    login: _Login


@pydantic_dataclass
class _TableRow:
    index: int
    _table: Any = field(default=None, repr=False)


class _HidesTable(BaseModel):
    index: int
    table: Any = Field(default=None, exclude=True)


def _names_in(value: object) -> set[str]:
    """Return the names `_private_names` finds in `value`."""
    met = _json._Met()
    _json._private_names(value, met)
    return met.names


def _with_attribute(holder: Any, value: object) -> object:  # noqa: ANN401
    """Return `holder` with `value` set as its attribute ``held``."""
    holder.held = value
    return holder


def _assigned(holder: Any, value: object) -> object:  # noqa: ANN401
    """Return `holder` with `value` set as its field ``shown``, unchecked."""
    holder.shown = value
    return holder


class TestCountsASerializerOnlyWhereItsClassWrote:
    """A serializer is its own code only where its class is known to have written."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda: _HoldsLogins.model_construct(
                    held=_MaskedLogins(_Login("bob"))
                ),
                id="subclass-of-the-declared-root",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(), _MasksLogin(held=_Login("bob"))
                ),
                id="another-class-with-a-serializer",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(), _MasksAndHidesLogin(held=_Login("bob"))
                ),
                id="another-class-that-leaves-the-field-out",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(), _WritesMasked(held=_Login("bob"))
                ),
                id="another-class-that-writes-itself",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(), _HoldsInAttributes(_Login("bob"))
                ),
                id="an-object-with-attributes",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(), OrderedDict(held=_Login("bob"))
                ),
                id="a-mapping-with-attributes",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShown(),
                    _with_attribute(OrderedDict(), _Login("bob")),
                ),
                id="a-mapping-with-the-field-as-an-attribute",
            ),
            pytest.param(
                lambda: _assigned(
                    _DeclaresShownRecord(), _HiddenRecord(_Login("bob"))
                ),
                id="another-dataclass-that-leaves-the-field-out",
            ),
            pytest.param(
                lambda: _HoldsAReader(
                    reader=cast("Any", _ReadsALogin)(_Login("bob"))
                ),
                id="a-field-computed-when-read",
            ),
        ],
    )
    def test_never_shows_the_field(self, value: Callable[[], object]) -> None:
        """The field is left out, or the value is refused."""
        try:
            view = public_view(value(), quiet=True)
        except TypeError as error:
            assert "Cannot tell whether" in str(error)  # noqa: PT017
            return

        assert "PRIVATE" not in repr(view)

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param(
                _WritesItself, {"_password": "masked"}, id="writes-itself"
            ),
            pytest.param(
                _WritesItsLogin,
                {"id": "1", "login": {"_password": "masked"}},
                id="writes-a-field-it-comes-with",
            ),
            pytest.param(
                lambda: _HoldsAWriter(held=_WritesItsLogin()),
                {"held": {"id": "1", "login": {"_password": "masked"}}},
                id="held-as-its-own-class",
            ),
            pytest.param(
                lambda: _HoldsDocuments(
                    documents=deque([{"_password": 1}]), login=_Login("bob")
                ),
                {"documents": [{"_password": 1}], "login": {"user": "bob"}},
                id="deque-of-documents",
            ),
        ],
    )
    def test_writes_the_key(
        self, value: Callable[[], object], expected: object
    ) -> None:
        """A key its own code or public data wrote is kept."""
        assert public_view(value(), quiet=True) == expected

    def test_refuses_a_key_two_classes_write_differently(self) -> None:
        """An object held under its class and under another one has no code of its own."""
        held = _WritesItsLogin()
        value = _HoldsADocumentTwice(writer=held, document=held)

        with pytest.raises(TypeError, match="Cannot tell whether"):
            public_view(value, quiet=True)

    def test_a_field_always_left_out_is_never_its_own_code(self) -> None:
        """A serializer on a field its class never writes accounts for no key."""
        assert _json._own_sources(_MasksAndHidesLogin) == {}


class TestLooksOnceAtWhatRowsShare:
    """What many rows hold in common is looked inside once per call."""

    @staticmethod
    def _opened(call: Callable[[], object]) -> int:
        """Return how many values `call` looks inside for a private name."""
        opened: list[int] = []

        def referents(*held: object) -> list[object]:
            opened.append(len(held))
            return gc.get_referents(*held)

        counting = SimpleNamespace(get_referents=referents)
        with patch.object(_json, "gc", counting), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            call()
        return sum(opened)

    def test_a_writer_looks_once_at_a_shared_private_value(self) -> None:
        """Each row and its own attributes, and the shared value once."""
        shared = {index: [index] for index in range(100)}
        rows: list[Any] = [_TableRow(index, shared) for index in range(50)]

        opened = self._opened(lambda: json_dumps_bytes(rows))

        assert opened < 3 * len(rows) + len(shared)

    def test_a_view_looks_once_at_a_shared_excluded_value(self) -> None:
        """Rows that each hold all the rows are looked inside once each."""
        rows = [_HidesTable(index=index) for index in range(50)]
        for row in rows:
            row.table = rows

        opened = self._opened(lambda: public_view(rows))

        assert opened < 6 * len(rows)

    def test_keeps_nothing_once_the_call_ends(self) -> None:
        """What a call looked at is freed, also when the call raises."""
        shared = _Login("bob")
        alive = weakref.ref(shared)
        rows: list[Any] = [_TableRow(0, shared), _TableRow(1, shared)]
        public_view(rows)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            json_dumps_bytes(rows)
        with pytest.raises(TypeError):
            public_view([*rows, iter(())])

        del shared, rows
        gc.collect()

        assert alive() is None


@pydantic_dataclass
class _Leaf:
    value: int = 1


@pydantic_dataclass
class _Plus:
    left: _Plus | _Times | _Leaf
    right: _Plus | _Times | _Leaf


@pydantic_dataclass
class _Times:
    left: _Plus | _Times | _Leaf
    right: _Plus | _Times | _Leaf


for _recursive in cast("list[Any]", [_Plus, _Times]):
    rebuild_dataclass(_recursive, force=True)


@pydantic_dataclass
class _Branch:
    number: int
    children: list[_Branch]


rebuild_dataclass(cast("Any", _Branch), force=True)


@pydantic_dataclass
class _NamedBranch(_Branch):
    name: str = "x"


def _expression(depth: int) -> object:
    """Return a tree of two classes that hold each other, `depth` levels deep."""
    tree: Any = _Leaf(1)
    for level in range(depth):
        tree = (_Plus if level % 2 else _Times)(tree, _Leaf(level))
    return tree


def _named_branches(depth: int) -> object:
    """Return a tree of a subclass held where its base class is declared."""
    tree = _NamedBranch(0, [])
    for level in range(depth):
        tree = _NamedBranch(level, [tree])
    return tree


type _LoginRows = list[_Login]


class _UsesAnAliasTwice(BaseModel):
    first: _LoginRows = []
    second: _LoginRows = []


class _UsesAnAliasOfAnAlias(BaseModel):
    first: dict[str, _LoginRows] = {}
    second: dict[str, _LoginRows] = {}


@dataclass
class _LooksLikeALogin:
    user: str

    def __post_init__(self) -> None:
        self._password = "PRIVATE"


class TestReadsWhatAFieldDeclares:
    """The classes a field declares are found once each, however they are named."""

    @pytest.mark.parametrize("build", [_expression, _named_branches])
    @pytest.mark.parametrize("write", [json_dumps_bytes, public_view])
    def test_a_deep_tree_reads_each_level_as_the_same_classes(
        self,
        build: Callable[[int], object],
        write: Callable[[object], object],
    ) -> None:
        """No level holds more classes than the tree has."""
        counts: list[int] = []
        candidates = _json._candidates

        def counting(*args: Any) -> tuple[type, ...]:  # noqa: ANN401
            found = candidates(*args)
            counts.append(len(found))
            assert len(found) <= 3  # noqa: PLR2004
            return found

        with (
            patch.object(_json, "_candidates", counting),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("ignore")
            write(build(12))

        assert len(counts) > 12  # noqa: PLR2004

    def test_rows_of_one_field_read_its_classes_once(self) -> None:
        """The classes of a wide union are read per class, not per row."""
        reads: list[type] = []
        declared = _json._declared

        def counting(kind: type) -> dict[int, Any]:
            reads.append(kind)
            return declared(kind)

        def count(rows: int) -> int:
            kinds: list[Any] = [
                pydantic_dataclass(
                    type(f"_Event{index}", (), {"__annotations__": {"at": Any}})
                )
                for index in range(5)
            ]
            batch: Any = pydantic_dataclass(
                type(
                    "_Batch",
                    (),
                    {
                        "__annotations__": {
                            "events": GenericAlias(
                                list, (functools.reduce(operator.or_, kinds),)
                            )
                        }
                    },
                )
            )
            reads.clear()
            value = batch(
                [kinds[row % 5](_Login("bob")) for row in range(rows)]
            )
            public_view(value)
            return len(reads)

        with patch.object(_json, "_declared", counting):
            assert count(50) == count(10) > 0

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(
                lambda held: _UsesAnAliasTwice.model_construct(first=[held]),
                id="twice",
            ),
            pytest.param(
                lambda held: _UsesAnAliasOfAnAlias.model_construct(
                    first={"a": [held]}
                ),
                id="alias-of-an-alias",
            ),
        ],
    )
    def test_an_alias_used_twice_names_its_classes(
        self, value: Callable[[object], object]
    ) -> None:
        """What another class writes in such a field stays private."""
        try:
            view = public_view(value(_LooksLikeALogin("bob")))
        except TypeError as error:
            assert "Cannot tell whether" in str(error)  # noqa: PT017
            return

        assert "PRIVATE" not in repr(view)

    def test_a_class_built_later_is_read_once_built(self) -> None:
        """A model built through the one that holds it declares its fields."""

        class Inner(BaseModel):
            model_config = ConfigDict(defer_build=True)

            login: _Login | None = None

        class Outer(BaseModel):
            inner: Inner

        value = Outer.model_validate({"inner": {}})
        value.inner.login = cast("Any", _LooksLikeALogin("bob"))

        try:
            view = public_view(value)
        except TypeError as error:
            assert "Cannot tell whether" in str(error)  # noqa: PT017
            return

        assert "PRIVATE" not in repr(view)

    def test_a_class_that_cannot_be_built_is_not_remembered(self) -> None:
        """What nobody can read is asked again, and counts as any class."""

        class Waits(BaseModel):
            later: _DefinedLater  # type: ignore[name-defined]  # noqa: F821  # ty: ignore[unresolved-reference]

        unread = _json._declared(Waits)

        assert [
            reference() for reference in unread[id(Waits)][_json._EXTRA]
        ] == [object]
        assert _json.runs_user_code(Waits)
        scopes = _json._scopes((Waits,), (Waits,), ["later"], _json._Met())
        assert scopes["later"][0] == (object,)

        Waits.model_rebuild(_types_namespace={"_DefinedLater": _Login})

        assert [
            reference()
            for reference in _json._declared(Waits)[id(Waits)]["later"]
        ] == [_Login]
        assert not _json.runs_user_code(Waits)
        scopes = _json._scopes((Waits,), (Waits,), ["later"], _json._Met())
        assert scopes["later"][0] == (_Login,)

    @pytest.mark.parametrize("decorate", [dataclass, pydantic_dataclass])
    def test_a_class_that_holds_itself_is_freed(
        self, decorate: Callable[[type], type]
    ) -> None:
        """A recursive class made at run time is freed once unused."""

        class Node:
            number: int
            child: Any = None

        kind = decorate(Node)
        check = _json._class_types(kind)
        assert callable(check)
        assert check(kind(1))
        assert not check(1)
        alive = weakref.ref(kind)

        del kind, Node
        gc.collect()

        assert alive() is None
        assert not check(1)

    def test_a_dataclass_built_later_is_written_as_its_fields(self) -> None:
        """Building a class later changes nothing in how it is written."""

        @pydantic_dataclass(config=ConfigDict(defer_build=True))
        class Later:
            number: int = 1

        assert _json._pydantic_plain(Later) is not None
        assert _json._pydantic_plain(_Login) is None

    @staticmethod
    def _family(size: int) -> list[Any]:
        """Return `size` classes made at run time that each hold all of them."""
        names = [f"_Kin{index}" for index in range(size)]
        namespace: dict[str, Any] = {}
        for name in names:
            namespace[name] = pydantic_dataclass(
                config=ConfigDict(defer_build=True)
            )(
                type(
                    name,
                    (),
                    {
                        "__annotations__": {
                            "held": f"list[{' | '.join(names)}]"
                        },
                        "held": field(default_factory=list),
                    },
                )
            )
        for name in names:
            rebuild_dataclass(
                namespace[name], force=True, _types_namespace=namespace
            )
        return list(namespace.values())

    @pytest.mark.parametrize("write", [json_dumps_bytes, public_view])
    def test_classes_that_hold_each_other_are_read_once(
        self, write: Callable[[object], object]
    ) -> None:
        """A second write reads nothing, and the first reads each class once."""
        family = self._family(6)
        tree = family[0]()
        tree.held = [family[1](), family[2]()]
        walked: list[object] = []
        merged: list[object] = []
        runs, merge = _json._schema_runs_code, _json._merged_classes

        def walking(schema: object) -> bool:
            walked.append(schema)
            return runs(schema)

        def merging(*args: Any) -> Any:  # noqa: ANN401
            merged.append(args)
            return merge(*args)

        with (
            patch.object(_json, "_schema_runs_code", walking),
            patch.object(_json, "_merged_classes", merging),
            warnings.catch_warnings(),
        ):
            warnings.simplefilter("ignore")
            write(tree)
            assert len(walked) == len(family)
            assert merged
            walked.clear()
            merged.clear()
            write(tree)

        assert not walked
        assert not merged

    def test_classes_that_hold_each_other_are_freed(self) -> None:
        """What is kept between writes keeps no class alive."""
        family = self._family(3)
        tree = family[0]()
        tree.held = [family[1]()]
        gc.collect()
        kept = len(_json._MERGED)
        public_view(tree)
        assert len(_json._MERGED) > kept
        alive = [weakref.ref(kind) for kind in family]

        del family, tree
        gc.collect()

        assert [reference() for reference in alive] == [None] * 3
        assert len(_json._MERGED) <= kept

    def test_the_base_model_itself_declares_no_class(self) -> None:
        """A field of any model writes what the model it holds writes."""

        class Holds(BaseModel):
            login: Any = None
            counts: Any = None

        class Envelope(BaseModel):
            payload: SerializeAsAny[BaseModel]

        holds = Holds(login=_Login("bob"), counts=Counter(_password=2))

        assert public_view(Envelope(payload=holds)) == {
            "payload": {
                "login": {"user": "bob"},
                "counts": {"_password": 2},
            }
        }
        assert not _json.runs_user_code(BaseModel)

    def test_a_root_model_of_no_type_declares_no_class(self) -> None:
        """What it holds is written by its own class."""

        class Envelope(BaseModel):
            payload: SerializeAsAny[RootModel]

        root = RootModel({"login": _Login("bob"), "counts": {"_password": 2}})

        assert public_view(Envelope(payload=root)) == {
            "payload": {
                "login": {"user": "bob"},
                "counts": {"_password": 2},
            }
        }
