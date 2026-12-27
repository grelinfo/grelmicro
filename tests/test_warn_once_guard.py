"""No code marks a warned-set by hand, outside `grelmicro._warn_once`.

Marking a key before its warning is out lets a warning turned into an
error raise once and pass silently after. `warn_once` marks after. A set
whose name says it holds what was warned or reported is marked only there,
or at a site listed below, each with its reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import grelmicro

_PACKAGE = Path(grelmicro.__file__).parent

_MARKS = ("warned", "reported")
"""A container whose name holds one of these records what was told."""

_LOG_ONLY = (
    "It precedes a log line, which no warnings filter turns into an error."
)

_ALLOWED: dict[tuple[str, str], str] = {
    ("_config.py", "_report_service_link"): _LOG_ONLY,
    ("_config.py", "_warn_immutable_skipped"): _LOG_ONLY,
    ("http/_response_cache.py", "_warn"): _LOG_ONLY,
    ("http/_response_cache.py", "_report"): _LOG_ONLY,
    ("integrations/_fastapi_ratelimit.py", "metered"): _LOG_ONLY,
    ("providers/_sqlalchemy.py", "_report_driver_change"): _LOG_ONLY,
    ("resilience/_match.py", "_already_warned"): _LOG_ONLY,
    ("security/clientip.py", "_warn_untrusted_peer"): _LOG_ONLY,
    ("log/_shared.py", "_warn"): (
        "It runs inside a log call, which must neither raise nor recurse "
        "when a `showwarning` logs, so it marks first and drops the error."
    ),
    ("log/_shared.py", "_warn_logfmt_frozendict"): (
        "It runs inside a log call, which must neither raise nor recurse "
        "when a `showwarning` logs, so it marks first and drops the error."
    ),
}
"""Sites that mark by hand, by file and function, with the reason."""


def _target(node: ast.expr) -> str | None:
    """Return the last name of `node`, such as `_warned` for `self._warned`."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _target(node.value)
    return None


_EMPTY_FACTORIES = frozenset({"set", "dict", "list", "frozenset", "tuple"})
"""The calls that build an empty container when given no argument."""


_MEMBERSHIP = (ast.In, ast.NotIn)  # codespell:ignore
"""The operators of `key in mapping` and `key not in mapping`."""


def _creates_an_empty_container(call: ast.Call) -> bool:
    """Return whether `call` is a `setdefault(key, <empty container>)`.

    Such a call only makes room for the keys of one owner, such as one set
    per provider. It marks nothing unless the same function also tests
    whether that owner is in the mapping.
    """
    func = call.func
    if (
        not isinstance(func, ast.Attribute)
        or func.attr != "setdefault"
        or len(call.args) != 2  # noqa: PLR2004
    ):
        return False
    default = call.args[1]
    if isinstance(default, ast.Dict):
        return not default.keys
    if isinstance(default, ast.List | ast.Set | ast.Tuple):
        return not default.elts
    return (
        isinstance(default, ast.Call)
        and isinstance(default.func, ast.Name)
        and default.func.id in _EMPTY_FACTORIES
        and not default.args
        and not default.keywords
    )


def _is_marked(name: str) -> bool:
    """Return whether `name` reads as a warned-set, such as `_WARNED`."""
    return any(m in name.lower() for m in _MARKS)


class _Marks(ast.NodeVisitor):
    """Collect the innermost function that adds to a warned-set."""

    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.functions: list[str] = []
        self.found: set[tuple[str, str]] = set()
        self.made_room: list[set[tuple[str, str]]] = []
        self.tested: list[set[tuple[str, str]]] = []

    def _enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.made_room.append(set())
        self.tested.append(set())
        self.generic_visit(node)
        if self.made_room[-1] & self.tested[-1]:
            self.found.add((self.relative, node.name))
        self.made_room.pop()
        self.tested.pop()
        self.functions.pop()

    visit_FunctionDef = _enter  # noqa: N815
    visit_AsyncFunctionDef = _enter  # noqa: N815

    def _note(self, name: str | None) -> None:
        if name and self.functions and _is_marked(name):
            self.found.add((self.relative, self.functions[-1]))

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {
            "add",
            "append",
            "setdefault",
        }:
            name = _target(node.func.value)
            if not _creates_an_empty_container(node):
                self._note(name)
            elif name and self.functions and _is_marked(name):
                self.made_room[-1].add((name, ast.dump(node.args[0])))
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        if self.functions:
            for op, right in zip(node.ops, node.comparators, strict=True):
                name = _target(right)
                if name and isinstance(op, _MEMBERSHIP):
                    self.tested[-1].add((name, ast.dump(node.left)))
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            if isinstance(target, ast.Subscript):
                self._note(_target(target))
        self.generic_visit(node)


def _marks_by_hand() -> set[tuple[str, str]]:
    """Return each file and function that adds to a warned-set by hand."""
    found: set[tuple[str, str]] = set()
    for path in sorted(_PACKAGE.rglob("*.py")):
        relative = path.relative_to(_PACKAGE).as_posix()
        if relative == "_warn_once.py":
            continue
        found |= _marks_in(path.read_text(encoding="utf-8"), relative)
    return found


def _marks_in(
    source: str, relative: str = "example.py"
) -> set[tuple[str, str]]:
    """Return each function of `source` that adds to a warned-set by hand."""
    marks = _Marks(relative)
    marks.visit(ast.parse(source))
    return marks.found


def test_no_code_marks_a_warned_set_outside_warn_once() -> None:
    """A new site that marks by hand fails here: use `warn_once`."""
    assert _marks_by_hand() <= set(_ALLOWED)


def test_every_allowed_site_still_marks_by_hand() -> None:
    """An allowed site that moved to `warn_once` leaves the list."""
    assert set(_ALLOWED) <= _marks_by_hand()


@pytest.mark.parametrize(
    "default", ["set()", "{}", "dict()", "list()", "[]", "frozenset()", "()"]
)
def test_a_setdefault_that_only_makes_room_is_no_mark(default: str) -> None:
    """One empty set per owner, as `_WARNED.setdefault(provider, set())`."""
    source = (
        f"def check(provider):\n    _WARNED.setdefault(provider, {default})\n"
    )

    assert _marks_in(source) == set()


def test_a_setdefault_whose_owner_is_tested_first_is_a_mark() -> None:
    """Testing the owner turns the empty container into the mark itself."""
    source = (
        "def check(provider):\n"
        "    if provider in _WARNED:\n"
        "        return\n"
        "    _WARNED.setdefault(provider, set())\n"
    )

    assert _marks_in(source) == {("example.py", "check")}


def test_a_setdefault_next_to_a_test_of_another_key_is_no_mark() -> None:
    """Only a test of the same owner counts, as in `warn_if_shared`."""
    source = (
        "def check(provider, key):\n"
        "    warned = _WARNED.setdefault(provider, set())\n"
        "    if key in warned:\n"
        "        return\n"
    )

    assert _marks_in(source) == set()


@pytest.mark.parametrize(
    "call",
    [
        "_warned.setdefault(key, True)",
        "_warned.setdefault(key)",
        "_warned.setdefault(key, {1})",
        "_warned.setdefault(key, [key])",
        "_warned.setdefault(key, set(seen))",
        "_warned.add(key)",
        "self._reported[key] = now",
    ],
)
def test_a_call_that_marks_a_key_is_caught(call: str) -> None:
    """A `setdefault` that stores a value for the key marks it."""
    source = f"def check(self, key, seen, now):\n    {call}\n"

    assert _marks_in(source) == {("example.py", "check")}
