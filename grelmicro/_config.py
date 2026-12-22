"""Configuration helpers for grelmicro components.

Exposes:

- `resolve_config`: build a validated Pydantic config from a pre-built
  instance or from kwargs merged with environment variables.
- `env_segment`: normalise an instance name into a POSIX env var
  segment.
- `default_env_prefix`: build a component instance's env prefix,
  dropping the name segment for the default instance.
- `parse_csv_or_json`: coerce an env var string into a list, accepting
  comma-separated or JSON-array form.
- `match_case`, `any_case`: match a string literal choice in any case.
- `Reconfigurable`: mixin providing atomic live reconfiguration for
  stateful components.

The full contract, including the precedence rules and the
name-as-namespace convention, is documented in
`docs/architecture/config.md`.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import warnings

# Imported at runtime, not under `TYPE_CHECKING`: both appear in the
# annotations of `resolve_config` and `defer_report`, which
# `typing.get_type_hints` has to resolve from module globals.
from collections import abc, deque
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from functools import lru_cache, partial
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as installed_version
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    Literal,
    Self,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)
from weakref import WeakSet, ref

from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Secret,
    TypeAdapter,
    ValidationError,
)
from typing_extensions import Doc

from grelmicro._diagnostics import ENV_LOAD_OFF, diagnostic
from grelmicro._json import json_loads
from grelmicro._redact import (
    MAX_DEPTH,
    field_names,
    has_type,
    is_own_config,
    read_field,
)
from grelmicro.errors import EnvLoadOffWarning, SettingsValidationError

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Collection, Generator, Sequence

    from pydantic_settings import (
        BaseSettings,
        EnvSettingsSource,
        PydanticBaseSettingsSource,
    )

C = TypeVar("C", bound=BaseModel)
ConfigT = TypeVar("ConfigT", bound=BaseModel)

logger = logging.getLogger("grelmicro")

_NON_ENV_CHARS = re.compile(r"[^A-Z0-9_]+")
_REPEATED_UNDERSCORES = re.compile(r"_+")


def parse_csv_or_json(value: Any) -> Any:  # noqa: ANN401
    """Coerce a string into a list or mapping, accepting CSV or JSON form.

    Pass-through for any non-string value. A string starting with `[` or
    `{` is parsed as JSON, so a field holding a mapping of path patterns
    reads the same from a variable as from a file. Otherwise the string
    is split on commas and each item is stripped, which is what an
    operator writes into a ConfigMap by hand. Empty items are dropped.
    """
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(("[", "{")):
            return json_loads(text)
        return [item.strip() for item in text.split(",") if item.strip()]
    return value


@lru_cache
def _spellings(choices: object) -> Mapping[str, str]:
    """Return each choice of a `Literal` or a `Literal` alias, by lowercase."""
    literal = getattr(choices, "__value__", choices)
    return {choice.lower(): choice for choice in get_args(literal)}


def match_case[T](choices: object, value: T) -> T:
    """Return `value` in the spelling `choices` gives it, matched in any case.

    `choices` is a `Literal` or a `Literal` alias. A string that equals a
    choice once both are lowercased becomes that choice, so `info` reads as
    `INFO`. Any other value is returned unchanged.
    """
    if isinstance(value, str):
        return cast("T", _spellings(choices).get(value.lower(), value))
    return value


def any_case(choices: object) -> BeforeValidator:
    """Match a string in any case against `choices`, a `Literal` or its alias.

    Runs `match_case` before the field validates, so a string that matches
    no choice is left for the field to reject.
    """
    spellings = _spellings(choices)

    def match(value: Any) -> Any:  # noqa: ANN401
        if isinstance(value, str):
            return spellings.get(value.lower(), value)
        return value

    return BeforeValidator(match)


def env_segment(name: str) -> str:
    """Normalise an instance ``name`` into a POSIX env var segment.

    Returns the upper-cased name with every character outside
    ``[A-Z0-9_]`` replaced by ``_`` and any run of underscores
    collapsed to a single underscore. Leading and trailing
    underscores are stripped. The result is suitable as a
    component of an environment variable name on every POSIX
    shell.

    Examples:
        ``cart`` -> ``CART``
        ``payments-eu`` -> ``PAYMENTS_EU``
        ``cart.v2`` -> ``CART_V2``
        ``foo:bar`` -> ``FOO_BAR``
        ``weather/svc`` -> ``WEATHER_SVC``
        ``my--lock`` -> ``MY_LOCK``

    Raises ``SettingsValidationError`` if the input produces an empty
    result (every character was non-portable) or starts with a digit
    (env var names must start with a letter or underscore). The name is
    repeated in the message: it is a literal the caller wrote in code, not
    a value read from the environment, so R7's never-echo rule does not
    reach it.
    """
    upper = name.upper()
    cleaned = _NON_ENV_CHARS.sub("_", upper)
    cleaned = _REPEATED_UNDERSCORES.sub("_", cleaned).strip("_")
    if not cleaned:
        msg = (
            f"name {name!r} produces an empty environment variable "
            f"segment. Pick a name with at least one letter or digit."
        )
        raise SettingsValidationError(msg)
    if cleaned[0].isdigit():
        msg = (
            f"name {name!r} produces env segment {cleaned!r} that "
            f"starts with a digit. Env var names must start with a "
            f"letter or underscore."
        )
        raise SettingsValidationError(msg)
    return cleaned


def default_env_prefix(component: str, name: str) -> str:
    """Build the env prefix for a component instance.

    The default instance drops the name segment, so its env vars read
    `GREL_{COMPONENT}_{FIELD}`. A named instance keeps the segment:
    `GREL_{COMPONENT}_{NAME}_{FIELD}`.
    """
    if name == "default":
        return f"GREL_{component}_"
    return f"GREL_{component}_{env_segment(name)}_"


def kind_env_prefix(component: str) -> str:
    """Build the kind-wide env prefix, `GREL_{COMPONENT}_`.

    Every instance of the component falls back to these variables when its
    own are unset, so one variable retunes a whole kind. A service with
    twelve named locks sets `GREL_LOCK_LEASE_DURATION` once instead of
    twelve times.
    """
    return f"GREL_{component}_"


def env_prefixes(
    component: str,
    name: str,
    override: str | None = None,
) -> tuple[str, str | None]:
    """Return the instance prefix and the kind prefix it falls back to.

    The kind prefix is `None` when there is nothing to fall back to: either
    the caller supplied an explicit `override`, which means "read exactly
    these variables", or the instance is the default one, which already owns
    the bare prefix.
    """
    if override:
        return override, None
    instance = default_env_prefix(component, name)
    kind = kind_env_prefix(component)
    return instance, (None if instance == kind else kind)


def retired_fields(config_cls: type[BaseModel]) -> Mapping[str, str]:
    """Return the fields `config_cls` no longer reads, each with its fix.

    A config lists them in a `_RETIRED_FIELDS` class variable. Each fix
    may name the variable prefix as `{prefix}`, such as
    `{"ignore_exceptions": "is no longer read, set {prefix}WHEN ..."}`.
    """
    return getattr(config_cls, "_RETIRED_FIELDS", {})


def _retired_message(prefix: str, field: str, fix: str) -> str:
    """Name the retired variable and its fix, never its value."""
    return f"- {prefix}{field.upper()}: {fix.format(prefix=prefix)}"


def refuse_retired_env(
    config_cls: type[BaseModel], prefixes: tuple[str | None, ...]
) -> None:
    """Raise when a variable names a field `config_cls` no longer reads.

    Raises:
        SettingsValidationError: Naming the first such variable and its fix.
    """
    retired = retired_fields(config_cls)
    if not retired:
        return
    present = {key.upper() for key in os.environ}
    for prefix in prefixes:
        if not prefix:
            continue
        for field, fix in retired.items():
            if f"{prefix}{field}".upper() in present:
                raise SettingsValidationError(
                    _retired_message(prefix.upper(), field, fix)
                )


_SERVICE_LINK = re.compile(r"([a-z]+)://(\[[0-9a-fA-F:.]+\]|[^\s:/]+):(\d+)")
"""The shape of `{SERVICE}_PORT`, such as `tcp://10.0.0.5:6379`.

