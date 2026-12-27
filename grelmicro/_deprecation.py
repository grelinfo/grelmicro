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
from collections.abc import Callable, Mapping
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
    OrjsonSerializerFutureWarning,
    _shared_lease_warning,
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

    build: Callable[[str], GrelmicroFutureWarning] | None = field(
        default=None, repr=False
    )
    """Builds the warning to emit from the message, for one that is marked.

    None emits the message under `category`.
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

    @property
    def _emitted(self) -> GrelmicroFutureWarning | str:
        """What `warn` and `warn_at` emit."""
        return self.message if self.build is None else self.build(self.message)

    def warn(self, stacklevel: int = 2, *, outside: bool = False) -> None:
        """Emit a `category` warning with `message`.

        `stacklevel` counts from the function that calls `warn`, so the
        default reports the line that called that function. With `outside`,
        the warning reports the first line outside grelmicro instead, for a
        change reached through several grelmicro frames.
        """
        if outside:
            warnings.warn(
                self._emitted,
                self.category,
                skip_file_prefixes=(_PACKAGE_DIR,),
            )
            return
        warnings.warn(self._emitted, self.category, stacklevel=stacklevel + 1)

    def warn_at(self, site: CallSite) -> None:
        """Emit a `category` warning with `message`, reported at `site`.

        For a change found after the caller's code has left the stack, such
        as a store that opens at startup. The warning filters and the
        once-per-line registry of the module at `site` apply.
        """
        warnings.warn_explicit(
            self._emitted,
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


KEYWORD_OVERRIDDEN = FutureChange(
    change="A value passed in code wins over an `ExternalConfig` source key "
    "that sets the same field",
    switch_in="0.47.0",
    keep=None,
    adopt="field=",
    remedy="Until then the key replaces the value passed in code. Remove "
    "the key, or the value from the code.",
)
"""A value passed in code wins over a source key that sets the same field.

Passed in code means written in the call, by keyword or by position, or
named by the factory called. A value a factory fills in for a field its
caller left out does not count.
"""


def keyword_overridden(*, component: str, field: str, key: str) -> FutureChange:
    """Return `KEYWORD_OVERRIDDEN` worded for one field.

    `component` is the class that took the value of `field` in code, and
    `key` the source key that replaces it, each named as the message names
    it.
    """
    return replace(
        KEYWORD_OVERRIDDEN,
        change=f"The `{field}` value passed in code to `{component}` wins "
        f"over the `{key}` key of an `ExternalConfig` source",
        remedy="Until then the key replaces the value passed in code. "
        f"Remove the `{key}` key, or the `{field}` value from the code.",
    )


MOUNTED_JSON = FutureChange(
    change="An `ExternalConfig` source key that the environment variable "
    "reads as JSON is read as JSON",
    switch_in="0.47.0",
    keep=None,
    adopt="field=",
    remedy="Until then the key applies as the text it holds. Check that "
    "the JSON value is the one you want.",
)
"""A mounted key is read as JSON where its environment variable is.

