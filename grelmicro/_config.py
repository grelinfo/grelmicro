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
from collections import OrderedDict, abc, deque
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy
from functools import lru_cache
from pathlib import Path
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Final,
    NamedTuple,
    Self,
    TypeVar,
    Union,
    cast,
    get_args,
    get_origin,
)
from weakref import WeakSet, ref

from pydantic import AliasChoices, BaseModel, BeforeValidator, ValidationError

from grelmicro._diagnostics import ENV_LOAD_OFF, diagnostic
from grelmicro._json import json_loads
from grelmicro.errors import (
    EnvLoadOffWarning,
    SettingsValidationError,
    settings_error,
)

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Iterable, Sequence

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
    read: set[str] = set()
    for field, info in settings_cls.model_fields.items():
        alias = info.validation_alias
        if isinstance(alias, AliasChoices):
            read.update(str(choice).upper() for choice in alias.choices)
        else:
            read.add(f"{env.env_prefix}{field}".upper())
    kept: dict[str, str | None] = {}
    for key, value in env.env_vars.items():
        if is_service_link(key, value):
            if key.upper() in read:
                _report_service_link(key.upper())
            continue
        kept[key] = value
    env.env_vars = kept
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
    from typing import get_args, get_origin  # noqa: PLC0415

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
            if implicit:
                warn_ignored_env(
                    config_cls,
                    env_prefix,
                    provided,
                    shared_env,
                    sibling,
                    kind_env_prefix,
                )
            config = config_cls.model_validate(provided)
        else:
            refuse_retired_env(config_cls, (env_prefix, kind_env_prefix))
            _reject_cross_arm_env(
                config_cls, sibling, env_prefix, kind_env_prefix
            )
            config = _resolve_from_env(
                config_cls, provided, env_prefix, shared_env, kind_env_prefix
            )
    except ValidationError as error:
        # Never let the raw pydantic error escape: it carries `input_value`,
        # and the value came from the environment, where a credential can
        # sit behind any name. `SettingsValidationError` renders the field
        # and the reason without the input. The reload path already
        # redacts, so this makes both directions of the same layer agree.
        raise settings_error(error, config_cls) from None
    return remember_keywords(config, provided.keys() - _filled_in.get())


_keywords_by_config: dict[int, tuple[ref[BaseModel], frozenset[str]]] = {}
"""The fields each config took as keyword arguments, by the config's id.

`resolve_config` records them and `_track_reconfigure` reads them for the
component that holds the config. An entry leaves with its config.
"""


_filled_in: ContextVar[frozenset[str]] = ContextVar(
    "grelmicro_filled_in", default=frozenset()
)
"""Fields a factory fills in for its caller, left out of the keyword record."""


@contextmanager
def filled_in(*fields: str) -> Generator[None]:
    """Leave `fields` out of the keyword record of a config built inside.

    A factory that forwards its own default for a field the caller left out
    wraps the constructor call in it, so only what the caller wrote counts
    as passed in code.
    """
    token = _filled_in.set(frozenset(fields))
    try:
        yield
    finally:
        _filled_in.reset(token)


def remember_keywords[M: BaseModel](config: M, fields: Iterable[str]) -> M:
    """Record `fields` as passed to `config` as keyword arguments, and return it.

    `resolve_config` calls it. A component that builds its config another way
    calls it too, before `_track_reconfigure`, so a source key that replaces
    one of them warns.
    """
    recorded = frozenset(fields)
    if recorded:
        key = id(config)
        _keywords_by_config[key] = (
            ref(config, lambda _: _keywords_by_config.pop(key, None)),
            recorded,
        )
    return config


def carry_keywords[M: BaseModel](source: BaseModel, copy: M, *also: str) -> M:
    """Record on `copy` the keyword fields of `source`, plus `also`, and return it.

    For a config replaced by a copy between `resolve_config` and
    `_track_reconfigure`, such as one that puts back a `None` keyword.
    """
    entry = _keywords_by_config.get(id(source))
    fields = entry[1] if entry is not None and entry[0]() is source else ()
    return remember_keywords(copy, (*fields, *also))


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


