"""Shield resilience pattern."""

from __future__ import annotations

import asyncio
import functools
import inspect
import os
import random
from annotationlib import Format
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from logging import getLogger
from typing import Annotated, Any, ClassVar, Literal, Self, TypeVar

from pydantic import Discriminator, PositiveFloat, ValidationError
from typing_extensions import Doc

from grelmicro._async import is_async_callable
from grelmicro._config import (
    Reconfigurable,
    default_env_prefix,
    env_load_default,
    env_prefixes,
    refuse_retired_env,
    remember_keywords,
    warn_ignored_env,
)
from grelmicro._key_checks import KeyTemplate, takes_self
from grelmicro._wrapping import (
    generator_message,
    is_generator,
    refuse_generator,
    refuse_registered,
)
from grelmicro.clock import monotonic, sleep
from grelmicro.errors import SettingsValidationError, settings_error
from grelmicro.metrics import _emit
from grelmicro.metrics._naming import callable_name
from grelmicro.resilience._match import Match
from grelmicro.resilience._outcome import Outcome
from grelmicro.resilience._when import WhenInput
from grelmicro.resilience.errors import ResilienceError
from grelmicro.resilience.shield._adaptive_gate import _AdaptiveGate
from grelmicro.resilience.shield._api import ApiShieldConfig
from grelmicro.resilience.shield._internal import InternalShieldConfig
from grelmicro.resilience.shield._key import default_cache_key
from grelmicro.resilience.shield._profile import KEY_TEMPLATE, _BaseShieldConfig
from grelmicro.resilience.shield._retry_budget import _RetryBudget
from grelmicro.resilience.shield._slow import SlowShieldConfig
from grelmicro.resilience.shield._timeout_estimator import _TimeoutEstimator

__all__ = ["Shield", "ShieldConfig"]

logger = getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

ShieldConfig = Annotated[
    InternalShieldConfig | ApiShieldConfig | SlowShieldConfig,
    Discriminator("kind"),
]
"""Discriminated union over the three Shield profile configs."""


_MAX_ATTEMPTS: int = 4
"""Total attempts: one initial call plus three retries."""


_GIVE_UP_BUDGET = "budget exhausted"
_GIVE_UP_ATTEMPTS = "attempts exhausted"
_GIVE_UP_NON_RETRY = "non-retryable exception"


_Profile = Literal["internal", "api", "slow"]
"""The name of a Shield preset."""


_PROFILE_BY_NAME: dict[_Profile, type[_BaseShieldConfig]] = {
    "internal": InternalShieldConfig,
    "api": ApiShieldConfig,
    "slow": SlowShieldConfig,
}


def _validate(
    cls: type[_BaseShieldConfig], kwargs: dict[str, Any]
) -> _BaseShieldConfig:
    """Build `cls`, raising `SettingsValidationError` on a bad value.

    `Shield` resolves its own configuration, so it wraps the pydantic
    error here instead of through `resolve_config`. Without this the raw
    error escapes carrying `input_value`, which is the rejected value.
    """
    try:
        return cls.model_validate(kwargs)
    except ValidationError as error:
        raise settings_error(error, cls) from None


def _fill_from_env(
    kwargs: dict[str, Any],
    field: str,
    passed: Any,  # noqa: ANN401
    read: Callable[[str], tuple[str, str] | None],
    *,
    cast: Callable[[str], Any] | None = None,
) -> None:
    """Take the caller's value, else the environment's, else leave unset.

    A keyword beats the environment, which is the same order
    `resolve_config` applies for every other pattern.

    `read` returns the variable it found together with the value, so a
    value the cast refuses raises `SettingsValidationError` naming the
    variable that is set rather than the instance address, which may not
    be. The shape matches what `resolve_config` renders. `float()` reports
    the rejected string in its own message, so it never escapes.
    """
    if passed is not None:
        kwargs[field] = passed
        return
    found = read(field.upper())
    if found is None:
        return
    env_key, value = found
    if cast is None:
        kwargs[field] = value
        return
    if value.strip() == "":
        return
    try:
        kwargs[field] = cast(value)
    except ValueError:
        msg = f"- {env_key}: input is not a valid number"
        raise SettingsValidationError(msg) from None