Such as `GREL_FALLBACK_{NAME}_DEFAULT`, where `false` is the text until
0.47.0 and the bool from it.
"""


def mounted_json(*, key: str) -> FutureChange:
    """Return `MOUNTED_JSON` worded for the source key `key`."""
    return replace(
        MOUNTED_JSON,
        change=f"The `{key}` key of an `ExternalConfig` source is read as "
        "JSON, as the environment variable is",
    )


JOB_END_ORDER = FutureChange(
    change="A SQL job table without the `end_order` column raises "
    "`SettingsValidationError`",
    switch_in="0.47.0",
    keep=None,
    adopt="auto_migrate=True",
    remedy="Add the column, or set `auto_migrate=True`.",
)
"""A SQL job table without the column that orders the ends is refused."""


def job_end_order(
    *, adapter: str, table: str, missing: str, sql: str
) -> FutureChange:
    """Return `JOB_END_ORDER` worded for `table`.

    `adapter` is the call that built the store on `table`, `missing` what
    the table lacks, such as "column 'end_order'", and `sql` the statements
    that add it.
    """
    return replace(
        JOB_END_ORDER,
        change=f"`{adapter}` on the job table '{table}' "
        f"with no {missing} raises `SettingsValidationError`",
        remedy="Until then its `max_kept_succeeded` and `max_kept_failed` "
        "caps keep the jobs with the latest end time, as 0.45 did. Run this "
        f"SQL, or set `auto_migrate=True`:\n{sql}",
    )


def job_end_order_name_taken(
    *, adapter: str, table: str, sequence: str
) -> FutureChange:
    """Return `JOB_END_ORDER` worded for a `sequence` name another relation takes.

    `adapter` is the call that built the store on `table`.
    """
    return replace(
        JOB_END_ORDER,
        change=f"`{adapter}` on the job table '{table}' whose sequence name "
        f"'{sequence}' another relation takes raises `SettingsValidationError`",
        remedy="Until then its `max_kept_succeeded` and `max_kept_failed` "
        "caps keep the jobs with the latest end time, as 0.45 did. Rename "
        "the job table or that relation.",
    )


LOG_JSON_VALUE = FutureChange(
    change="A value in a JSON log record that `pydantic_core` writes "
    "differently, such as a `set`, is written as `pydantic_core` writes it",
    switch_in="0.47.0",
    keep=None,
    adopt="GREL_LOG_JSON_SERIALIZER=auto",
    verb="Set",
    remedy="Until then it is written as before. This warns once per kind "
    "of value per process. To write it another way, log it in that form, "
    "such as `sorted(tags)` for a set.",
)
"""A JSON log line writes each value the way `pydantic_core` writes it."""


def log_json_value(*, kind: str, becomes: str) -> FutureChange:
    """Return `LOG_JSON_VALUE` worded for `kind`.

    `kind` names the type, such as "`set`", never the value, and `becomes`
    says how pydantic_core writes it, such as "as a JSON array".
    """
    return replace(
        LOG_JSON_VALUE,
        change=f"A {kind} in a JSON log record is written {becomes}",
    )


ORJSON_SERIALIZER_REFUSED = FutureChange(
    change='`GREL_LOG_JSON_SERIALIZER=orjson` and `json_serializer="orjson"` '
    "raise `SettingsValidationError`",
    switch_in="0.47.0",
    keep=None,
    adopt="GREL_LOG_JSON_SERIALIZER=auto",
    verb="Set",
    narrow=OrjsonSerializerFutureWarning,
    remedy="grelmicro no longer uses orjson, which has unpatched advisories. "
    "Until then log records are written the way `auto` writes them. Remove "
    "the setting, or set `GREL_LOG_JSON_SERIALIZER=auto`.",
)
"""The orjson log serializer, warned since 0.45.7, is refused."""


COLLIDING_LEASE_NAME = FutureChange(
    change="A coordination name that shares a Kubernetes Lease with another "
    "name raises `SettingsValidationError` when it acquires",
    switch_in="0.47.0",
    keep=None,
    adopt="name",
    build=_shared_lease_warning,
    remedy="Rename one of them.",
)
"""A coordination name that shares a Kubernetes Lease with another is refused."""


def colliding_lease_name(
    name: str, *, kind: str, shared: str, prefix: str = ""
) -> FutureChange:
    """Return `COLLIDING_LEASE_NAME` worded for `name`.

    `kind` names what took `name`, such as `Lock` or `LeaderElection`,
    `shared` is the Lease and the other name, as the message names them,
    and `prefix` is the adapter prefix, when there is one.
    """
    under = f" under the prefix {prefix!r}" if prefix else ""
    return replace(
        COLLIDING_LEASE_NAME,
        change=f"The {kind} name {name!r}{under} shares {shared} on "
        "Kubernetes, and its acquire raises `SettingsValidationError`",
        remedy="Until then both hold that one Lease, so each blocks the "
        "other. Rename one of them.",
    )


CIRCUIT_BREAKER_ROUND = FutureChange(
    change="A SQL circuit breaker store built with `auto_migrate=False` "
    "raises `SettingsValidationError` at start on a schema without the "
    "half-open round",
    switch_in="0.47.0",
    keep=None,
    adopt="auto_migrate=True",
    remedy="Run the SQL the warning gives, or set `auto_migrate=True`.",
)
"""A circuit breaker schema without the half-open round is refused."""


def circuit_breaker_round(
    *, adapter: str, table: str, missing: str, sql: str
) -> FutureChange:
    """Return `CIRCUIT_BREAKER_ROUND` worded for `adapter` on `table`.

    `missing` names what the schema lacks, and `sql` holds the statements
    that add it, in order.
    """
    return replace(
        CIRCUIT_BREAKER_ROUND,
        change=f"`{adapter}(auto_migrate=False)` raises "
        f"`SettingsValidationError` at start on the table '{table}' without "
        f"{missing}",
        remedy="Until then a half-open probe counts in any half-open round, "
        "as before. Run this SQL, or set `auto_migrate=True`:\n"
        f"{sql}",
    )


SHIELD_METHOD_KEY = FutureChange(
    change="`Shield` on a method with a cache and no `cache_key=` or "
    "`key_template=` raises `TypeError`",
    switch_in="0.47.0",
    keep=None,
    adopt="key_template=",
    remedy="Until then its default key holds `self`, so it depends on the "
    "object's identity. Pass `key_template=` naming what identifies the "
    "result.",
)
"""A Shield with a cache on a method that takes `self` needs a key."""


def shield_method_key(*, method: str, template: str) -> FutureChange:
    """Return `SHIELD_METHOD_KEY` worded for `method`.

    `method` is the qualified name of the decorated method, and `template`
    the key template the message offers in place of the default key.
    """
    return replace(
        SHIELD_METHOD_KEY,
        change=f"`Shield` on the method `{method}` with a cache and no "
        "`cache_key=` or `key_template=` raises `TypeError`",
        remedy="Until then its default key holds `self`, so it depends on "
        f'the object\'s identity. Pass `key_template="{template}"` instead. '
        "Add an attribute such as `{self.tenant}` when the result depends "
        "on the object.",
    )


JSON_WRITE = FutureChange(
    change="A value grelmicro writes as JSON reads back as `pydantic_core` "
    "writes it",
    switch_in="0.47.0",
    keep=None,
    adopt="plain JSON data",
    verb="Compare",
    remedy="Until then grelmicro writes it as the standard library does. "
    "Turn it into plain JSON data before writing it to keep what reads back.",
)
"""A value whose JSON reads back differently once `pydantic_core` writes it."""

_JSON_WRITE_CHANGES: Mapping[str, tuple[str, str]] = {
    "utc": (
        (
            "A `datetime` or `time` at UTC written as JSON reads back ending in "
            "`Z`, not `+00:00`,"
        ),
        (
            "Compare it as a parsed `datetime`, or write it as text yourself "
            "with `isoformat()` to keep `+00:00`."
        ),
    ),
    "offset-seconds": (
        (
            "A `datetime` or `time` whose UTC offset has seconds is written as "
            "JSON with the offset cut to whole minutes"
        ),
        (
            "Convert it to UTC before writing it, so it reads back as the same "
            "instant."
        ),
    ),
    "none-key": (
        (
            'A `None` dict key written as JSON reads back as `"None"`, not '
            '`"null"`,'
        ),
        "Use a str key to keep what reads back.",
    ),
    "pydantic-dataclass": (
        (
            "A pydantic dataclass is written as JSON as its own serializer "
            "writes it, as `model_dump_json()` does, computed fields and "
            "serializers included,"
        ),
        (
            "Until then it is written as its fields by name, excluded "
            "fields included and computed fields left out. Write a dict of "
            "the fields you want to keep what reads back."
        ),
    ),
}
"""The change and the remedy of each kind of value `json_write` names."""


def json_write(kind: str) -> FutureChange:
    """Return `JSON_WRITE` worded for `kind`, a key of `_JSON_WRITE_CHANGES`.

    An unknown `kind` keeps the general wording.
    """
    if kind not in _JSON_WRITE_CHANGES:
        return JSON_WRITE
    change, remedy = _JSON_WRITE_CHANGES[kind]
    return replace(JSON_WRITE, change=change, remedy=remedy)


COLLIDING_COORDINATION_NAME = FutureChange(
    change="A coordination name that reaches the Redis key of another lock "
    "is refused",
    switch_in="0.47.0",
    keep=None,
    adopt="name",
    remedy="Rename the lock or task.",
)
"""A coordination name that reaches another lock's Redis key is refused."""


