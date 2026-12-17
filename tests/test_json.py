"""Tests for shared JSON serialization utilities."""

from __future__ import annotations

import json
import math
import threading
import time as time_module
import warnings
from collections import OrderedDict, deque
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple, overload
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    WrapSerializer,
    computed_field,
    field_serializer,
    model_serializer,
)
from pydantic.dataclasses import dataclass as pydantic_dataclass
from pydantic_core import to_json

from grelmicro import _json
from grelmicro._deprecation import json_write
from grelmicro._json import (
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
    with warnings.catch_warnings(record=True) as caught:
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
        """A NaN key next to a set raises `TypeError` in either order, as the set did."""
        items: list[tuple[object, object]] = [("s", {1}), (math.nan, 1)]
        value = dict(items if first == "set" else items[::-1])

        with pytest.raises(TypeError):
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

        assert caught[0].filename == __file__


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
            b'{"a":"\\ud800"}',
            b"[" * 300 + b"]" * 300,
            b'{"a":1}x',
            b"\xff\xfe\xfd",
        ],
        ids=["lone-surrogate", "deep", "trailing", "not-text"],
    )
    def test_a_document_it_refuses_raises_value_error(
        self, document: bytes
    ) -> None:
        """A lone surrogate escape, deep nesting and broken text are refused."""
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
        """A pydantic dataclass holding it keeps every data key, and warns."""
        value = _PydanticHolder(inner={"__all__": 1, "sib": {"_token": "data"}})

        with pytest.warns(Grelmicro047Warning):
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