The groups are the protocol, the host (an IPv6 address in brackets) and
the port.
"""


def _field_variables(
    field: str,
    env_prefix: str,
    kind_env_prefix: str | None,
    shared_env: Mapping[str, str] | None,
) -> list[str]:
    """Return the variables a field reads, most specific first.

    The instance variable, then the kind-wide one every instance shares,
    then the app-wide one. The first that is set is the one read.
    """
    names = [f"{env_prefix}{field.upper()}"]
    if kind_env_prefix:
        names.append(f"{kind_env_prefix}{field.upper()}")
    if shared_env and field in shared_env:
        names.append(shared_env[field])
    return names


def is_service_link(name: str, value: object) -> bool:
    """Return True for a service link Kubernetes set, such as `GREL_OPS_PORT`.

    Kubernetes injects `{SERVICE}_PORT=tcp://<ip>:<port>` into every pod
    for each Service in the namespace, so a Service named `grel-ops` sets
    `GREL_OPS_PORT`. It always sets `{SERVICE}_PORT_<port>_<PROTO>` to the
    same value beside it. A name ending in `_PORT` is a service link only
    when its value has that shape and that companion holds the same value.
    """
    # `type`, not `isinstance`: a value can be a proxy that raises when
    # asked for its `__class__`.
    if not name.upper().endswith("_PORT") or type(value) is not str:
        return False
    match = _SERVICE_LINK.fullmatch(value)
    if match is None:
        return False
    proto, _, port = match.groups()
    return os.environ.get(f"{name.upper()}_{port}_{proto.upper()}") == value


def refuse_link_shaped_port(
    error: ValidationError, variables: Mapping[str, Sequence[str]]
) -> None:
    """Raise a clear error for a port shaped like a service link.

    Called after validation failed. A service link Kubernetes set never
    reaches validation, since `settings_sources` drops it. A value with the
    same shape but without the companion Kubernetes sets beside it is
    reported here, naming the variable and never the value. Returns
    without raising when no error matches, so the caller raises the usual
    one.

    `variables` maps the location pydantic reports a field under to the
    variables that field reads.

    Raises:
        SettingsValidationError: Naming the variable and the fix.
    """
    for data in error.errors(include_url=False):
        value = data.get("input")
        if type(value) is not str or not _SERVICE_LINK.fullmatch(value):
            continue
        location = next(iter(data["loc"]), None)
        for name in variables.get(str(location), ()):
            upper = name.upper()
            if upper.endswith("_PORT") and os.environ.get(upper) == value:
                msg = (
                    f"- {upper}: looks like a Kubernetes service link, but "
                    f"Kubernetes did not set it. Set a plain port number, or "
                    f"`enableServiceLinks: false` on the pod if it came from "
                    f"a Service."
                )
                raise SettingsValidationError(msg)


_reported_service_links: set[str] = set()
"""Service link variables already logged as ignored, process-wide."""


def _report_service_link(name: str) -> None:
    """Log once that `name` holds a service link and is ignored.

    The record names the variable and the Service, never the value, and
    carries the variable in a `variable` field. It waits until logging is
    configured.
    """
    if name in _reported_service_links:
        return
    _reported_service_links.add(name)
    service = name.removesuffix("_PORT").lower().replace("_", "-")
    message = (
        f"{name} holds a Kubernetes service link for a Service named "
        f"`{service}`, so it is ignored. Set `enableServiceLinks: false` on "
        f"the pod to drop these variables."
    )
    defer_report(lambda: logger.info(message, extra={"variable": name}))


@lru_cache(maxsize=256)
def _read_variables(
    settings_cls: type[BaseSettings], env_prefix: str
) -> Mapping[str, str]:
    """Return each variable a settings class reads, upper case, with its lower case.

    Cached per class, as `_build_settings_cls` caches the class itself.
    """
    read: dict[str, str] = {}
    for field, info in settings_cls.model_fields.items():
        alias = info.validation_alias
        names = (
            [str(choice) for choice in alias.choices]
            if isinstance(alias, AliasChoices)
            else [f"{env_prefix}{field}"]
        )
        for name in names:
            read[name.upper()] = name.lower()
    return read


def settings_sources(
    cls: type[BaseSettings],  # noqa: ARG001
    settings_cls: type[BaseSettings],
    init_settings: PydanticBaseSettingsSource,
    env_settings: PydanticBaseSettingsSource,
    dotenv_settings: PydanticBaseSettingsSource,
    file_secret_settings: PydanticBaseSettingsSource,
) -> tuple[PydanticBaseSettingsSource, ...]:
    """Return the default sources, with service links dropped from the env.

    The body of `settings_customise_sources` on every grelmicro settings
    class. A variable `is_service_link` matches is treated as unset, so its
    field falls back to the next variable, then to its default. A dropped
    variable the class would have read is logged once.
    """
    env = cast("EnvSettingsSource", env_settings)
    read = _read_variables(settings_cls, env.env_prefix)
    kept: dict[str, str | None] = {}
    for key, value in env.env_vars.items():
        if is_service_link(key, value):
            if key.upper() in read:
                _report_service_link(key.upper())
            continue
        kept[key] = value
    env.env_vars = kept
    seen = _env_seen.get()
    if seen is not None:
        # The names this class reads that the environment holds, after
        # service links are dropped: exactly what pydantic-settings will
        # match, in any case. A handful of lookups, never a sweep.
        seen.update(
            [
                name
                for name, lower in read.items()
                if lower in kept or name in kept
            ]
        )
    return init_settings, env_settings, dotenv_settings, file_secret_settings


_ENV_LOAD_VAR = "GREL_ENV_LOAD"
_ENV_LOAD_TRUTHY = frozenset({"1", "true", "yes", "on"})


def env_load_default() -> bool:
    """Return False when env-driven configuration is turned off process-wide.

    Reads ``GREL_ENV_LOAD``. Unset or blank reads the ``GREL_*`` variables,
    and so do ``1``, ``true``, ``yes`` and ``on`` (case-insensitive). Any
    other value, such as ``0``, turns the reads off.
    """
    value = os.environ.get(_ENV_LOAD_VAR, "").strip().lower()
    return not value or value in _ENV_LOAD_TRUTHY


def _union_arms(union: object) -> tuple[type[BaseModel], ...]:
    """Return the config classes a discriminated union is made of.

    Unwraps `Annotated[A | B, Discriminator("kind")]` down to `(A, B)`.
    A non-union returns empty, so a caller can pass one unconditionally.
    """
    from typing import get_args  # noqa: PLC0415

    inner = union
    if get_origin(inner) is Annotated:
        inner = get_args(inner)[0]
    arms = get_args(inner)
    return tuple(
        arm
        for arm in arms
        if isinstance(arm, type) and issubclass(arm, BaseModel)
    )


def _sibling_fields(
    union: object | None, config_cls: type[BaseModel]
) -> frozenset[str]:
    """Return field names other arms declare and `config_cls` does not.

    These are the names an operator reaches for when they believe a
    different algorithm is running. They belong to the pattern, so a
    variable naming one is ours to report, unlike an arbitrary name under
    the same prefix.
    """
    if union is None:
        return frozenset()
    mine = set(config_cls.model_fields)
    others: set[str] = set()
    for arm in _union_arms(union):
        if arm is not config_cls:
            others |= set(arm.model_fields)
    return frozenset(others - mine)


def _running_kind(config_cls: type[BaseModel]) -> str:
    """Return the algorithm name a config class carries in its `kind` field."""
    field = config_cls.model_fields.get("kind")
    default = getattr(field, "default", None)
    if default is None or type(default).__name__ == "PydanticUndefinedType":
        return config_cls.__name__
    return str(default)


def _reject_cross_arm_env(
    config_cls: type[BaseModel],
    sibling: frozenset[str],
    env_prefix: str,
    kind_env_prefix: str | None,
) -> None:
    """Refuse to start when one instance is handed another algorithm's variable.

    Only the instance address is checked. The bare kind prefix is a
    broadcast: a fleet running both algorithms legitimately tunes its
    token buckets with `GREL_RATELIMITER_CAPACITY` while sliding-window
    limiters ignore it, so warning there would fire on every start.

    An instance address names one object whose algorithm is known, so the
    variable is an unambiguous mistake. Running on would let a deployment
    believe a limit is enforced when it is not, which is the silent drift
    this contract exists to prevent.

    A variable matches in any case, as the environment is read.

    Raises:
        SettingsValidationError: If a variable at the instance address
            names a field belonging to another algorithm.
    """
    if kind_env_prefix is None:
        return
    wanted = {f"{env_prefix}{field}".upper() for field in sibling}
    found = sorted(key for key in os.environ if key.upper() in wanted)
    if not found:
        return
    kind = _running_kind(config_cls)
    names = ", ".join(found)
    msg = (
        f"{names} names a field of a different algorithm, but this "
        f"instance runs {kind!r}. The environment tunes an algorithm's "
        f"fields and never selects the algorithm. Remove the variable or "
        f"build the instance with the algorithm it belongs to."
    )
    raise SettingsValidationError(msg)


UnappliedReason = Literal[
    "env-load-off", "keyword", "outranked", "external", "reconfigure"
]
"""Why a value that was set is not the one in effect.

`env-load-off` when `GREL_ENV_LOAD=0` turns the environment off, `keyword`
when code passed the field, `outranked` when a more specific variable is set
too, `external` when an `ExternalConfig` key replaced the value, and
`reconfigure` when a call to `reconfigure()` from code replaced it.
"""

ConfigSource = Literal[
    "keyword", "env", "external", "from_config", "reconfigure", "default"
]
"""Which source supplied a configuration value.

`keyword` for a keyword argument or a factory method, `env` for an
environment variable, `external` for a key in an `ExternalConfig` source,
`from_config` for a field set on a config passed to `from_config`,
`reconfigure` for a value a call to `reconfigure()` from code set, and
`default` for the field default.
"""


@dataclass(frozen=True, slots=True)
class Unapplied:
    """A value that was set for a field and is not the one in effect."""

    variable: Annotated[
        str | None,
        Doc(
            "The variable that was set, such as `GREL_LOCK_LEASE_DURATION`. "
            "`None` when the value that lost was set in code."
        ),
    ]
    reason: Annotated[UnappliedReason, Doc("Why it is not in effect.")]
    source: Annotated[
        ConfigSource,
        Doc(
            "Where the value that lost came from, such as `env`, "
            "`keyword` or `reconfigure`."
        ),
    ]


@dataclass(frozen=True, slots=True)
class FieldSource:
    """Where one field's value came from, as recorded when it was set."""

    source: ConfigSource
    variable: str | None = None
    location: str | None = None
    secret: bool = False
    key_removed: bool = False
    unapplied: tuple[Unapplied, ...] = ()
    origin: int | None = dataclass_field(default=None, compare=False)
    """Identity of the external source that set the value, if one did."""
    leaves: Mapping[str, FieldSource] | None = dataclass_field(
        default=None, hash=False
    )
    """The source of each field of a nested model, where it differs.

    Filled by a `reconfigure` that changed some fields of a nested model
    and kept the others. A field it does not list answers by `leaf_source`.
    """


@dataclass(frozen=True, slots=True)
class ConfigSources:
    """Where each field of one config object came from.

    `whole` answers for every field `fields` does not list, which is
    `default` for every config grelmicro records. The prefixes are the
    addresses the config was resolved under, which give a report its kind
    and name.
    """

    whole: ConfigSource
    fields: Mapping[str, FieldSource] = dataclass_field(default_factory=dict)
    env_prefix: str | None = None
    kind_env_prefix: str | None = None

    def of(self, field: str) -> FieldSource:
        """Return the source of `field`."""
        found = self.fields.get(field)
        return found if found is not None else _WHOLE[self.whole]


_WHOLE: Final[Mapping[ConfigSource, FieldSource]] = {
    source: FieldSource(source)
    for source in (
        "keyword",
        "env",
        "external",
        "from_config",
        "reconfigure",
        "default",
    )
}
"""One shared record per source, so a plain field costs no allocation."""

_KEYWORD: Final = _WHOLE["keyword"]

_config_sources: dict[
    int, tuple[ref[Any], ConfigSources | Callable[[], ConfigSources]]
] = {}
"""How each live config object was resolved, keyed by its identity.

Held beside the config rather than on it: a config is frozen, and a private
attribute would take part in its equality, which `reconfigure` relies on.
Each entry holds its config weakly and goes when the config does, so a
pattern built per request keeps nothing.
"""

_claims: dict[int, ref[Any]] = {}
"""The object each resolved config belongs to, keyed by the config's identity.

A config can be handed to a second object, through `from_config`. The
resolution record tells the story of the object that resolved it, so only
that object reads it.
"""

_instance_sources: dict[int, tuple[ref[Any], ref[Any], ConfigSources]] = {}
"""Where each object's current values came from, once they changed after construction.

Keyed by the object, weakly, so two objects sharing one config object keep
their own story. The second reference is the config the record describes:
a record for a config the object no longer runs on is stale and ignored.
"""

_env_seen: ContextVar[set[str] | None] = ContextVar("_env_seen", default=None)
"""The variable names the settings source found, while a config resolves."""


class _SourceRef(ref[Any]):
    """A weak reference that knows its key, and the table it is a key of."""

    __slots__ = ("key", "table")
    key: int
    table: dict[int, Any]


def _forget(dead: ref[Any]) -> None:
    """Drop the entry of an object or a config that was collected."""
    held = cast("_SourceRef", dead)
    entry = held.table.get(held.key)
    if entry is not None and entry[0] is dead:
        del held.table[held.key]
        if held.table is _config_sources:
            _claims.pop(held.key, None)