def warn_ignored_env(
    config_cls: type[BaseModel],
    env_prefix: str,
    provided: Mapping[str, object],
    shared_env: Mapping[str, str] | None = None,
    sibling: frozenset[str] = frozenset(),
    kind_env_prefix: str | None = None,
) -> None:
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
    """
    for field in (*config_cls.model_fields, *sorted(sibling)):
        if field in provided:
            continue
        # The kind address applies to every instance since 0.38.0, so a
        # variable set there would have been read too. Still an exact-name
        # lookup of a declared field, never a prefix sweep.
        names = _field_variables(field, env_prefix, kind_env_prefix, shared_env)
        instance_name = names[0]
        for name in names:
            if (
                name not in os.environ
                or name in _warned_ignored_env
                or is_service_link(name, os.environ[name])
            ):
                continue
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
            from grelmicro._warn_once import warn_once  # noqa: PLC0415

            # One more frame than a direct call: `warn_once` calls
            # `warnings.warn`.
            warn_once(
                _warned_ignored_env,
                name,
                warnings.warn,
                diagnostic(ENV_LOAD_OFF, message),
                EnvLoadOffWarning,
                stacklevel=5,
            )
            if _logging_configured:
                _log_ignored_env(name, message)
            else:
                _pending_ignored_env.append((name, message))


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
        raise settings_error(error, config_cls) from None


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
    _keywords: dict[str, object] | None = None
    """The value of each field passed as a keyword argument, by field.

    A field leaves once a source key replaced it and it warned, so the value
    is not kept alive.
    """
    _built_at: tuple[str, int, str] | None = None
    """The file, line and module name of the line that built it.

    A replaced keyword argument warns there. Kept as plain values, so a
    component built with keyword arguments loads no warning module and
    still pickles.
    """
    _warned_keywords: set[str]
    """The keyword fields a source key replaced that have warned already."""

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
        construction, where a keyword argument still wins over it. Reading
        it here would let one broadcast key overwrite a value the code
        pinned, which is the one thing the resolution order never allows.

        Also records the value of each field passed as a keyword argument
        and the line that built the component. A source key that replaces
        one warns there with `Grelmicro047Warning`, once per field.
        """
        self._env_prefix = env_prefix
        _reconfigurables.add(self)
        config = self._config
        entry = _keywords_by_config.get(id(config))
        if entry is None or entry[0]() is not config:
            return
        fields = type(config).model_fields
        self._keywords = {
            field: getattr(config, field)
            for field in entry[1]
            if field in fields
        }
        self._built_at = _outside_line()
        self._warned_keywords = set()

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
        if same_config(new_config, current):
            return
        async with self._reconfigure_lock:
            # Double-checked locking. A concurrent caller can win the lock
            # first and install the same `new_config`; this re-read avoids
            # rebinding twice. Not deterministically reachable from a
            # single-event-loop test, so coverage is excluded by design.
            if same_config(new_config, self._config):  # pragma: no cover
                return
            await self._apply_reconfigure(new_config)
            self._config = new_config
            self._forget_replaced_keywords(new_config)

    def _forget_replaced_keywords(self, new_config: ConfigT) -> None:
        """Drop the kept value of each keyword field `new_config` changed.

        The running value no longer comes from the code, so the value passed
        in code is not kept alive, and a later source key does not warn for it.
        A field `new_config` holds as an equal object keeps that object, so the
        value passed in code is not kept alive either.
        """
        keywords = self._keywords
        if not keywords:
            return
        for field, value in list(keywords.items()):
            current = getattr(new_config, field, value)
            if differs(current, value):
                del keywords[field]
            elif current is not value:
                keywords[field] = current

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
    cls = type(current)
    fields = cls.model_fields
    retired = retired_fields(cls)
    prefix_len = len(env_prefix)
    prefix_upper = env_prefix.upper()
    overrides: dict[str, str] = {}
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
                _decode_mounted(cls, field, value)
                if field in fields
                else value,
            )
            continue
        if field in fields:
            overrides[field] = value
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
        return current
    decoded = {
        field: _decode_mounted(cls, field, value)
        for field, value in overrides.items()
    }
    return cls.model_validate({**current.model_dump(), **decoded})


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


