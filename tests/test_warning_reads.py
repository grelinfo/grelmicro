"""Tests read a recorded warning by its kind, never by its place."""

import ast
from pathlib import Path

_TESTS = Path(__file__).parent


def _recorded_names(function: ast.AST) -> set[str]:
    """Return the names `pytest.warns` or `catch_warnings(record=True)` bind."""
    names = set()
    for node in ast.walk(function):
        for item in getattr(node, "items", []):
            call, name = item.context_expr, item.optional_vars
            if isinstance(call, ast.Call) and isinstance(name, ast.Name):
                called = getattr(
                    call.func, "attr", getattr(call.func, "id", "")
                )
                if called == "warns" or any(
                    k.arg == "record" for k in call.keywords
                ):
                    names.add(name.id)
    return names


def test_no_test_reads_a_recorded_warning_by_index() -> None:
    """A warning another test left behind may come first, so none is read by index."""
    found = []
    for path in sorted(_TESTS.rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                names = _recorded_names(function)
                found += [
                    f"{path.relative_to(_TESTS)}:{node.lineno}"
                    for node in ast.walk(function)
                    if isinstance(node, ast.Subscript)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in names
                ]

    assert found == []