def _hold(item: object, table: dict[int, Any]) -> _SourceRef:
    """Return a weak reference to `item` that removes its entry from `table`."""
    held = _SourceRef(item, _forget)
    held.key = id(item)
    held.table = table
    return held


def _record(
    config: BaseModel, sources: ConfigSources | Callable[[], ConfigSources]
) -> None:
    """Remember how `config` was resolved, for as long as it lives.

    `sources` may be a call that returns them. It runs once, the first
    time `config_sources` is asked, so a config nothing reports on never
    pays for its record.
    """
    held = _hold(config, _config_sources)
    _config_sources[held.key] = (held, sources)
    _claims.pop(held.key, None)


def record_config(
    config: BaseModel, sources: ConfigSources | Callable[[], ConfigSources]
) -> None:
    """Record how a pattern that resolves its own config resolved it.

    The door `Fallback` and `Shield` take: they build their config outside
    `resolve_config`, from the same `sources_from_env` and
    `sources_gate_off` answers. `sources` may be a call that returns them,
    run when the record is first read.
    """
    _record(config, sources)


def copy_with_keywords[C: BaseModel](
    config: C, update: Mapping[str, object]
) -> C:
    """Return a copy of `config` with `update` set, as keyword arguments would.

    The copy keeps the record of how `config` was resolved. Each field in
    `update` reports `keyword`, and lists every variable it beat as not
    applied.
    """
    copied = config.model_copy(update=dict(update))
    resolved = config_sources(config)
    if resolved is None:
        return copied
    fields = dict(resolved.fields)
    for field in update:
        prior = resolved.of(field)
        beaten = [prior.variable] if prior.source == "env" else []
        beaten += [lost.variable for lost in prior.unapplied]
        fields[field] = FieldSource(
            "keyword",
            unapplied=tuple(
                Unapplied(variable, "keyword", "env")
                for variable in beaten
                if variable is not None
            ),
        )
    _record(copied, replace(resolved, fields=fields))
    return copied


def record_keywords(config: BaseModel, passed: Collection[str]) -> None:
    """Record a config a component built from its own keyword arguments.

    A field in `passed` reports `keyword`, and every other one `default`.
    """
    _record(config, ConfigSources("default", dict.fromkeys(passed, _KEYWORD)))


def new_from_config[T](cls: type[T], config: BaseModel) -> T:
    """Return a bare `cls`, recorded as built from `config` passed whole.

    The one door every `from_config` takes. The new object reports what
    the caller set on `config` as `from_config` and the rest as
    `default`, whichever object resolved `config` first, and never claims
    it from that object.
    """
    item = cls.__new__(cls)
    try:
        held = _hold(item, _instance_sources)
    except TypeError:
        return item
    _instance_sources[held.key] = (held, ref(config), passed_whole(config))
    return item


def _forget_passed_whole(item: object, config: BaseModel) -> None:
    """Drop the `from_config` record of `item`, which resolved `config` itself.

    A factory that resolves a config and builds through `from_config`
    registers the object afterwards, which makes it the resolver.
    """
    entry = _instance_sources.get(id(item))
    if entry is not None and entry[0]() is item and entry[1]() is config:
        del _instance_sources[id(item)]


def claim(item: object, config: BaseModel) -> None:
    """Mark `item` as the object `config` was resolved for.

    Called when an object takes its config. A config another object already
    claimed stays that object's, even once it is freed, so the second one
    reads it as passed whole.
    """
    entry = _config_sources.get(id(config))
    if entry is None or entry[0]() is not config or id(config) in _claims:
        return
    try:
        _claims[id(config)] = ref(item)
    except TypeError:
        return


def _record_for(
    item: object, config: BaseModel, sources: ConfigSources
) -> None:
    """Remember where `item`'s values came from, while it runs on `config`."""
    try:
        held = _hold(item, _instance_sources)
    except TypeError:
        # An object that takes no weak reference keeps the record on its
        # config instead, which it does not share in practice.
        _record(config, sources)
        return
    _instance_sources[held.key] = (held, ref(config), sources)


def sources_for(item: object, config: BaseModel) -> ConfigSources | None:
    """Return where `item`'s values came from, while it runs on `config`.

    A change after construction, from a reload or a `reconfigure`, is kept
    for the object itself. Otherwise the record of how `config` was resolved
    answers, when `item` is the object it was resolved for. A config that
    another object resolved and `item` was handed reports as passed whole.
    """
    entry = _instance_sources.get(id(item))
    if entry is not None and entry[0]() is item and entry[1]() is config:
        return entry[2]
    resolved = config_sources(config)
    if resolved is None:
        return None
    owner = _claims.get(id(config))
    if owner is None or owner() is item:
        return resolved
    return passed_whole(config, resolved.env_prefix, resolved.kind_env_prefix)


_secret_marks: dict[int, tuple[ref[Any], frozenset[str]]] = {}
"""The fields of each live config object a secret source set.

Kept per config object, so the mark follows the object wherever it goes,
whatever the object that first held it does later. Keyed by identity and
held weakly like the other tables: two equal configs are two objects, and
a config that cannot be hashed is still marked.
"""


def secret_fields(config: BaseModel) -> frozenset[str]:
    """Return the fields of `config` whose value came from a secret source."""
    entry = _secret_marks.get(id(config))
    if entry is None or entry[0]() is not config:
        return frozenset()
    return entry[1]


def _mark_secret(
    config: BaseModel, fields: Collection[str], depth: int = 0
) -> None:
    """Add `fields` to the fields of `config` a secret source set.

    A grelmicro config a marked field holds, alone or in a list, a tuple,
    a set or as a dict value, is marked whole too, so it stays masked once
    it is passed somewhere else.
    """
    marked = secret_fields(config).union(fields)
    if not marked:
        return
    held = _hold(config, _secret_marks)
    _secret_marks[held.key] = (held, marked)
    if depth >= MAX_DEPTH:
        return
    for field in fields:
        for nested in _nested_configs(read_field(config, field)):
            if not type(nested).model_fields.keys() <= secret_fields(nested):
                _mark_secret(nested, type(nested).model_fields, depth + 1)


def _nested_configs(value: object, depth: int = 0) -> list[BaseModel]:
    """Return the grelmicro configs `value` is or holds.

    Looks through dict values, lists, tuples and sets, at most `MAX_DEPTH`
    deep. Never raises.
    """
    if depth >= MAX_DEPTH:
        return []
    if _same_config_type(value, value):
        return [cast("BaseModel", value)]
    return [
        found
        for member in _members(value)
        for found in _nested_configs(member, depth + 1)
    ]


def _members(value: object) -> list[object]:
    """Return what a dict, a list, a tuple or a set holds, nothing otherwise."""
    kind = type(value)
    if kind is dict:
        return list(cast("dict[Any, Any]", value).values())
    if kind is list or kind is tuple or kind is set or kind is frozenset:
        return list(cast("abc.Iterable[object]", value))
    return []


@lru_cache(maxsize=256)
def _plain_sources(
    whole: ConfigSource, env_prefix: str, kind_env_prefix: str | None
) -> ConfigSources:
    """Return the shared record of a config no field of which says more.

    Most configs are all defaults, so one frozen record per address serves
    every one of them and recording costs no allocation.
    """
    return ConfigSources(
        whole, env_prefix=env_prefix, kind_env_prefix=kind_env_prefix
    )


def passed_whole(
    config: BaseModel,
    env_prefix: str | None = None,
    kind_env_prefix: str | None = None,
) -> ConfigSources:
    """Return the sources of a config the caller built and passed whole.

    A field the caller set reports `from_config`. One left out holds the
    class default, and reports `default`.
    """
    try:
        given = tuple(config.model_fields_set)
    except Exception:  # noqa: BLE001
        given = ()
    return ConfigSources(
        "default",
        dict.fromkeys(given, _WHOLE["from_config"]),
        env_prefix,
        kind_env_prefix,
    )


def _replaced(
    prior: FieldSource, reason: UnappliedReason
) -> tuple[Unapplied, ...]:
    """Return what a field lists as not applied once `reason` replaced it.

    Everything it already listed lost to the new value too, so each takes
    the new reason, except a variable the gate left unread. The value that
    was in effect is listed last, unless it was the default. Each entry is
    listed once, at its last place, so repeated changes keep it bounded.
    """
    lost = [
        item
        if item.reason == "env-load-off"
        else Unapplied(item.variable, reason, item.source)
        for item in prior.unapplied
    ]
    if prior.source != "default":
        lost.append(Unapplied(prior.variable, reason, prior.source))
    return tuple(reversed(dict.fromkeys(reversed(lost))))


def _same(
    left: object,
    right: object,
    depth: int = 0,
    path: frozenset[int] = frozenset(),
) -> bool:
    """Return whether two field values are the same, never raising.

    A model, a list, a tuple or a dict is compared part by part, at most
    `MAX_DEPTH` deep, and one that holds itself counts as changed, so a
    value that refers to itself never recurses without end. A value such
    as a numpy array answers `==` with something that is no bool, so a
    value that cannot say counts as changed.
    """
    if left is right:
        return True
    try:
        if type(left) is type(right) and has_type(
            left, BaseModel, list, tuple, dict
        ):
            if depth >= MAX_DEPTH or id(left) in path:
                return False
            return _same_parts(left, right, depth + 1, path | {id(left)})
        return bool(left == right)
    except Exception:  # noqa: BLE001
        return False


def _unchanged(new: BaseModel, current: BaseModel) -> bool:
    """Return whether a `reconfigure` to `new` changes nothing.

    The model's own `==` decides first, so a private attribute or a custom
    `__eq__` counts. Then each field must be the same by `_same`. A
    comparison that raises counts as a change.
    """
    try:
        equal = bool(new == current)
    except Exception:  # noqa: BLE001
        return False
    return equal and _same(new, current)


def _same_parts(
    left: object, right: object, depth: int, path: frozenset[int]
) -> bool:
    """Return whether two models, lists, tuples or dicts hold the same parts."""
    if has_type(left, BaseModel):
        left, right = cast("BaseModel", left), cast("BaseModel", right)
        return all(
            _same(getattr(left, name), getattr(right, name), depth, path)
            for name in type(left).model_fields
        ) and _same(
            left.__pydantic_extra__, right.__pydantic_extra__, depth, path
        )
    if has_type(left, dict):
        left, right = (
            cast("dict[Any, Any]", left),
            cast("dict[Any, Any]", right),
        )
        return left.keys() == right.keys() and all(
            _same(item, right[key], depth, path) for key, item in left.items()
        )
    left, right = cast("list[Any]", left), cast("list[Any]", right)
    return len(left) == len(right) and all(
        _same(a, b, depth, path) for a, b in zip(left, right, strict=True)
    )


def record_reconfigure(
    item: object,
    previous: BaseModel,
    config: BaseModel,
    env_prefix: str | None,
) -> None:
    """Record that code moved `item` from `previous` to `config` with `reconfigure`.

    A field whose value changed reports `reconfigure` and lists what it
    replaced, whoever built the config object passed. One whose value is the
    same keeps the source it had, since that source still supplies it, and
    the secret mark it had too.
    """
    before = sources_for(item, previous) or passed_whole(previous, env_prefix)
    _record_for(item, config, _changed_by(before, previous, config))
    _carry_marks(previous, config)