def _decode_mounted(cls: type[BaseModel], field: str, value: str) -> object:
    """Decode the mounted `value` of `field` the way its variable is read.

    A config lists in `_JSON_FIELDS` a field whose variable is JSON-parsed
    before validation, such as a fallback `default`. Its mounted value stays
    the text until 0.47.0, as before, and `_json_switched` warns when JSON
    reads it otherwise. Any other field goes through `_decode_external`.
    """
    if field in getattr(cls, "_JSON_FIELDS", ()):
        return value
    return _decode_external(cls.model_fields[field].annotation, value)


_warned_mounted_json: set[str] = set()
"""Mounted keys already reported by `_json_switched`, once per process."""


def _json_switched(
    instance: Reconfigurable[Any],
    env_prefix: str,
    mapping: Mapping[str, str],
) -> list[str]:
    """Return each key of `mapping` that 0.47.0 reads as JSON to another value.

    Only a field the config lists in `_JSON_FIELDS`, whose mounted value
    applies as text until 0.47.0 and as JSON from it, as its variable does.
    Text that is not JSON reads the same both ways. A key reported already
    is left out.
    """
    cls = type(instance._config)  # noqa: SLF001
    json_fields = getattr(cls, "_JSON_FIELDS", frozenset())
    if not json_fields:
        return []
    immutable = instance._IMMUTABLE_RECONFIGURE_FIELDS  # noqa: SLF001
    prefix_upper = env_prefix.upper()
    # The last key of a field wins, whatever its case, as it does on apply.
    applied: dict[str, tuple[str, str]] = {}
    for key, value in mapping.items():
        upper = key.upper()
        if upper.startswith(prefix_upper):
            applied[upper[len(prefix_upper) :].lower()] = (upper, value)
    switched = []
    for field, (upper, value) in applied.items():
        if (
            field not in json_fields
            or field in immutable
            or upper in _warned_mounted_json
        ):
            continue
        try:
            decoded: object = json_loads(value)
        except Exception:  # noqa: BLE001
            decoded = value
        if differs(decoded, value):
            switched.append(upper)
    return switched


def _warn_json_switched(key: str) -> None:
    """Warn that 0.47.0 reads the mounted `key` as JSON.

    Marks the key once the warning is out, so a filter that turns the
    warning into an error raises again on the next read.
    """
    from grelmicro._deprecation import mounted_json  # noqa: PLC0415
    from grelmicro._warn_once import warn_once  # noqa: PLC0415

    warn_once(
        _warned_mounted_json, key, mounted_json(key=key).warn, outside=True
    )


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
    except ValueError, RecursionError:
        # Nested too deep to parse raises `RecursionError`.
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


