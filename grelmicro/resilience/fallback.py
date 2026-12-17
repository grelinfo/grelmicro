"""Fallback."""

from __future__ import annotations

import asyncio
import functools
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Self,
    TypeVar,
    cast,
    overload,
)

from pydantic import (
    BaseModel,
    ValidationError,
    model_validator,
)
from typing_extensions import Doc

from grelmicro._async import is_async_callable
from grelmicro._config import (
    ConfigSources,
    FieldSource,
    Reconfigurable,
    Unapplied,
    _build_settings_cls,
    capture_env,
    default_env_prefix,
    env_load_default,
    env_prefixes,
    environ_in_any_case,
    new_from_config,
    record_config,
    sources_from_env,
    sources_gate_off,
    spelled,
    warn_ignored_env,
)
from grelmicro._json import json_loads
from grelmicro._wrapping import refuse_registered
from grelmicro.errors import SettingsValidationError
from grelmicro.resilience._match import Matcher
from grelmicro.resilience._outcome import Outcome
from grelmicro.resilience._when import OutcomeFilter, WhenInput

if TYPE_CHECKING:
    from collections.abc import Awaitable
    from types import TracebackType

__all__ = [
    "Fallback",
    "FallbackConfig",
    "FallbackResult",
    "fallback",
    "falling_back",
]


F = TypeVar("F", bound=Callable[..., Any])

# Sentinel used to distinguish "default not provided" from "default is None".
# ``None`` is a valid fallback value, so we cannot use it as the unset marker.
_UNSET: Any = object()


class FallbackConfig(BaseModel, frozen=True, extra="forbid"):
    """Fallback policy configuration.

    Holds the exception filter plus exactly one of ``default`` or
    ``factory``. Frozen Pydantic data class. Three-paths configuration:
    kwargs, instance, or env vars.

    Read more in the [Fallback](../resilience/fallback.md) docs.
    """

    when: Annotated[
        OutcomeFilter,
        Doc(
            "Exception filter that engages the fallback. Pass a "
            "[`Match`][grelmicro.resilience.Match] or a shorthand: "
            "an exception class, a tuple of classes, or a predicate "
            "on the exception. ``BaseException`` subclasses outside "
            "``Exception`` are never caught."
        ),
    ]

    default: Annotated[
        Any,
        Doc(
            "Static value returned when ``when`` matches. Mutually "
            "exclusive with ``factory``. Exactly one must be set."
        ),
    ] = _UNSET

    factory: Annotated[
        Callable[[BaseException], Any] | None,
        Doc(
            "Callable that produces the fallback value from the "
            "exception. Mutually exclusive with ``default``."
        ),
    ] = None

    @model_validator(mode="after")
    def _check_mutual_exclusion(self) -> Self:
        """Enforce that exactly one of ``default`` / ``factory`` is set."""
        has_default = self.default is not _UNSET
        has_factory = self.factory is not None
        if has_default and has_factory:
            msg = "FallbackConfig: pass either default= or factory=, not both"
            raise ValueError(msg)
        if not has_default and not has_factory:
            msg = (
                "FallbackConfig: exactly one of default= or factory= "
                "must be set"
            )
            raise ValueError(msg)
        return self


def _resolve_value(config: FallbackConfig, exc: BaseException) -> Any:  # noqa: ANN401
    """Compute the fallback value for a matched exception."""
    if config.factory is not None:
        return config.factory(exc)
    return config.default


@dataclass(frozen=True, slots=True)
class _State:
    """Read-side snapshot bundling the config with its compiled matcher."""

    config: FallbackConfig
    matcher: Matcher


def _validate(build: Callable[[], Any]) -> FallbackConfig:
    """Run `build`, raising `SettingsValidationError` on a bad value.

    `Fallback` resolves its own configuration, so it wraps the pydantic
    error here instead of through `resolve_config`. Without this the raw
    error escapes carrying `input_value`, which is the rejected value.
    """
    try:
        return build()
    except ValidationError as error:
        raise SettingsValidationError(error) from None


