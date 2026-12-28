"""The transition of `auto` JSON log lines to pydantic_core.

Every test here goes with the transitional writer. `TestSwitchedIn047`
changes in 0.47.0, when the warned values take the pydantic_core form. The
rest is removed in 0.48.0, with the byte-identity guarantee.
"""

import builtins
import collections
import collections.abc
import contextlib
import dataclasses
import gc
import importlib
import json
import math
import pathlib
import re
import sys
import warnings
import weakref
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Final, Self, TextIO, cast
from unittest.mock import MagicMock
from uuid import UUID
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import (
    AnyUrl,
    BaseModel,
    HttpUrl,
    Secret,
    SecretBytes,
    SecretStr,
    TypeAdapter,
)
from pydantic_core import to_json

from grelmicro._deprecation import (
    LOG_JSON_VALUE,
    ORJSON_SERIALIZER_REFUSED,
    PENDING,
)
from grelmicro.errors import (
    Grelmicro047Warning,
    OrjsonSerializerFutureWarning,
    OrjsonSerializerWarning,
)
from grelmicro.log import _shared, configure
from grelmicro.log._shared import _stdlib_json_dumps, record_dumps
from tests._warnings import first_warning, without_resource_warnings
from tests.logging.conftest import BACKENDS, log_message

# ---------------------------------------------------------------------------
# The 0.45.7 `auto` writer, copied as the oracle. Removed in 0.48.0.
# ---------------------------------------------------------------------------


def _oracle_finite(obj: object, _seen: frozenset[int] = frozenset()) -> object:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict | list | tuple):
        if id(obj) in _seen:
            msg = "Circular reference detected"
            raise TypeError(msg)
        seen = _seen | {id(obj)}
        if isinstance(obj, dict):
            return {k: _oracle_finite(v, seen) for k, v in obj.items()}
        return [_oracle_finite(v, seen) for v in obj]
    return obj


def _oracle_public_fields(obj: Any) -> dict[str, object]:  # noqa: ANN401
    return {
        f.name: getattr(obj, f.name)
        for f in fields(obj)
        if not f.name.startswith("_")
    }


def _oracle_text_key(key: object) -> object:
    if isinstance(key, float) and not math.isfinite(key):
        return "null"
    if key is None or isinstance(key, str | int | float | bool):
        return key
    if isinstance(key, datetime | date | time):
        return key.isoformat()
    if isinstance(key, Enum):
        return _oracle_text_key(key.value)
    return str(key)


def _oracle_text_keys(obj: object) -> object:
    if isinstance(obj, dict):
        return {
            _oracle_text_key(k): _oracle_text_keys(v) for k, v in obj.items()
        }
    if isinstance(obj, list | tuple):
        return [_oracle_text_keys(v) for v in obj]
    return obj


def _oracle_default(obj: object) -> object:
    if isinstance(obj, datetime | date | time):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return _oracle_finite(obj.value)
    if is_dataclass(obj) and not isinstance(obj, type):
        return _oracle_finite(_oracle_public_fields(obj))
    return repr(obj)


def _oracle_dumps_once(obj: object) -> str:
    return json.dumps(
        obj,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=_oracle_default,
    )


_ORACLE_SURROGATE: Final = re.compile("[\ud800-\udfff]")