def _resolve_config_from_env(
    name: str,
    *,
    profile: _Profile,
    when: Any,  # noqa: ANN401
    max_rate: float | None,
    cache: Any,  # noqa: ANN401
    cache_key: Callable[..., str] | None,
    key_template: str | None,
    fallback: Callable[..., Any] | None,
) -> _BaseShieldConfig:
    """Build the `profile` preset, filling unpassed values from the environment.

    Raises `SettingsValidationError` when a variable names a retired field,
    such as `GREL_SHIELD_{NAME}_PROFILE` or `GREL_SHIELD_PROFILE`.
    """
    cls = _PROFILE_BY_NAME[profile]
    env_prefix, kind_prefix = env_prefixes("SHIELD", name)
    refuse_retired_env(cls, (env_prefix, kind_prefix))

    def _env(field: str) -> tuple[str, str] | None:
        """Read the instance variable, falling back to the kind-wide one.

        Returns the variable it read together with the value, so an error
        names the one the operator set.
        """
        env_key = f"{env_prefix}{field}"
        value = os.environ.get(env_key)
        if value is None and kind_prefix:
            env_key = f"{kind_prefix}{field}"
            value = os.environ.get(env_key)
        if value is None:
            return None
        return env_key, value

    kwargs: dict[str, Any] = {"kind": profile}
    _fill_from_env(kwargs, "when", when, _env)
    _fill_from_env(kwargs, "max_rate", max_rate, _env, cast=float)
    if cache is not None:
        kwargs["cache"] = cache
    if cache_key is not None:
        kwargs["cache_key"] = cache_key
    if key_template is not None:
        kwargs["key_template"] = key_template
    if fallback is not None:
        kwargs["fallback"] = fallback
    return _validate(cls, kwargs)


def _build_config(
    name: str,
    *,
    profile: _Profile,
    when: Any,  # noqa: ANN401
    max_rate: float | None,
    cache: Any,  # noqa: ANN401
    cache_key: Callable[..., str] | None,
    key_template: str | None,
    fallback: Callable[..., Any] | None,
    env_load: bool | None,
) -> _BaseShieldConfig:
    """Resolve a `_BaseShieldConfig` from kwargs or env.

    Records the values passed, so a source key that replaces one warns.
    """
    passed = tuple(
        field
        for field, value in (
            ("when", when),
            ("max_rate", max_rate),
            ("cache", cache),
            ("cache_key", cache_key),
            ("key_template", key_template),
            ("fallback", fallback),
        )
        if value is not None
    )
    implicit = env_load is None
    if implicit:
        env_load = env_load_default()
    if env_load:
        return remember_keywords(
            _resolve_config_from_env(
                name,
                profile=profile,
                when=when,
                max_rate=max_rate,
                cache=cache,
                cache_key=cache_key,
                key_template=key_template,
                fallback=fallback,
            ),
            passed,
        )
    cls = _PROFILE_BY_NAME[profile]
    kwargs: dict[str, Any] = {"kind": profile}
    if when is not None:
        kwargs["when"] = when
    if max_rate is not None:
        kwargs["max_rate"] = max_rate
    if cache is not None:
        kwargs["cache"] = cache
    if cache_key is not None:
        kwargs["cache_key"] = cache_key
    if key_template is not None:
        kwargs["key_template"] = key_template
    if fallback is not None:
        kwargs["fallback"] = fallback
    if implicit:
        # R7: a variable that would have applied is never dropped in
        # silence. Shield resolves its own configuration, so it reports
        # through the same helper every other pattern reaches via
        # `resolve_config`.
        instance_prefix, kind_prefix = env_prefixes("SHIELD", name)
        warn_ignored_env(
            cls,
            instance_prefix,
            kwargs,
            kind_env_prefix=kind_prefix,
        )
    return remember_keywords(_validate(cls, kwargs), passed)