def _resolve_config(
    name: str,
    *,
    when: WhenInput | None,
    default: Any,  # noqa: ANN401
    factory: Callable[[BaseException], Any] | None,
    env_load: bool | None,
) -> FallbackConfig:
    """Build a `FallbackConfig` from kwargs or env.

    Mirrors :func:`grelmicro._config.resolve_config` but treats
    ``default`` with the ``_UNSET`` sentinel so that ``default=None``
    is preserved as a valid value.
    """
    kwargs: dict[str, Any] = {}
    if when is not None:
        kwargs["when"] = when
    if factory is not None:
        kwargs["factory"] = factory
    if default is not _UNSET:
        kwargs["default"] = default

    implicit = env_load is None
    if implicit:
        env_load = env_load_default()
    env_prefix, kind_prefix = env_prefixes("FALLBACK", name)
    provided = frozenset(kwargs)
    if not env_load:
        found = (
            warn_ignored_env(
                FallbackConfig, env_prefix, kwargs, kind_env_prefix=kind_prefix
            )
            if implicit
            else []
        )
        config = _validate(lambda: FallbackConfig.model_validate(kwargs))
        record_config(
            config,
            functools.partial(
                sources_gate_off,
                FallbackConfig,
                provided,
                found,
                env_prefix,
                kind_prefix,
            ),
        )
        return config

    read = _load_default_from_env(kwargs, env_prefix, kind_prefix)
    settings_cls = _build_settings_cls(
        FallbackConfig, env_prefix, kind_env_prefix=kind_prefix
    )
    with capture_env() as seen:
        config = _validate(lambda: settings_cls(**kwargs))
    record_config(
        config,
        functools.partial(
            _sources_from_env,
            provided,
            spelled(seen),
            env_prefix,
            kind_prefix,
            read,
            ()
            if read is None
            else tuple(
                name
                for name in _default_variables(env_prefix, kind_prefix)
                if name != read
            ),
        ),
    )
    return config


def _sources_from_env(
    provided: frozenset[str],
    seen: Mapping[str, str],
    env_prefix: str,
    kind_prefix: str | None,
    read: str | None,
    outranked: tuple[str, ...],
) -> ConfigSources:
    """Return the sources of a `FallbackConfig` read from the environment.

    `read` names the variable `default` was pre-parsed from, if one was.
    That value reaches the settings class as a keyword, so only what code
    passed counts as one. Its source is that variable, and `outranked`
    names every other variable of `default` that is set, in any case.
    """
    sources = sources_from_env(
        FallbackConfig, provided, seen, env_prefix, kind_prefix
    )
    if read is None:
        return sources
    return replace(
        sources,
        fields={
            **sources.fields,
            "default": FieldSource(
                "env",
                variable=read,
                unapplied=tuple(
                    Unapplied(name, "outranked", "env") for name in outranked
                ),
            ),
        },
    )


def _default_variables(env_prefix: str, kind_prefix: str | None) -> list[str]:
    """Return the variables `default` is read from that are set, most specific first.

    Each is looked up in any case, as the settings class matches it, and
    comes back as the environment spells it.
    """
    candidates = [f"{env_prefix}DEFAULT"]
    if kind_prefix is not None:
        candidates.append(f"{kind_prefix}DEFAULT")
    in_any_case = environ_in_any_case()
    return [
        in_any_case[name.upper()][0]
        for name in candidates
        if name.upper() in in_any_case
    ]


def _load_default_from_env(
    kwargs: dict[str, Any], env_prefix: str, kind_prefix: str | None = None
) -> str | None:
    """Pre-parse the ``DEFAULT`` env var as JSON before BaseSettings reads it.

    `default` accepts any value, so pydantic-settings would pass an env
    string straight through as a string. Pre-parsing here (only on the
    env path) turns ``GREL_FALLBACK_X_DEFAULT=[]`` into a list and
    ``=null`` into ``None``. The instance variable wins, then the
    kind-wide one under `kind_prefix`. Strings that fail to parse are kept
    verbatim. Direct ``default=...`` kwargs are never reinterpreted.

    Only a variable in its exact name is pre-parsed. One in another case
    is left to the settings class, which reads it as text. Returns the
    variable read here, or `None` when none was.
    """
    if "default" in kwargs:
        return None
    name = f"{env_prefix}DEFAULT"
    raw = os.environ.get(name)
    if raw is None and kind_prefix is not None:
        name = f"{kind_prefix}DEFAULT"
        raw = os.environ.get(name)
    if raw is None:
        return None
    try:
        kwargs["default"] = json_loads(raw)
    except Exception:  # noqa: BLE001
        kwargs["default"] = raw
    return name