def oracle_stdlib(obj: object) -> str:
    """Return the line 0.45.7's `stdlib` wrote for `obj`."""

    def default(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        return repr(value)

    try:
        return json.dumps(obj, separators=(",", ":"), default=default)
    except TypeError:
        return json.dumps(
            _oracle_text_keys(obj), separators=(",", ":"), default=default
        )


def oracle(obj: object) -> str:
    """Return the line 0.45.7's `auto` wrote for `obj`."""
    try:
        text = _oracle_dumps_once(obj)
    except TypeError, ValueError:
        text = _oracle_dumps_once(_oracle_finite(_oracle_text_keys(obj)))
    if text.isascii() or _ORACLE_SURROGATE.search(text) is None:
        return text
    return _ORACLE_SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", text)


# ---------------------------------------------------------------------------
# Log-typical values
# ---------------------------------------------------------------------------


class _Color(Enum):
    RED = "red"
    ONE = 1
    DAY = date(2026, 1, 2)


@dataclass
class _Hidden:
    x: int
    when: datetime
    _token: str = "s3cret"


class _Odd:
    def __repr__(self) -> str:
        return "<Odd>"


class _Wrapped(Enum):
    SECRET = SecretStr("pw")


@dataclass
class _Field:
    value: object


class _UnhashableMeta(type):
    __hash__ = None  # type: ignore[assignment]


class _Unhashed(metaclass=_UnhashableMeta):
    def __repr__(self) -> str:
        return "<Unhashed>"


class _Text(str):
    __slots__ = ()


@dataclass
class _Payload(dict[str, object]):
    label: str


@dataclass
class _Rows(list[object]):
    label: str

    def __init__(self, items: list[object], label: str) -> None:
        super().__init__(items)
        self.label = label


@dataclass(eq=False)
class _Label(str):  # noqa: SLOT000
    text: str


@dataclass(eq=False)
class _Count(int):
    n: int


@dataclass(eq=False)
class _Ratio2(float):
    x: float


@dataclass(init=False, eq=False)
class _When(datetime):
    label: str = "internal"


@dataclass(init=False, eq=False)
class _Id(UUID):
    label: str = "internal"


_SCALAR_DATACLASSES: Final = [
    _Label("ok"),
    _Count(3),
    _Ratio2(0.5),
    _Ratio2(5e-05),
    _Ratio2(float("nan")),
    _When(2026, 1, 2, tzinfo=UTC),
    _Id(int=7),
]
"""Dataclasses that are also a scalar, which 0.45.7 wrote as the scalar."""

_FIELD_READS: list[str] = []
"""The reads of `_Counted.value`, one entry each."""


@dataclass
class _Counted:
    value: object

    def __getattribute__(self, name: str) -> object:
        if name == "value":
            _FIELD_READS.append(name)
        return object.__getattribute__(self, name)


def _deep(value: object, depth: int) -> object:
    """Return `value` nested in `depth` lists."""
    for _ in range(depth):
        value = [value]
    return value


def _payload() -> _Payload:
    """Return a dataclass that is also a dict, holding one item."""
    payload = _Payload("internal")
    payload["count"] = 3
    return payload


class _EnumKey(Enum):
    EMPTY = None
    YES = True
    HALF = 1.5
    NAN = float("nan")
    RAW = b"x"
    PAIR = (1, 2)


class _Status(str, Enum):  # noqa: UP042 - the mixin whose value differs
    ACTIVE = "active"

    def __new__(cls, text: str) -> Self:
        member = str.__new__(cls, text)
        member._value_ = 1
        return member


class _Code(int, Enum):
    FIVE = 5

    def __new__(cls, number: int) -> Self:
        member = int.__new__(cls, number)
        member._value_ = "five"
        return member


class _Ratio(float, Enum):
    TINY = 5e-05

    def __new__(cls, number: float) -> Self:
        member = float.__new__(cls, number)
        member._value_ = "tiny"
        return member


class _Day(date, Enum):
    FIRST = (2026, 1, 2)

    def __new__(cls, year: int, month: int, day: int) -> Self:
        member = date.__new__(cls, year, month, day)
        member._value_ = "first"
        return member


class _Moment(datetime, Enum):
    START = (2026, 1, 2, 3, 4, 5, 0, UTC)


class _Clock(time, Enum):
    NOON = (12, 0)


class _OddFloat(float):
    __slots__ = ()

    def __abs__(self) -> float:
        msg = "no abs"
        raise RuntimeError(msg)

    def __float__(self) -> float:
        msg = "no float"
        raise RuntimeError(msg)


class _ShortId(UUID):
    __slots__ = ()

    def __str__(self) -> str:
        return "short"


class _Items(list[object]):
    """A container that a weak reference can point to."""


class _Table(dict[str, object]):
    """A container that a weak reference can point to."""


class _Tags(set[object]):
    """A container that a weak reference can point to."""


_PROXIED: Final = (
    _Items([1, {"secret": "x"}]),
    _Table({"secret": "x"}),
    _Tags({b"x"}),
)
"""Containers kept alive for the proxies the tests log."""


class _Lying(list[object]):
    """A list whose `len` is not the number of its items."""

    def __init__(self, items: list[object], length: int) -> None:
        super().__init__(items)
        self.length = length

    def __len__(self) -> int:
        return self.length


class _CountedKey:
    def __init__(self) -> None:
        self.calls = 0

    def __str__(self) -> str:
        self.calls += 1
        return "counted"


class _Secret(BaseModel):
    user: str
    password: SecretStr


_ZONES: Final = [
    None,
    UTC,
    timezone(timedelta(hours=5, minutes=30, seconds=10)),
    timezone(timedelta(hours=-3)),
    ZoneInfo("Europe/Zurich"),
]

_LONE_SURROGATES: Final = ["a\ud800b", "Zürich\udcff", "\udfff"]

_leaves = st.one_of(
    st.text(),
    st.sampled_from(_LONE_SURROGATES),
    st.integers(),
    st.integers(min_value=-(2**80), max_value=2**80),
    st.floats(),
    st.booleans(),
    st.none(),
    st.uuids(),
    st.sampled_from(list(_Color)),
    st.datetimes(timezones=st.sampled_from(_ZONES)),
    st.dates(),
    st.times(timezones=st.sampled_from(_ZONES)),
    st.builds(
        _Hidden,
        x=st.integers(),
        when=st.datetimes(timezones=st.sampled_from(_ZONES)),
    ),
    st.builds(ValueError, st.text()),
    st.just(_Odd()),
    st.frozensets(st.integers(), max_size=3),
    st.sets(st.integers(), max_size=3),
    st.binary(max_size=4),
    st.decimals(allow_nan=False),
    st.builds(complex, st.floats(), st.floats()),
    st.builds(SecretStr, st.text()),
    st.builds(SecretBytes, st.binary(max_size=4)),
    st.sampled_from(
        [
            AnyUrl("https://a.example/x"),
            TypeAdapter(HttpUrl).validate_python("https://a.example/y"),
            Secret[int](3),
            _Wrapped.SECRET,
            _payload(),
            _Rows([1], "internal"),
            _Moment.START,
            _Clock.NOON,
            _OddFloat(5e-05),
            _OddFloat(0.5),
        ]
    ),
    st.sampled_from(range(len(_SCALAR_DATACLASSES))).map(
        _SCALAR_DATACLASSES.__getitem__
    ),
    st.builds(_Field, st.builds(SecretStr, st.text())),
)

_keys = st.one_of(
    st.text(),
    st.integers(),
    st.none(),
    st.booleans(),
    st.floats(),
    st.uuids(),
    st.dates(),
    st.sampled_from(list(_Color)),
)

_values = st.recursive(
    _leaves,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.tuples(children, children),
        st.dictionaries(_keys, children, max_size=4),
    ),
    max_leaves=12,
)

_records = st.dictionaries(st.text(), _values, max_size=12)


@pytest.fixture(autouse=True)
def _fresh_warnings() -> Generator[None]:
    """Forget the kinds an earlier test warned about."""
    _shared._LOG_JSON_WARNED.clear()
    yield
    _shared._LOG_JSON_WARNED.clear()


# ---------------------------------------------------------------------------
# Byte identity with 0.45.7. Removed in 0.48.0.
# ---------------------------------------------------------------------------