async def reconfigure_all(mapping: Mapping[str, str]) -> None:
    """Reconfigure every live registered instance from `mapping`.

    Patches each instance from the flat env-style `mapping` and applies it
    through `reconfigure`, which is a no-op when the config is unchanged. A
    value the instance rejects (an invalid value, or an attempt to change an
    immutable field) is logged and skipped so one bad key never stops the
    others from updating.

    Validation failures log only field locations and error types, never the
    offending value, so a secret patched from a mounted source cannot leak.

    A key that replaces a field passed as a keyword argument still applies,
    and warns with `Grelmicro047Warning` once per component and field, at
    the line that built the component. A mounted key that 0.47.0 reads as
    JSON to another value warns with it once. Every warning is emitted after every
    instance is reconfigured, so a filter that turns one into an error
    leaves no instance half applied.
    """
    replaced: list[_Replaced] = []
    switched: list[str] = []
    for instance in list(_reconfigurables):
        env_prefix = instance._env_prefix  # noqa: SLF001
        if env_prefix is None:  # pragma: no cover
            continue
        try:
            new_config = resolve_config_from_mapping(
                instance._config,  # noqa: SLF001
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
        except Warning:
            # A warning a filter turned into an error is the caller's to see.
            raise
        except (ValueError, TypeError, RecursionError) as exc:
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
        # Found before `reconfigure`, which drops the kept value of each
        # keyword field the new config changes. Each one found is kept until
        # its own warning is emitted, so a warning a filter turns into an
        # error leaves the others to the next pass.
        found = _replaced_keywords(instance, env_prefix, new_config, mapping)
        keywords = instance._keywords or {}  # noqa: SLF001
        kept = {entry.field: keywords[entry.field] for entry in found}
        try:
            await instance.reconfigure(new_config)
            keywords.update(kept)
            replaced.extend(found)
            switched.extend(_json_switched(instance, env_prefix, mapping))
        except Warning:
            raise
        except (ValueError, TypeError, RecursionError) as exc:
            # Only the class name, for the reason the handler above gives:
            # the message belongs to a `reconfigure` implementation, or to a
            # value whose comparison raises, and may name the value. Any
            # other error is a bug, and propagates.
            logger.warning(
                "External config rejected for %s: %s",
                env_prefix,
                type(exc).__name__,
            )
    _warn_all(replaced, switched)


def _warn_all(replaced: list[_Replaced], switched: list[str]) -> None:
    """Warn for each replaced keyword argument, then each key read as JSON."""
    for entry in replaced:
        _warn_replaced_keyword(entry)
    for key in dict.fromkeys(switched):
        _warn_json_switched(key)


class _Replaced(NamedTuple):
    """A keyword argument that a source key replaced."""

    instance: Reconfigurable[Any]
    field: str
    key: str
    built_at: tuple[str, int, str]


def _replaced_keywords(
    instance: Reconfigurable[Any],
    env_prefix: str,
    config: BaseModel,
    mapping: Mapping[str, str],
) -> list[_Replaced]:
    """Return each keyword argument of `instance` a key of `mapping` replaced.

    A key names a field as it does when it applies. A key whose value equals
    the keyword argument replaces nothing, and a field that warned already
    is left out.
    """
    keywords = instance._keywords  # noqa: SLF001
    built_at = instance._built_at  # noqa: SLF001
    if not keywords or built_at is None:
        return []
    immutable = instance._IMMUTABLE_RECONFIGURE_FIELDS  # noqa: SLF001
    warned = instance._warned_keywords  # noqa: SLF001
    prefix_upper = env_prefix.upper()
    applied = {
        key[len(env_prefix) :].lower()
        for key in mapping
        if key.upper().startswith(prefix_upper)
    }
    replaced = []
    for field, value in keywords.items():
        key = f"{env_prefix}{field}".upper()
        if (
            field in applied
            and field not in immutable
            and field not in warned
            and differs(getattr(config, field), value)
        ):
            replaced.append(_Replaced(instance, field, key, built_at))
    return replaced


def _warn_replaced_keyword(replaced: _Replaced) -> None:
    """Warn that a source key replaced a keyword argument.

    Marks the field and drops its kept value only once the warning is out.
    A filter that turns the warning into an error then raises again on the
    next reload, which still finds the kept value replaced. The warning
    reports the line that built the component.
    """
    from grelmicro._deprecation import keyword_overridden  # noqa: PLC0415
    from grelmicro._unset import CallSite  # noqa: PLC0415
    from grelmicro._warn_once import warn_once  # noqa: PLC0415

    instance = replaced.instance
    filename, lineno, module_name = replaced.built_at
    module = sys.modules.get(module_name)
    registry = (
        vars(module).setdefault("__warningregistry__", {})
        if module is not None
        else _orphan_registry
    )
    warn_once(
        instance._warned_keywords,  # noqa: SLF001
        replaced.field,
        keyword_overridden(
            component=type(instance).__name__,
            field=replaced.field,
            key=replaced.key,
        ).warn_at,
        CallSite(filename, lineno, module_name, registry),
    )
    (instance._keywords or {}).pop(replaced.field, None)  # noqa: SLF001


_orphan_registry: dict[Any, Any] = {}
"""The warning registry of a build line whose module is no longer loaded."""


def differs(left: object, right: object) -> bool:
    """Return whether `left` and `right` differ.

    A comparison that raises anything, a warning a filter promotes
    included, or answers something other than a bool, as a numpy array
    does, counts as a difference. It only decides a notice, so it never
    stops a reload.
    """
    try:
        return not _same(left, right)
    except Exception:  # noqa: BLE001
        return True


def same_config(left: BaseModel, right: BaseModel) -> bool:
    """Return whether two configs hold the same values.

    Equal by `==`, and with a bool, an int and a float of the same number
    kept apart in every field, at any depth, so `True` never stands for a
    field that holds `1`.

    The same object, or the same value in a field, is the same without a
    comparison, as pydantic reads it. A comparison that raises anything
    reads as a change, so a value that cannot compare never stops a reload.
    """
    if left is right:
        return True
    try:
        return _equal(left, right) and _same(_fields(left), _fields(right))
    except Exception:  # noqa: BLE001
        return False


def _number_kind(value: object) -> type | None:
    """Return `bool`, `int` or `float` for a number of that kind, else `None`."""
    if isinstance(value, bool):
        return bool
    if isinstance(value, int):
        return int
    if isinstance(value, float):
        return float
    return None


def _same(left: object, right: object) -> bool:
    """Return whether `left` and `right` are the same value.

    Like `==`, but a bool, an int and a float are never the same, and a
    list and a tuple are never the same, at any depth. A tuple subclass,
    such as a named tuple, is the same as an equal tuple. Two `OrderedDict`
    are the same only in the same order.
    """
    if left is right:
        return True
    kind = _number_kind(left)
    if kind is not None or _number_kind(right) is not None:
        return kind is _number_kind(right) and _equal(left, right)
    if isinstance(left, list | tuple) and isinstance(right, list | tuple):
        return (
            isinstance(left, tuple) is isinstance(right, tuple)
            and len(left) == len(right)
            and all(_same(a, b) for a, b in zip(left, right, strict=True))
        )
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        # Two `OrderedDict` are equal only in the same order, as their `==`.
        ordered = isinstance(left, OrderedDict) and isinstance(
            right, OrderedDict
        )
        keys_match = (
            list(left) == list(right)
            if ordered
            else left.keys() == right.keys()
        )
        return keys_match and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, BaseModel) and isinstance(right, BaseModel):
        return _equal(left, right) and _same(_fields(left), _fields(right))
    return _equal(left, right)


def _fields(model: BaseModel) -> dict[str, object]:
    """Return the value of each declared field of `model`, by name.

    Read by name, because a model with a field named `keys` cannot be read
    as a mapping.
    """
    return {name: getattr(model, name) for name in type(model).model_fields}


def _equal(left: object, right: object) -> bool:
    """Return whether `left == right` answers a real `True`.

    Any other answer, such as a numpy array or `[False]`, is not read as
    true, so it counts as a difference.
    """
    result = left == right
    return isinstance(result, bool) and result


_PACKAGE_DIR: Final = f"{Path(__file__).parent}{os.sep}"
"""Frames under this directory are passed over by `_outside_line`."""


def _outside_line() -> tuple[str, int, str]:
    """Return the file, line and module name of the first line outside grelmicro.

    Kept here rather than in `grelmicro._unset`, so building a component
    loads no module of its own for it.
    """
    frame = sys._getframe(1)  # noqa: SLF001
    while frame.f_back is not None and frame.f_code.co_filename.startswith(
        _PACKAGE_DIR
    ):
        frame = frame.f_back
    return (
        frame.f_code.co_filename,
        frame.f_lineno,
        frame.f_globals.get("__name__", "<unknown>"),
    )