@dataclass(frozen=True, slots=True)
class _State:
    """Read-side snapshot of the published Shield configuration and helpers.

    Each in-flight call captures one `_State` reference at the top of
    `_execute`. A subsequent `reconfigure` swaps `Shield._state` to a
    fresh instance with new helpers; the in-flight call continues to
    use its captured snapshot end-to-end.
    """

    config: _BaseShieldConfig
    transient: Match
    retry_budget: _RetryBudget
    adaptive_gate: _AdaptiveGate
    timeout_estimator: _TimeoutEstimator
    key_template: KeyTemplate | None


async def _maybe_await(value: Any) -> Any:  # noqa: ANN401
    """Await `value` when it is a coroutine, return it as-is otherwise."""
    if inspect.isawaitable(value):
        return await value
    return value


_CACHE_ERROR_LOG_INTERVAL = 60.0
"""Seconds between two cache-failure warnings from one shield.

A cache write rides along with every successful call, so an unreachable
store would otherwise log once per request for as long as it stays down.
The counter carries the volume, the log carries the diagnosis.
"""


async def _safe_cache_set(
    cache: Any,  # noqa: ANN401
    key: str,
    value: Any,  # noqa: ANN401
    report: Callable[[str, str], None],
    attributes: dict[str, dict[str, Any]],
) -> None:
    """Write `value` to `cache` under `key`.

    A failed write never breaks the call it rode along with, but it is
    reported: this is the copy the shield serves when the primary fails,
    so a store that silently stops accepting writes leaves nothing to
    fall back to. `BaseException` (notably `asyncio.CancelledError`)
    propagates so task cancellation during shutdown reaches the asyncio
    scheduler unchanged.
    """
    try:
        await cache.set(key, value)
    except Exception as error:  # noqa: BLE001 - reported, never propagated
        _emit.incr(
            "grelmicro.shield.cache_writes",
            {**attributes["error"], "error.type": type(error).__name__},
            unit="{write}",
        )
        report(key, type(error).__name__)
    else:
        _emit.incr(
            "grelmicro.shield.cache_writes",
            attributes["success"],
            unit="{write}",
        )


def _warn_method_key(fn: Callable[..., Any]) -> None:
    """Warn that the default key of the method `fn` holds `self`.

    The message offers a key template built from the name of `fn` and the
    parameters after `self` that a template can read. The warning reports
    the first line outside grelmicro.
    """
    from grelmicro._deprecation import shield_method_key  # noqa: PLC0415

    readable = (
        f"{{{parameter.name}}}"
        for parameter in list(
            inspect.signature(
                fn, annotation_format=Format.FORWARDREF
            ).parameters.values()
        )[1:]
        if parameter.kind
        not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
    )
    method = callable_name(fn)
    template = ":".join((method.rpartition(".")[2], *readable))
    shield_method_key(method=method, template=template).warn(outside=True)


