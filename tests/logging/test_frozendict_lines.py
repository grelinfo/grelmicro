"""Test which values the text log formats open as a `dict`."""

import builtins
import warnings
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime
from typing import Any, Final
from unittest.mock import Mock

import pytest

from grelmicro.errors import Grelmicro047Warning
from grelmicro.log._shared import (
    logfmt_dumps,
    render_pretty_lines,
    render_text_line,
)

_FROZENDICT: Final = getattr(builtins, "frozendict", None)
"""The builtin `frozendict`, on a Python that has it."""

needs_frozendict = pytest.mark.skipif(
    _FROZENDICT is None, reason="Python has no builtin frozendict"
)

_RENDERERS: Final[dict[str, Callable[[dict[str, Any]], str]]] = {
    "logfmt": logfmt_dumps,
    "text": lambda record: render_text_line(record, colors=False),
    "pretty": lambda record: render_pretty_lines(record, colors=False),
}


def _record(mapping: type) -> dict[str, Any]:
    """Return a record whose error is a `mapping`."""
    return {
        "time": datetime(2026, 4, 1, 10, 30, tzinfo=UTC),
        "level": "ERROR",
        "msg": "failed",
        "logger": "mod",
        "error": mapping(type="ValueError", message="bad", stack="line 1"),
    }


@needs_frozendict
@pytest.mark.parametrize("renderer", ["text", "pretty"])
def test_a_frozendict_error_renders_as_a_dict_error(renderer: str) -> None:
    """The type, message and stack of a `frozendict` error are shown."""
    # Arrange
    assert _FROZENDICT is not None
    render = _RENDERERS[renderer]

    # Act
    rendered = render(_record(_FROZENDICT))

    # Assert
    assert rendered == render(_record(dict))


@pytest.fixture
def _logfmt_warns_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget that a `frozendict` in a `logfmt` line warned before."""
    # Not raising keeps a missing warning a failed `pytest.warns`.
    monkeypatch.setattr(
        "grelmicro.log._shared._LOGFMT_FROZENDICT_WARNED", [], raising=False
    )


@needs_frozendict
@pytest.mark.usefixtures("_logfmt_warns_again")
@pytest.mark.parametrize("key", ["ctx", "error"])
def test_logfmt_writes_a_frozendict_as_its_text_and_warns(key: str) -> None:
    """Until 0.47.0, `logfmt` writes a `frozendict` as before, and warns once."""
    # Arrange
    assert _FROZENDICT is not None
    value = _FROZENDICT(a=1)
    record = {"msg": "m", key: value}

    # Act
    with pytest.warns(Grelmicro047Warning, match="`frozendict` value"):
        rendered = logfmt_dumps(record)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        again = logfmt_dumps(record)

    # Assert
    assert rendered == again == f'msg=m {key}="{value}"'


class _StandIn(Mapping[str, Any]):
    """A mapping that is no `dict`, read as a dict the way `frozendict` is."""

    def __init__(self, **items: Any) -> None:  # noqa: ANN401
        self._items = items

    def __getitem__(self, key: str) -> Any:  # noqa: ANN401
        return self._items[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"_StandIn({self._items!r})"


@pytest.mark.usefixtures("_logfmt_warns_again")
def test_logfmt_writes_another_dict_type_as_its_text_and_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On any Python, a dict type other than `dict` warns and keeps its text."""
    # Arrange
    monkeypatch.setattr("grelmicro.log._shared.DICTS", (dict, _StandIn))
    value = _StandIn(a=1)

    # Act
    with pytest.warns(Grelmicro047Warning, match="`frozendict` value"):
        rendered = logfmt_dumps({"msg": "m", "ctx": value})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        again = logfmt_dumps({"msg": "m", "ctx": value})

    # Assert
    assert rendered == again == f'msg=m ctx="{value}"'


def test_logfmt_writes_a_dict_in_dot_notation() -> None:
    """A dict, and one inside it, use dot notation."""
    # Arrange
    record = {"msg": "m", "ctx": {"a": 1, "b": {"c": "x"}}}

    # Act
    rendered = logfmt_dumps(record)

    # Assert
    assert rendered == "msg=m ctx.a=1 ctx.b.c=x"


@pytest.mark.parametrize("renderer", list(_RENDERERS))
def test_a_mock_of_a_dict_is_written_as_its_text(renderer: str) -> None:
    """A value whose `__class__` claims a dict, and fails to open, keeps its line.

    The value and the error are each written as their text.
    """
    # Arrange
    record = {**_record(dict), "ctx": Mock(spec=dict), "error": Mock(spec=dict)}

    # Act
    rendered = _RENDERERS[renderer](record)

    # Assert
    assert rendered.count("<Mock spec='dict'") == len(("ctx", "error"))


class _Proxy:
    """Forward to a wrapped object and claim its class, as `wrapt` does."""

    def __init__(self, wrapped: object) -> None:
        object.__setattr__(self, "_wrapped", wrapped)

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return type(self._wrapped)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._wrapped, name)

    def __getitem__(self, key: object) -> Any:  # noqa: ANN401
        return self._wrapped[key]

    def __iter__(self) -> Iterator[Any]:
        return iter(self._wrapped)

    def __len__(self) -> int:
        return len(self._wrapped)

    def __contains__(self, key: object) -> bool:
        return key in self._wrapped

    def __repr__(self) -> str:
        return repr(self._wrapped)

    def __str__(self) -> str:
        return str(self._wrapped)


@pytest.mark.parametrize("renderer", list(_RENDERERS))
def test_a_proxy_of_a_dict_renders_as_the_dict(renderer: str) -> None:
    """A proxy that forwards to a dict is opened as that dict is."""
    # Arrange
    render = _RENDERERS[renderer]
    plain = {**_record(dict), "ctx": {"a": 1}}
    proxied = {
        **plain,
        "ctx": _Proxy(plain["ctx"]),
        "error": _Proxy(plain["error"]),
    }

    # Act
    rendered = render(proxied)

    # Assert
    assert rendered == render(plain)