def colliding_coordination_name(
    name: str, *, kind: str, reached: str
) -> FutureChange:
    """Return `COLLIDING_COORDINATION_NAME` worded for `name`.

    `kind` names what took `name`, such as a `ReadWriteLock` or a `cron task`, and
    `reached` is the key of the other lock it reaches, as the message names
    it.
    """
    renamed = "task" if kind == "cron task" else "lock"
    return replace(
        COLLIDING_COORDINATION_NAME,
        change=f"The {kind} name {name!r} reaches {reached} on Redis, and "
        "is refused",
        remedy="Until then both can take the same Redis key and break each "
        f"other. Rename the {renamed}.",
    )


PENDING: tuple[FutureChange | Rename | Removal | Moved, ...] = (
    INVALID_METADATA_KEY,
    METER_PROVIDER_LEFT_IN_PLACE,
    METER_PROVIDER_AFTER_START,
    GENERATOR_FUNCTION,
    KEYWORD_OVERRIDDEN,
    MOUNTED_JSON,
    JOB_END_ORDER,
    LOG_JSON_VALUE,
    ORJSON_SERIALIZER_REFUSED,
    COLLIDING_LEASE_NAME,
    CIRCUIT_BREAKER_ROUND,
    SHIELD_METHOD_KEY,
    JSON_WRITE,
    COLLIDING_COORDINATION_NAME,
)
"""Every behavior change, rename and removal that currently warns."""
