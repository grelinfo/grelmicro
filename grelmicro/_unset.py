"""Sentinels for a keyword the caller did not pass."""

import os
import sys
from pathlib import Path
from types import FrameType
from typing import Any, Final, NamedTuple


class Unset:
    """Stands for a keyword the caller left out, where `None` is a value."""

    def __repr__(self) -> str:
        """Return the name it is published under."""
        return "UNSET"


UNSET: Final = Unset()
"""The one instance of `Unset`."""


_OLD_DEFAULT_TABLE_NAMES: Final = {
    "grelmicro_locks": "locks",
    "grelmicro_rwlocks": "rwlocks",
    "grelmicro_schedules": "schedules",
}
"""The default table name before 0.46.0, by the default that replaced it."""


class DefaultTableName(str):
    """A table name left at its default, which took the prefix in 0.46.0.

    It equals the default, so the adapter uses it. Its type tells it apart
    from the same name passed in, so only a default is checked against the
    table it replaced when the adapter opens.
    """

    __slots__ = ()

    @property
    def was(self) -> str:
        """The default table name before 0.46.0."""
        return _OLD_DEFAULT_TABLE_NAMES[self]


_PACKAGE_DIR: Final = f"{Path(__file__).parent}{os.sep}"
"""Frames under this directory are passed over by `call_site`."""


class CallSite(NamedTuple):
    """A line of the caller's code, kept to report a later warning there."""

    filename: str
    lineno: int
    module: str
    registry: dict[Any, Any]
    """The once-per-line warning registry of the module at that line."""


def call_site(*, skip: tuple[str, ...] = ()) -> CallSite:
    """Return the first line outside grelmicro that led to this call.

    A component calls it while it is built, so a warning it gives later,
    such as when it opens, reports the line that built it. Frames of a file
    whose path starts with one of `skip` are passed over too, such as
    `typing` for a `TTLCache[User](...)` call.
    """
    passed_over = (_PACKAGE_DIR, *skip)
    frame: FrameType = sys._getframe(1)  # noqa: SLF001
    while frame.f_back is not None and frame.f_code.co_filename.startswith(
        passed_over
    ):
        frame = frame.f_back
    module_globals = frame.f_globals
    return CallSite(
        frame.f_code.co_filename,
        frame.f_lineno,
        module_globals.get("__name__", "<unknown>"),
        module_globals.setdefault("__warningregistry__", {}),
    )


def default_name_site(table_name: str) -> CallSite | None:
    """Return the first line outside grelmicro, when `table_name` is a default.

    An adapter calls it while it is built, so the warning it gives when it
    opens reports the line that built it, such as `Grelmicro(uses=[...])`.
    A name passed in returns `None`.
    """
    if not isinstance(table_name, DefaultTableName):
        return None
    return call_site()