def _carry_marks(
    previous: BaseModel,
    config: BaseModel,
    depth: int = 0,
    skip: Collection[str] = (),
) -> None:
    """Carry the secret marks of `previous` to `config`, field by field.

    A marked field whose value did not change stays marked. A nested
    grelmicro config that is a new object, equal or changed in part, keeps
    the marks of its own unchanged fields, at any depth up to `MAX_DEPTH`.
    A field in `skip` carries nothing.
    """
    marked = secret_fields(previous)
    kept: set[str] = set()
    for field in field_names(config):
        if field in skip:
            continue
        old, new = read_field(previous, field), read_field(config, field)
        if field in marked and _same(new, old):
            kept.add(field)
        for before, after in _config_pairs(old, new, depth):
            _carry_marks(before, after, depth + 1)
    _mark_secret(config, kept)


def _config_pairs(
    old: object, new: object, depth: int
) -> list[tuple[BaseModel, BaseModel]]:
    """Return each grelmicro config of `new` beside the one it replaced in `old`.

    Looks through dict values, lists, tuples and sets, at most `MAX_DEPTH`
    deep. A list or a tuple pairs by position, a dict by key and a set
    with an equal member. Never raises.
    """
    if new is old or depth >= MAX_DEPTH:
        return []
    if _same_config_type(old, new):
        return [(cast("BaseModel", old), cast("BaseModel", new))]
    kind = type(new)
    if type(old) is not kind:
        return []
    if kind is dict:
        pairs = _matched_keys(
            cast("dict[Any, Any]", old), cast("dict[Any, Any]", new)
        )
    elif kind is list or kind is tuple or kind is set or kind is frozenset:
        pairs = _matched(
            _members(old),
            _members(new),
            by_position=kind is list or kind is tuple,
        )
    else:
        return []
    return [
        found
        for before, after in pairs
        for found in _config_pairs(before, after, depth + 1)
    ]


def _matched_keys(
    old: dict[Any, Any], new: dict[Any, Any]
) -> list[tuple[object, object]]:
    """Pair each value of `new` with the value `old` holds under its key.

    A key that refuses comparison pairs nothing.
    """
    try:
        return [(old[key], item) for key, item in new.items() if key in old]
    except Exception:  # noqa: BLE001
        return []


def _matched(
    old: list[object], new: list[object], *, by_position: bool
) -> list[tuple[object, object]]:
    """Pair each member of `new` with the member of `old` it replaced.

    The very object first, then an equal one. What is left pairs by
    position in a list or a tuple, and stays unpaired in a set.
    """
    left = list(old)
    pairs: list[tuple[object, object]] = []
    unmatched: list[object] = []
    for item in new:
        index = next((i for i, a in enumerate(left) if a is item), None)
        if index is None:
            unmatched.append(item)
        else:
            pairs.append((left.pop(index), item))
    rest: list[object] = []
    for item in unmatched:
        index = next((i for i, a in enumerate(left) if _same(a, item)), None)
        if index is None:
            rest.append(item)
        else:
            pairs.append((left.pop(index), item))
    if by_position:
        pairs.extend(zip(left, rest, strict=False))
    return pairs


def _same_config_type(old: object, new: object) -> bool:
    """Return whether both are grelmicro configs of one type, never raising."""
    return (
        type(old) is type(new)
        and has_type(new, BaseModel)
        and is_own_config(new)
    )


def leaf_source(
    parent: FieldSource, model: BaseModel, field: str
) -> FieldSource:
    """Return the source of `field` of `model`, a nested model `parent` set.

    A field a `reconfigure` recorded answers as recorded. Otherwise a field
    the nested model was given takes `parent`'s source, and one it left out
    holds its class default and reports `default`. A `kind` counts as given
    with its model: choosing the model chose it.
    """
    found = parent.leaves.get(field) if parent.leaves else None
    if found is not None:
        return found
    if parent.source == "default" or (
        field != "kind" and field not in model.model_fields_set
    ):
        return _WHOLE["default"]
    return replace(parent, leaves=None) if parent.leaves else parent


def _changed(
    prior: FieldSource,
    old: object,
    new: object,
    depth: int = 0,
    path: frozenset[int] = frozenset(),
) -> FieldSource:
    """Return the source of a field after `reconfigure` moved it from `old`.

    A nested grelmicro model of the same type is compared field by field,
    so only the fields whose value changed report `reconfigure`. Past
    `MAX_DEPTH`, or in a model that holds itself, the whole field does.
    """
    if not (
        _same_config_type(old, new)
        and depth < MAX_DEPTH
        and id(new) not in path
    ):
        return FieldSource(
            "reconfigure", unapplied=_replaced(prior, "reconfigure")
        )
    old, new = cast("BaseModel", old), cast("BaseModel", new)
    path |= {id(new)}
    leaves: dict[str, FieldSource] = {}
    for field in field_names(new):
        before = leaf_source(prior, old, field)
        left, right = read_field(old, field), read_field(new, field)
        leaves[field] = (
            before
            if _same(left, right)
            else _changed(before, left, right, depth + 1, path)
        )
    return replace(prior, leaves=leaves, secret=False)


def _changed_by(
    before: ConfigSources, previous: BaseModel, config: BaseModel
) -> ConfigSources:
    """Return `before` with every field `config` changed marked `reconfigure`."""
    fields = dict(before.fields)
    for field in field_names(config):
        old, new = read_field(previous, field), read_field(config, field)
        if _same(new, old):
            continue
        try:
            fields[field] = _changed(before.of(field), old, new)
        except Exception:  # noqa: BLE001
            fields[field] = FieldSource(
                "reconfigure",
                unapplied=_replaced(before.of(field), "reconfigure"),
            )
    return ConfigSources(
        before.whole, fields, before.env_prefix, before.kind_env_prefix
    )


def provider_source(
    *, passed: bool, env_load: bool, variables: Sequence[str]
) -> FieldSource:
    """Return where one provider setting came from.

    A provider composes its connection from a keyword argument or from the
    first of `variables` that is set, read in any case as its settings
    class reads them. Each other one that is set is listed as not applied,
    as a component lists it. It is asked once, at construction, beside
    that read.
    """
    present: list[str] = []
    if env_load:
        in_any_case = environ_in_any_case()
        present = [
            in_any_case[variable.upper()][0]
            for variable in variables
            if variable.upper() in in_any_case
        ]
    if passed:
        if not present:
            return _KEYWORD
        return FieldSource(
            "keyword",
            unapplied=tuple(
                Unapplied(name, "keyword", "env") for name in present
            ),
        )
    if present:
        return FieldSource(
            "env",
            variable=present[0],
            unapplied=tuple(
                Unapplied(name, "outranked", "env") for name in present[1:]
            ),
        )
    return _WHOLE["default"]


def provider_from_config(
    config: BaseModel, fields: Mapping[str, Sequence[str]]
) -> dict[str, FieldSource]:
    """Return the sources of a provider built from a config passed whole.

    `fields` maps each reported setting to the config fields that make it,
    such as `url` to `url` and `host`. A setting the config set reports
    `from_config`, one it left out `default`.
    """
    given = config.model_fields_set
    return {
        name: _WHOLE["from_config"]
        if given.intersection(parts)
        else _WHOLE["default"]
        for name, parts in fields.items()
    }


type EnvFallbacks = Mapping[str, tuple[object, FieldSource]]
"""The value each field takes from outside its config, and the source of it."""


def env_fallback(
    config: BaseModel,
    field: str,
    variables: Sequence[str],
    *,
    empty: Collection[str] = (),
) -> EnvFallbacks:
    """Return the value a field left `None` or empty takes from the environment.

    For a field a library falls back on its own, such as the OTLP exporter
    endpoint. The first of `variables` that is set and not empty supplies
    the value, read by its exact name, as that library reads it. A variable
    named in `empty` supplies it when set to an empty value too. Each other
    one that is set and not skipped is listed as not applied. The value is
    validated as the field's own type, so a report masks it by the same
    rule, and reads `***` when that type refuses it. Empty when the config
    sets the field or no variable supplies a value.
    """
    current = read_field(config, field)
    if isinstance(current, Secret):
        current = current.get_secret_value()
    if current is not None and current != "":
        return {}
    present = [
        name
        for name in variables
        if os.environ.get(name) or (name in empty and name in os.environ)
    ]
    if not present:
        return {}
    raw = os.environ[present[0]]
    source = FieldSource(
        "env",
        variable=present[0],
        unapplied=tuple(
            Unapplied(name, "outranked", "env") for name in present[1:]
        ),
    )
    annotation = cast(
        "type[object]", type(config).model_fields[field].annotation
    )
    try:
        value = TypeAdapter(annotation).validate_python(raw)
    except ValidationError:
        return {field: (raw, replace(source, secret=True))}
    return {field: (value, source)}


_OTLP_ENDPOINT: Final = "OTEL_EXPORTER_OTLP_ENDPOINT"
"""The endpoint variable every OTLP signal shares."""

_OTLP_HTTP_EXPORTER: Final = "opentelemetry-exporter-otlp-proto-http"
"""The distribution of the OTLP HTTP exporter."""

_OTLP_HTTP_SKIPS_EMPTY: Final = (1, 45)
"""The first OTLP HTTP exporter release that skips an empty endpoint variable."""

_RELEASE: Final = re.compile(r"(\d+)\.(\d+)")
"""The major and minor numbers a version starts with."""


def otlp_endpoint_fallback(
    config: BaseModel, exporter: str, signal_variable: str
) -> EnvFallbacks:
    """Return the endpoint an OTLP exporter takes from the environment.

    The value the exporter named `exporter` uses when the config leaves
    `endpoint` unset or empty: `signal_variable` first, then
    `OTEL_EXPORTER_OTLP_ENDPOINT`. A variable set to an empty value is
    reported as the exporter reads it:

    - The HTTP exporter before 1.45 uses an empty value of either variable.
    - The HTTP exporter from 1.45 on skips an empty value of either one.
    - The gRPC exporter skips an empty signal variable and uses an empty
      shared one.

    Empty for an exporter that is not OTLP.
    """
    if not exporter.startswith("otlp"):
        return {}
    variables = (signal_variable, _OTLP_ENDPOINT)
    empty: tuple[str, ...] = ()
    if exporter == "otlp-grpc":
        empty = (_OTLP_ENDPOINT,)
    elif (
        any(os.environ.get(name) == "" for name in variables)
        and _otlp_http_uses_empty()
    ):
        empty = variables
    return env_fallback(config, "endpoint", variables, empty=empty)