class Shield(Reconfigurable[_BaseShieldConfig]):
    """Shield resilience pattern.

    Wraps a single async callable with:

    - A per-attempt timeout estimated from the rolling p95 of the last
      32 successful latencies.
    - Exponential-jittered retries gated by a consecutive-failure budget.
    - A CUBIC-style adaptive rate limiter that engages on the first
      slow-down and ramps back gradually.
    - Optional cache and fallback recovery paths on give-up.

    One `Shield` instance covers one logical dependency. Multiple
    functions hitting the same dependency share one `Shield` and
    therefore one retry budget and one CUBIC controller.

    Read more in the [Shield](../resilience/shield.md) docs.
    """

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"key_template"}
    )
    """The key template, because a new one moves every stored copy."""

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                "Registration name of the Shield instance. Appears in "
                "logs, metrics, and PEP 678 notes attached on give-up."
            ),
        ],
        *,
        when: Annotated[
            WhenInput | None,
            Doc(
                "Outcome filter naming the errors that count as transient. "
                "Pass a [`Match`][grelmicro.resilience.Match] or a "
                "shorthand (exception class, tuple, callable). Anything "
                "else goes straight to recovery. `TimeoutError` always "
                "counts. Required unless the value comes from env."
            ),
        ] = None,
        max_rate: Annotated[
            PositiveFloat | None,
            Doc(
                "Optional hard ceiling on the adaptive bucket's rate "
                "in tokens per second."
            ),
        ] = None,
        cache: Annotated[  # noqa: ANN401
            Any,
            Doc(
                "Optional cache instance read on give-up and written "
                "fire-and-forget on success."
            ),
        ] = None,
        cache_key: Annotated[
            Callable[..., str] | None,
            Doc(
                "Optional callable returning the cache key for a call. "
                "Defaults to "
                '`f"{name}:{module}.{qualname}:{stable_hash(args, kwargs)}"`, '
                "where `module` and `qualname` name the function. Use it "
                "for the fully dynamic case. For a key rendered from the "
                "arguments, pass `key_template` instead. Passing both "
                "raises `TypeError`."
            ),
        ] = None,
        key_template: Annotated[
            str | None,
            Doc(
                "Optional cache key template rendered from the call's "
                'arguments, so `key_template="user:{user_id}"` keys the '
                "copy under `user:42` for a call with `user_id=42`. A "
                "literal template with no placeholders keys every call "
                "under the same string. Passing both `cache_key` and "
                "`key_template` raises `TypeError`."
            ),
        ] = None,
        fallback: Annotated[
            Callable[[BaseException], Any]
            | Callable[[BaseException], Awaitable[Any]]
            | None,
            Doc(
                "Optional callable invoked on give-up when the cache "
                "path returns nothing. Receives the underlying exception."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. Defaults to the "
                "process-wide `GREL_ENV_LOAD` flag. "
                "Pass False when the values here are the whole "
                "truth, because env reads fill every field not passed."
            ),
        ] = None,
        time_source: Annotated[
            Callable[[], float] | None,
            Doc("Monotonic clock for tests. Defaults to `time.monotonic`."),
        ] = None,
        random_source: Annotated[
            Callable[[], float] | None,
            Doc(
                "Uniform `[0, 1)` random function for backoff jitter. "
                "Defaults to `random.random`."
            ),
        ] = None,
    ) -> None:
        """Initialize the Shield instance with the `api` profile by default.

        Raises:
            TypeError: If both `cache_key` and `key_template` are given.
            SettingsValidationError: If a value fails validation, such as
                a `key_template` that cannot be read or reads a positional
                field.
        """
        self._setup(
            name=name,
            config=_build_config(
                name,
                profile="api",
                when=when,
                max_rate=max_rate,
                cache=cache,
                cache_key=cache_key,
                key_template=key_template,
                fallback=fallback,
                env_load=env_load,
            ),
            time_source=time_source,
            random_source=random_source,
            register=True,
        )

    def _setup(
        self,
        *,
        name: str,
        config: _BaseShieldConfig,
        time_source: Callable[[], float] | None,
        random_source: Callable[[], float] | None,
        register: bool = False,
    ) -> None:
        """Wire the resolved config and helpers onto the instance.

        Registers the instance for external reload under its
        name-as-namespace prefix when `register` is true. The declarative
        `from_config` path passes `register=False` and stays static.
        """
        self._name = name
        # One mapping per outcome, bound once, so the cache write that
        # rides along with every call emits without building a dict.
        self._cache_attrs: dict[str, dict[str, Any]] = {
            outcome: {
                "grelmicro.shield.name": name,
                "grelmicro.outcome": outcome,
            }
            for outcome in ("success", "error")
        }
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        if register:
            self._track_reconfigure(default_env_prefix("SHIELD", name))
        self._time = time_source or monotonic
        self._random = random_source or random.random
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._cache_error_logged_at: float | None = None
        self._keyless_methods: list[Callable[..., Any]] = []
        self._state = self._build_state(config)

    @property
    def name(self) -> str:
        """Return the Shield instance name."""
        return self._name

    @classmethod
    def from_config(
        cls,
        name: Annotated[str, Doc("Name of the Shield instance.")],
        config: Annotated[
            _BaseShieldConfig,
            Doc("The pre-built Shield profile configuration."),
        ],
        *,
        time_source: Annotated[
            Callable[[], float] | None,
            Doc("Monotonic clock for tests. Defaults to `time.monotonic`."),
        ] = None,
        random_source: Annotated[
            Callable[[], float] | None,
            Doc(
                "Uniform `[0, 1)` random function for backoff jitter. "
                "Defaults to `random.random`."
            ),
        ] = None,
    ) -> Self:
        """Construct a `Shield` from a name and a pre-built profile config."""
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            name=name,
            config=config,
            time_source=time_source,
            random_source=random_source,
        )
        return instance

    @classmethod
    def internal(
        cls,
        name: Annotated[str, Doc("Name of the Shield instance.")],
        *,
        when: WhenInput | None = None,
        max_rate: PositiveFloat | None = None,
        cache: Any = None,  # noqa: ANN401
        cache_key: Callable[..., str] | None = None,
        key_template: str | None = None,
        fallback: Callable[[BaseException], Any]
        | Callable[[BaseException], Awaitable[Any]]
        | None = None,
    ) -> Self:
        """Construct a Shield with the `internal` profile."""
        return cls._make(
            name=name,
            profile="internal",
            when=when,
            max_rate=max_rate,
            cache=cache,
            cache_key=cache_key,
            key_template=key_template,
            fallback=fallback,
        )

    @classmethod
    def api(
        cls,
        name: Annotated[str, Doc("Name of the Shield instance.")],
        *,
        when: WhenInput | None = None,
        max_rate: PositiveFloat | None = None,
        cache: Any = None,  # noqa: ANN401
        cache_key: Callable[..., str] | None = None,
        key_template: str | None = None,
        fallback: Callable[[BaseException], Any]
        | Callable[[BaseException], Awaitable[Any]]
        | None = None,
    ) -> Self:
        """Construct a Shield with the `api` profile (the default)."""
        return cls._make(
            name=name,
            profile="api",
            when=when,
            max_rate=max_rate,
            cache=cache,
            cache_key=cache_key,
            key_template=key_template,
            fallback=fallback,
        )

    @classmethod
    def slow(
        cls,
        name: Annotated[str, Doc("Name of the Shield instance.")],
        *,
        when: WhenInput | None = None,
        max_rate: PositiveFloat | None = None,
        cache: Any = None,  # noqa: ANN401
        cache_key: Callable[..., str] | None = None,
        key_template: str | None = None,
        fallback: Callable[[BaseException], Any]
        | Callable[[BaseException], Awaitable[Any]]
        | None = None,
    ) -> Self:
        """Construct a Shield with the `slow` profile."""
        return cls._make(
            name=name,
            profile="slow",
            when=when,
            max_rate=max_rate,
            cache=cache,
            cache_key=cache_key,
            key_template=key_template,
            fallback=fallback,
        )

    @classmethod
    def _make(
        cls,
        *,
        name: str,
        profile: _Profile,
        when: WhenInput | None,
        max_rate: PositiveFloat | None,
        cache: Any,  # noqa: ANN401
        cache_key: Callable[..., str] | None,
        key_template: str | None,
        fallback: Callable[..., Any] | None,
        env_load: bool | None = None,
    ) -> Self:
        """Build a Shield with the preset named by the calling factory.

        Values still resolve from the environment when the gate is on, the
        same way every other pattern's factory behaves.
        """
        config = _build_config(
            name,
            profile=profile,
            when=when,
            max_rate=max_rate,
            cache=cache,
            cache_key=cache_key,
            key_template=key_template,
            fallback=fallback,
            env_load=env_load,
        )
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            name=name,
            config=config,
            time_source=None,
            random_source=None,
            register=True,
        )
        return instance

    # ------------------------------------------------------------------ run

    async def run(
        self,
        fn: Annotated[
            Callable[..., Awaitable[Any]],
            Doc("Async callable to invoke under this Shield."),
        ],
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """Run `fn(*args, **kwargs)` through this Shield instance.

        Raises:
            TypeError: If `fn` is a generator function or is not async.
            ValueError: If a cache is set and `key_template` names a
                parameter `fn` does not take. `fn` does not run.
        """
        if not is_async_callable(fn):
            if is_generator(fn):
                raise TypeError(generator_message(fn, f"Shield {self._name!r}"))
            msg = (
                "Shield.run requires an async callable. "
                f"Got {fn!r}. Wrap sync code in asyncio.to_thread(...)."
            )
            raise TypeError(msg)
        template = self._state.key_template
        if template is not None and self._state.config.cache is not None:
            template.renderer(fn)
        return await self._execute(fn, args, kwargs)

    def __call__[**P, R](
        self,
        fn: Annotated[
            Callable[P, Awaitable[R]],
            Doc("Async function to decorate."),
        ],
    ) -> Callable[P, Awaitable[R]]:
        """Decorate `fn` so each call runs through this Shield.

        Raises:
            TypeError: If `fn` is a generator function or is not async,
                or a registrar already holds it, so this would wrap
                direct calls alone.
            ValueError: If `key_template` names a parameter `fn` does
                not take.
        """
        refuse_registered(fn, f"Shield {self._name!r}")
        if not is_async_callable(fn):
            refuse_generator(fn, f"Shield {self._name!r}")
            msg = (
                "Shield only decorates async functions. "
                f"Got {fn!r}. Wrap sync code in asyncio.to_thread(...)."
            )
            raise TypeError(msg)
        state = self._state
        if state.key_template is not None:
            state.key_template.renderer(fn)
        elif takes_self(fn):
            self._keyless_methods.append(fn)
            self._warn_keyless_methods(state.config)

        @functools.wraps(fn)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            return await self._execute(fn, args, kwargs)

        return wrapper

    # ------------------------------------------------------------- internals

    async def _execute(  # noqa: C901
        self,
        fn: Callable[..., Awaitable[Any]],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:  # noqa: ANN401
        state = self._state
        started = self._time()
        retries_consumed = 0
        attempt = 0
        last_exc: BaseException | None = None
        give_up_reason = _GIVE_UP_ATTEMPTS
        while attempt < _MAX_ATTEMPTS:  # pragma: no branch
            attempt += 1
            await state.adaptive_gate.acquire()
            timeout = state.timeout_estimator.estimate()
            call_started = self._time()
            try:
                async with asyncio.timeout(timeout):
                    result = await fn(*args, **kwargs)
            except BaseException as exc:
                # ResilienceError propagates immediately. No retry, no
                # CUBIC update, no cache or fallback recovery, no PEP
                # 678 note. Matches the BaseException-outside-Exception
                # treatment in the classification table.
                if isinstance(exc, ResilienceError):
                    raise
                # BaseException outside Exception (CancelledError,
                # KeyboardInterrupt, SystemExit) propagates immediately.
                if not isinstance(exc, Exception):
                    raise
                last_exc = exc
                # Non-retryable Exception: surface unchanged.
                if not state.transient(Outcome.from_exception(exc)):
                    give_up_reason = _GIVE_UP_NON_RETRY
                    break
                # Retryable slow-down: shrink CUBIC, try the budget.
                state.adaptive_gate.on_slow_down()
                if attempt >= _MAX_ATTEMPTS:
                    give_up_reason = _GIVE_UP_ATTEMPTS
                    break
                allowed = await state.retry_budget.try_acquire()
                if not allowed:
                    logger.debug(
                        "shield %s: retry budget exhausted", self._name
                    )
                    give_up_reason = _GIVE_UP_BUDGET
                    break
                retries_consumed += 1
                delay = self._backoff_for(state, attempt)
                if delay > 0:  # pragma: no branch
                    await sleep(delay)
                continue
            else:
                latency = self._time() - call_started
                state.timeout_estimator.record(latency)
                state.adaptive_gate.on_success()
                if retries_consumed == 0:
                    await state.retry_budget.refund(1)
                else:
                    await state.retry_budget.refund(retries_consumed)
                if state.config.cache is not None:
                    self._fire_and_forget_cache_set(
                        state, fn, args, kwargs, result
                    )
                return result
        # Give-up path: try cache, then fallback, then re-raise with note.
        elapsed = self._time() - started
        note = (
            f"shield: {give_up_reason} after {attempt}/{_MAX_ATTEMPTS} "
            f"attempts in {elapsed:.2f}s ({state.config.profile_name} profile)"
        )
        return await self._handle_give_up(
            state, fn, args, kwargs, last_exc, note
        )

    def _backoff_for(self, state: _State, attempt_number: int) -> float:
        """Return the sleep delay before retry `attempt_number`."""
        # `attempt_number` is the just-failed attempt index (1..N). The
        # retry index `i` used by the formula starts at 1 for the first
        # retry, which is the same value.
        config = state.config
        cap = config.backoff_cap
        scale = config.backoff_scale
        ceiling = min(scale * (2 ** (attempt_number - 1)), cap)
        return self._random() * ceiling

    async def _handle_give_up(
        self,
        state: _State,
        fn: Callable[..., Awaitable[Any]],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        exc: BaseException | None,
        note: str,
    ) -> Any:  # noqa: ANN401
        # 1. Cache lookup.
        config = state.config
        cache = config.cache
        if cache is not None:
            key = ""
            try:
                # Built inside the guard: a key that cannot be built is a
                # cache that cannot be read, not a reason to drop the
                # recovery paths below.
                key = self._compute_key(state, fn, args, kwargs)
                value = await cache.get(key)
            except Exception as error:  # noqa: BLE001 - reported, never propagated
                # Same broken-cache condition the write path reports, and it
                # matters more here: this is the give-up path, so a silent
                # read failure means no fallback at the moment it is needed.
                _emit.incr(
                    "grelmicro.shield.cache_reads",
                    {
                        **self._cache_attrs["error"],
                        "error.type": type(error).__name__,
                    },
                    unit="{read}",
                )
                self._report_cache_error(key, type(error).__name__, read=True)
                value = None
            else:
                _emit.incr(
                    "grelmicro.shield.cache_reads",
                    self._cache_attrs["success"],
                    unit="{read}",
                )
            if value is not None:
                return value
        # 2. Fallback callable.
        if config.fallback is not None and exc is not None:
            return await _maybe_await(config.fallback(exc))
        # 3. Re-raise with PEP 678 note.
        if exc is None:  # pragma: no cover  # defensive
            msg = "Shield give-up without an exception"
            raise RuntimeError(msg)
        exc.add_note(note)
        raise exc

    def _compute_key(
        self,
        state: _State,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> str:
        """Compute the cache key for one call."""
        custom = state.config.cache_key
        if custom is not None:
            return custom(*args, **kwargs)
        if state.key_template is not None:
            return state.key_template.renderer(fn)(args, kwargs)
        return default_cache_key(self._name, fn, args, kwargs)

    def _fire_and_forget_cache_set(
        self,
        state: _State,
        fn: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        value: Any,  # noqa: ANN401
    ) -> None:
        """Write the successful return value to the cache without awaiting.

        The task is tracked in `self._pending_tasks` so the event loop
        retains a strong reference and cannot garbage-collect the task
        mid-execution. The done callback removes the entry.
        """
        cache = state.config.cache
        if cache is None:  # pragma: no cover
            return
        try:
            key = self._compute_key(state, fn, args, kwargs)
        except Exception as error:  # noqa: BLE001 - reported, never propagated
            # The call already ran and succeeded, so a key that cannot be
            # built fails the write it rides along with, never the call.
            _emit.incr(
                "grelmicro.shield.cache_writes",
                {
                    **self._cache_attrs["error"],
                    "error.type": type(error).__name__,
                },
                unit="{write}",
            )
            self._report_cache_error("", type(error).__name__)
            return
        task = asyncio.create_task(
            _safe_cache_set(
                cache,
                key,
                value,
                self._report_cache_error,
                self._cache_attrs,
            )
        )
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    def _report_cache_error(
        self, _key: str, error_type: str, *, read: bool = False
    ) -> None:
        """Warn about a failing cache, at most once per interval.

        The counters record every failed read and write. This log exists to
        name the error once, not once per request. It never names the key, which a
        custom `cache_key` can build from a secret. `read` reports a
        failed lookup on give-up instead of a failed write.
        """
        now = self._time()
        last = self._cache_error_logged_at
        if last is not None and (now - last) < _CACHE_ERROR_LOG_INTERVAL:
            return
        self._cache_error_logged_at = now
        if read:
            logger.warning(
                "Shield %r cache read failed with %s, so the give-up served "
                "no cached copy. Further failures are counted on "
                "grelmicro.shield.cache_reads and logged at most every %.0fs.",
                self.name,
                error_type,
                _CACHE_ERROR_LOG_INTERVAL,
            )
            return
        logger.warning(
            "Shield %r cache write failed with %s, there will be no fallback "
            "copy to serve. Further failures are counted on "
            "grelmicro.shield.cache_writes and logged at most every %.0fs.",
            self.name,
            error_type,
            _CACHE_ERROR_LOG_INTERVAL,
        )

    async def _apply_reconfigure(self, new_config: _BaseShieldConfig) -> None:
        """Rebuild derived state from `new_config`.

        Swaps `self._state` to a fresh `_State` carrying new helpers.
        In-flight calls keep their captured snapshot end-to-end.

        Raises:
            SettingsValidationError: If `new_config` changes
                `key_template`, which every decorated function was
                checked against.
        """
        current = self._config.key_template
        if new_config.key_template != current:
            msg = (
                f"Shield {self._name!r} key_template is immutable and cannot "
                f"change ({current!r} -> {new_config.key_template!r}). "
                "Reuse the existing key_template on the new config."
            )
            raise SettingsValidationError(msg)
        self._state = self._build_state(new_config)
        self._warn_keyless_methods(new_config)

    def _warn_keyless_methods(self, config: _BaseShieldConfig) -> None:
        """Warn once for each method this Shield keys on the default key.

        A method that takes `self`, decorated with no `key_template`, is
        keyed on the default key while `config` has a cache and no
        `cache_key`. Each such method warns the first time that holds,
        reported at the first line outside grelmicro.
        """
        if config.cache is None or config.cache_key is not None:
            return
        methods, self._keyless_methods = self._keyless_methods, []
        for fn in methods:
            _warn_method_key(fn)

    def _build_state(self, config: _BaseShieldConfig) -> _State:
        """Build a fresh `_State` with helpers wired to `config`."""
        cap = config.max_rate or config.max_rate_cap_default
        return _State(
            config=config,
            transient=Match.exception(TimeoutError) | config.when,
            retry_budget=_RetryBudget(capacity=config.max_consecutive_failures),
            adaptive_gate=_AdaptiveGate(
                initial_max_rate=config.initial_max_rate,
                capacity=config.adaptive_burst_capacity,
                min_rate_floor=config.min_rate_floor,
                max_rate_cap=cap,
                time_source=self._time,
            ),
            timeout_estimator=_TimeoutEstimator(
                initial_timeout=config.initial_timeout,
                clamp_min=config.timeout_clamp_min,
                clamp_max=config.timeout_clamp_max,
            ),
            key_template=(
                KeyTemplate(config.key_template, KEY_TEMPLATE)
                if config.key_template is not None
                else None
            ),
        )
