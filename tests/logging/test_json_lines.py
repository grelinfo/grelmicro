"""JSON log lines written with pydantic_core, through every backend."""

import collections
import json
import threading
import warnings
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any
from uuid import UUID

import pytest
from pydantic import BaseModel

from grelmicro.log import _shared, configure
from grelmicro.log._shared import (
    _stdlib_json_dumps,
    record_dumps,
    stdlib_record_dumps,
)
from tests.logging.conftest import BACKENDS, log_message, parse_json_log


@dataclass
class _Account:
    name: str
    _token: str = "s3cret-token"


@dataclass
class _Node:
    name: str
    parent: object = None
    children: list[object] = field(default_factory=list)


class _Wrapped(Enum):
    ACCOUNT = _Account("ops")


def _cyclic() -> dict[str, object]:
    """Return a dict that holds itself."""
    ctx: dict[str, object] = {"name": "ctx"}
    ctx["self"] = ctx
    return ctx


_WRITERS: dict[str, Callable[[Mapping[str, Any]], str]] = {
    "auto": record_dumps,
    "stdlib": _stdlib_json_dumps,
}


def _with_stack(size: int, write: Callable[[], str]) -> str:
    """Return what `write` returns in a thread whose stack holds `size` bytes.

    The depth `json` reaches follows the stack, which differs per machine.
    """
    former = threading.stack_size(size)
    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(write).result()
    finally:
        threading.stack_size(former)


