"""Pending behavior changes, renames and removals, each warned one release ahead.

Declare each one here as a module constant, add it to `PENDING`, and call
its `warn()` where the old behavior or the old name is reached, or the
`load()` of a `Moved` entry from the module `__getattr__`. Each one warns
with the `GrelmicroFutureWarning` subclass of the release that switches
it. A test fails once the changelog reaches the release that should switch
the default or remove the old name.
"""

import importlib
import os
import warnings
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from grelmicro._unset import CallSite
from grelmicro._wrapping import named
from grelmicro.errors import (
    Grelmicro045Warning,
    Grelmicro046Warning,
    Grelmicro047Warning,
    GrelmicroFutureWarning,
)

_PACKAGE_DIR = f"{Path(__file__).parent}{os.sep}"
"""Frames under this directory are skipped by `warn(outside=True)`."""

RELEASE_WARNINGS: dict[str, type[GrelmicroFutureWarning]] = {
    category.switch_in: category
    for category in (
        Grelmicro045Warning,
        Grelmicro046Warning,
        Grelmicro047Warning,
    )
}
"""The `GrelmicroFutureWarning` subclass of each switching release, by release."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FutureChange:
    """A behavior that changes in `switch_in`.

    A changed default warns only while the argument is left at its default.
    A changed check result, or a value that becomes refused, warns each time
    the check or the value is reached.
    """

    change: str
    """What changes, as a sentence with no period.

    Such as "`Cron(gate=)` defaults to `leader`".
    """

    switch_in: str
    """The release that switches the default, as `MAJOR.MINOR.PATCH`."""

    keep: str | None
    """The setting that keeps the current behavior, such as `gate=None`.

    None when no setting keeps it, so the message offers only `adopt`.
    """

    adopt: str
    """The setting that adopts the new behavior now."""

    verb: Literal["Pass", "Set", "Compare"] = "Pass"
    """How the message asks for `keep` and `adopt`.

    "Pass" for an argument, "Set" for an environment variable, and
    "Compare" for a value read back.
    """

    narrow: type[GrelmicroFutureWarning] | None = None
    """A subclass of the release's category for this change alone.

    None warns with the release's category.
    """

    remedy: str | None = None
    """A sentence that replaces the `keep` and `adopt` advice, with its period.

    For a fix that no single setting names. None words the advice from
    `keep` and `adopt`.
    """

    @property
    def category(self) -> type[GrelmicroFutureWarning]:
        """The warning category `warn` emits."""
        return self.narrow or RELEASE_WARNINGS[self.switch_in]

    @property
    def message(self) -> str:
        """The warning message."""
        if self.remedy is not None:
            return f"{self.change} from {self.switch_in}. {self.remedy}"
        if self.keep is None:
            return (
                f"{self.change} from {self.switch_in}. "
                f"{self.verb} `{self.adopt}` now."
            )
        return (
            f"{self.change} from {self.switch_in}. "
            f"{self.verb} `{self.keep}` to keep the current behavior, "
            f"or `{self.adopt}` to adopt the new one now."
        )

    def warn(self, stacklevel: int = 2, *, outside: bool = False) -> None:
        """Emit a `category` warning with `message`.

        `stacklevel` counts from the function that calls `warn`, so the
        default reports the line that called that function. With `outside`,
        the warning reports the first line outside grelmicro instead, for a
        change reached through several grelmicro frames.
        """
        if outside:
            warnings.warn(
                self.message,
                self.category,
                skip_file_prefixes=(_PACKAGE_DIR,),
            )
            return
        warnings.warn(self.message, self.category, stacklevel=stacklevel + 1)

    def warn_at(self, site: CallSite) -> None:
        """Emit a `category` warning with `message`, reported at `site`.

        For a change found after the caller's code has left the stack, such
        as a store that opens at startup. The warning filters and the
        once-per-line registry of the module at `site` apply.
        """
        warnings.warn_explicit(
            self.message,
            self.category,
            site.filename,
            site.lineno,
            module=site.module,
            registry=site.registry,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class Rename:
    """A public name replaced by `new`, with `old` removed in `removed_in`."""

    old: str
    """The name being retired."""

    new: str
    """The name that replaces it."""

    removed_in: str
    """The release that removes `old`, as `MAJOR.MINOR.PATCH`."""

    @property
    def message(self) -> str:
        """The warning message."""
        return (
            f"`{self.old}` is renamed to `{self.new}`. "
            f"`{self.old}` is removed in {self.removed_in}."
        )

    @property
    def category(self) -> type[GrelmicroFutureWarning]:
        """The warning category `warn` emits, the one of `removed_in`."""
        return RELEASE_WARNINGS[self.removed_in]

    def warn(self, stacklevel: int = 2) -> None:
        """Emit a `category` warning with `message`.

        `stacklevel` counts from the function that calls `warn`, so the
        default reports the line that called that function.
        """
        warnings.warn(self.message, self.category, stacklevel=stacklevel + 1)


@dataclass(frozen=True, slots=True, kw_only=True)
class Removal:
    """A public name removed in `removed_in`, with `use` in its place."""

    old: str
    """The name being retired."""

    use: str
    """What to use instead, as a phrase with no period.

    Such as "`\"prometheus\"` and the `MetricsExporter` type".
    """

    removed_in: str
    """The release that removes `old`, as `MAJOR.MINOR.PATCH`."""

    @property
    def message(self) -> str:
        """The warning message."""
        return (
            f"`{self.old}` is removed in {self.removed_in}. "
            f"Use {self.use} instead."
        )

    @property
    def category(self) -> type[GrelmicroFutureWarning]:
        """The warning category `warn` emits, the one of `removed_in`."""
        return RELEASE_WARNINGS[self.removed_in]

    def warn(self, stacklevel: int = 2) -> None:
        """Emit a `category` warning with `message`.

        `stacklevel` counts from the function that calls `warn`, so the
        default reports the line that called that function.
        """
        warnings.warn(self.message, self.category, stacklevel=stacklevel + 1)


@dataclass(frozen=True, slots=True, kw_only=True)
class Moved:
    """Names that `module` serves until `removed_in`, each from its home.

    `module` loads each name from its home on access and warns. The names
    stay out of its `__all__` and `dir()`.
    """

    module: str
    """The module the names leave, such as `grelmicro.integrations.fastapi`."""

    homes: Mapping[str, str] = field(repr=False)
    """The module each name loads from, by name.

    A home with a leading underscore in any part is private, and the message
    says so rather than asking for an import from it.
    """

    removed_in: str
    """The release that removes the names, as `MAJOR.MINOR.PATCH`."""

    @property
    def change(self) -> str:
        """What changes, as a phrase with no period."""
        return f"names `{self.module}` served without listing them"

    @property
    def category(self) -> type[GrelmicroFutureWarning]:
        """The warning category `load` emits, the one of `removed_in`."""
        return RELEASE_WARNINGS[self.removed_in]

    def message_for(self, name: str) -> str:
        """Return the warning message for `name`."""
        home = self.homes[name]
        moves = f"`{name}` moves out of `{self.module}` in {self.removed_in}."
        if any(part.startswith("_") for part in home.split(".")):
            return f"{moves} It is private and lives in `{home}`."
        return f"{moves} Import it from `{home}` instead."

    def load(self, name: str, stacklevel: int = 2) -> object:
        """Return `name` from its home and emit a `category` warning.

        Raise `AttributeError` for a name `module` never served.
        `stacklevel` counts from the function that calls `load`, so the
        default reports the line that called that function.
        """
        home = self.homes.get(name)
        if home is None:
            msg = f"module {self.module!r} has no attribute {name!r}"
            raise AttributeError(msg)
        value = getattr(importlib.import_module(home), name)
        warnings.warn(
            self.message_for(name), self.category, stacklevel=stacklevel + 1
        )
        return value


_METADATA_KEY_RULE = (
    "A key takes 1 to 63 characters: letters, digits, `-`, `_` and `.`, "
    "starting and ending with a letter or a digit."
)
"""The metadata key rule, as the warning words it."""

INVALID_METADATA_KEY = FutureChange(
    change="A `LeaderElection(metadata=)` key that is not a Kubernetes "
    "annotation name raises `SettingsValidationError`",
    switch_in="0.47.0",
    keep=None,
    adopt="metadata=",
    remedy=f"Rename the key. {_METADATA_KEY_RULE}",
)
"""A leader election metadata key outside the annotation name rule is refused."""


def invalid_metadata_keys(keys: list[str]) -> FutureChange:
    """Return `INVALID_METADATA_KEY` worded for the refused `keys`.

    `keys` holds one key or more, in the order they were passed.
    """
    names = ", ".join(repr(key) for key in keys)
    noun = "key" if len(keys) == 1 else "keys"
    subject = (
        f"key {names} is not a Kubernetes annotation name, and raises"
        if len(keys) == 1
        else f"keys {names} are not Kubernetes annotation names, and raise"
    )
    return replace(
        INVALID_METADATA_KEY,
        change=f"`LeaderElection(metadata=)` {subject} "
        "`SettingsValidationError`",
        remedy="Until then the Kubernetes backend fails every acquire, so the "
        f"worker never leads there, and every other backend stores the {noun}. "
        f"{_METADATA_KEY_RULE}",
    )


METER_PROVIDER_LEFT_IN_PLACE = FutureChange(
    change="`Metrics` leaves a meter provider installed before it started "
    "in place",
    switch_in="0.47.0",
    keep=None,
    adopt="set_meter_provider",
    remedy="Meters that other libraries take will record on that provider, "
    "and grelmicro's own metrics on `Metrics`. Install no meter provider of "
    "your own to keep every metric on `Metrics`.",
)
"""A meter provider installed before `Metrics` started stays the global one."""

METER_PROVIDER_AFTER_START = FutureChange(
    change="OpenTelemetry refuses a meter provider installed after `Metrics` "
    "started",
    switch_in="0.47.0",
    keep=None,
    adopt="set_meter_provider",
    remedy="Install your meter provider before the app starts.",
)
"""A meter provider installed while `Metrics` runs is refused."""

GENERATOR_FUNCTION = FutureChange(
    change="`Retry`, `Fallback` and `CircuitBreaker` refuse a generator "
    "function with `TypeError`",
    switch_in="0.47.0",
    keep=None,
    adopt="Retry(...)(consumer)",
    remedy="Wrap the function that consumes it, or the call inside the body.",
)
"""A generator function passed to `Retry` or `Fallback` is refused.

So is a sync one passed to `CircuitBreaker`.
"""


def generator_function(function: object, by: str) -> FutureChange:
    """Return `GENERATOR_FUNCTION` worded for `function` and the decorator `by`.

    `by` is the decorator as it reads in the message, such as
    `"Retry 'db'"` or `"@fallback"`.
    """
    return replace(
        GENERATOR_FUNCTION,
        change=f"{by} refuses the generator function {named(function)} "
        "with `TypeError`",
        remedy="A generator runs its body while it is iterated and not "
        f"when it is called, so {by} only wraps building the generator "
        "and protects nothing. Wrap the function that consumes it, or the "
        "call inside the body.",
    )


PENDING: tuple[FutureChange | Rename | Removal | Moved, ...] = (
    INVALID_METADATA_KEY,
    METER_PROVIDER_LEFT_IN_PLACE,
    METER_PROVIDER_AFTER_START,
    GENERATOR_FUNCTION,
)
"""Every behavior change, rename and removal that currently warns."""