class FallbackResult[T]:
    """Holder for the value produced inside a `falling_back` block.

    Call [`set(value)`][grelmicro.resilience.FallbackResult.set]
    on success. When the block raises an exception matching ``when=``,
    the exception is suppressed and the holder is filled with the
    configured default (or the factory output). Access the resulting
    value with the
    [`value`][grelmicro.resilience.FallbackResult.value] property
    after the block exits.
    """

    __slots__ = ("_value", "_was_set")

    def __init__(self) -> None:
        """Initialize an empty result holder."""
        self._value: Any = None
        self._was_set = False

    def set(self, value: T) -> None:
        """Record the success value for the block."""
        self._value = value
        self._was_set = True

    @property
    def value(self) -> T:
        """Return the recorded value (success or fallback).

        Raises:
            RuntimeError: When accessed before any value was set.
        """
        if not self._was_set:
            msg = (
                "FallbackResult.value accessed before any value was set. "
                "Call result.set(...) inside the block, or rely on the "
                "fallback path to fill it when an exception is matched."
            )
            raise RuntimeError(msg)
        return self._value


class _FallbackBlock[T]:
    """Context manager for the `falling_back` block form."""

    __slots__ = ("_config", "_matcher", "_result")

    def __init__(self, config: FallbackConfig, matcher: Matcher) -> None:
        self._config = config
        self._matcher = matcher
        self._result: FallbackResult[T] = FallbackResult()

    def __enter__(self) -> FallbackResult[T]:
        """Enter the block (sync)."""
        return self._result

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        """Suppress matched exceptions and fill the result."""
        return self._handle_exit(exc)

    async def __aenter__(self) -> FallbackResult[T]:
        """Enter the block (async)."""
        return self._result

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        """Suppress matched exceptions and fill the result."""
        return self._handle_exit(exc)

    def _handle_exit(self, exc: BaseException | None) -> bool:
        if exc is None:
            return False
        # Never catch CancelledError, KeyboardInterrupt, SystemExit.
        if not isinstance(exc, Exception):
            return False
        if not self._matcher(Outcome.from_exception(exc)):
            return False
        self._result.set(_resolve_value(self._config, exc))
        return True


