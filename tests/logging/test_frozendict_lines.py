"""Test that the text log formats read a `frozendict` as a `dict`."""

import builtins
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from grelmicro.log._shared import (
    logfmt_dumps,
    render_pretty_lines,
    render_text_line,
)

_FROZENDICT: Final = getattr(builtins, "frozendict", None)
"""The builtin `frozendict`, on a Python that has it."""

pytestmark = pytest.mark.skipif(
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


@pytest.mark.parametrize("renderer", list(_RENDERERS))
def test_a_frozendict_error_renders_as_a_dict_error(renderer: str) -> None:
    """The type, message and stack of a `frozendict` error are shown."""
    # Arrange
    assert _FROZENDICT is not None
    render = _RENDERERS[renderer]

    # Act
    rendered = render(_record(_FROZENDICT))

    # Assert
    assert rendered == render(_record(dict))


def test_logfmt_flattens_a_frozendict_value() -> None:
    """A `frozendict` value, and one inside it, use dot notation."""
    # Arrange
    assert _FROZENDICT is not None
    record = {"msg": "m", "ctx": _FROZENDICT(a=1, b=_FROZENDICT(c="x"))}

    # Act
    rendered = logfmt_dumps(record)

    # Assert
    assert rendered == "msg=m ctx.a=1 ctx.b.c=x"