class TestRemovedIn048:
    """`auto` writes the bytes 0.45.7's `auto` wrote."""

    @settings(
        max_examples=600,
        deadline=None,
        suppress_health_check=[HealthCheck.too_slow],
    )
    @given(record=_records)
    def test_every_record_is_written_as_0_45_7_wrote_it(
        self, record: dict[str, object]
    ) -> None:
        """Any record of log-typical values comes out byte-identical."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            written = record_dumps(record)

        # Assert
        assert written == oracle(record)

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(
                {"time": datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)},
                id="utc",
            ),
            pytest.param(
                {"t": time(1, 2, 3, tzinfo=UTC)},
                id="utc-time",
            ),
            pytest.param(
                {"t": datetime(2026, 1, 1, tzinfo=_ZONES[2])},
                id="offset-seconds",
            ),
            pytest.param(
                {"by_day": {datetime(2026, 1, 1, tzinfo=UTC): 1}}, id="utc-key"
            ),
            pytest.param({"m": "Zürich\udcff"}, id="lone-surrogate"),
            pytest.param({"b": b"\xff\x00"}, id="invalid-utf8"),
            pytest.param(
                {"s": _Hidden(1, datetime(2026, 1, 1, tzinfo=UTC))},
                id="private-field",
            ),
            pytest.param(
                {"f": float("nan"), "i": float("-inf")}, id="non-finite"
            ),
            pytest.param({1: "a", "1": "b"}, id="colliding-keys"),
            pytest.param({"e": ValueError("boom"), "o": _Odd()}, id="repr"),
            pytest.param({"k": {_Color.DAY: 1, UUID(int=1): 2}}, id="odd-keys"),
            pytest.param(
                {"big": 2**70, "tiny": 5e-324, "huge": 1e22}, id="numbers"
            ),
            pytest.param({"id": _ShortId(int=1)}, id="uuid-subclass-str"),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "id": [_ShortId(int=1)]},
                id="uuid-subclass-str-fallback",
            ),
            pytest.param(
                {"by": {1e-07: 1, 1e22: 2, -2.5e-10: 3, 0.5: 4}},
                id="float-keys-in-exponent-form",
            ),
            pytest.param(
                {"p": [weakref.proxy(value) for value in _PROXIED]},
                id="weakref-proxy",
            ),
            pytest.param(
                {"u": _Unhashed(), "l": [_Unhashed()], "d": {"a": _Unhashed()}},
                id="unhashable-metaclass",
            ),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "payload": _payload()},
                id="dataclass-dict",
            ),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "items": _Rows([1], "internal")},
                id="dataclass-list",
            ),
            pytest.param(
                {"values": _SCALAR_DATACLASSES}, id="dataclass-scalar"
            ),
            # Only these values, so the walk reaches each one: an odd key
            # or a float subclass before them sends the record to the
            # 0.45.7 writer first.
            pytest.param({"payload": _payload()}, id="dataclass-dict-walked"),
            pytest.param(
                {"when": _When(2026, 1, 2, tzinfo=UTC), "id": _Id(int=7)},
                id="dataclass-scalar-walked",
            ),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "values": _SCALAR_DATACLASSES},
                id="dataclass-scalar-fallback",
            ),
            pytest.param(
                {"deep": _deep([_SCALAR_DATACLASSES], 600)},
                id="dataclass-scalar-deep",
            ),
            pytest.param(
                {"s": _Status.ACTIVE, "c": _Code.FIVE, "r": _Ratio.TINY},
                id="mixin-enum",
            ),
            pytest.param(
                {"d": _Day.FIRST, "m": _Moment.START, "c": _Clock.NOON},
                id="date-mixin-enum",
            ),
            pytest.param(
                {"small": _OddFloat(5e-05), "half": _OddFloat(0.5)},
                id="float-subclass-methods",
            ),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "half": [_OddFloat(0.5)]},
                id="float-subclass-methods-fallback",
            ),
        ],
    )
    def test_known_case_is_written_as_0_45_7_wrote_it(
        self, record: dict[object, object]
    ) -> None:
        """Each value that pydantic_core alone writes differently comes out the same."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            written = record_dumps(record)  # type: ignore[arg-type]

        # Assert
        assert written == oracle(record)

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_backend_line_is_unchanged(
        self,
        backend: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """Each backend writes the line 0.45.7 wrote for its record."""
        # Arrange
        seen: list[tuple[str, str]] = []

        def both(record: Mapping[str, Any], **kwargs: Any) -> str:  # noqa: ANN401
            line = record_dumps(record, **kwargs)
            seen.append((line, oracle(dict(record))))
            return line

        monkeypatch.setattr("grelmicro.log._shared.record_dumps", both)
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        monkeypatch.setenv("GREL_LOG_CALLER_ENABLED", "true")
        configure()

        # Act
        log_message(
            backend,
            "request handled",
            user_id=123,
            duration_ms=12.5,
            request_id=UUID(int=1),
            spot=_Hidden(1, datetime(2026, 1, 1, tzinfo=_ZONES[2])),
            color=_Color.RED,
            city="Zürich",
        )

        # Assert
        out = capsys.readouterr().out
        [(line, expected)] = seen
        assert line == expected
        assert line in out


# ---------------------------------------------------------------------------
# Warned values. Switched in 0.47.0.
# ---------------------------------------------------------------------------

_WARNED: Final = [
    pytest.param({1, 2}, "`set`", id="set"),
    pytest.param(frozenset({1}), "`frozenset`", id="frozenset"),
    pytest.param(b"abc", "`bytes`", id="bytes"),
    pytest.param(bytearray(b"abc"), "`bytearray`", id="bytearray"),
    pytest.param(
        _Secret(user="a", password=SecretStr("pw")),
        "pydantic model",
        id="pydantic-model",
    ),
    pytest.param({None: 1}, "`None` dict key", id="none-key"),
    pytest.param({float("nan"): 1}, "NaN or infinite dict key", id="nan-key"),
    pytest.param({(1, 2): 1}, "`tuple` dict key", id="tuple-key"),
    pytest.param({complex(1, 2): 1}, "`complex` dict key", id="complex-key"),
    pytest.param(
        {frozenset({1}): 1}, "`frozenset` dict key", id="frozenset-key"
    ),
    pytest.param(
        {ValueError("x"): 1}, "`ValueError` dict key", id="exception-key"
    ),
    pytest.param(Decimal("1.5"), "`Decimal`", id="decimal"),
    pytest.param(Path("/srv"), f"`{type(Path()).__name__}`", id="path"),
    pytest.param(timedelta(seconds=1), "`timedelta`", id="timedelta"),
    pytest.param(collections.deque([1]), "`deque`", id="deque"),
    pytest.param(ip_address("10.0.0.1"), "`IPv4Address`", id="ip-address"),
    pytest.param(Fraction(1, 2), "`Fraction`", id="fraction"),
    pytest.param(AnyUrl("https://a.example/x"), "`AnyUrl`", id="any-url"),
    pytest.param(
        TypeAdapter(HttpUrl).validate_python("https://a.example/x"),
        "`HttpUrl`",
        id="http-url",
    ),
    pytest.param(SecretStr("pw"), "`SecretStr`", id="secret-str"),
    pytest.param(SecretBytes(b"pw"), "`SecretBytes`", id="secret-bytes"),
    pytest.param(Secret[int](3), "`Secret", id="secret"),
    pytest.param(complex(1, 2), "`complex`", id="complex"),
    pytest.param(_Wrapped.SECRET, "`SecretStr`", id="inside-an-enum"),
    pytest.param(_Field(SecretStr("pw")), "`SecretStr`", id="dataclass-field"),
    pytest.param(_Field(complex(1, 2)), "`complex`", id="complex-field"),
]


def _failing_display(
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: TextIO | None = None,
    line: str | None = None,
) -> None:
    """Fail to show a warning, as a broken `showwarning` does."""
    _ = message, category, filename, lineno, file, line
    msg = "display failed"
    raise RuntimeError(msg)


def test_rebuilt_key_is_read_once() -> None:
    """A dict key the standard library refuses is turned into text once."""
    # Arrange
    key = _CountedKey()

    # Act
    rebuilt = _shared.rebuilt({key: 1}, keys=True)

    # Assert
    assert rebuilt == {"counted": 1}
    assert key.calls == 1


class TestSwitchedIn047:
    """A value pydantic_core writes differently keeps its form and warns once."""

    @pytest.mark.parametrize(("value", "kind"), _WARNED)
    def test_value_keeps_its_form_and_warns_once(
        self, value: object, kind: str
    ) -> None:
        """The line is the one 0.45.7 wrote, and the kind warns only the first time."""
        # Arrange
        record = {"msg": "odd", "value": value}

        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            first = record_dumps(record)
            second = record_dumps(record)

        # Assert
        assert first == second == oracle(record)
        assert [type(w.message) for w in without_resource_warnings(caught)] == [
            Grelmicro047Warning
        ]
        message = str(first_warning(caught, Grelmicro047Warning).message)
        assert kind in message
        assert "0.47.0" in message
        assert "once per kind of value per process" in message

    @given(st.floats(allow_nan=False, allow_infinity=False))
    def test_float_in_exponent_form_is_noted(self, value: float) -> None:
        """A float Python writes with an exponent is left to the standard library.

        pydantic_core writes exponents differently from one version to the
        next, so the rule follows the float's `repr`, as 0.45.7 wrote it.
        """
        # Arrange
        walk = _shared._Walk()

        # Act
        kept = _shared._float(value, walk)

        # Assert
        assert kept == value
        assert walk.exponent == ("e" in repr(value))

    @pytest.mark.parametrize(
        "value",
        [1e22, -1e16, 1.5e300, 1.7976931348623157e308, 5e-324, 2.5e-10],
    )
    def test_float_with_any_exponent_keeps_its_form(self, value: float) -> None:
        """A large or tiny float is written as 0.45.7 wrote it, quietly."""
        # Arrange
        record = {"n": value}

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = record_dumps(record)

        # Assert
        assert written == oracle(record)

    @pytest.mark.parametrize("value", [1.2e-05, -3e-07, 1e-09])
    def test_small_float_keeps_its_form_and_warns_nothing(
        self, value: float
    ) -> None:
        """A float in exponent notation is the same number, so it stays quiet."""
        # Arrange
        record = {"duration": value}

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = record_dumps(record)

        # Assert
        assert written == oracle(record)

    def test_warning_is_visible_with_the_default_filter(self) -> None:
        """With the default filter, the warning prints once per kind."""
        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.resetwarnings()
            warnings.simplefilter("default")
            record_dumps({"tags": {"a"}})
            record_dumps({"tags": {"b"}})

        # Assert
        assert [type(w.message) for w in without_resource_warnings(caught)] == [
            Grelmicro047Warning
        ]

    def test_secret_in_a_model_is_not_in_the_warning(self) -> None:
        """The warning names the kind, never the value."""
        # Act
        with pytest.warns(Grelmicro047Warning) as caught:
            record_dumps({"m": _Secret(user="alice", password=SecretStr("pw"))})

        # Assert
        assert "alice" not in str(
            first_warning(caught, Grelmicro047Warning).message
        )

    def test_ordinary_record_warns_nothing(self) -> None:
        """Strings, numbers, a UUID, an Enum and a datetime warn nothing."""
        # Arrange
        record = {
            "time": datetime(2026, 1, 1, tzinfo=UTC),
            "msg": "fine",
            "n": 3,
            "ratio": 0.5,
            "id": UUID(int=1),
            "color": _Color.RED,
            "error": ValueError("boom"),
            "odd": _Odd(),
            "spot": _Hidden(1, datetime(2026, 1, 1, tzinfo=UTC)),
            "by_code": {200: 3, True: 1},
        }

        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            record_dumps(record)

        # Assert
        assert without_resource_warnings(caught) == []

    @pytest.mark.parametrize(
        ("record", "kinds"),
        [
            pytest.param(
                {"duration": 5e-05, "tags": {"a"}},
                {"`set`"},
                id="set-after-small-float",
            ),
            pytest.param(
                {
                    "by_id": {UUID(int=1): 1},
                    "model": _Secret(user="a", password=SecretStr("pw")),
                },
                {"pydantic model"},
                id="model-after-uuid-key",
            ),
            pytest.param(
                {"tags": {"a"}, "raw": b"x", "by": {None: 1}},
                {"`set`", "`bytes`", "`None` dict key"},
                id="three-kinds",
            ),
            pytest.param(
                {"spot": _Field(5e-05), "secret": SecretStr("pw")},
                {"`SecretStr`"},
                id="secret-after-dataclass-float",
            ),
            pytest.param(
                {"color": _Wrapped.SECRET, "tags": [{"a"}]},
                {"`SecretStr`", "`set`"},
                id="set-after-enum",
            ),
            pytest.param(
                {"obj": _Unhashed(), "tags": {1}},
                {"`set`"},
                id="set-after-unhashable-metaclass",
            ),
            pytest.param(
                {"by": {_Unhashed(): 1}, "tags": [{1}]},
                {"`set`"},
                id="set-after-unhashable-metaclass-key",
            ),
            pytest.param(
                {"duration": 5e-05, "d": collections.deque([b"abc"])},
                {"`deque`", "`bytes`"},
                id="bytes-in-a-deque",
            ),
            pytest.param(
                {"tags": frozenset({b"x"}), "s": {(1, 2)}},
                {"`frozenset`", "`bytes`", "`set`"},
                id="bytes-in-a-frozenset",
            ),
            pytest.param(
                {"duration": 5e-05, "rows": _Lying([{1}], 0)},
                {"`set`"},
                id="set-in-a-list-claiming-no-items",
            ),
        ],
    )
    def test_every_kind_after_the_switch_warns(
        self, record: dict[str, object], kinds: set[str]
    ) -> None:
        """A kind after the one that sends the record to the old writer warns too."""
        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            written = record_dumps(record)

        # Assert
        assert written == oracle(record)
        assert kinds == _shared._LOG_JSON_WARNED
        assert len(without_resource_warnings(caught)) == len(kinds)

    def test_kind_in_each_of_many_dataclasses_warns(self) -> None:
        """Each dataclass is scanned, however many the record holds."""
        # Arrange
        record = {
            "a": _Field(SecretStr("pw")),
            "b": _Field(b"x"),
            "c": _Field({"x"}),
        }

        # Act
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            record_dumps(record)

        # Assert
        assert {"`SecretStr`", "`bytes`", "`set`"} == _shared._LOG_JSON_WARNED

    def test_kind_after_a_deep_value_warns(self) -> None:
        """A kind after a value too deep for the walk warns too."""
        # Arrange
        deep: list[object] = []
        for _ in range(5_000):
            deep = [deep]
        record = {"deep": deep, "tags": {"a"}}

        # Act
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            record_dumps(record)

        # Assert
        assert {"`set`"} == _shared._LOG_JSON_WARNED

    def test_kind_beside_many_plain_values_warns(self) -> None:
        """Plain values do not use up the scan before a kind is found."""
        # Arrange
        record = {"tags": {1}, "blob": b"abc", "items": [0] * 100_000}

        # Act
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            record_dumps(record)

        # Assert
        assert {"`set`", "`bytes`"} == _shared._LOG_JSON_WARNED

    @given(st.floats(allow_nan=False, allow_infinity=False))
    def test_float_key_in_exponent_form_goes_to_the_old_writer(
        self, key: float
    ) -> None:
        """A float key follows the rule of a float value."""
        # Act
        kept = _shared._key_kept(key)

        # Assert
        assert kept == ("e" not in repr(key))

    @pytest.mark.parametrize(
        "odd",
        [
            pytest.param({}, id="plain"),
            pytest.param({"by_id": {UUID(int=1): 1}}, id="odd-key"),
            pytest.param({"f": float("nan")}, id="nan"),
        ],
    )
    @pytest.mark.parametrize(
        "make",
        [
            pytest.param(
                lambda: [weakref.proxy(value) for value in _PROXIED],
                id="weak-proxy",
            ),
            pytest.param(
                lambda: [
                    MagicMock(spec=kind)
                    for kind in (list, tuple, dict, str, int, float, set)
                ],
                id="mock",
            ),
        ],
    )
    def test_value_claiming_a_type_is_written_as_0_45_7_wrote_it(
        self, odd: dict[str, object], make: Callable[[], list[object]]
    ) -> None:
        """A value whose `__class__` differs from its type matches 0.45.7 and warns nothing."""
        # Arrange
        record = {**odd, "p": make()}

        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            written = record_dumps(record)
            stdlib = _stdlib_json_dumps(record)

        # Assert
        assert written == oracle(record)
        assert stdlib == oracle_stdlib(record)
        assert without_resource_warnings(caught) == []

    @pytest.mark.parametrize("length", [0, 1, 5, 2**100])
    def test_list_whose_length_disagrees_is_written_by_iteration(
        self, length: int
    ) -> None:
        """A list whose `len` disagrees with its items is written item by item."""
        # Arrange
        record = {"by_id": {UUID(int=1): 1}, "l": _Lying([1, 2], length)}

        # Act
        written = record_dumps(record)
        stdlib = _stdlib_json_dumps(record)

        # Assert
        assert written == oracle(record)
        assert stdlib == oracle_stdlib(record)

    def test_kind_after_many_empty_containers_warns(self) -> None:
        """Empty containers do not use up the scan before a later kind."""
        # Arrange
        empties: list[object] = [[] for _ in range(_shared._SCAN_LIMIT + 1)]
        record = {"duration": 5e-05, "rows": [{1}, *empties]}

        # Act
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            record_dumps(record)

        # Assert
        assert {"`set`"} == _shared._LOG_JSON_WARNED

    @pytest.mark.parametrize(
        "record",
        [
            pytest.param(
                {"spot": _Counted(1), "tags": {1}}, id="after-a-warned-kind"
            ),
            pytest.param(
                {"duration": 5e-05, "spot": _Counted(1)}, id="after-a-float"
            ),
            pytest.param(
                {"by_id": {UUID(int=1): 1}, "spot": _Counted(1)},
                id="with-an-odd-key",
            ),
            pytest.param(
                {"spot": _Counted(1), "deep": _deep(1, 600)}, id="deep"
            ),
        ],
    )
    def test_field_is_read_once(self, record: dict[str, object]) -> None:
        """A dataclass field is read once, however the line is written."""
        # Arrange
        expected = oracle(record)
        _FIELD_READS.clear()

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            written = record_dumps(record)

        # Assert
        assert written == expected
        assert len(_FIELD_READS) == 1

    def test_kinds_are_found_in_a_value_inside_itself(self) -> None:
        """A record holding itself is walked once, and its kinds warn."""
        # Arrange
        loop: list[object] = [5e-05, {"a"}]
        loop.append(loop)

        # Act
        with warnings.catch_warnings(record=True):
            warnings.simplefilter("always")
            record_dumps({"loop": loop})

        # Assert
        assert {"`set`"} == _shared._LOG_JSON_WARNED

    def test_failing_warning_display_never_drops_a_line(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A `showwarning` that raises cannot fail a log call."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            monkeypatch.setattr(warnings, "showwarning", _failing_display)
            written = record_dumps({"tags": {"a"}})

        # Assert
        assert written == '{"tags":"{\'a\'}"}'

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_failing_warning_display_never_drops_a_backend_line(
        self,
        backend: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """Each backend writes the line when `showwarning` raises."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        configure()

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            monkeypatch.setattr(warnings, "showwarning", _failing_display)
            log_message(backend, "tagged", tags={"a"})

        # Assert
        captured = capsys.readouterr()
        assert '"tags":"{\'a\'}"' in captured.out.replace('": ', '":')
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize(("value", "kind"), _WARNED[:3])
    def test_stdlib_warns_nothing(self, value: object, kind: str) -> None:
        """`stdlib` keeps the standard library's text, so it has nothing to warn."""
        _ = kind
        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            _stdlib_json_dumps({"value": value})

        # Assert
        assert without_resource_warnings(caught) == []

    def test_a_warning_turned_into_an_error_still_writes_the_line(self) -> None:
        """An error filter cannot fail a log call: the line keeps its old form."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            first = record_dumps({"tags": {"a"}})
            second = record_dumps({"tags": {"a"}})

        # Assert
        assert first == second == '{"tags":"{\'a\'}"}'
        assert "`set`" in _shared._LOG_JSON_WARNED

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_error_filter_never_drops_a_line(
        self,
        backend: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """Each backend writes the line under `error::grelmicro.Grelmicro047Warning`."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        configure()

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            log_message(backend, "tagged", tags={"a"})

        # Assert
        captured = capsys.readouterr()
        assert '"tags":"{\'a\'}"' in captured.out.replace('": ', '":')
        assert "Traceback" not in captured.err

    def test_orjson_serializer_joins_the_0_47_0_warnings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`error::grelmicro.Grelmicro047Warning` catches the orjson warning."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_JSON_SERIALIZER", "orjson")

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            warnings.simplefilter("error", Grelmicro047Warning)
            with pytest.raises(Grelmicro047Warning) as caught:
                _shared.load_settings()

        # Assert
        assert isinstance(caught.value, OrjsonSerializerWarning)
        assert isinstance(caught.value, OrjsonSerializerFutureWarning)
        assert "orjson-serializer" in str(caught.value)
        assert "0.47.0" in str(caught.value)
        assert ORJSON_SERIALIZER_REFUSED in PENDING
        assert (
            ORJSON_SERIALIZER_REFUSED.category is OrjsonSerializerFutureWarning
        )

    def test_change_is_pending_for_0_47_0(self) -> None:
        """The change is declared, under `Grelmicro047Warning`."""
        # Assert
        assert LOG_JSON_VALUE in PENDING
        assert LOG_JSON_VALUE.category is Grelmicro047Warning

    @pytest.mark.parametrize("backend", BACKENDS)
    def test_backend_warns_and_keeps_the_line(
        self,
        backend: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """A set logged through any backend warns and is written as before."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        configure()

        # Act
        with pytest.warns(Grelmicro047Warning, match="`set`"):
            log_message(backend, "tagged", tags={"a"})

        # Assert
        out = capsys.readouterr().out
        assert '"tags":"{\'a\'}"' in out.replace('": ', '":')


# ---------------------------------------------------------------------------
# The table of native types is complete. Switched in 0.47.0.
# ---------------------------------------------------------------------------

_SCANNED_MODULES: Final = (
    "pydantic",
    "pydantic.networks",
    "pydantic.types",
    "pydantic_core",
    "builtins",
    "collections",
    "decimal",
    "fractions",
    "pathlib",
    "re",
    "datetime",
    "ipaddress",
    "uuid",
)
"""The modules whose public types the completeness test probes."""

_HANDLED_ELSEWHERE: Final = (
    str,
    int,
    float,
    bool,
    type(None),
    UUID,
    *_shared._MAPPINGS,
    list,
    tuple,
    datetime,
    date,
    time,
    Enum,
    collections.abc.Iterator,
)
"""Types the walk writes before the table is read, as 0.45.7 wrote them."""


def _blank(kind: type) -> object | None:
    """Return an instance of `kind` made without `__init__`, or None."""
    try:
        return object.__new__(kind)
    except TypeError:
        try:
            new: Any = kind.__new__
            return new(kind)
        except Exception:  # noqa: BLE001
            return None


def _written_natively(kind: type) -> bool:
    """Return whether `to_json` writes a blank `kind` without its fallback."""
    blank = _blank(kind)
    if blank is None:
        return False
    fell_back: list[object] = []
    # A blank instance can fail in its own `__repr__` or `__del__`, which
    # Python reports as unraisable. It is a probe, so that is dropped.
    hook = sys.unraisablehook
    sys.unraisablehook = lambda _: None
    try:
        with contextlib.suppress(Exception):
            to_json(blank, fallback=fell_back.append)
        del blank
        gc.collect()
    finally:
        sys.unraisablehook = hook
    return not fell_back


def _public_types() -> set[type]:
    """Return every public class of the scanned modules."""
    found: set[type] = set()
    for name in _SCANNED_MODULES:
        module = importlib.import_module(name)
        for attribute in dir(module):
            if attribute.startswith("_"):
                continue
            value = getattr(module, attribute, None)
            if isinstance(value, type):
                found.add(value)
    return found


class TestNativeTableIsComplete:
    """Every type pydantic_core writes natively is in the table. Switched in 0.47.0."""

    def test_no_native_type_is_missing(self) -> None:
        """A pydantic upgrade that writes a new type natively fails here first."""
        # Arrange
        candidates = {
            kind
            for kind in _public_types()
            if not issubclass(kind, _HANDLED_ELSEWHERE)
            and not dataclasses.is_dataclass(kind)
        }

        # Act
        missing = sorted(
            f"{kind.__module__}.{kind.__qualname__}"
            for kind in candidates
            if _written_natively(kind)
            and not issubclass(kind, _shared._NATIVE_TYPES)
        )

        # Assert
        assert missing == []

    def test_probe_finds_the_known_native_types(self) -> None:
        """The probe itself sees a set, a URL and a secret as native."""
        # Act / Assert
        assert _written_natively(set)
        assert _written_natively(AnyUrl)
        assert _written_natively(SecretStr)
        assert not _written_natively(ValueError)


_SAME_KEY_TEXT_UNTIL_048: Final = (datetime, date, time)
"""Key types written in their 0.45.7 form until 0.48.0, as their values are."""


def _key_texts(key: object) -> tuple[str, str] | None:
    """Return the key text 0.45.7 wrote and the one `to_json` writes, or None."""
    try:
        [old] = json.loads(_shared.compatible_record_dumps({key: 0}))
    except Exception:  # noqa: BLE001
        return None
    try:
        [new] = json.loads(to_json({key: 0}, fallback=repr))
    except Exception:  # noqa: BLE001
        new = "<refused>"
    return old, new


class TestKeyTableIsComplete:
    """Every key type `to_json` writes differently is warned. Switched in 0.47.0."""

    def test_no_differing_key_type_is_missing(self) -> None:
        """A key type whose text changes in 0.47.0 is caught by `_key_differs`."""
        # Arrange
        hook = sys.unraisablehook
        sys.unraisablehook = lambda _: None
        missing: list[str] = []
        try:
            for kind in _public_types():
                if issubclass(kind, (str, int, float, type(None))):
                    continue
                blank = _blank(kind)
                try:
                    hash(blank)
                except Exception:  # noqa: BLE001, S112
                    continue
                texts = _key_texts(blank)

                # Act
                differs = texts is not None and texts[0] != texts[1]
                if (
                    differs
                    and not isinstance(blank, _SAME_KEY_TEXT_UNTIL_048)
                    and not _shared._key_differs(blank)
                ):
                    missing.append(f"{kind.__module__}.{kind.__qualname__}")
        finally:
            sys.unraisablehook = hook

        # Assert
        assert sorted(missing) == []

    @pytest.mark.parametrize(
        "key",
        [
            pathlib.PurePath("a/b"),
            pathlib.PurePosixPath("a/b"),
            pathlib.PureWindowsPath("a/b"),
            Path("a/b"),
            re.compile("a.b"),
        ],
        ids=[
            "pure-path",
            "pure-posix-path",
            "pure-windows-path",
            "path",
            "pattern",
        ],
    )
    def test_key_with_a_real_value_is_decided_right(self, key: object) -> None:
        """A path or pattern key warns exactly when its text changes."""
        # Arrange
        texts = _key_texts(key)
        assert texts is not None

        # Act
        differs = _shared._key_differs(key)

        # Assert
        assert differs == (texts[0] != texts[1])

    @pytest.mark.parametrize("key", list(_EnumKey), ids=lambda key: key.name)
    def test_enum_key_is_warned_by_its_value(self, key: _EnumKey) -> None:
        """An Enum key warns when the text of its value changes."""
        # Arrange
        texts = _key_texts(key)
        assert texts is not None

        # Act
        differs = _shared._key_differs(key)

        # Assert
        assert differs == (texts[0] != texts[1])

    @pytest.mark.parametrize(
        "key",
        [
            UUID(int=1),
            Decimal("1.5"),
            Path("/srv"),
            _Color.RED,
            Fraction(1, 2),
            _Text("label"),
        ],
        ids=["uuid", "decimal", "path", "enum", "fraction", "str-subclass"],
    )
    def test_key_written_the_same_does_not_warn(self, key: object) -> None:
        """A key `to_json` writes as 0.45.7 did warns nothing."""
        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            written = record_dumps({"by": {key: 1}})

        # Assert
        assert without_resource_warnings(caught) == []
        assert written == oracle({"by": {key: 1}})


_FROZENDICT: Final = getattr(builtins, "frozendict", None)
"""The builtin `frozendict`, on a Python that has it."""

needs_frozendict = pytest.mark.skipif(
    _FROZENDICT is None, reason="Python has no builtin frozendict"
)


@needs_frozendict
class TestWritesAFrozendictAsADict:
    """A `frozendict` is written as an equal `dict` is, as 0.45.7 wrote it."""

    def test_holds_values_in_their_former_form(self) -> None:
        """A UTC datetime and bytes inside it read as 0.45.7 wrote them."""
        # Arrange
        assert _FROZENDICT is not None
        at = datetime(2026, 1, 1, tzinfo=UTC)
        record = {"v": _FROZENDICT(at=at, raw=b"x")}

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            written = _shared.record_dumps(record)

        # Assert
        assert written == _shared.record_dumps({"v": {"at": at, "raw": b"x"}})

    def test_writes_a_nan_inside_it_as_null(self) -> None:
        """A NaN inside it is written as `null`, so the line is never lost."""
        # Arrange
        assert _FROZENDICT is not None

        # Act
        written = _shared.record_dumps({"v": _FROZENDICT(a=math.nan)})

        # Assert
        assert json.loads(written) == {"v": {"a": None}}

    @pytest.mark.parametrize(
        ("inner", "expected"),
        [
            pytest.param({"score": math.nan}, {"score": None}, id="nan"),
            pytest.param(
                {UUID(int=1): 1},
                {"00000000-0000-0000-0000-000000000001": 1},
                id="uuid-key",
            ),
            pytest.param(
                {date(2026, 1, 1): 1}, {"2026-01-01": 1}, id="date-key"
            ),
        ],
    )
    def test_is_opened_when_the_record_goes_to_the_former_writer(
        self, inner: dict[object, object], expected: dict[str, object]
    ) -> None:
        """Beside a value only the 0.45.7 writer takes, it is written as a dict is."""
        # Arrange
        assert _FROZENDICT is not None
        record = {"duration": 5e-05, "ctx": _FROZENDICT(inner)}

        # Act
        written = _shared.record_dumps(record)

        # Assert
        assert written == _shared.record_dumps(
            {"duration": 5e-05, "ctx": inner}
        )
        assert json.loads(written)["ctx"] == expected

    def test_inside_itself_is_written_as_a_dict_is(self) -> None:
        """Met again inside itself, it is written as `{...}`."""
        # Arrange
        assert _FROZENDICT is not None
        held: list[object] = []
        value = _FROZENDICT(a=held)
        held.append(value)

        # Act
        written = _shared.record_dumps({"v": value})

        # Assert
        assert json.loads(written) == {"v": {"a": ["{...}"]}}

    @pytest.mark.parametrize(
        "beside",
        [
            pytest.param({UUID(int=5): 1}, id="odd-key"),
            pytest.param({"n": math.nan, "d": 5e-05}, id="nan"),
        ],
    )
    @pytest.mark.parametrize("dumps", [record_dumps, _stdlib_json_dumps])
    def test_a_value_that_claims_to_be_one_is_not_opened(
        self,
        dumps: Callable[[object], str],
        beside: dict[object, object],
    ) -> None:
        """A mock of a `frozendict` is written as its `repr`, as 0.45.7 did."""
        # Arrange
        assert _FROZENDICT is not None
        claims = MagicMock(spec=_FROZENDICT)

        # Act
        written = dumps({"v": claims, **beside})

        # Assert
        assert json.loads(written)["v"] == repr(claims)

    def test_warns_when_it_is_a_dict_key(self) -> None:
        """pydantic_core refuses it as a key, so it warns and keeps 0.45.7 text."""
        # Arrange
        assert _FROZENDICT is not None
        key = _FROZENDICT(a=1)

        # Act
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            written = _shared.record_dumps({"v": {key: 0}})

        # Assert
        assert json.loads(written) == {"v": {str(key): 0}}
        assert any(
            issubclass(w.category, Grelmicro047Warning)
            for w in without_resource_warnings(caught)
        )


class _WhenSubclass(datetime):
    """A `datetime` subclass the walk has no entry for."""


class _TextSubclass(str):
    """A `str` subclass the walk has no entry for."""

    __slots__ = ()


class _CountSubclass(int):
    """An `int` subclass the walk has no entry for."""

    __slots__ = ()


class _IdSubclass(UUID):
    """A `UUID` subclass the walk has no entry for."""

    __slots__ = ()


class _RatioSubclass(float):
    """A `float` subclass the walk has no entry for."""

    __slots__ = ()


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(_WhenSubclass(2026, 1, 2, tzinfo=UTC), id="datetime"),
        pytest.param(_TextSubclass("text"), id="str"),
        pytest.param(_CountSubclass(3), id="int"),
        pytest.param(_IdSubclass(int=1), id="uuid"),
    ],
)
def test_a_builtin_subclass_is_written_as_0_45_7_wrote_it(
    value: object,
) -> None:
    """A subclass of a builtin scalar is written as the 0.45.7 writer wrote it."""
    # Arrange
    record = {"v": value}

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        written = _shared.record_dumps(record)
        former = _shared.compatible_record_dumps(record)

    # Assert
    assert written == former


def test_a_record_that_is_not_a_dict_shortens_to_unserializable() -> None:
    """A record with no fields to keep is replaced whole, so the line is kept."""
    # Act
    shortened = _shared.shortened([[1]], json.dumps)

    # Assert
    assert shortened == _shared._UNSERIALIZABLE


@pytest.mark.parametrize(
    "convert",
    [
        pytest.param(_shared._legacy_value, id="legacy-value"),
        pytest.param(_shared._prepare_scalar, id="scalar"),
    ],
)
def test_a_float_subclass_is_converted_to_an_exact_float(
    convert: Callable[[object, _shared._Walk], object],
) -> None:
    """A `float` subclass is read with `float.__float__`, never its own methods."""
    # Arrange
    number = 1.5

    # Act
    converted = convert(_RatioSubclass(number), _shared._Walk())

    # Assert
    assert type(converted) is float
    assert converted == number


@pytest.mark.parametrize(
    "convert",
    [
        pytest.param(_shared._legacy_value, id="legacy-value"),
        pytest.param(_shared._prepare_scalar, id="scalar"),
    ],
)
def test_a_float_subclass_in_exponent_form_is_noted(
    convert: Callable[[object, _shared._Walk], object],
) -> None:
    """A `float` subclass in exponent form is left to the standard library."""
    # Arrange
    walk = _shared._Walk()

    # Act
    converted = convert(_RatioSubclass(1e20), walk)

    # Assert
    assert type(converted) is float
    assert walk.exponent


class _GrowingTime(datetime):
    """A `datetime` that adds a key to `live` each time it is written."""

    live: dict[object, object]

    def isoformat(self, sep: str = "T", timespec: str = "auto") -> str:
        self.live[f"late{len(self.live)}"] = 1
        return super().isoformat(sep, timespec)


class _GrowingKey:
    """A dict key that adds a key to `live` each time it is written."""

    def __init__(self, live: dict[object, object]) -> None:
        self._live = live

    def __str__(self) -> str:
        self._live[f"late{len(self._live)}"] = 1
        return "key"


class TestWritesADictThatChangesMeanwhile:
    """A dict that gets a key while its line is written never loses the line."""

    def test_while_a_value_is_written(self) -> None:
        """The entries it held at the start are written."""
        # Arrange
        at = _GrowingTime(2026, 1, 1, tzinfo=UTC)
        live: dict[object, object] = {"at": at, "n": 1}
        at.live = live

        # Act
        written = json.loads(_shared.record_dumps({"stats": live}))

        # Assert
        assert written == {"stats": {"at": "2026-01-01T00:00:00+00:00", "n": 1}}

    def test_while_a_key_is_written(self) -> None:
        """The 0.45.7 writer keeps the entries it found too."""
        # Arrange
        live: dict[object, object] = {}
        live[_GrowingKey(live)] = math.nan

        # Act
        written = json.loads(_shared.record_dumps({"stats": live}))

        # Assert
        assert written["stats"]["key"] is None


class TestWritesAnEnumHoldingOddKeys:
    """An `Enum` is opened whatever its value holds."""

    @pytest.mark.parametrize(
        ("held", "expected"),
        [
            pytest.param(
                {UUID(int=5): 1},
                {"00000000-0000-0000-0000-000000000005": 1},
                id="uuid-key",
            ),
            pytest.param(({(1, 2): 1},), [{"(1, 2)": 1}], id="tuple-key"),
            pytest.param({"n": math.nan}, {"n": None}, id="nan"),
        ],
    )
    def test_writes_the_value(self, held: object, expected: object) -> None:
        """Its value is written as it is outside the `Enum`."""
        # Arrange
        member = Enum("_Odd", {"X": held})["X"]

        # Act
        written = _shared.record_dumps({"v": member})

        # Assert
        assert json.loads(written) == {"v": expected}
        assert written == _shared.record_dumps({"v": held})


class _Forwards:
    """An object that forwards every attribute it lacks to another one."""

    def __init__(self, held: object) -> None:
        self._held = held

    def __getattr__(self, name: str) -> object:
        return getattr(self._held, name)

    def __repr__(self) -> str:
        return "<Forwards>"


class _Proxy(_Forwards):
    """An object that claims the class of what it holds and every method."""

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return type(self._held)

    def __iter__(self) -> Any:  # noqa: ANN401
        return iter(cast("Any", self._held))

    def __next__(self) -> Any:  # noqa: ANN401
        return next(cast("Any", self._held))

    def __str__(self) -> str:
        return str(self._held)


@dataclass
class _Account:
    name: str = "ann"
    _token: str = "PRIVATE"


class _AccountModel(BaseModel):
    name: str = "ann"


class TestWritesAProxyAsItsRepr:
    """An object standing for another one is never opened."""

    @pytest.mark.parametrize("beside", [{}, {"d": 5e-05}, {"n": math.nan}])
    @pytest.mark.parametrize(
        "value",
        [
            _Forwards(_Account()),
            _Forwards(_AccountModel()),
            _Proxy(_AccountModel()),
            _Proxy(Decimal("1.5")),
            _Proxy(Path("/srv")),
        ],
        ids=["dataclass", "model", "claims-model", "decimal", "path"],
    )
    def test_writes_its_repr(
        self, value: object, beside: dict[str, float]
    ) -> None:
        """No field of what it stands for shows, whatever the record holds."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            written = record_dumps({"v": value, **beside})

        # Assert
        assert json.loads(written)["v"] == "<Forwards>"

    @pytest.mark.parametrize("beside", [{}, {"d": 5e-05}, {"n": math.nan}])
    @pytest.mark.parametrize(
        ("held", "expected"),
        [
            (UUID(int=5), "00000000-0000-0000-0000-000000000005"),
            (datetime(2026, 1, 1, tzinfo=UTC), "2026-01-01T00:00:00+00:00"),
            (date(2026, 1, 1), "2026-01-01"),
        ],
        ids=["uuid", "datetime", "date"],
    )
    def test_writes_an_id_or_a_time_as_text(
        self, held: object, expected: str, beside: dict[str, float]
    ) -> None:
        """A context-local request id stays the id."""
        # Act
        written = record_dumps({"v": _Proxy(held), **beside})

        # Assert
        assert json.loads(written)["v"] == expected


def test_an_exponent_float_beside_a_surrogate_and_a_nan() -> None:
    """The line keeps the float's text, the surrogate escape and a `null`."""
    # Act
    written = record_dumps({"d": 5e-05, "s": "\ud800é", "n": math.nan})

    # Assert
    assert written == '{"d":5e-05,"s":"\\ud800é","n":null}'


def test_an_exponent_float_beside_every_exact_type() -> None:
    """A tiny duration changes the form of no other value in the line."""
    # Arrange
    record = {
        "id": UUID(int=5),
        "at": datetime(2026, 1, 1, tzinfo=UTC),
        "day": date(2026, 1, 1),
        "clock": time(1, 2),
        "ok": True,
        "none": None,
        "items": (1, 1.5, [UUID(int=6)]),
        2: 3,
    }

    # Act
    beside = record_dumps({**record, "duration": 5e-05})

    # Assert
    assert beside == record_dumps(record)[:-1] + ',"duration":5e-05}'


@pytest.mark.parametrize(
    ("value", "kind", "written"),
    [
        ({1}, "`set`", b"[1]"),
        (frozenset({1}), "`frozenset`", b"[1]"),
        (b"abc", "`bytes`", b'"abc"'),
        (bytearray(b"abc"), "`bytearray`", b'"abc"'),
        (_AccountModel(), "pydantic model", b'{"name":"ann"}'),
        ({None: 1}, "`None` dict key", b'{"None":1}'),
    ],
)
def test_the_form_a_warning_names_is_the_one_pydantic_core_writes(
    value: object, kind: str, written: bytes
) -> None:
    """Each form a warning promises holds on the installed pydantic."""
    assert kind in _shared._LOG_JSON_BECOMES
    assert to_json(value, fallback=repr) == written