class Fallback(Reconfigurable[FallbackConfig]):
    """Fallback policy.

    A named, reusable fallback policy with three-paths configuration
    and live reconfiguration. Use the constructor for the common
    case and `Fallback.from_config` when configuration is assembled
    elsewhere.

    Read more in the [Fallback](../resilience/fallback.md) docs.
    """

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                "The name of the fallback policy. Used as the env "
                "namespace and exposed via the ``name`` property."
            ),
        ],
        *,
        when: Annotated[
            WhenInput | None,
            Doc(
                "Exception filter that engages the fallback. Pass a "
                "[`Match`][grelmicro.resilience.Match] or a shorthand "
                "(class, tuple of classes, callable). Required unless "
                "the value comes from env."
            ),
        ] = None,
        default: Annotated[  # noqa: ANN401
            Any,
            Doc(
                "Static fallback value. Mutually exclusive with "
                "``factory``. ``None`` is a valid value."
            ),
        ] = _UNSET,
        factory: Annotated[
            Callable[[BaseException], Any] | None,
            Doc(
                "Callable that produces the fallback value from the "
                "matched exception. Mutually exclusive with ``default``."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. Defaults to "
                "the process-wide ``GREL_ENV_LOAD`` flag. "
                "Pass False when the values here are the whole "
                "truth, because env reads fill every field not passed."
            ),
        ] = None,
    ) -> None:
        """Initialize the fallback policy."""
        self._setup(
            name,
            _resolve_config(
                name,
                when=when,
                default=default,
                factory=factory,
                env_load=env_load,
            ),
        )
        self._track_reconfigure(default_env_prefix("FALLBACK", name))

    def _setup(self, name: str, config: FallbackConfig) -> None:
        """Wire the validated config and runtime state onto the instance."""
        self._name = name
        self._config = config
        self._state = _State(config=config, matcher=config.when)
        self._reconfigure_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        """Return the fallback policy identity."""
        return self._name

    @classmethod
    def from_config(
        cls,
        name: Annotated[str, Doc("The name of the fallback policy.")],
        config: Annotated[
            FallbackConfig,
            Doc("The pre-built fallback configuration."),
        ],
    ) -> Self:
        """Construct a `Fallback` from a name and a pre-built `FallbackConfig`.

        The config is taken as-is: no environment variable is read, and
        the instance is not registered for live reconfiguration.
        """
        instance = new_from_config(cls, config)
        instance._setup(name, config)  # noqa: SLF001
        return instance

    @overload
    def __call__[**P, R](
        self, fn: Callable[P, Awaitable[R]], /
    ) -> Callable[P, Awaitable[R]]: ...

    @overload
    def __call__[**P, R](self, fn: Callable[P, R], /) -> Callable[P, R]: ...

    def __call__(self, fn: Callable[..., Any], /) -> Callable[..., Any]:
        """Decorate ``fn`` so each call runs through this fallback policy.

        Raises:
            TypeError: If a registrar already holds `fn`, so this would
                wrap direct calls alone.
        """
        refuse_registered(fn, f"Fallback {self._name!r}")
        return self._wrap(fn)

    def _wrap(self, fn: Callable[..., Any], /) -> Callable[..., Any]:
        """Wrap `fn` without the guard, for composing inside a `Stack`."""
        if is_async_callable(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                state = self._state
                try:
                    return await fn(*args, **kwargs)
                except Exception as exc:
                    if not state.matcher(Outcome.from_exception(exc)):
                        raise
                    return _resolve_value(state.config, exc)

            return async_wrapper

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            state = self._state
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if not state.matcher(Outcome.from_exception(exc)):
                    raise
                return _resolve_value(state.config, exc)

        return sync_wrapper

    async def _apply_reconfigure(self, new_config: FallbackConfig) -> None:
        """Publish a fresh snapshot."""
        self._state = _State(config=new_config, matcher=new_config.when)


def fallback(
    *,
    when: Annotated[
        WhenInput, Doc("Exception filter that engages the fallback.")
    ],
    default: Annotated[  # noqa: ANN401
        Any, Doc("Static fallback value. Mutually exclusive with factory.")
    ] = _UNSET,
    factory: Annotated[
        Callable[[BaseException], Any] | None,
        Doc("Callable producing the fallback value from the exception."),
    ] = None,
) -> Callable[[F], F]:
    """Build an anonymous fallback decorator.

    Exactly one of ``default=`` or ``factory=`` must be set.
    """
    kwargs: dict[str, Any] = {"when": when, "factory": factory}
    if default is not _UNSET:
        kwargs["default"] = default
    config = _validate(lambda: FallbackConfig.model_validate(kwargs))
    matcher: Matcher = config.when

    def wrap(fn: F) -> F:
        refuse_registered(fn, "@fallback")
        if is_async_callable(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                try:
                    return await fn(*args, **kwargs)
                except Exception as exc:
                    if not matcher(Outcome.from_exception(exc)):
                        raise
                    return _resolve_value(config, exc)

            return cast("F", async_wrapper)

        @functools.wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if not matcher(Outcome.from_exception(exc)):
                    raise
                return _resolve_value(config, exc)

        return cast("F", sync_wrapper)

    return wrap


def falling_back(
    *,
    when: Annotated[
        WhenInput, Doc("Exception filter that engages the fallback.")
    ],
    default: Annotated[  # noqa: ANN401
        Any, Doc("Static fallback value. Mutually exclusive with factory.")
    ] = _UNSET,
    factory: Annotated[
        Callable[[BaseException], Any] | None,
        Doc("Callable producing the fallback value from the exception."),
    ] = None,
) -> _FallbackBlock[Any]:
    """Build a fallback context manager for the block form.

    Use ``async with falling_back(...) as result:`` (or the sync
    ``with`` form) to wrap a block of statements. Call
    ``result.set(value)`` on the success path. On a matched
    exception, the exception is suppressed and ``result.value``
    holds the configured default or factory output.

    Exactly one of ``default=`` or ``factory=`` must be set.
    """
    kwargs: dict[str, Any] = {"when": when, "factory": factory}
    if default is not _UNSET:
        kwargs["default"] = default
    config = _validate(lambda: FallbackConfig.model_validate(kwargs))
    return _FallbackBlock(config, config.when)
