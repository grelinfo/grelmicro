"""No code marks a warned-set by hand, outside `grelmicro._warn_once`.

Marking a key before its warning is out lets a warning turned into an
error raise once and pass silently after. `warn_once` marks after. A set
whose name says it holds what was warned or reported is marked only there,
or at a site listed below, each with its reason.
"""

from __future__ import annotations

import ast
from pathlib import Path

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


class _Marks(ast.NodeVisitor):
    """Collect the innermost function that adds to a warned-set."""

    def __init__(self, relative: str) -> None:
        self.relative = relative
        self.functions: list[str] = []
        self.found: set[tuple[str, str]] = set()

    def _enter(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    visit_FunctionDef = _enter  # noqa: N815
    visit_AsyncFunctionDef = _enter  # noqa: N815

    def _note(self, name: str | None) -> None:
        if name and self.functions and any(m in name.lower() for m in _MARKS):
            self.found.add((self.relative, self.functions[-1]))

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr in {
            "add",
            "append",
            "setdefault",
        }:
            self._note(_target(node.func.value))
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
        marks = _Marks(relative)
        marks.visit(ast.parse(path.read_text(encoding="utf-8")))
        found |= marks.found
    return found


def test_no_code_marks_a_warned_set_outside_warn_once() -> None:
    """A new site that marks by hand fails here: use `warn_once`."""
    assert _marks_by_hand() <= set(_ALLOWED)


def test_every_allowed_site_still_marks_by_hand() -> None:
    """An allowed site that moved to `warn_once` leaves the list."""
    assert set(_ALLOWED) <= _marks_by_hand()
