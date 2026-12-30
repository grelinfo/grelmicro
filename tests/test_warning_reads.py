"""Tests record warnings with `recorded_warnings`, and read `pytest.warns` or `recwarn` by kind."""

import ast
import warnings
from pathlib import Path

import pytest

from tests._warnings import first_warning, recorded_warnings

_TESTS = Path(__file__).parent
_READERS = {"first_warning", "without_resource_warnings"}


def _called(call: ast.Call) -> str:
    """Return the name a call calls, as `warns` for `pytest.warns(...)`."""
    return getattr(call.func, "attr", getattr(call.func, "id", ""))


def _raw_reads(tree: ast.Module) -> list[int]:
    """Return the lines that read recorded warnings raw.

    That is a `catch_warnings(record=True)`, or a read of a list
    `pytest.warns` or the `recwarn` fixture recorded other than through
    `_READERS`.
    """
    parents = {
        child: node
        for node in ast.walk(tree)
        for child in ast.iter_child_nodes(node)
    }
    lines = []
    lists: list[tuple[ast.AST, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node) == "catch_warnings":
            lines += [k.lineno for k in node.keywords if k.arg == "record"]
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            arguments = node.args.posonlyargs + node.args.args
            arguments += node.args.kwonlyargs
            lists += [(node, a.arg) for a in arguments if a.arg == "recwarn"]
        if (
            isinstance(node, ast.withitem)
            and isinstance(node.context_expr, ast.Call)
            and _called(node.context_expr) == "warns"
            and isinstance(node.optional_vars, ast.Name)
        ):
            scope: ast.AST = node
            while not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                scope = parents[scope]
            lists.append((scope, node.optional_vars.id))
    for scope, recorded in lists:
        lines += [
            name.lineno
            for name in ast.walk(scope)
            if isinstance(name, ast.Name)
            and name.id == recorded
            and isinstance(name.ctx, ast.Load)
            and not (
                isinstance(call := parents[name], ast.Call)
                and _called(call) in _READERS
            )
        ]
    return lines


def test_no_test_reads_recorded_warnings_raw() -> None:
    """A `ResourceWarning` another test left behind may land in a raw list."""
    found = [
        f"{path.relative_to(_TESTS)}:{line}"
        for path in sorted(_TESTS.rglob("*.py"))
        if path.name != "_warnings.py"
        for line in _raw_reads(ast.parse(path.read_text(encoding="utf-8")))
    ]

    assert found == []


def test_recorded_warnings_records_each_warning_as_it_comes() -> None:
    """A wait can watch the list while the block runs."""
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        warnings.warn("first", UserWarning, stacklevel=1)
        seen = len(caught)
        warnings.warn("second", DeprecationWarning, stacklevel=1)

    assert seen == 1
    assert [(w.category, str(w.message)) for w in caught] == [
        (UserWarning, "first"),
        (DeprecationWarning, "second"),
    ]


def _record_a_leak() -> list[warnings.WarningMessage]:
    """Return what the recorder keeps of a lone `ResourceWarning`."""
    with recorded_warnings() as caught:
        warnings.simplefilter("always")
        warnings.warn("left open", ResourceWarning, stacklevel=1)
    return caught


def test_recorded_warnings_raises_resource_warnings_after_the_block() -> None:
    """A `ResourceWarning` stays out of the list and still reaches the run."""
    with pytest.warns(ResourceWarning) as outer:
        recorded = _record_a_leak()

    assert recorded == []
    assert str(first_warning(outer, ResourceWarning).message) == "left open"