class TestSelfReferencingRecord:
    """A record that holds itself is written, with the repeat elided."""

    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    def test_a_dict_that_holds_itself_is_written(self, serializer: str) -> None:
        """The repeated dict is written as `{...}`, as its `repr` writes it."""
        # Arrange
        record = {"msg": "loop", "ctx": _cyclic()}

        # Act
        written = _WRITERS[serializer](record)

        # Assert
        assert json.loads(written) == {
            "msg": "loop",
            "ctx": {"name": "ctx", "self": "{...}"},
        }

    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    def test_a_list_that_holds_itself_is_written(self, serializer: str) -> None:
        """The repeated list is written as `[...]`."""
        # Arrange
        items: list[object] = [1]
        items.append(items)

        # Act
        written = _WRITERS[serializer]({"items": items})

        # Assert
        assert json.loads(written) == {"items": [1, "[...]"]}

    def test_a_dataclass_that_holds_itself_is_written(self) -> None:
        """The repeated dataclass is written as its class name and `(...)`."""
        # Arrange
        root = _Node("root")
        root.children.append(_Node("leaf", parent=root))

        # Act
        written = record_dumps({"tree": root})

        # Assert
        assert json.loads(written) == {
            "tree": {
                "name": "root",
                "parent": None,
                "children": [
                    {"name": "leaf", "parent": "_Node(...)", "children": []}
                ],
            }
        }

    def test_the_same_dict_twice_is_written_twice(self) -> None:
        """Only a dict inside itself is elided, not one shared by two fields."""
        # Arrange
        shared = {"a": 1}

        # Act
        written = record_dumps({"x": shared, "y": [shared, shared]})

        # Assert
        assert json.loads(written) == {"x": {"a": 1}, "y": [{"a": 1}, {"a": 1}]}

    def test_structlog_stdlib_spacing_writes_a_cycle(self) -> None:
        """The spaced form structlog asks the standard library for also writes it."""
        # Act
        written = stdlib_record_dumps({"ctx": _cyclic()})

        # Assert
        assert json.loads(written) == {"ctx": {"name": "ctx", "self": "{...}"}}

    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_every_backend_writes_the_line(
        self,
        backend: str,
        serializer: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """No backend loses a line to a record that holds itself."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        monkeypatch.setenv("GREL_LOG_JSON_SERIALIZER", serializer)

        # Act
        configure()
        log_message(backend, "loop", ctx=_cyclic())

        # Assert
        record = parse_json_log(capsys.readouterr().out)
        assert record["ctx"] == {"name": "ctx", "self": "{...}"}


class TestPublicFields:
    """`auto` writes a dataclass as its public fields, as 0.45.7 did."""

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(_Account("ops"), id="top-level"),
            pytest.param({"inner": [_Account("ops")]}, id="nested"),
            pytest.param(_Wrapped.ACCOUNT, id="enum-value"),
            pytest.param((_Account("ops"),), id="tuple"),
        ],
    )
    def test_private_field_is_left_out(self, value: object) -> None:
        """A field named with a leading `_` is left out, wherever the dataclass sits as JSON."""
        # Act
        written = record_dumps({"account": value})

        # Assert
        assert "s3cret-token" not in written
        assert "_token" not in written
        assert '"name":"ops"' in written


class TestIterators:
    """A log call never consumes an iterator it was given."""

    def test_generator_is_written_as_its_repr_and_left_whole(self) -> None:
        """The generator still yields every item after the line is written."""

        # Arrange
        def numbers() -> Generator[int]:
            yield from (1, 2)

        items = numbers()

        # Act
        written = record_dumps({"items": items})

        # Assert
        assert json.loads(written)["items"] == repr(items)
        assert list(items) == [1, 2]


class TestEveryBackendWritesWithPydanticCore:
    """`auto` writes an ordinary line with pydantic_core on every backend."""

    @pytest.mark.parametrize("serializer", ["auto", "orjson"])
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_line_is_written_by_pydantic_core(
        self,
        backend: str,
        serializer: str,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """The line comes from `to_json`, never from the standard library."""
        # Arrange
        calls: list[object] = []
        real = _shared.to_json

        def spy(value: object, **kwargs: Any) -> bytes:  # noqa: ANN401
            calls.append(value)
            return real(value, **kwargs)

        def refuse(*_: object, **__: object) -> str:
            msg = "the standard library wrote the line"
            raise AssertionError(msg)

        monkeypatch.setattr(_shared, "to_json", spy)
        monkeypatch.setattr(_shared, "compatible_record_dumps", refuse)
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        monkeypatch.setenv("GREL_LOG_JSON_SERIALIZER", serializer)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            configure()

        # Act
        log_message(
            backend,
            "request handled",
            user_id=123,
            duration_ms=12.5,
            request_id=UUID(int=1),
            city="Zürich",
            at=datetime(2026, 12, 17, 8, 30, tzinfo=UTC),
        )

        # Assert
        out = capsys.readouterr().out
        record = parse_json_log(out)
        assert calls
        assert record["msg"] == "request handled"
        assert record["request_id"] == "00000000-0000-0000-0000-000000000001"
        assert '"city":"Zürich"' in out.replace('": ', '":')
        assert '"at":"2026-12-17T08:30:00+00:00"' in out.replace('": ', '":')
        assert record["time"].endswith("+00:00")


class _AnyModel(BaseModel):
    a: Any


# ---------------------------------------------------------------------------
# A dataclass that holds itself is written on every path
# ---------------------------------------------------------------------------

_LEGACY_TRIGGERS: dict[str, object] = {
    "small-float": 5e-05,
    "set": {1},
    "none-key": {None: 2},
    "bytes": b"abc",
    "pydantic-model": _AnyModel(a=1),
    "lone-surrogate": "a\ud800b",
    "uuid-key": {UUID(int=1): 1},
    "nan": float("nan"),
}
"""A value next to the cycle that sends the record to the 0.45.7 writer."""


def _tree() -> _Node:
    """Return a root whose child points back to it."""
    root = _Node("root")
    root.children.append(_Node("leaf", parent=root))
    return root


class TestDataclassCycleOnEveryPath:
    """A dataclass inside itself never loses the line."""

    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    @pytest.mark.parametrize("trigger", sorted(_LEGACY_TRIGGERS))
    def test_cycle_next_to_a_legacy_value_is_written(
        self, trigger: str, serializer: str
    ) -> None:
        """The line is written, with the repeat elided, whatever sits beside it."""
        # Arrange
        record = {"tree": _tree(), "beside": _LEGACY_TRIGGERS[trigger]}

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            line = _WRITERS[serializer](record)

        # Assert
        written = json.loads(line)
        assert "root" in json.dumps(written["tree"])

    @pytest.mark.parametrize("trigger", sorted(_LEGACY_TRIGGERS))
    def test_auto_elides_the_repeat_the_same_way(self, trigger: str) -> None:
        """`auto` writes the repeated dataclass as its class name and `(...)`."""
        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            line = record_dumps(
                {"tree": _tree(), "beside": _LEGACY_TRIGGERS[trigger]}
            )

        # Assert
        assert json.loads(line)["tree"]["children"][0]["parent"] == "_Node(...)"


# ---------------------------------------------------------------------------
# A deep record
# ---------------------------------------------------------------------------


@dataclass
class _Credentials:
    _token: str = "sensitive"


def _nested(depth: int) -> object:
    """Return a list nested `depth` levels deep."""
    value: object = []
    for _ in range(depth):
        value = [value]
    return value


class TestDeepRecord:
    """A record nested past Python's recursion limit keeps its line."""

    @pytest.mark.parametrize("depth", [1_500, 10_000])
    @pytest.mark.parametrize("backend", BACKENDS)
    def test_deep_record_is_written(
        self,
        backend: str,
        depth: int,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
        reset_backend: None,  # noqa: ARG002
    ) -> None:
        """The line is written as 0.45.7 wrote it, on every backend."""
        # Arrange
        monkeypatch.setenv("GREL_LOG_BACKEND", backend)
        monkeypatch.setenv("GREL_LOG_FORMAT", "json")
        monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")
        configure()

        # Act
        log_message(backend, "deep", v=_nested(depth))

        # Assert
        captured = capsys.readouterr()
        assert '"msg":"deep"' in captured.out.replace('": ', '":')
        assert "[" * depth in captured.out
        assert "Traceback" not in captured.err

    @pytest.mark.parametrize("depth", [1_500, 10_000])
    @pytest.mark.parametrize(
        "beside",
        [
            pytest.param(float("nan"), id="nan"),
            pytest.param({UUID(int=1): 1}, id="uuid-key"),
        ],
    )
    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    def test_deep_record_that_needs_the_second_pass_is_written(
        self, serializer: str, beside: object, depth: int
    ) -> None:
        """A deep value beside a NaN or an odd key still writes the line."""
        # Arrange
        record = {"v": _nested(depth), "beside": beside}

        # Act
        line = _WRITERS[serializer](record)

        # Assert
        assert line.startswith('{"v":')
        assert "[" * depth in line
        assert '"beside":' in line

    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    def test_value_too_deep_never_shows_a_private_field(
        self, serializer: str
    ) -> None:
        """A value too deep to write is a placeholder, never a `repr`."""
        # Arrange
        record = {"v": [_Credentials(), _nested(200_000)], "n": 1}

        # Act
        line = _with_stack(8 << 20, lambda: _WRITERS[serializer](record))

        # Assert
        assert "sensitive" not in line
        assert json.loads(line) == {"v": "<unserializable>", "n": 1}

    def test_deep_record_matches_the_0_45_7_writer(self) -> None:
        """`record_dumps` writes the bytes of the 0.45.7 writer."""
        # Arrange
        record = {"v": _nested(1_500)}

        # Act / Assert
        assert record_dumps(record) == _shared.compatible_record_dumps(record)


# ---------------------------------------------------------------------------
# A generator the record holds is never read
# ---------------------------------------------------------------------------


def _numbers() -> Generator[int]:
    """Return a generator of two numbers."""
    yield from (1, 2)


class TestNothingIsConsumed:
    """Writing a line never reads a generator the record holds."""

    @pytest.mark.parametrize(
        "holder",
        [
            pytest.param(lambda gen: _AnyModel(a=gen), id="model"),
            pytest.param(lambda gen: {gen}, id="set"),
            pytest.param(lambda gen: collections.deque([gen]), id="deque"),
            pytest.param(lambda gen: frozenset({gen}), id="frozenset"),
        ],
    )
    @pytest.mark.parametrize("serializer", ["auto", "stdlib"])
    def test_nested_generator_is_left_unread(
        self, holder: Callable[[object], object], serializer: str
    ) -> None:
        """The generator still yields every item after the line is written."""
        # Arrange
        items = _numbers()

        # Act
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            _WRITERS[serializer]({"v": holder(items)})

        # Assert
        assert list(items) == [1, 2]
