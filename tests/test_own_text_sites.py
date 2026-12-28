"""Every `OwnTextError` grelmicro raises builds its text from constants and field names.

A settings error reads such a message as fixed text, so a raise that puts
the input in its text, outside `from_input`, would hide a repeat of it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import grelmicro

_PACKAGE = Path(grelmicro.__file__).parent

_FIELD_NAMES = frozenset({"name", "field_name"})
"""Variables that hold the name of the field being validated, never its value."""

_REVIEWED = {
    ("_paths.py", "_refuse", "message"): (
        "refuse_bare_string, refuse_bare_method and refuse_bare_name pass"
        " BARE_STRING_MESSAGE, BARE_METHOD_MESSAGE or BARE_NAME_MESSAGE"
    ),
}
"""Raise sites whose text the walk cannot prove, each with why it is fixed."""


def _module_constants(tree: ast.Module) -> set[str]:
    return {
        target.id
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (
            node.targets if isinstance(node, ast.Assign) else [node.target]
        )
        if isinstance(target, ast.Name) and target.id.isupper()
    }


def _is_fixed(
    node: ast.expr, constants: set[str], local: dict[str, ast.expr]
) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.Name):
        if node.id in constants or node.id in _FIELD_NAMES:
            return True
        assigned = local.get(node.id)
        return assigned is not None and _is_fixed(assigned, constants, {})
    if isinstance(node, ast.JoinedStr):
        return all(
            isinstance(part, ast.Constant)
            or (
                isinstance(part, ast.FormattedValue)
                and part.format_spec is None
                and _is_fixed(part.value, constants, local)
            )
            for part in node.values
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_fixed(node.left, constants, local) and _is_fixed(
            node.right, constants, local
        )
    return False


def _own_text_call(statement: ast.stmt) -> ast.Call | None:
    """Return the `OwnTextError(...)` a `raise` statement builds, or `None`."""
    if not isinstance(statement, ast.Raise):
        return None
    call = statement.exc
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "OwnTextError"
    ):
        return call
    return None


def _assigned_before(body: list[ast.stmt], index: int) -> dict[str, ast.expr]:
    """Return the one name the statement just before `index` assigns, with its value."""
    if index == 0:
        return {}
    before = body[index - 1]
    if (
        isinstance(before, ast.Assign)
        and len(before.targets) == 1
        and isinstance(before.targets[0], ast.Name)
    ):
        return {before.targets[0].id: before.value}
    return {}


def _bodies(tree: ast.AST) -> list[tuple[str, list[ast.stmt]]]:
    """Return every statement list in `tree`, with the function it sits in."""
    found = []
    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(function):
                for field in ("body", "orelse", "finalbody"):
                    body = getattr(node, field, None)
                    if (
                        isinstance(body, list)
                        and body
                        and isinstance(body[0], ast.stmt)
                    ):
                        found.append((function.name, body))
    return found


def unproven_raises(root: Path) -> list[str]:
    """Return each `raise OwnTextError(...)` whose text is not proven fixed.

    A name passed as the text is read from the assignment just before the
    raise, as `msg = ...` then `raise OwnTextError(msg)` writes it.
    """
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = _module_constants(tree)
        for function, body in _bodies(tree):
            for index, statement in enumerate(body):
                call = _own_text_call(statement)
                if call is None:
                    continue
                text = call.args[0] if len(call.args) == 1 else None
                name = text.id if isinstance(text, ast.Name) else ""
                if (
                    path.relative_to(root).as_posix(),
                    function,
                    name,
                ) in _REVIEWED:
                    continue
                local = _assigned_before(body, index)
                if text is None or not _is_fixed(text, constants, local):
                    found.add(
                        f"{path.relative_to(root).as_posix()}:{statement.lineno} in {function}"
                    )
    return sorted(found, key=lambda entry: int(entry.split(":")[1].split()[0]))


def test_every_own_text_raise_builds_its_text_from_constants() -> None:
    """No `OwnTextError` raise puts anything but constants and field names in its text."""
    assert unproven_raises(_PACKAGE) == []


def test_the_walk_finds_every_raise_site() -> None:
    """The walk reads the sites it proves, so an empty result means something."""
    calls = [
        node
        for path in _PACKAGE.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "OwnTextError"
    ]
    assert len(calls) >= 6  # noqa: PLR2004


_PLANTED = """
LIMIT = "a constant"


def interpolates(value, name):
    raise OwnTextError(f"{name} got {value}")


def through_a_variable(text, name):
    msg = f"{name} rejected {text!r}"
    raise OwnTextError(msg)


def concatenated(value):
    raise OwnTextError("bad " + value)


def by_call(value):
    raise OwnTextError(str(value))


def reassigned(value, name):
    msg = f"{name} is fixed"
    msg = msg + value
    raise OwnTextError(msg)


def fixed(name):
    msg = f"{name} must be set, see " + LIMIT
    raise OwnTextError(msg)
"""


def test_a_planted_raise_with_input_in_its_text_fails(tmp_path: Path) -> None:
    """A raise that builds its text from the input is reported, a fixed one is not."""
    (tmp_path / "planted.py").write_text(_PLANTED, encoding="utf-8")

    found = unproven_raises(tmp_path)

    assert [entry.rpartition(" in ")[2] for entry in found] == [
        "interpolates",
        "through_a_variable",
        "concatenated",
        "by_call",
        "reassigned",
    ]