def _otlp_http_uses_empty() -> bool:
    """Return whether the installed OTLP HTTP exporter uses an empty endpoint variable.

    False when the exporter is not installed or its version cannot be read.
    """
    try:
        installed = installed_version(_OTLP_HTTP_EXPORTER)
    except PackageNotFoundError:
        return False
    release = _RELEASE.match(installed)
    return (
        release is not None
        and (
            int(release[1]),
            int(release[2]),
        )
        < _OTLP_HTTP_SKIPS_EMPTY
    )


def config_sources(config: BaseModel) -> ConfigSources | None:
    """Return where `config`'s values came from, or `None` if not recorded.

    A config grelmicro did not resolve has no record, such as one passed to
    `reconfigure` by hand.
    """
    entry = _config_sources.get(id(config))
    if entry is None or entry[0]() is not config:
        return None
    sources = entry[1]
    if type(sources) is not ConfigSources:
        sources = cast("Callable[[], ConfigSources]", sources)()
        _config_sources[id(config)] = (entry[0], sources)
    return sources


@lru_cache(maxsize=256)
def _declared_names(
    config_cls: type[BaseModel],
    env_prefix: str,
    kind_env_prefix: str | None,
    shared_env: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Return each value field with the variables it reads, upper case.

    Most specific first, as `_field_variables` orders them. `kind` is left
    out, because the environment never chooses an algorithm. Cached per
    address, as `_build_settings_cls` is.
    """
    shared = dict(shared_env)
    return tuple(
        (
            field,
            tuple(
                name.upper()
                for name in _field_variables(
                    field, env_prefix, kind_env_prefix, shared
                )
            ),
        )
        for field in config_cls.model_fields
        if field != "kind"
    )


@contextmanager
def capture_env() -> Generator[set[str]]:
    """Collect the variables a grelmicro settings class reads while open.

    The set fills with each declared name the environment holds, as the
    settings source sees it: in any case, service links dropped.
    """
    seen: set[str] = set()
    token = _env_seen.set(seen)
    try:
        yield seen
    finally:
        _env_seen.reset(token)


def present_variables(
    config_cls: type[BaseModel],
    env_prefix: str,
    kind_env_prefix: str | None,
    fields: Collection[str],
) -> set[str]:
    """Return the declared variables of `fields` that are set, by exact name.

    For a pattern that reads the environment itself, as `Shield` does, with
    `os.environ` and exact names. Still a lookup of declared names only,
    never a sweep.
    """
    return {
        name
        for field, names in _declared_names(
            config_cls, env_prefix, kind_env_prefix, ()
        )
        if field in fields
        for name in names
        if name in os.environ
    }


def sources_from_env(
    config_cls: type[BaseModel],
    provided: Collection[str],
    seen: Mapping[str, str],
    env_prefix: str,
    kind_env_prefix: str | None,
    shared_env: Mapping[str, str] | None = None,
) -> ConfigSources:
    """Return the sources of a config read from the environment.

    `provided` names the fields code passed. `seen` holds the variables that
    were set and read, from `capture_env` or `present_variables`, each
    with its name as the environment spells it, from `spelled`. So this
    repeats the choice the read made: the first variable of a field that is
    set wins, and a keyword argument beats them all. `resolve_config`,
    `Fallback` and `Shield` all answer through it.
    """
    model_fields = config_cls.model_fields
    if not provided and not seen and "kind" not in model_fields:
        return _plain_sources("default", env_prefix, kind_env_prefix)
    fields: dict[str, FieldSource] = dict.fromkeys(provided, _KEYWORD)
    if "kind" in model_fields:
        # The environment never chooses an algorithm (R6).
        fields["kind"] = _KEYWORD
    if seen:
        shared = tuple(sorted(shared_env.items())) if shared_env else ()
        for field, names in _declared_names(
            config_cls, env_prefix, kind_env_prefix, shared
        ):
            present = [seen[name] for name in names if name in seen]
            if not present:
                continue
            if field in provided:
                fields[field] = FieldSource(
                    "keyword",
                    unapplied=tuple(
                        Unapplied(name, "keyword", "env") for name in present
                    ),
                )
            else:
                fields[field] = FieldSource(
                    "env",
                    variable=present[0],
                    unapplied=tuple(
                        Unapplied(name, "outranked", "env")
                        for name in present[1:]
                    ),
                )
    return ConfigSources("default", fields, env_prefix, kind_env_prefix)


def sources_gate_off(
    config_cls: type[BaseModel],
    provided: Collection[str],
    found: Sequence[tuple[str, str]],
    env_prefix: str,
    kind_env_prefix: str | None,
) -> ConfigSources:
    """Return the sources of a config resolved with the environment off.

    `found` pairs each field with a variable of it that is set and was not
    read, as `warn_ignored_env` looked them up. An algorithm `kind` reports
    `keyword`, as it does with the environment on: code chose it.
    """
    has_kind = "kind" in config_cls.model_fields
    if not provided and not found and not has_kind:
        return _plain_sources("default", env_prefix, kind_env_prefix)
    fields: dict[str, FieldSource] = dict.fromkeys(provided, _KEYWORD)
    if has_kind:
        fields["kind"] = _KEYWORD
    lost: dict[str, list[Unapplied]] = {}
    for field, name in found:
        if field == "kind":
            continue
        reason: UnappliedReason = (
            "keyword" if field in provided else "env-load-off"
        )
        lost.setdefault(field, []).append(Unapplied(name, reason, "env"))
    for field, unapplied in lost.items():
        fields[field] = FieldSource(
            "keyword" if field in provided else "default",
            unapplied=tuple(unapplied),
        )
    return ConfigSources("default", fields, env_prefix, kind_env_prefix)


def resolve_config[C: BaseModel](
    config_cls: type[C],
    *,
    explicit: C | None,
    kwargs: Mapping[str, object | None],
    env_prefix: str,
    env_load: bool | None = None,
    shared_env: Mapping[str, str] | None = None,
    kind_env_prefix: str | None = None,
    union: object | None = None,
) -> C:
    """Build a validated ``config_cls`` from an explicit instance or kwargs and env.

    Resolution has two mutually exclusive modes. If ``explicit`` is
    provided, it is returned as-is and any non-``None`` value in
    ``kwargs`` raises ``TypeError``. Otherwise, ``None`` kwarg values
    are treated as unset and never reach the model, caller-supplied
    non-``None`` kwargs win over environment variables, and
    environment variables win over defaults declared on ``config_cls``.

    The env path is on by default. When ``env_load`` is ``None`` (the
    default), the process-wide ``GREL_ENV_LOAD`` flag decides: env reads
    run unless it is set to a falsy value such as ``0``. Pass
    ``env_load=True`` or ``env_load=False`` on the call to override
    the flag for that construction.

    The env path constructs a one-off ``BaseSettings`` subclass that
    inherits ``config_cls`` so its validators, ``frozen``, and
    ``extra`` flags are preserved. Only the ``env_prefix`` is added.

    ``shared_env`` maps a field name to an app-wide variable that fills
    it when the component's own variable is unset, as
    ``{"timezone": "GREL_TIMEZONE"}`` does. The component variable
    always wins, and a keyword argument still wins over both. See
    `docs/architecture/config.md` for what qualifies as app-wide.

    ``kind_env_prefix`` names the kind-wide prefix a named instance falls
    back to, so ``GREL_LOCK_LEASE_DURATION`` retunes every ``Lock`` that
    does not set its own ``GREL_LOCK_{NAME}_LEASE_DURATION``. Build it with
    ``env_prefixes``, which returns ``None`` for the default instance and
    for a caller-supplied prefix.

    A value the model rejects raises ``SettingsValidationError``, never
    the raw ``pydantic.ValidationError``, which carries the input.

    See `docs/architecture/config.md` for the full contract,
    including the name-as-namespace convention used to derive
    component-specific prefixes.
    """
    provided = {k: v for k, v in kwargs.items() if v is not None}

    if explicit is not None:
        if provided:
            msg = "pass a pre-built config OR individual kwargs, not both"
            raise TypeError(msg)
        # A config another object resolved keeps the record it has: its
        # values still came from where that record says.
        if config_sources(explicit) is None:
            _record(
                explicit,
                passed_whole(explicit, env_prefix, kind_env_prefix),
            )
        return explicit

    # An explicit `env_load=False` is a deliberate opt-out and is never
    # reported. `GREL_ENV_LOAD=0` is process-wide, so a variable it leaves
    # unread is reported.
    implicit = env_load is None
    if implicit:
        env_load = env_load_default()

    sibling = _sibling_fields(union, config_cls)

    try:
        if not env_load:
            found: Sequence[tuple[str, str]] = ()
            if implicit:
                found = warn_ignored_env(
                    config_cls,
                    env_prefix,
                    provided,
                    shared_env,
                    sibling,
                    kind_env_prefix,
                )
            config = config_cls.model_validate(provided)
            sources: Callable[[], ConfigSources] = partial(
                sources_gate_off,
                config_cls,
                tuple(provided),
                found,
                env_prefix,
                kind_env_prefix,
            )
        else:
            refuse_retired_env(config_cls, (env_prefix, kind_env_prefix))
            _reject_cross_arm_env(
                config_cls, sibling, env_prefix, kind_env_prefix
            )
            seen: set[str] = set()
            token = _env_seen.set(seen)
            try:
                config = _resolve_from_env(
                    config_cls,
                    provided,
                    env_prefix,
                    shared_env,
                    kind_env_prefix,
                )
            finally:
                _env_seen.reset(token)
            sources = partial(
                sources_from_env,
                config_cls,
                tuple(provided),
                spelled(seen),
                env_prefix,
                kind_env_prefix,
                shared_env,
            )
    except ValidationError as error:
        # Never let the raw pydantic error escape: it carries `input_value`,
        # and the value came from the environment, where a credential can
        # sit behind any name. `SettingsValidationError` renders the field
        # and the reason without the input. The reload path already
        # redacts, so this makes both directions of the same layer agree.
        raise SettingsValidationError(error) from None
    _record(config, sources)
    return config


def _resolve_from_env[C: BaseModel](
    config_cls: type[C],
    provided: Mapping[str, object],
    env_prefix: str,
    shared_env: Mapping[str, str] | None,
    kind_env_prefix: str | None,
) -> C:
    """Build ``config_cls`` from ``provided`` and the environment.

    Loads pydantic-settings on first use.

    Raises:
        SettingsValidationError: If a complex field holds malformed JSON.
    """
    from pydantic_settings.exceptions import SettingsError  # noqa: PLC0415

    settings_cls = _build_settings_cls(
        config_cls,
        env_prefix,
        tuple(sorted(shared_env.items())) if shared_env else (),
        kind_env_prefix,
    )
    try:
        # The dynamic subclass is built at runtime via `type(...)` below, so
        # ty cannot prove that `settings_cls` accepts the kwargs declared on
        # `config_cls` or that it returns `C`. Pydantic's runtime validation
        # enforces the contract.
        return settings_cls(**provided)  # ty: ignore[invalid-explicit-return, invalid-argument-type]
    except ValidationError as error:
        # An aliased field is reported under its first variable, a plain
        # one under its name, so both keys lead to the same variables.
        variables: dict[str, list[str]] = {}
        for field in config_cls.model_fields:
            names = _field_variables(
                field, env_prefix, kind_env_prefix, shared_env
            )
            variables[field] = variables[names[0]] = names
        refuse_link_shaped_port(error, variables)
        raise
    except SettingsError as error:
        # A complex field (a dict or a list) is JSON-decoded by
        # pydantic-settings in the source stage, before validation runs, so a
        # malformed `GREL_METRICS_HEADERS` never reaches `ValidationError`.
        # The field name is in the message, the value is not. The hint is
        # added because the message alone does not say what shape was
        # expected, and JSON is not the first guess for an env var.
        message = f"{error}. A field holding many values is written as JSON."
        raise SettingsValidationError(message) from None


_warned_ignored_env: set[str] = set()
"""Variable names already reported by `warn_ignored_env`, process-wide.

A component is often constructed many times, and the same misconfiguration
would otherwise be reported on every construction.
"""

_pending_ignored_env: deque[tuple[str, str]] = deque()
"""Reported variable names and their report text still waiting for a log record.

A component resolves its config before logging is configured, so the reports
queue here until `flush_ignored_env_reports` drains them.
"""

_pending_reports: deque[Callable[[], None]] = deque()
"""Startup reports from elsewhere in grelmicro, waiting for logging.

Same queue discipline as `_pending_ignored_env`, for a report that carries
more than a variable name. `_environment` puts the backend scope report here.
"""

_logging_configured = False
"""True while `grelmicro.log` has its handlers installed."""

_IGNORED_ENV_MESSAGE = (
    "%s is set but was not applied: %s turns environment-driven "
    "configuration off. Unset it or set %s=1 to read the variable, or pass "
    "the value directly."
)
"""Report text, shared by the `warnings` and the `logging` channel."""

_FOREIGN_ENV_MESSAGE = (
    "%s is set but was not applied: it names a field of a different "
    "algorithm than %r, which this instance runs. Remove the variable, or "
    "build the instance with the algorithm the field belongs to."
)
"""Report text for a variable naming a sibling algorithm's field.

Deliberately not the shared text above. Enabling the gate is the fix for
an ordinary ignored variable and the wrong advice here, because with the
gate on this same variable refuses the instance at construction.
"""


def _ignored_env_message(name: str) -> str:
    """Return the report text for the unread variable `name`."""
    return _IGNORED_ENV_MESSAGE % (name, _ENV_LOAD_VAR, _ENV_LOAD_VAR)


_environ_in_any_case: (
    tuple[dict[object, object], dict[str, tuple[str, str]]] | None
) = None
"""The environment as last read, beside its variables keyed by upper-case name."""


def environ_in_any_case() -> Mapping[str, tuple[str, str]]:
    """Return each variable as it is spelled and its value, keyed in upper case.

    Of two names that differ only by case, the one the environment lists
    last is kept, the one a settings class reads. The environment is
    walked again only when it changed since the last call, so one call
    costs one comparison.
    """
    global _environ_in_any_case  # noqa: PLW0603
    known = _environ_in_any_case
    raw = getattr(os.environ, "_data", None)
    if known is not None and known[0] == raw:
        return known[1]
    folded = {key.upper(): (key, value) for key, value in os.environ.items()}
    if type(raw) is dict:
        _environ_in_any_case = (dict(raw), folded)
    return folded


def spelled(names: Collection[str]) -> Mapping[str, str]:
    """Return each variable of `names` with its name as the environment spells it.

    A name the environment does not hold in any case is kept as given.
    The environment is not looked at when `names` is empty.
    """
    if not names:
        return _NO_VARIABLE
    in_any_case = environ_in_any_case()
    return {name: in_any_case.get(name.upper(), (name,))[0] for name in names}


_NO_VARIABLE: Final[Mapping[str, str]] = {}
"""The spelling of no variable at all."""


def environ_value(name: str) -> str | None:
    """Return the value of variable `name`, by exact name, then in any case.

    The lookup a settings class makes, which matches a name in any case,
    shared by every place that reads one variable by name or reports it.
    """
    found = environ_in_any_case().get(name.upper())
    return None if found is None else os.environ.get(name, found[1])


def warn_ignored_env(
    config_cls: type[BaseModel],
    env_prefix: str,
    provided: Mapping[str, object],
    shared_env: Mapping[str, str] | None = None,
    sibling: frozenset[str] = frozenset(),
    kind_env_prefix: str | None = None,
) -> list[tuple[str, str]]:
    """Report a variable this config declares that is set but will not be read.

    Only the exact names `config_cls` declares are looked up, plus the
    app-wide name each `shared_env` field falls back to. A prefix scan
    would match unrelated variables, and Kubernetes injects
    `{SVCNAME}_SERVICE_HOST` for every Service, so a Service named `grel-log`
    would produce a warning on every pod start.

    A field the caller passed is skipped: a keyword argument outranks the
    environment, so that variable would not have applied either way and the
    caller has already done what the message would ask of them.

    Each name is reported on both channels. `warnings` carries it under
    `EnvLoadOffWarning`, which a test suite can filter or turn into an
    error. `logging` carries it on the `grelmicro` logger with the name in a
    `variable` field, so a pipeline can match the field instead of the
    message text. The log record waits until logging is configured.

    Returns each declared field paired with a variable of it that is set,
    the passed fields included, whether or not it was reported before. A
    configuration report lists them as not applied.
    """
    found: list[tuple[str, str]] = []
    in_any_case = environ_in_any_case()
    fields = config_cls.model_fields
    for field in (*fields, *sorted(sibling)):
        # The kind address applies to every instance since 0.38.0, so a
        # variable set there would have been read too. Still an exact-name
        # lookup of a declared field, never a prefix sweep.
        names = _field_variables(field, env_prefix, kind_env_prefix, shared_env)
        instance_name = names[0]
        for name in names:
            held = in_any_case.get(name.upper())
            if held is None:
                continue
            exact = os.environ.get(name)
            if is_service_link(name, held[1] if exact is None else exact):
                continue
            if field in fields:
                found.append((field, held[0] if exact is None else name))
            # The warning keeps to the exact name it always matched.
            if (
                field in provided
                or name in _warned_ignored_env
                or name not in os.environ
            ):
                continue
            _warned_ignored_env.add(name)
            # A sibling field is a mistake only at an instance address,
            # which names one object whose algorithm is known. At the kind
            # address it is a broadcast that legitimately tunes the other
            # algorithm's instances, so telling the operator to remove it
            # would have them delete working configuration. The default
            # instance owns the kind address, so it is a broadcast too.
            foreign = (
                field in sibling
                and kind_env_prefix is not None
                and name == instance_name
            )
            message = (
                _FOREIGN_ENV_MESSAGE % (name, _running_kind(config_cls))
                if foreign
                else _ignored_env_message(name)
            )
            warnings.warn(
                diagnostic(ENV_LOAD_OFF, message),
                EnvLoadOffWarning,
                stacklevel=4,
            )
            if _logging_configured:
                _log_ignored_env(name, message)
            else:
                _pending_ignored_env.append((name, message))
    return found


def _log_ignored_env(name: str, message: str) -> None:
    """Emit one ignored-variable report on the `grelmicro` logger.

    Rendered before it reaches `logging`, so this channel carries the same
    sentence and the same diagnostic code as the `warnings` one, and the
    record holds no positional arguments a formatter could read as something
    else. The code also travels as a structured field.
    """
    logger.warning(
        diagnostic(ENV_LOAD_OFF, message),
        extra={"variable": name, "diagnostic": ENV_LOAD_OFF},
    )


def flush_ignored_env_reports() -> None:
    """Emit the queued ignored-variable reports as log records.

    Called by `grelmicro.log` once the backend has installed its handlers, so
    a queued report is emitted with logging in place. Later reports go
    straight to the logger.
    """
    global _logging_configured  # noqa: PLW0603
    _logging_configured = True
    while _pending_ignored_env:
        _log_ignored_env(*_pending_ignored_env.popleft())
    while _pending_reports:
        _pending_reports.popleft()()


def defer_report(emit: Callable[[], None]) -> None:
    """Emit a startup log record now, or queue it until logging is configured.

    The `warnings` channel fires where the report is made. The log record
    waits, so a report made before `Log` installs its handlers still lands in
    the log stream instead of a root logger with nothing on it.
    """
    if _logging_configured:
        emit()
    else:
        _pending_reports.append(emit)


def hold_ignored_env_reports() -> None:
    """Queue the reports again, until logging is configured once more.

    Called by `grelmicro.log` when the `Log` component restores a root logger
    that had no logging on it. A report made between two lifecycles then waits
    for the next one instead of reaching a root logger with nothing installed.
    """
    global _logging_configured  # noqa: PLW0603
    _logging_configured = False


def ignored_env_reports_enabled() -> bool:
    """Return True while a report goes straight to the logger."""
    return _logging_configured


@lru_cache(maxsize=256)
def _build_settings_cls[C: BaseModel](
    config_cls: type[C],
    env_prefix: str,
    shared_env: tuple[tuple[str, str], ...] = (),
    kind_env_prefix: str | None = None,
) -> type[BaseSettings]:
    """Create a one-off BaseSettings subclass that reads env vars.

    The dynamic class inherits ``config_cls`` so all fields,
    validators, and ``model_config`` flags (``frozen``, ``extra``)
    are preserved. Only the ``env_prefix`` is added.

    Each ``shared_env`` field is redeclared with an ``AliasChoices``
    naming the component's own variable first and the app-wide one
    second, so the component variable wins and pydantic-settings keeps
    doing the matching. The prefix is composed into the alias rather
    than assumed, so a caller-supplied ``env_prefix`` still applies.
    Redeclaring a field replaces its name for population, hence
    ``populate_by_name`` so keyword arguments keep working under
    ``extra="forbid"``.

    Cached on ``(config_cls, env_prefix, shared_env)`` with a bounded
    LRU. The expected keyspace is small (one entry per declared
    component instance per process); the bound is a safety net for long-
    running processes that derive prefixes from runtime inputs.
    """
    from pydantic_settings import (  # noqa: PLC0415
        BaseSettings,
        SettingsConfigDict,
    )

    # `model_config` is a TypedDict (`SettingsConfigDict`/`ConfigDict`).
    # Spreading it into a plain dict to add `env_prefix` widens the value
    # type to `dict[str, object]`.
    merged_config: dict[str, object] = {**(config_cls.model_config or {})}
    merged_config["env_prefix"] = env_prefix
    namespace: dict[str, Any] = {}
    shared_map = dict(shared_env)
    if shared_map or kind_env_prefix:
        # A redeclared field is populated by its alias only, so the field
        # name itself would read as an extra input and the keyword path
        # would stop working under `extra="forbid"`. `populate_by_name`
        # is the spelling that works on the whole supported pydantic
        # range; `validate_by_name` needs 2.11.
        merged_config["populate_by_name"] = True
        annotations: dict[str, Any] = {}
        for field, info in config_cls.model_fields.items():
            # pydantic-settings takes the first variable that is set.
            choices = _field_variables(
                field, env_prefix, kind_env_prefix, shared_map
            )
            if len(choices) == 1:
                continue
            # Copy the original `FieldInfo` rather than building a new one,
            # so a default factory, a description, or any other attribute
            # carries over. The annotation is taken bare, because the
            # copied `FieldInfo` already holds the metadata and passing
            # both would embed it twice.
            aliased = copy(info)
            aliased.validation_alias = AliasChoices(*choices)
            annotations[field] = info.annotation
            namespace[field] = aliased
        namespace["__annotations__"] = annotations
    namespace["model_config"] = SettingsConfigDict(**merged_config)
    namespace["settings_customise_sources"] = classmethod(settings_sources)
    # The module of the config it extends, so a report knows the class as
    # grelmicro's own and applies grelmicro's rules to it.
    namespace["__module__"] = config_cls.__module__
    namespace["__grelmicro_config__"] = config_cls
    return type(
        f"_{config_cls.__name__}Settings",
        (config_cls, BaseSettings),
        namespace,
    )


def build_config[C: BaseModel](config_cls: type[C], /, **fields: object) -> C:
    """Build a config, raising the one error a bad value raises.

    The door a hand-wired ASGI middleware builds its settings through.
    Constructing the model directly would let pydantic's own error out,
    and that one carries `input_value`, so a rejected value would be
    echoed by a layer that never echoes one. It would also name a config
    class the caller never mentioned.

    Raises:
        SettingsValidationError: If a value fails validation.
    """
    try:
        return config_cls(**fields)
    except ValidationError as error:
        raise SettingsValidationError(error) from None


def _is_env_settings(config: BaseModel) -> bool:
    """Return whether ``config`` was built from the environment.

    Such a config is a ``BaseSettings`` subclass. Never loads
    pydantic-settings: when it is not loaded, no config was built from
    the environment.
    """
    settings = sys.modules.get("pydantic_settings")
    return settings is not None and isinstance(config, settings.BaseSettings)


class Live[StateT]:
    """One slot a middleware reads its snapshot from.

    An ASGI middleware is built once and handed to the framework, which
    holds it for the life of the process, so a live reconfigure cannot
    rebuild it. It reads its snapshot through this cell instead: one
    plain attribute read off a slotted cell, and a reconfigure
    publishes a new snapshot with a single assignment.

    The slot holds the whole snapshot rather than a field each, so a
    reader can never see one field from the new configuration beside
    another from the old. The read and the write are single attribute
    operations on a plain object, which stay atomic on free-threaded
    builds, so neither side takes a lock.

    A middleware built by hand owns a cell of its own holding the one
    snapshot it was constructed with, so both doors read the same way.
    """

    __slots__ = ("state",)

    def __copy__(self) -> Self:
        """Return this cell, which a copy shares the snapshots a reconfigure publishes with."""
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        """Return this cell, which a deep copy shares the snapshots a reconfigure publishes with."""
        return self

    def __init__(self, state: StateT) -> None:
        """Hold the first snapshot."""
        self.state = state


class Reconfigurable[ConfigT: BaseModel]:
    """Mixin that adds atomic live reconfiguration to a component.

    Subclasses initialize `self._config` and
    `self._reconfigure_lock = asyncio.Lock()` in `__init__`, and
    override `_apply_reconfigure` to rebuild any cached derived
    state. The default `_apply_reconfigure` is a no-op.

    See [Live reconfiguration](../architecture/reconfigure.md) for
    the full contract.
    """

    _config: ConfigT
    _reconfigure_lock: asyncio.Lock
    _env_prefix: str | None = None

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset()
    """Field names a live reconfigure must never patch from external config.

    `resolve_config_from_mapping` skips any key whose suffix names one of
    these fields, so a co-located mutable change in the same mapping still
    applies instead of being dropped when the whole instance is rejected.
    """

    def __copy__(self) -> Self:
        """Return this object itself, which shares its state and configuration."""
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        """Return this object itself, which shares its state and configuration."""
        return self

    @property
    def config(self) -> ConfigT:
        """Return the current configuration."""
        return self._config

    def _track_reconfigure(self, env_prefix: str) -> None:
        """Record the env prefixes and register for external reload.

        Called from a component's constructor under its derived
        name-as-namespace `env_prefix`. The recorded prefix lets
        `ExternalConfig` re-resolve this instance from a mounted
        ConfigMap or Secret using the same keys the environment uses,
        whether or not the instance loaded any value from the
        environment at construction. Instances built from a pre-built
        config (the declarative `from_config` path) skip this and stay
        static.

        Only the instance prefix. The kind prefix is a fallback at
        construction, where a keyword argument still wins over it, and a
        reload has no record of what was passed in code. Reading it here
        would let one broadcast key overwrite a value the code pinned,
        which is the one thing the resolution order never allows.
        """
        self._env_prefix = env_prefix
        _reconfigurables.add(self)
        config = getattr(self, "_config", None)
        if isinstance(config, BaseModel):
            _forget_passed_whole(self, config)
            claim(self, config)

    async def reconfigure(self, new_config: ConfigT) -> None:
        """Atomically swap to `new_config`.

        Operations in flight when `reconfigure` is called complete on
        the previous config. Operations started after `reconfigure`
        returns see the new config. Equal configs are a no-op.

        Raises:
            TypeError: If `new_config` is not the same runtime type
                as the current config.
        """
        current = self._config
        # The env path builds a `BaseSettings` subclass of the declared
        # config, so an instance constructed from the environment holds a
        # `_LockConfigSettings` where the caller has a `LockConfig`. The
        # declared class, the first base of that subclass, is accepted in
        # its place. A parent class of it stays rejected: it declares fewer
        # fields, so accepting it would trade a clean `TypeError` here for
        # an `AttributeError` deeper in `_apply_reconfigure`.
        if not isinstance(new_config, type(current)) and not (
            _is_env_settings(current)
            and isinstance(new_config, type(current).__mro__[1])
        ):
            msg = (
                f"reconfigure requires {type(current).__name__}, "
                f"got {type(new_config).__name__}"
            )
            raise TypeError(msg)
        if _unchanged(new_config, current):
            return
        async with self._reconfigure_lock:
            # Double-checked locking. A concurrent caller can win the lock
            # first and install the same `new_config`; this re-read avoids
            # rebinding twice. Not deterministically reachable from a
            # single-event-loop test, so coverage is excluded by design.
            if _unchanged(new_config, self._config):  # pragma: no cover
                return
            previous = self._config
            await self._apply_reconfigure(new_config)
            self._config = new_config
            # Inside the lock, right after the swap: two concurrent calls
            # then record in the order they installed their configs.
            try:
                record_reconfigure(self, previous, new_config, self._env_prefix)
            except Exception:  # noqa: BLE001
                # The new config is live, so the call must not fail now. The
                # report then says only that `reconfigure` set every field.
                _record_for(self, new_config, ConfigSources("reconfigure"))

    async def _apply_reconfigure(self, new_config: ConfigT) -> None:
        """Rebuild cached derived state for `new_config`.

        Runs under `self._reconfigure_lock`. Must not assign
        `self._config`. The default does nothing.
        """


_reconfigurables: WeakSet[Reconfigurable[Any]] = WeakSet()
"""Live `Reconfigurable` instances registered under a name-as-namespace prefix.

Process-global and weakly held: an instance drops out when it is garbage
collected, so a module-level `Lock("ledger")` is tracked for as long as it
lives without pinning it. `ExternalConfig` reads this set to reconfigure
every live instance from a mounted ConfigMap or Secret.
"""


def reconfigurable_instances() -> list[Reconfigurable[Any]]:
    """Return the live `Reconfigurable` instances registered for reload."""
    return list(_reconfigurables)


def resolve_config_from_mapping[C: BaseModel](
    current: C,
    *,
    env_prefix: str,
    mapping: Mapping[str, str],
    immutable_fields: frozenset[str] = frozenset(),
) -> C:
    """Patch `current` with values from a flat env-style `mapping`.

    Keys are matched case-insensitively against `env_prefix`. Only keys
    whose suffix names a field on the config are applied, so unrelated
    keys in a shared ConfigMap are ignored and every field the mapping
    omits keeps its current value. Keys naming an `immutable_fields`
    entry (a lock `worker`) are skipped, so a co-located mutable change
    in the same mapping still applies instead of being dropped because
    the immutable field cannot change.

    Present values are coerced through the model's own validators, so a
    CSV or JSON-array string resolves into a list exactly as it does
    from the environment. Returns `current` unchanged when the mapping
    carries nothing for this prefix.

    A key naming a field the config lists as retired raises
    `SettingsValidationError` naming the key and the fix.

    The raw `pydantic.ValidationError` propagates. This is the reload
    path, whose caller `reconfigure_all` logs a redacted summary and
    keeps the running config, so the error is never raised at a caller.

    Raises:
        pydantic.ValidationError: If a present value fails validation.
        SettingsValidationError: If a key names a retired field.
    """
    return _patch_from_mapping(
        current,
        env_prefix=env_prefix,
        mapping=mapping,
        immutable_fields=immutable_fields,
    )[0]


def _patch_from_mapping[C: BaseModel](
    current: C,
    *,
    env_prefix: str,
    mapping: Mapping[str, str],
    immutable_fields: frozenset[str] = frozenset(),
) -> tuple[C, dict[str, str]]:
    """Patch `current` from `mapping`, and say which key set each field.

    The work of `resolve_config_from_mapping`, which see. Also returns each
    patched field with the key it came from, so a report can name it.
    """
    cls = type(current)
    fields = cls.model_fields
    retired = retired_fields(cls)
    prefix_len = len(env_prefix)
    prefix_upper = env_prefix.upper()
    overrides: dict[str, str] = {}
    keys: dict[str, str] = {}
    unmatched = 0
    for key, value in mapping.items():
        if not key.upper().startswith(prefix_upper):
            continue
        field = key[prefix_len:].lower()
        if field in retired:
            msg = _retired_message(prefix_upper, field, retired[field])
            raise SettingsValidationError(msg)
        if field in immutable_fields:
            _warn_immutable_skipped(
                current,
                env_prefix,
                field,
                _decode_external(fields[field].annotation, value)
                if field in fields
                else value,
            )
            continue
        if field in fields:
            overrides[field] = value
            keys[field] = key
        else:
            unmatched += 1
    if unmatched:
        # Key names are not logged: in a directory-mounted Secret the
        # filename is the key, so a name itself can be sensitive.
        logger.debug(
            "External config carries %d key(s) under %s that match no "
            "field on %s",
            unmatched,
            env_prefix,
            cls.__name__,
        )
    if not overrides:
        return current, {}
    decoded = {
        field: _decode_external(fields[field].annotation, value)
        for field, value in overrides.items()
    }
    # The current values are passed as they are, not dumped, so a nested
    # model keeps the fields it was given and reports the others as default.
    kept = {field: getattr(current, field) for field in fields}
    return cls.model_validate({**kept, **decoded}), keys


def _record_external(
    item: object,
    before: ConfigSources,
    config: BaseModel,
    keys: Mapping[str, str],
    origins: Mapping[str, tuple[str | None, bool]],
    origin: int | None = None,
) -> None:
    """Record that `keys` from an external source set fields of `item`.

    `before` is where `item`'s values came from before the reload. Every
    other field keeps that source. A replaced field lists what it replaced
    as not applied: the key replaces a keyword argument too, until #1568
    changes the order. The same key read again replaces nothing.
    """
    fields = dict(before.fields)
    for field, key in keys.items():
        prior = before.of(field)
        unapplied = (
            prior.unapplied
            if prior.source == "external" and prior.variable == key
            else _replaced(prior, "external")
        )
        location, secret = origins.get(key, (None, False))
        fields[field] = FieldSource(
            "external",
            variable=key,
            location=location,
            secret=secret,
            unapplied=unapplied,
            origin=origin,
        )
    _record_for(
        item,
        config,
        ConfigSources(
            before.whole, fields, before.env_prefix, before.kind_env_prefix
        ),
    )


def _flag_removed_keys(
    item: object,
    config: BaseModel,
    present: Mapping[str, object],
    origin: int | None,
) -> None:
    """Mark each external key of `item` that its source no longer holds.

    The value it set stays in effect until a restart or a new value, so the
    report keeps its source and says the key is gone. A key that comes back
    clears the flag. Only keys `origin` set are checked: `present` is that
    source's snapshot, and says nothing of another source's keys.
    """
    sources = sources_for(item, config)
    if sources is None:
        return
    upper = {key.upper() for key in present}
    changed = {
        field: _removed(source, removed=removed)
        for field, source in sources.fields.items()
        if source.source == "external"
        and source.origin == origin
        and source.variable is not None
        and (removed := source.variable.upper() not in upper)
        != source.key_removed
    }
    if changed:
        _record_for(
            item,
            config,
            replace(sources, fields={**sources.fields, **changed}),
        )


def _removed(source: FieldSource, *, removed: bool) -> FieldSource:
    """Return `source` with its key flagged, and every leaf the key set."""
    leaves = source.leaves
    if leaves:
        leaves = {
            field: _removed(leaf, removed=removed)
            if (leaf.source, leaf.variable, leaf.origin)
            == (source.source, source.variable, source.origin)
            else leaf
            for field, leaf in leaves.items()
        }
    return replace(source, key_removed=removed, leaves=leaves)


_CONTAINER_ORIGINS: Final = (
    tuple,
    list,
    set,
    frozenset,
    dict,
    abc.Mapping,
    abc.MutableMapping,
    abc.Sequence,
    abc.Collection,
    abc.Set,
)
"""Field origins whose value arrives as one string and holds many.

The abstract ones as well as the concrete, because a field annotated
`Sequence[str]` reads from a mounted source exactly as `tuple[str, ...]`
does.
"""


def _is_container(annotation: object) -> bool:
    """Return whether this annotation holds many values in one field.

    The same question pydantic-settings asks of a field before it
    JSON-decodes one from the environment, so the mounted door and the
    environment door read a document the same way. A nested `BaseModel`
    counts: a discriminated backoff arrives as one JSON object.

    Walks a union, so `tuple[str, ...] | None` counts as one, and unwraps
    `Annotated`, which pydantic keeps inside a union because the metadata
    on one arm cannot be lifted out of it. A scalar is left alone,
    because pydantic already builds one from a string.
    """
    if get_origin(annotation) is Annotated:
        return _is_container(get_args(annotation)[0])
    origin = get_origin(annotation)
    if origin in {Union, UnionType}:
        return any(
            _is_container(argument)
            for argument in get_args(annotation)
            if argument is not type(None)
        )
    if origin in _CONTAINER_ORIGINS:
        return True
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _decode_external(annotation: object, value: str) -> object:
    """Decode one mounted value the way the environment source decodes it.

    A mounted source carries strings, and a field holding many values has
    to say all of them in one. pydantic-settings JSON-decodes a complex
    field before validation runs, so this does the same and the two
    external doors answer alike: the same ConfigMap says the same thing
    whether it is mounted as a volume or read through `envFrom`.

    Only JSON, for that reason. A field that also reads a comma-separated
    list says so with a validator of its own, which then sees the string
    on both doors rather than on one.

    A scalar field is passed through untouched: pydantic builds an `int`,
    a `float` or a `bool` from its string already, and decoding first
    would turn a `str` field holding `60` into an integer it then refuses.

    Malformed JSON is left as it arrived, so the model reports the field
    rather than this helper reporting the syntax, and the value stays out
    of the message either way.
    """
    if not _is_container(annotation):
        return value
    text = value.strip()
    if not text.startswith(("[", "{")):
        return value
    try:
        return json_loads(text)
    except ValueError:
        return value


_warned_immutable_skipped: set[str] = set()
"""Immutable-field keys already reported by `_warn_immutable_skipped`.

The same mounted source is re-read on every resync, so a key that stays
put would otherwise be reported for as long as the process runs.
"""


def _warn_immutable_skipped(
    current: BaseModel,
    env_prefix: str,
    field: str,
    value: object,
) -> None:
    """Report an attempt to live-change a field that only applies at startup.

    Only a value that differs from the running one is reported. The usual
    deployment mounts the same source that seeded the environment at
    startup, so every startup-only key in it arrives on each resync
    carrying the value already in effect. Reporting those would drown the
    one case worth seeing, which is an operator editing a field that
    cannot take effect until the next restart.

    The value is never logged: a mounted Secret can carry one under any
    field name.
    """
    cls = type(current)
    if field not in cls.model_fields:
        return
    try:
        candidate = cls.model_validate({**current.model_dump(), field: value})
    except ValidationError:
        # A value the model rejects cannot be the one already running, so
        # it is an attempted change and worth reporting.
        pass
    else:
        if getattr(candidate, field) == getattr(current, field):
            return
    marker = f"{env_prefix}{field.upper()}"
    if marker in _warned_immutable_skipped:
        return
    _warned_immutable_skipped.add(marker)
    logger.warning(
        "External config changes %s, which only applies at startup. "
        "The running value is kept until the process restarts.",
        marker,
        extra={"variable": marker},
    )


def _redact_validation_error(exc: ValidationError) -> str:
    """Summarize a `ValidationError` without ever echoing input values.

    Returns one `field: error_type` entry per error, joined with commas.
    The offending input is never included, so a Secret value patched in
    from a mounted source cannot leak into the logs.
    """
    parts = []
    for error in exc.errors(include_url=False):
        location = ".".join(str(loc) for loc in error["loc"]) or "(root)"
        parts.append(f"{location}: {error['type']}")
    return ", ".join(parts)


def _mark_reloaded(
    previous: BaseModel,
    config: BaseModel,
    keys: Mapping[str, str],
    origins: Mapping[str, tuple[str | None, bool]] | None,
) -> set[str]:
    """Mark the fields of a reloaded `config` a secret source set.

    A field the reload left alone keeps the mark it had on `previous`.
    Returns the fields a key from a secret source set in this reload.
    """
    secret = {
        field
        for field, key in keys.items()
        if (origins or {}).get(key, (None, False))[1]
    }
    if config is not previous:
        _carry_marks(previous, config, skip=keys.keys())
        _mark_secret(config, secret)
    return secret


async def reconfigure_all(
    mapping: Mapping[str, str],
    *,
    origins: Mapping[str, tuple[str | None, bool]] | None = None,
    origin: object = None,
) -> None:
    """Reconfigure every live registered instance from `mapping`.

    `origins` maps a key to the location of the source it came from and
    whether that source holds secrets, so a configuration report can name
    it and mask it. `origin` is the object that reloads, such as an
    `ExternalConfig`, so two sources never flag each other's keys as
    removed.

    Patches each instance from the flat env-style `mapping` and applies it
    through `reconfigure`, which is a no-op when the config is unchanged. A
    value the instance rejects (an invalid value, or an attempt to change an
    immutable field) is logged and skipped so one bad key never stops the
    others from updating.

    Validation failures log only field locations and error types, never the
    offending value, so a secret patched from a mounted source cannot leak.
    """
    for instance in list(_reconfigurables):
        env_prefix = instance._env_prefix  # noqa: SLF001
        if env_prefix is None:  # pragma: no cover
            continue
        # `origins` comes with a whole snapshot of the sources, so a key
        # missing from it was removed, whether or not the rest validated. A
        # bare mapping says nothing of that.
        try:
            previous = instance._config  # noqa: SLF001
            before = sources_for(instance, previous) or passed_whole(
                previous, env_prefix
            )
            try:
                new_config, keys = _patch_from_mapping(
                    previous,
                    env_prefix=env_prefix,
                    mapping=mapping,
                    immutable_fields=instance._IMMUTABLE_RECONFIGURE_FIELDS,  # noqa: SLF001
                )
            except SettingsValidationError as exc:
                # Raised only for a retired key, with a message that names the
                # key and the fix and never the value.
                logger.warning(
                    "Ignoring invalid external config for %s: %s",
                    env_prefix,
                    exc,
                )
                continue
            except ValidationError as exc:
                logger.warning(
                    "Ignoring invalid external config for %s: %s",
                    env_prefix,
                    _redact_validation_error(exc),
                )
                continue
            except (ValueError, TypeError) as exc:
                # A validator can raise something pydantic does not convert into
                # a `ValidationError`, and a `TypeError` in particular is never
                # converted. Uncaught it aborts the loop, so one bad key in a
                # mounted ConfigMap stops every other instance from updating.
                # Only the class name is logged: the message is not ours and may
                # carry the value.
                logger.warning(
                    "Ignoring invalid external config for %s: %s",
                    env_prefix,
                    type(exc).__name__,
                )
                continue
            secret_keys = _mark_reloaded(previous, new_config, keys, origins)
            try:
                await instance.reconfigure(new_config)
            except (ValueError, TypeError) as exc:
                # Only the class name, for the reason the handler above gives:
                # the message belongs to a `reconfigure` implementation and may
                # name the value it rejected.
                logger.warning(
                    "External config rejected for %s: %s",
                    env_prefix,
                    type(exc).__name__,
                )
                continue
            # A key the source sets is the source of its field, even when it
            # repeats the value in effect and `reconfigure` kept the running
            # config: its removal is then tracked, and a secret mount masks it.
            running = instance._config  # noqa: SLF001
            if keys and (running is new_config or running is previous):
                _mark_secret(running, secret_keys)
                _record_external(
                    instance,
                    before,
                    running,
                    keys,
                    origins or {},
                    None if origin is None else id(origin),
                )
        finally:
            if origins is not None:
                _flag_removed_keys(
                    instance,
                    instance._config,  # noqa: SLF001
                    mapping,
                    None if origin is None else id(origin),
                )
