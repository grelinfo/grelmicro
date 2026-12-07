"""Cached Decorator."""

import asyncio
import contextlib
import contextvars
import functools
import inspect
import json
import logging
import math
import random
import threading
import time
from collections import OrderedDict
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Sequence,
)
from datetime import timedelta
from typing import (
    Annotated,
    Any,
    NamedTuple,
    ParamSpec,
    Protocol,
    TypeVar,
    cast,
    overload,
)

from typing_extensions import Doc

from grelmicro._async import (
    is_async_callable,
    on_backend_loop,
    raise_backend_not_open,
    raise_event_loop_deadlock,
    run_in_thread,
)
from grelmicro._duration import check_duration
from grelmicro._key_checks import (
    KeyFunction,
    check_key_choice,
    check_template_fields,
    template_fields,
)
from grelmicro._wrapping import refuse_registered
from grelmicro.cache._key import make_cache_key
from grelmicro.cache._stampede import (
    AsyncStampedeGuard,
    Fold,
    check_fold,
    compute_with_stampede,
    stream_with_stampede,
)
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.serializers import PickleSerializer
from grelmicro.cache.ttl import (
    _XFETCH_SUFFIX,
    CacheInfo,
    TTLCache,
    _stored_key,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.metrics import _emit
from grelmicro.metrics._naming import callable_name, unwrap_callable
from grelmicro.types import BackendScope

# Decorator factories cannot use PEP 695 cleanly: the inner
# ``decorator`` would inherit ``cached``'s type parameters instead
# of being fresh-generic per decoration site. Module-level
# ``ParamSpec``/``TypeVar`` is the working pattern.
P = ParamSpec("P")
R = TypeVar("R")
T = TypeVar("T")


class CachedFunction(Protocol[P, R]):
    """A function wrapped by `@cached`.

    Calling it reads through the cache. The helpers alongside it act on
    the whole `TTLCache` backing the function, not on one entry.
    """

    __wrapped__: Callable[P, R]
    """The undecorated function."""

    __name__: str
    """The undecorated function's name."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Return the cached result, computing it on a miss."""
        ...

    def refresh(self, *args: P.args, **kwargs: P.kwargs) -> R:
        """Recompute for these arguments, store the result, and return it.

        Skips the read, so a live entry is replaced rather than served.
        Use it for a caller-driven refresh, such as an endpoint honouring
        `Cache-Control: no-cache`.

        Each caller recomputes, so a refresh never returns a value
        computed before the call started. Under the default `lock`,
        refreshes for one key also serialize, within the process and,
        with `lock="host"` or `lock="cluster"`, through the app's lock
        backend. An error
        propagates, even under `stale_ttl`, because a caller asking for
        fresh data is not served the value it asked to bypass.

        A result the `skip` predicate rejects is not stored, so the
        previous entry stays and keeps being served.

        Accessed on an instance, call it as `Class.method.refresh(obj,
        ...)`. Attribute access on a bound method does not bind `self`
        for the helper.

        Returns a coroutine for an async function and the value itself
        for a sync one, matching the call it mirrors.
        """
        ...

    def cache_info(self) -> CacheInfo:
        """Return statistics for the whole cache backing this function."""
        ...

    def cache_clear(self) -> Awaitable[None]:
        """Remove every entry from the cache backing this function.

        Always a coroutine, even for a sync function, so it must be
        awaited.
        """
        ...

    def __get__(
        self,
        instance: Any,  # noqa: ANN401
        owner: Any = None,  # noqa: ANN401
        /,
    ) -> Any:  # noqa: ANN401
        """Bind as a method.

        Typed as `Any` because a signature carrying `ParamSpec` cannot
        also express descriptor binding.
        """
        ...


class CachedStream(Protocol[P, T]):
    """An async generator producer wrapped by `@cached`.

    Iterating it streams the items. On a miss they arrive live from the
    producer and the assembled list is stored once the producer runs to
    completion. On a hit the stored list is replayed. A caller that stops
    reading early stores nothing, so a truncated stream never becomes the
    entry every later caller reads.

    `collect` reads the same entry as a whole, so a streaming endpoint
    and a buffered one share one producer, one key, and one execution.
    """

    __wrapped__: Callable[P, AsyncIterator[T]]
    """The undecorated producer."""

    __name__: str
    """The undecorated producer's name."""

    def __call__(self, *args: P.args, **kwargs: P.kwargs) -> AsyncGenerator[T]:
        """Stream the items, producing them on a miss."""
        ...

    def collect(
        self, *args: P.args, **kwargs: P.kwargs
    ) -> Coroutine[Any, Any, list[T]]:
        """Return the whole sequence, producing it on a miss.

        The buffered read of the entry `__call__` streams. Both share the
        key, so whichever runs first populates it and the other serves it.
        """
        ...

    def refresh(
        self, *args: P.args, **kwargs: P.kwargs
    ) -> Coroutine[Any, Any, list[T]]:
        """Produce the sequence again, store it, and return it whole.

        Skips the read, so a live entry is replaced rather than served.
        """
        ...

    def cache_info(self) -> CacheInfo:
        """Return statistics for the whole cache backing this producer."""
        ...

    def cache_clear(self) -> Awaitable[None]:
        """Remove every entry from the cache backing this producer."""
        ...

    def __get__(
        self,
        instance: Any,  # noqa: ANN401
        owner: Any = None,  # noqa: ANN401
        /,
    ) -> Any:  # noqa: ANN401
        """Bind as a method.

        Typed as `Any` because a signature carrying `ParamSpec` cannot
        also express descriptor binding.
        """
        ...


class _CachedDecorator(Protocol):
    """The decorator `cached()` returns.

    An async generator producer becomes a `CachedStream`, and anything
    else a `CachedFunction`.
    """

    @overload
    def __call__(  # type: ignore[overload-overlap]
        self, func: Callable[P, AsyncIterator[T]], /
    ) -> CachedStream[P, T]: ...

    @overload
    def __call__(self, func: Callable[P, R], /) -> CachedFunction[P, R]: ...

    def __call__(self, func: Any, /) -> Any:
        """Wrap the decorated function."""
        ...


logger = logging.getLogger(__name__)

_SENTINEL = object()

_PER_KEY_LOCK_BUDGET = 1024


class _TagSpec(NamedTuple):
    """Tag templates plus the bound signature used to render them."""

    templates: Sequence[str]
    signature: inspect.Signature | None

    def render(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> list[str]:
        """Render the templates from the call's bound arguments.

        Each template is formatted with the bound arguments, so
        ``"user:{user_id}"`` becomes ``"user:42"``. Literal tags with no
        placeholders pass through unchanged.
        """
        if not self.templates:
            return []
        if self.signature is None:  # pragma: no cover - defensive
            return list(self.templates)
        bound = self.signature.bind(*args, **kwargs)
        bound.apply_defaults()
        return [t.format_map(bound.arguments) for t in self.templates]


# Seams rebound by tests for deterministic ``early`` behavior. ``_random``
# rolls the XFetch die; ``_now`` is the wall clock that ages entries.
_random = random.random
_now = time.time


def _evict_idle_locks_sync(
    locks: OrderedDict[str, threading.Lock],
) -> None:
    """Drop the oldest unheld entries while over the per-key budget.

    Caller must hold the per-decorator guard lock. ``threading.Lock``
    has no public ``locked()`` accessor, so we probe with a non-
    blocking ``acquire``: success means the lock was idle, and we
    release immediately so behavior is unchanged. The newest entry is
    always kept.
    """
    newest = next(reversed(locks), None)
    while len(locks) > _PER_KEY_LOCK_BUDGET:
        for stale_key, stale_lock in locks.items():
            if stale_key != newest and stale_lock.acquire(blocking=False):
                stale_lock.release()
                del locks[stale_key]
                break
        else:  # pragma: no cover - every entry currently held
            return


class _PrivateMemoryCacheAdapter(MemoryCacheAdapter):
    """Memory backend for a private `@cached(ttl=...)` cache.

    The cache is built at decoration without an app or an explicit
    `async with`, so the running event loop is captured on the first
    async access instead. `_loop` lets the sync `@cached` wrapper
    dispatch coroutines back into that loop, so a sync function reaches
    a private cache only after one async access has primed the loop.
    """

    async def get(self, *, key: str) -> bytes | None:
        """Capture the running loop on first read, then read by key."""
        if self._loop is None:
            self._loop = asyncio.get_running_loop()
        return await super().get(key=key)


def _check_cache_choice(
    cache: TTLCache | None, ttl: int | timedelta | None
) -> None:
    """Refuse both a cache and a `ttl=`, or neither.

    Raises:
        TypeError: If both or neither were passed.
    """
    if cache is not None and ttl is not None:
        msg = (
            "cached() takes either a cache or ttl=, not both. Pass a "
            "TTLCache to share a store, or ttl= for a private "
            "process-local cache."
        )
        raise TypeError(msg)
    if cache is None and ttl is None:
        msg = (
            "cached() needs a cache or a ttl=. Pass a TTLCache, or "
            "ttl= for a private process-local cache (e.g. "
            "@cached(ttl=30))."
        )
        raise TypeError(msg)


def _private_cache(
    func: Callable[..., Any], ttl: timedelta, maxsize: int
) -> TTLCache:
    """Build the process-local cache `ttl=` asks for.

    It is named after the function it serves, so one decorated function's
    hit rate is readable next to another's. Two partials of one function
    are two caches under one name, because the name comes from the
    function behind the partial. Pass a `TTLCache` to tell them apart.
    """
    return TTLCache(
        maxsize=maxsize,
        ttl=ttl,
        name=callable_name(func),
        backend=_PrivateMemoryCacheAdapter(),
        serializer=PickleSerializer(),
    )


def _check_templates(
    func: Callable[..., Any], key_template: str | None, tags: Sequence[str]
) -> None:
    """Refuse a key or tag template that no call of `func` can render.

    A key template with no opening brace is the key as written. Every tag
    is rendered.

    Raises:
        ValueError: If a template cannot be read, reads a positional
            field, or names a parameter `func` does not take.
    """
    templates = [("@cached tag template", tag) for tag in tags]
    if key_template is not None and "{" in key_template:
        templates.insert(0, ("@cached key template", key_template))
    for what, template in templates:
        fields = template_fields(template, what)
        if fields:
            parameters = inspect.signature(func).parameters
            check_template_fields(template, fields, parameters, func, what)


def _takes_self(func: Callable[..., Any]) -> bool:
    """Return whether `func` receives an instance as its first argument.

    Matches the parameter name rather than the enclosing class, because a
    `staticmethod` carries no instance and a `classmethod` receives a class,
    whose `repr()` is stable. Only an instance drags an unstable `repr()`
    into the key.
    """
    parameters = iter(inspect.signature(func).parameters.values())
    first = next(parameters, None)
    return first is not None and first.name == "self"


def _report_a_bound_method(
    func: Callable[..., Any], *, keyed: bool, private: bool
) -> None:
    """Log a method bound to an instance, which the default key leaves out.

    Two instances wrapped on one cache then share every entry. A method
    bound to a class is not logged, because a class is the same object
    for every caller. Nor is one with its own key, or one on a private
    cache, which serves that one bound method only.
    """
    if keyed or private:
        return
    target = unwrap_callable(func)
    if not inspect.ismethod(target) or isinstance(target.__self__, type):
        return
    logger.warning(
        "@cached on the bound method %s uses the default key, which leaves "
        "out the instance it is bound to. Two instances wrapped on one "
        "cache then share every entry. Pass key= or key_template= to name "
        "what identifies the entry, for example key_template='user:{user_id}'.",
        callable_name(func),
    )


def cached(  # noqa: PLR0913, C901
    cache: Annotated[
        TTLCache | None,
        Doc(
            """
            The TTLCache instance to store results in.

            Omit it and pass `ttl=` instead for the plain memoize case.
            The decorator then builds a private process-local
            `TTLCache` on a `MemoryCacheAdapter` owned by this
            function. That private cache never resolves the active app,
            so its entries live only in this process and are not shared
            across replicas. Pass a `TTLCache` when you want a shared
            backend, tag invalidation, or to reuse one cache across
            functions.
            """,
        ),
    ] = None,
    *,
    ttl: Annotated[
        int | timedelta | None,
        Doc(
            """
            TTL for the private process-local cache, in whole seconds or
            as a `timedelta`. A float is refused.

            Only valid when `cache` is omitted. It builds a private
            `TTLCache(maxsize=maxsize, ttl=ttl)` on a
            `MemoryCacheAdapter` for plain in-process memoization
            (the `functools.lru_cache` case). To share results across
            replicas, pass a `TTLCache` instead. Passing both `cache`
            and `ttl` raises `TypeError`.
            """,
        ),
    ] = None,
    maxsize: Annotated[
        int,
        Doc(
            """
            Maximum number of entries in the private process-local
            cache. `0` (the default) means unlimited. Only used when
            `cache` is omitted and `ttl` is given.
            """,
        ),
    ] = 0,
    key: Annotated[
        KeyFunction | None,
        Doc(
            """
            Derive the cache key from the call. Receives
            ``(func, args, kwargs)`` and returns the key string. Use it
            for the fully dynamic case. For a key rendered from the
            arguments, pass `key_template=` instead. A string raises
            `TypeError`, and so does passing both `key` and
            `key_template`. A `key` function fully determines the key,
            so `typed` does not apply.
            """,
        ),
    ] = None,
    key_template: Annotated[
        str | None,
        Doc(
            """
            Cache key template rendered from the call's arguments, so
            ``key_template="user:{user_id}"`` keys the entry under
            ``user:42`` for a call with ``user_id=42``. A literal template
            with no placeholders keys every call under the same string.
            Use it instead of the default argument-repr key when you want
            a stable, readable key. A template fully determines the key,
            so `typed` does not apply. Passing both `key` and
            `key_template` raises `TypeError`.
            """,
        ),
    ] = None,
    skip: Annotated[
        Callable[[Any], bool] | None,
        Doc(
            """
            Optional predicate receiving the function result. When
            it returns ``True`` the result is **not** cached.
            """,
        ),
    ] = None,
    typed: Annotated[
        bool,
        Doc(
            """
            If ``True``, arguments of different types are cached
            separately (e.g. ``3`` vs ``3.0``).
            """,
        ),
    ] = False,
    lock: Annotated[
        BackendScope | None,
        Doc(
            """
            How far concurrent misses on one key share a single call of
            the function.

            - ``"process"`` (default): misses fold in the process, with no
              lock backend call. Each replica still calls the function once.
            - ``"host"`` or ``"cluster"``: misses fold in the process, then
              through the lock backend of the app's `Coordination`, so one
              call serves every process the backend reaches. The backend
              has to reach that far, and its absence raises
              `OutOfContextError`. A lock backend that fails is logged,
              and the misses fold in the process only.
            - ``None``: no folding. Every concurrent miss calls the
              function.
            """,
        ),
    ] = "process",
    early: Annotated[
        float | None,
        Doc(
            """
            Probabilistic early refresh (XFetch). A float in ``[0, 1)``.
            When a cached entry is read inside the last ``early``
            fraction of its TTL, the call may roll a die and, on success,
            schedule a background recompute while still returning the
            cached value. The hottest keys then refresh before they
            expire, so no caller ever blocks on a cold miss.

            Costs one extra recompute per refresh. Leave ``None`` to
            disable.
            """,
        ),
    ] = None,
    stale_ttl: Annotated[
        int | timedelta | None,
        Doc(
            """
            Serve-stale-on-error budget, in whole seconds or as a
            `timedelta`. A float is refused. When set, each cached result
            is also kept as a fallback copy for ``ttl + stale_ttl``. If a
            later recompute (on a miss) raises, the most recent value is
            served instead of propagating the error, for up to
            ``stale_ttl`` past its TTL. A flaky upstream then degrades to
            slightly stale data instead of an error storm.

            Composes with ``lock`` and ``early``. Leave ``None`` to
            propagate errors as usual.
            """,
        ),
    ] = None,
    tags: Annotated[
        Sequence[str],
        Doc(
            """
            Tags to associate with each cached result. Each tag is a
            template rendered from the call's arguments, so
            ``tags=["users", "user:{user_id}"]`` tags the entry with
            both ``users`` and ``user:42`` for a call with
            ``user_id=42``. Literal tags with no placeholders pass
            through unchanged. Invalidate every entry sharing a tag at
            once with ``cache.delete_tags(...)``.
            """,
        ),
    ] = (),
) -> _CachedDecorator:
    """Cache decorator for async functions, and for sync functions with a cache.

    Automatically detects whether the decorated function is sync or
    async and wraps it accordingly. The ``ttl=`` form supports async
    functions only and raises ``TypeError`` on a ``def``, because the
    private cache it builds has no event loop for a sync wrapper. Pass a
    ``TTLCache`` to cache a sync function.

    An async generator producer is wrapped as a
    [`CachedStream`][grelmicro.cache.CachedStream]: iterating it streams
    the items and stores the assembled list once the producer completes,
    and `collect()` reads that same entry whole. A sync generator is not
    supported and raises.

    The decorated function exposes ``refresh()``, which recomputes for
    the given arguments and overwrites the stored entry, plus
    ``cache_info()`` and ``cache_clear()``. The last two act on the whole
    `TTLCache`, so on a cache shared between functions they report and
    clear every function's entries, not only this one's.
    ``cache_clear()`` is always a coroutine (must be awaited).

    Pass a ``TTLCache`` as ``cache`` to share one store across
    functions, invalidate by tag, or override it in tests. For the
    plain memoize case, omit ``cache`` and pass ``ttl=`` instead. The
    decorator then builds a private process-local cache for this
    function alone.

    Raises:
        TypeError: If both ``cache`` and ``ttl`` are given, if neither is
            given, if ``key`` is a string, if both ``key`` and
            ``key_template`` are given, if the decorated function is a
            sync generator, or if the ``ttl=`` form decorates a sync
            function.
        ValueError: If ``key_template`` or a tag template cannot be
            read, reads a positional field, or names a parameter the
            decorated function does not take.
        SettingsValidationError: If ``lock`` is not a backend scope or
            ``None``, if ``lock`` reaches past the process with ``ttl=``,
            if ``early`` is outside ``[0, 1)``, or if ``ttl`` or
            ``stale_ttl`` is a float, not positive, or over 100 years.

    Returns:
        A decorator that caches function results.
    """
    check_key_choice(key, key_template)
    is_private_cache = cache is None
    _check_cache_choice(cache, ttl)
    scope = check_fold(lock)
    if is_private_cache and scope in {"host", "cluster"}:
        msg = (
            f"@cached(ttl=..., lock={scope!r}) keeps its entries in one "
            "process, so folding misses across processes buys nothing. "
            "Pass a TTLCache the app shares to fold across processes, or "
            "leave lock='process'."
        )
        raise SettingsValidationError(msg)
    if early is not None and not 0 <= early < 1:
        msg = "early= must be a float in [0, 1)"
        raise SettingsValidationError(msg)
    try:
        private_ttl = check_duration(ttl, "ttl") if ttl is not None else None
        stale_duration = (
            check_duration(stale_ttl, "stale_ttl")
            if stale_ttl is not None
            else None
        )
    except ValueError as error:
        raise SettingsValidationError(str(error)) from None

    def decorator(
        func: Callable[P, R],
    ) -> Any:  # noqa: ANN401
        refuse_registered(func, "@cached")
        resolved_cache = (
            # `ttl` is set exactly when no cache was passed, which
            # `_check_cache_choice` has already enforced.
            _private_cache(func, private_ttl, maxsize)
            if private_ttl is not None
            else cast("TTLCache", cache)
        )
        if inspect.isgeneratorfunction(func):
            name = getattr(func, "__qualname__", repr(func))
            msg = (
                f"@cached does not support the sync generator {name}. A "
                f"generator yields its items once, so a cached one would "
                f"replay as empty. Make it an async generator to stream "
                f"from the cache, or return a list to cache it whole."
            )
            raise TypeError(msg)
        _report_a_bound_method(
            func,
            keyed=key is not None or key_template is not None,
            private=is_private_cache,
        )
        if key is None and key_template is None and _takes_self(func):
            name = getattr(func, "__qualname__", repr(func))
            msg = (
                f"@cached on {name} needs an explicit key= or key_template=, "
                f"because the default key is built from repr() of every "
                f"argument, and here that includes self. Two instances "
                f"whose repr matches then share one entry, and a default "
                f"repr carries a memory address, so the key changes on "
                f"every restart. Name what identifies the entry, for "
                f"example key_template='user:{{user_id}}'."
            )
            raise TypeError(msg)
        is_async_gen_func = inspect.isasyncgenfunction(func)
        is_async_func = is_async_callable(func) or is_async_gen_func
        if is_private_cache and not is_async_func:
            msg = (
                "@cached(ttl=...) supports async functions only: the "
                "private cache has no event loop for a sync wrapper. "
                "Pass a TTLCache opened by the app, or use "
                "functools.lru_cache for pure sync memoization."
            )
            raise TypeError(msg)
        _check_templates(func, key_template, tags)
        fold = _declared_fold(func, scope)
        tag_spec = _TagSpec(tags, inspect.signature(func) if tags else None)
        resolved_key_function = key
        if key_template is not None and "{" in key_template:
            key_spec = _TagSpec((key_template,), inspect.signature(func))

            def resolved_key_function(
                _func: Callable[..., Any],
                args: tuple[Any, ...],
                kwargs: dict[str, Any],
            ) -> str:
                return key_spec.render(args, kwargs)[0]
        elif key_template is not None:

            def resolved_key_function(
                _func: Callable[..., Any],
                _args: tuple[Any, ...],
                _kwargs: dict[str, Any],
            ) -> str:
                return key_template

        if is_async_gen_func:
            wrapper = _build_async_gen_wrapper(
                func,
                resolved_cache,
                resolved_key_function,
                skip,
                typed=typed,
                fold=fold,
                early=early,
                stale_ttl=stale_duration,
                tag_spec=tag_spec,
            )
        elif is_async_func:
            wrapper = _build_async_wrapper(
                func,
                resolved_cache,
                resolved_key_function,
                skip,
                typed=typed,
                fold=fold,
                early=early,
                stale_ttl=stale_duration,
                tag_spec=tag_spec,
            )
        else:
            wrapper = _build_sync_wrapper(
                func,
                resolved_cache,
                resolved_key_function,
                skip,
                typed=typed,
                fold=fold,
                early=early,
                stale_ttl=stale_duration,
                tag_spec=tag_spec,
            )
        wrapper.cache_info = resolved_cache.cache_info
        wrapper.cache_clear = resolved_cache.clear
        return wrapper

    return decorator


def _declared_fold(
    func: Callable[..., Any], scope: BackendScope | None
) -> Fold | None:
    """Return the fold of `func`, recorded for the backend check.

    `None` turns folding off.
    """
    if scope is None:
        return None
    fold = Fold(callable_name(func), scope)
    fold.declare()
    return fold


# --- Stampede helpers ---


def _xfetch_should_refresh(remaining: float, delta: float) -> bool:
    """Roll the Vattani XFetch die for an entry in its early window.

    ``remaining`` is the seconds left before expiry and ``delta`` is the
    last recompute duration. The entry refreshes when
    ``delta * -ln(rand) >= remaining``, so a key whose recompute is
    expensive relative to its remaining life refreshes sooner.
    """
    rand = _random() or 1.0
    return delta * -math.log(rand) >= remaining


async def _read_meta(cache: TTLCache, key: str) -> tuple[float, float] | None:
    """Return ``(written_epoch, delta)`` for an XFetch entry, or None."""
    raw = await cache._get_backend().get(  # noqa: SLF001
        key=f"{_stored_key(key)}{_XFETCH_SUFFIX}"
    )
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return float(data["w"]), float(data["d"])
    except ValueError, KeyError, TypeError:  # pragma: no cover - corrupt
        return None


async def _write_meta(
    cache: TTLCache, key: str, written: float, delta: float
) -> None:
    """Store the XFetch ``(written, delta)`` sidecar next to a value."""
    raw = json.dumps({"w": written, "d": delta}).encode()
    await cache._get_backend().set(  # noqa: SLF001
        key=f"{_stored_key(key)}{_XFETCH_SUFFIX}",
        value=raw,
        ttl=cache.config.ttl,
    )


def _due_for_early_refresh(
    meta: tuple[float, float] | None, ttl: float, early: float
) -> bool:
    """Decide whether a read should trigger a background refresh."""
    if meta is None:
        return False
    written, delta = meta
    remaining = written + ttl - _now()
    if remaining <= 0 or remaining > early * ttl:
        # Outside the early window (or already expired and refetched).
        return False
    return _xfetch_should_refresh(remaining, delta)


def _refresh_attrs(
    cache: TTLCache, error: BaseException | None
) -> dict[str, Any]:
    """Build the attributes for one `grelmicro.cache.early_refreshes` point."""
    attributes: dict[str, Any] = {
        "grelmicro.cache.name": cache.name,
        "grelmicro.outcome": "success" if error is None else "error",
    }
    if error is not None:
        attributes["error.type"] = type(error).__name__
    return attributes


# --- Stale-on-error helpers ---


async def _serve_stale_async(cache: TTLCache, key: str) -> tuple[bool, Any]:
    """Return ``(found, value)`` for a stale-reserve fallback on ``key``.

    Records ``grelmicro.cache.stale_serves`` when a fallback is served.
    """
    stale = await cache._read_stale(key, _SENTINEL)  # noqa: SLF001
    if stale is _SENTINEL:
        return False, None
    _emit.incr(
        "grelmicro.cache.stale_serves",
        cache._metric_attrs,  # noqa: SLF001
        unit="{serve}",
    )
    return True, stale


def _serve_stale_sync(cache: TTLCache, key: str, loop: Any) -> tuple[bool, Any]:  # noqa: ANN401
    """Sync variant of `_serve_stale_async`, run on the cache loop."""
    stale = _run(cache._read_stale(key, _SENTINEL), loop)  # noqa: SLF001
    if stale is _SENTINEL:
        return False, None
    _emit.incr(
        "grelmicro.cache.stale_serves",
        cache._metric_attrs,  # noqa: SLF001
        unit="{serve}",
    )
    return True, stale


# --- Async function ---


def _build_async_wrapper(  # noqa: C901
    func: Any,  # noqa: ANN401
    cache: TTLCache,
    key_function: Any,  # noqa: ANN401
    skip: Any,  # noqa: ANN401
    *,
    typed: bool,
    fold: Fold | None,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
    guard: AsyncStampedeGuard | None = None,
) -> Any:  # noqa: ANN401
    """Build async wrapper for cached decorator.

    ``guard`` is shared when a streaming producer builds its buffered
    twin, so both fold onto the same per-key lock instead of running the
    producer once each.
    """
    guard = guard if guard is not None else AsyncStampedeGuard()
    # Strong references to in-flight background refreshes. The event loop
    # holds only weak references, so a task with no other referent can be
    # collected before it finishes and would then report nothing at all.
    # Scoped to this decoration so it dies with the wrapper, rather than
    # pinning tasks from a closed loop for the life of the process.
    refresh_tasks: set[asyncio.Task[None]] = set()

    @functools.wraps(func)
    async def async_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        key = _derive_key(func, args, kwargs, key_function, typed=typed)
        result = await cache.get(key, _SENTINEL)
        if result is not _SENTINEL:
            if early is not None:
                await _maybe_refresh_async(
                    func,
                    args,
                    kwargs,
                    cache,
                    key,
                    skip,
                    early,
                    stale_ttl,
                    guard,
                    tag_spec,
                    refresh_tasks,
                )
            return result

        async def compute() -> Any:  # noqa: ANN401
            return await _compute_and_cache(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )

        if stale_ttl is None:
            return await compute_with_stampede(
                cache,
                key,
                compute,
                guard,
                fold=fold,
            )

        try:
            return await compute_with_stampede(
                cache,
                key,
                compute,
                guard,
                fold=fold,
            )
        except Exception:  # serve stale on any recompute failure
            found, value = await _serve_stale_async(cache, key)
            if found:
                return value
            raise

    async def async_refresh(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        key = _derive_key(func, args, kwargs, key_function, typed=typed)

        async def recompute() -> Any:  # noqa: ANN401
            return await _compute_and_cache(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )

        if fold is None:
            return await recompute()
        # Serialized, never folded: each caller runs the function itself,
        # so a refresh never returns a value computed before it started.
        # The locks nest in the same order as a miss, so the two never
        # deadlock against each other.
        async with await guard.get_lock(key), fold.across(key):
            return await recompute()

    wrapper: Any = async_wrapper
    wrapper.refresh = async_refresh
    return wrapper


async def _maybe_refresh_async(  # noqa: PLR0913, PLR0917
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    early: float,
    stale_ttl: timedelta | None,
    guard: AsyncStampedeGuard,
    tag_spec: _TagSpec,
    refresh_tasks: set[asyncio.Task[None]],
) -> None:
    """Schedule a background recompute when an entry is due for refresh."""
    meta = await _read_meta(cache, key)
    if not _due_for_early_refresh(
        meta, cache.config.ttl.total_seconds(), early
    ):
        return
    the_lock = await guard.get_lock(key)
    if the_lock.locked():
        # A refresh or cold miss is already computing this key.
        return

    async def refresh() -> None:
        if the_lock.locked():  # pragma: no cover - raced lock
            return
        async with the_lock:
            await _compute_and_cache(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )

    task = asyncio.create_task(refresh())
    refresh_tasks.add(task)
    task.add_done_callback(refresh_tasks.discard)
    task.add_done_callback(
        functools.partial(_report_refresh_failure, cache, callable_name(func))
    )


def _report_refresh_failure(
    cache: TTLCache, name: str, task: asyncio.Task[None]
) -> None:
    """Surface a failed background refresh instead of discarding it.

    An early refresh runs with no caller to raise into. Left silent, a
    permanently failing recompute degrades every hot key back to a cold
    miss while the cache still reports hits.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is None:
        _emit.incr(
            "grelmicro.cache.early_refreshes",
            _refresh_attrs(cache, None),
            unit="{refresh}",
        )
        return
    _emit.incr(
        "grelmicro.cache.early_refreshes",
        _refresh_attrs(cache, error),
        unit="{refresh}",
    )
    logger.warning(
        "Cache early refresh failed for %s, the entry will expire "
        "instead of refreshing",
        name,
        exc_info=error,
    )


async def _compute_and_cache(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    *,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
) -> Any:  # noqa: ANN401
    """Execute async function and store result in cache."""
    started = time.perf_counter()
    result = await func(*args, **kwargs)
    delta = time.perf_counter() - started
    if skip is None or not skip(result):
        await cache.set(
            key,
            result,
            tags=tag_spec.render(args, kwargs),
            stale_ttl=stale_ttl,
        )
        if early is not None:
            await _write_meta(cache, key, _now(), delta)
    return result


# --- Async generator producer ---


def _build_async_gen_wrapper(
    func: Any,  # noqa: ANN401
    cache: TTLCache,
    key_function: Any,  # noqa: ANN401
    skip: Any,  # noqa: ANN401
    *,
    typed: bool,
    fold: Fold | None,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
) -> Any:  # noqa: ANN401
    """Build the wrapper for an async generator producer."""
    guard = AsyncStampedeGuard()
    refresh_tasks: set[asyncio.Task[None]] = set()

    @functools.wraps(func)
    async def collector(*args: Any, **kwargs: Any) -> list[Any]:  # noqa: ANN401
        async with contextlib.aclosing(func(*args, **kwargs)) as source:
            return [item async for item in source]

    # The buffered twin drains the producer into the list the stream
    # stores, so `collect()` and `refresh()` inherit the stampede
    # folding, early refresh and stale reserve already built there.
    def producer_key(
        _: Callable[..., Any],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> str:
        """Key the buffered twin on the producer, as the stream does."""
        return _derive_key(func, args, kwargs, key_function, typed=typed)

    buffered = _build_async_wrapper(
        collector,
        cache,
        producer_key,
        skip,
        typed=typed,
        fold=fold,
        early=early,
        stale_ttl=stale_ttl,
        tag_spec=tag_spec,
        guard=guard,
    )

    @functools.wraps(func)
    async def stream_wrapper(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:  # noqa: ANN401
        key = _derive_key(func, args, kwargs, key_function, typed=typed)
        result: Any = await cache.get(key, _SENTINEL)
        if result is not _SENTINEL:
            if early is not None:
                await _maybe_refresh_async(
                    collector,
                    args,
                    kwargs,
                    cache,
                    key,
                    skip,
                    early,
                    stale_ttl,
                    guard,
                    tag_spec,
                    refresh_tasks,
                )
            for item in result:
                yield item
            return

        def produce() -> AsyncGenerator[Any]:
            return _stream_and_store(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )

        stream = stream_with_stampede(
            cache,
            key,
            produce,
            guard,
            fold=fold,
        )
        if stale_ttl is not None:
            stream = _stream_stale_on_error(stream, cache, key)
        async with contextlib.aclosing(stream) as source:
            async for item in source:
                yield item

    wrapper: Any = stream_wrapper
    wrapper.collect = buffered
    wrapper.refresh = buffered.refresh
    return wrapper


async def _stream_stale_on_error(
    stream: AsyncGenerator[Any],
    cache: TTLCache,
    key: str,
) -> AsyncGenerator[Any]:
    """Replay the stale reserve for a stream that failed at the start.

    A reserve can only stand in for a producer that failed before its
    first item. Past that the caller already holds part of the live
    sequence, and replaying a stored one would repeat what it just read,
    so the error propagates instead.
    """
    started = False
    try:
        async with contextlib.aclosing(stream) as source:
            async for item in source:
                started = True
                yield item
    except Exception:
        if started:
            raise
        found, value = await _serve_stale_async(cache, key)
        if not found:
            raise
        for item in value:
            yield item


async def _stream_and_store(
    func: Callable[..., AsyncGenerator[Any]],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    *,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
) -> AsyncGenerator[Any]:
    """Stream a producer live, storing the assembled list at the end.

    Nothing is stored until the producer is exhausted, so a caller that
    stops reading, and a producer that raises part way, both leave the
    key untouched rather than publishing a truncated sequence.
    """
    started = time.perf_counter()
    items: list[Any] = []
    async with contextlib.aclosing(func(*args, **kwargs)) as source:
        async for item in source:
            items.append(item)
            yield item
    delta = time.perf_counter() - started
    if skip is None or not skip(items):
        await cache.set(
            key,
            items,
            tags=tag_spec.render(args, kwargs),
            stale_ttl=stale_ttl,
        )
        if early is not None:
            await _write_meta(cache, key, _now(), delta)


# --- Sync function (delegates to async cache via from_thread) ---


def _build_sync_wrapper(  # noqa: C901
    func: Any,  # noqa: ANN401
    cache: TTLCache,
    key_function: Any,  # noqa: ANN401
    skip: Any,  # noqa: ANN401
    *,
    typed: bool,
    fold: Fold | None,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
) -> Any:  # noqa: ANN401
    """Build sync wrapper for cached decorator.

    The cache must be touched from the running event loop once
    (typically inside lifespan startup) before the sync wrapper can
    reach it from a worker thread.
    """
    key_locks: OrderedDict[str, threading.Lock] = OrderedDict()
    key_locks_guard = threading.Lock()

    def backend_loop() -> asyncio.AbstractEventLoop:
        """Return the event loop the cache backend captured on open."""
        loop = cache._get_backend()._loop  # noqa: SLF001
        if loop is None:
            raise_backend_not_open("The cache")
        if on_backend_loop(loop):
            raise_event_loop_deadlock(
                f"The sync `@cached` function {callable_name(func)!r}",
                "Await an async `@cached` function from async code, or run "
                "the sync one through `asyncio.to_thread(...)`.",
            )
        return loop

    def get_key_lock(key: str) -> threading.Lock:
        with key_locks_guard:
            the_lock = key_locks.get(key)
            if the_lock is None:
                the_lock = threading.Lock()
                key_locks[key] = the_lock
                _evict_idle_locks_sync(key_locks)
            else:
                key_locks.move_to_end(key)
            return the_lock

    def sync_refresh(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        key = _derive_key(func, args, kwargs, key_function, typed=typed)
        loop = backend_loop()

        def recompute() -> Any:  # noqa: ANN401
            return _compute_and_cache_sync(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                loop,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )

        if fold is None:
            return recompute()
        with get_key_lock(key):
            if fold.crosses:
                return _run(
                    _distributed_orchestrate(
                        func,
                        args,
                        kwargs,
                        cache,
                        key,
                        skip,
                        early=early,
                        stale_ttl=stale_ttl,
                        tag_spec=tag_spec,
                        fold=fold,
                        peek=False,
                    ),
                    loop,
                )
            return recompute()

    @functools.wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        key = _derive_key(func, args, kwargs, key_function, typed=typed)
        loop = backend_loop()
        result = _run(cache.get(key, _SENTINEL), loop)
        if result is not _SENTINEL:
            if early is not None:
                _maybe_refresh_sync(
                    func,
                    args,
                    kwargs,
                    cache,
                    key,
                    skip,
                    early,
                    stale_ttl,
                    loop,
                    get_key_lock,
                    tag_spec,
                )
            return result

        def miss() -> Any:  # noqa: ANN401
            if fold is None:
                return _compute_and_cache_sync(
                    func,
                    args,
                    kwargs,
                    cache,
                    key,
                    skip,
                    loop,
                    early=early,
                    stale_ttl=stale_ttl,
                    tag_spec=tag_spec,
                )

            the_lock = get_key_lock(key)
            with the_lock:
                peeked = _run(cache._peek(key, _SENTINEL), loop)  # noqa: SLF001
                if peeked is not _SENTINEL:
                    return peeked
                if fold.crosses:
                    return _run(
                        _distributed_orchestrate(
                            func,
                            args,
                            kwargs,
                            cache,
                            key,
                            skip,
                            early=early,
                            stale_ttl=stale_ttl,
                            tag_spec=tag_spec,
                            fold=fold,
                        ),
                        loop,
                    )
                return _compute_and_cache_sync(
                    func,
                    args,
                    kwargs,
                    cache,
                    key,
                    skip,
                    loop,
                    early=early,
                    stale_ttl=stale_ttl,
                    tag_spec=tag_spec,
                )

        if stale_ttl is None:
            return miss()
        try:
            return miss()
        except Exception:  # serve stale on any recompute failure
            found, value = _serve_stale_sync(cache, key, loop)
            if found:
                return value
            raise

    wrapper: Any = sync_wrapper
    wrapper.refresh = sync_refresh
    return wrapper


def _run(coro: Any, loop: Any) -> Any:  # noqa: ANN401
    """Run a coroutine on the cache's event loop from a worker thread."""
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


async def _distributed_orchestrate(  # noqa: PLR0913
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    *,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
    fold: Fold,
    peek: bool = True,
) -> Any:  # noqa: ANN401
    """Hold the cross-process fold and recompute, all in one loop task.

    The blocking function runs in an executor so it does not stall the
    loop, while the `Lock` acquire and release stay on the same task so
    ownership holds. A refresh passes `peek=False`, so it recomputes
    instead of returning an entry another caller just stored. The function
    runs in a copy of this task's context, which carries the caller's.
    """
    async with fold.across(key) as crossed:
        if peek and crossed:
            result = await cache._peek(key, _SENTINEL)  # noqa: SLF001
            if result is not _SENTINEL:
                return result
        started = time.perf_counter()
        result = await run_in_thread(None, func, *args, **kwargs)
        delta = time.perf_counter() - started
        if skip is None or not skip(result):
            await cache.set(
                key,
                result,
                tags=tag_spec.render(args, kwargs),
                stale_ttl=stale_ttl,
            )
            if early is not None:
                await _write_meta(cache, key, _now(), delta)
        return result


def _maybe_refresh_sync(  # noqa: PLR0913, PLR0917
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    early: float,
    stale_ttl: timedelta | None,
    loop: Any,  # noqa: ANN401
    get_key_lock: Callable[[str], threading.Lock],
    tag_spec: _TagSpec,
) -> None:
    """Schedule a background recompute for a sync entry due for refresh."""
    meta = _run(_read_meta(cache, key), loop)
    if not _due_for_early_refresh(
        meta, cache.config.ttl.total_seconds(), early
    ):
        return
    the_lock = get_key_lock(key)
    if not the_lock.acquire(blocking=False):
        return

    def refresh() -> None:
        try:
            _compute_and_cache_sync(
                func,
                args,
                kwargs,
                cache,
                key,
                skip,
                loop,
                early=early,
                stale_ttl=stale_ttl,
                tag_spec=tag_spec,
            )
        except Exception as error:
            _emit.incr(
                "grelmicro.cache.early_refreshes",
                _refresh_attrs(cache, error),
                unit="{refresh}",
            )
            logger.warning(
                "Cache early refresh failed for %s, the entry will "
                "expire instead of refreshing",
                callable_name(func),
                exc_info=True,
            )
        else:
            _emit.incr(
                "grelmicro.cache.early_refreshes",
                _refresh_attrs(cache, None),
                unit="{refresh}",
            )
        finally:
            the_lock.release()

    threading.Thread(
        target=refresh, daemon=True, context=contextvars.copy_context()
    ).start()


def _compute_and_cache_sync(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    cache: TTLCache,
    key: str,
    skip: Callable[[Any], bool] | None,
    loop: Any,  # noqa: ANN401
    *,
    early: float | None,
    stale_ttl: timedelta | None,
    tag_spec: _TagSpec,
) -> Any:  # noqa: ANN401
    """Execute sync function and store result in async cache."""
    started = time.perf_counter()
    result = func(*args, **kwargs)
    delta = time.perf_counter() - started
    if skip is None or not skip(result):
        _run(
            cache.set(
                key,
                result,
                tags=tag_spec.render(args, kwargs),
                stale_ttl=stale_ttl,
            ),
            loop,
        )
        if early is not None:
            _run(_write_meta(cache, key, _now(), delta), loop)
    return result


# --- Shared helpers ---


def _derive_key(
    func: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    key_function: KeyFunction | None,
    *,
    typed: bool,
) -> str:
    if key_function is not None:
        return key_function(func, args, kwargs)
    return make_cache_key(func, args, kwargs, typed=typed)
