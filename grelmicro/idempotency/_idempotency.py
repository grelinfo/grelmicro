"""Idempotency core."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ClassVar,
    Generic,
    Self,
    TypeVar,
    cast,
)

from typing_extensions import Doc

from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    resolve_config,
)
from grelmicro._environment import (
    Binding,
    falls_short,
    label,
    record,
    required_scope,
)
from grelmicro._wrapping import named
from grelmicro.cache._stampede import (
    IN_PROCESS_LOCK,
    AsyncStampedeGuard,
    _has_lock_backend,
    _stampede_lock_name,
)
from grelmicro.cache.ttl import _CACHE_PREFIX, TTLCache
from grelmicro.coordination.lock import Lock
from grelmicro.errors import _AMBIENT_SCOPE_NOTE, _AmbientMissError
from grelmicro.idempotency.config import IdempotencyConfig
from grelmicro.idempotency.errors import (
    IdempotencyConflictError,
    IdempotencyStateError,
    IdempotencyWaitTimeoutError,
)
from grelmicro.metrics import _emit
from grelmicro.types import BackendScope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

    from grelmicro.cache.serializers import CacheSerializer

T = TypeVar("T", default=Any)

_SENTINEL = object()

_FINGERPRINT_PREFIX = "fp\x1f"
"""What the storage key of a fingerprint record starts with, before the scoped key.

No response record starts with it. The `\x1f` separator is valid in a
Postgres text key.
"""

_OLD_FINGERPRINT_SUFFIX = "\x1ffp"
"""What 0.45.1 and earlier put after the scoped key of a fingerprint record.

`TTLCache` never stores a value under a key that ends with it.
"""

_FINGERPRINT_MARGIN = timedelta(seconds=1)
"""How much longer the fingerprint is kept than the response it guards."""


class Operation(Generic[T]):
    """Handle for a single idempotent operation, yielded by `Idempotency.__call__`.

    On a replay, `replayed` is True and `result()` returns the stored
    value. On a first execution, `replayed` is False and the body runs
    the work and calls `store(response)` to persist it.
    """

    def __init__(self, *, replayed: bool, response: T | None) -> None:
        """Initialize the operation handle."""
        self._replayed = replayed
        self._response = response
        self._stored: T | None = None
        self._has_store = False

    @property
    def replayed(self) -> bool:
        """Whether the key was already stored and the response replayed."""
        return self._replayed

    def result(self) -> T:
        """Return the stored response. Valid only on a replay.

        On a replay (`replayed` is True) this returns the stored value,
        so a replay branch can return it directly without a cast. On a
        first execution (`replayed` is False) no response is stored yet,
        so calling it raises `IdempotencyStateError`. Guard with
        `if op.replayed:`.
        """
        if not self._replayed:
            msg = (
                "Operation.result() is only available on a replay "
                "(replayed is True). On a first execution, run the work "
                "and call store(response)."
            )
            raise IdempotencyStateError(msg)
        return cast("T", self._response)

    def store(
        self,
        response: Annotated[
            T,
            Doc("The response to store and replay on later calls."),
        ],
    ) -> None:
        """Record the response to persist for this key.

        Called once during a first execution. The value is written when
        the block exits without an exception. Calling it on a replay is
        a no-op.
        """
        if self._replayed:
            return
        self._stored = response
        self._has_store = True


def _lift_deadline(scope: asyncio.Timeout) -> None:
    """Lift the deadline of `scope`, unless it already expired."""
    if not scope.expired():
        scope.reschedule(None)


class _Block(Generic[T]):
    """Async context manager driving one `Idempotency` key.

    On enter, reads the stored response and replays it when present.
    Otherwise it holds the single-flight lock across the block body so a
    duplicate arriving mid-flight waits and replays the stored response.
    On exit, persists the response when one was stored and no exception
    propagated, then releases the lock.
    """

    def __init__(
        self,
        idempotency: Idempotency[T],
        key: str,
        fingerprint: str | None,
        max_wait: float | None = None,
    ) -> None:
        """Initialize the block."""
        self._idempotency = idempotency
        self._key = key
        self._fingerprint = fingerprint
        self._max_wait = max_wait
        self._ttl = idempotency._config.ttl  # noqa: SLF001
        self._operation: Operation[T] | None = None
        self._local_lock: Any = None
        self._distributed_lock: Lock | None = None

    def _cache_miss(self, error: _AmbientMissError) -> _AmbientMissError:
        """Return the cache resolution miss, reworded for this idempotency."""
        name = self._idempotency.name
        if error.bound:
            msg = (
                f"Idempotency({name!r}) resolved no cache backend. Register "
                f"a Cache component in Grelmicro(uses=[...]), or pass cache=."
            )
        else:
            msg = (
                f"Idempotency({name!r}) resolved no cache backend. Pass "
                f"cache=, register a Cache component, or run the call inside "
                f"`async with micro:`. {_AMBIENT_SCOPE_NOTE}"
            )
        return _AmbientMissError(msg, key=error.key, bound=error.bound)

    async def __aenter__(self) -> Operation[T]:
        """Return an `Operation`, replaying or starting a first execution.

        Raises:
            OutOfContextError: No cache backend resolved in this scope.
                Pass `cache=`, register a `Cache` Component, or run the
                call inside `async with micro:`. `micro.install(app)`
                covers request and message handlers, and not a lifespan of
                your own. Also raised, with its own fix, when the cache
                backend is not open.
            IdempotencyWaitTimeoutError: `max_wait` elapsed while an
                execution already in flight held the single-flight lock.
        """
        try:
            replay = await self._idempotency._replay(  # noqa: SLF001
                self._key, self._fingerprint
            )
        # `_replay` resolves nothing but the cache, so a resolution miss here
        # is the cache's. Any other `OutOfContextError`, such as a backend
        # that is not open, already names its own fix and goes through.
        except _AmbientMissError as error:
            raise self._cache_miss(error) from None
        if replay is not _SENTINEL:
            _emit.incr(
                "grelmicro.idempotency.operations",
                {
                    "grelmicro.idempotency.name": self._idempotency._name,  # noqa: SLF001
                    "grelmicro.outcome": "replay",
                },
                unit="{operation}",
            )
            self._operation = Operation(replayed=True, response=replay)
            return self._operation

        guard = self._idempotency._guard  # noqa: SLF001
        try:
            async with asyncio.timeout(self._max_wait) as scope:
                deadline = scope.when()
                self._local_lock = await guard.get_lock(self._key)
                await self._local_lock.acquire()
                # `max_wait` bounds the waits for the locks only.
                _lift_deadline(scope)
                try:
                    replay = await self._idempotency._replay(  # noqa: SLF001
                        self._key, self._fingerprint
                    )
                    if replay is not _SENTINEL:
                        self._local_lock.release()
                        self._local_lock = None
                        _emit.incr(
                            "grelmicro.idempotency.operations",
                            {
                                "grelmicro.idempotency.name": self._idempotency._name,  # noqa: SLF001
                                "grelmicro.outcome": "replay",
                            },
                            unit="{operation}",
                        )
                        self._operation = Operation(
                            replayed=True, response=replay
                        )
                        return self._operation

                    if _has_lock_backend():
                        # Bound to the block only once held, so a failed or
                        # cancelled acquire never sends `_release` at a lock
                        # this block does not own.
                        lock = Lock(
                            _stampede_lock_name(
                                self._idempotency._scoped(self._key)  # noqa: SLF001
                            )
                        )
                        scope.reschedule(deadline)
                        await lock.acquire()
                        _lift_deadline(scope)
                        self._distributed_lock = lock
                        replay = await self._idempotency._replay(  # noqa: SLF001
                            self._key, self._fingerprint
                        )
                        if replay is not _SENTINEL:
                            await self._release()
                            _emit.incr(
                                "grelmicro.idempotency.operations",
                                {
                                    "grelmicro.idempotency.name": self._idempotency._name,  # noqa: SLF001
                                    "grelmicro.outcome": "replay",
                                },
                                unit="{operation}",
                            )
                            self._operation = Operation(
                                replayed=True, response=replay
                            )
                            return self._operation
                except BaseException:
                    await self._release()
                    raise
        except TimeoutError:
            if scope.expired():
                raise IdempotencyWaitTimeoutError(
                    name=self._idempotency._name,  # noqa: SLF001
                    key=self._key,
                    timeout=cast("float", self._max_wait),
                ) from None
            raise

        _emit.incr(
            "grelmicro.idempotency.operations",
            {
                "grelmicro.idempotency.name": self._idempotency._name,  # noqa: SLF001
                "grelmicro.outcome": "execute",
            },
            unit="{operation}",
        )
        self._operation = Operation(replayed=False, response=None)
        return self._operation

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Persist the stored response on success, then release the lock."""
        operation = self._operation
        try:
            if (
                exc_type is None
                and operation is not None
                and not operation._replayed  # noqa: SLF001
                and operation._has_store  # noqa: SLF001
            ):
                await self._idempotency._persist(  # noqa: SLF001
                    self._key,
                    cast("T", operation._stored),  # noqa: SLF001
                    self._fingerprint,
                    self._ttl,
                )
        finally:
            await self._release()

    async def _release(self) -> None:
        """Release the distributed and in-process locks, in that order.

        The in-process release runs even when the distributed release
        fails or is cancelled, so a key never stays locked for the life of
        the process.
        """
        try:
            if self._distributed_lock is not None:
                await self._distributed_lock.release()
                self._distributed_lock = None
        finally:
            if self._local_lock is not None:
                self._local_lock.release()
                self._local_lock = None


class _LockRequirement:
    """Stands for the lock an `Idempotency` needs, in the scope check."""


class Idempotency(Reconfigurable[IdempotencyConfig], Generic[T]):
    """Idempotency keys for safe retries of an operation.

    Each named `Idempotency` stores a response under a caller-supplied
    key for `ttl`. A repeated key within that window replays the
    stored response without running the operation again. A duplicate
    arriving while the first execution is in flight waits and receives
    the stored response, across replicas when a lock backend is
    configured and in-process otherwise. An exception in the block
    stores nothing and a later retry with the same key executes fresh.

    Storage rides the cache layer. Pass an explicit `cache` to bind a
    `TTLCache`, or leave it unset to resolve the active app's `Cache`
    component. Without either, `OutOfContextError` is raised on first
    use.

    Supports live reconfiguration via `reconfigure(new_config)`. A swap
    takes effect on the next call. In-flight calls keep the config they
    started with.

    The type parameter `T` represents the stored response type. Defaults
    to `Any` when unspecified.

    `Idempotency[Response]` stores responses with
    `PydanticSerializer(Response)` unless a `cache` or a `serializer` is
    given. Without a type parameter, responses store as JSON.
    """

    _IDEMPOTENCY_PREFIX = "idempotency"

    default_requires: ClassVar[BackendScope] = "cluster"
    """Default `requires=`: a retry replays on whichever replica it lands."""

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                """
                The idempotency namespace.

                Keys are scoped under this name, so the same key used by
                two different `Idempotency` instances does not collide.
                """,
            ),
        ],
        *,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                """
                Lifetime of a stored response, in whole seconds or as a
                `timedelta`. A float is refused.

                Default: one day. When unset and env reads are enabled (see
                `env_load` and `GREL_ENV_LOAD`), resolves from the
                environment variable
                `GREL_IDEMPOTENCY_TTL` for the default instance
                (`GREL_IDEMPOTENCY_{NAME_UPPER}_TTL` for a named one) if
                present, otherwise falls back to the `IdempotencyConfig`
                default.
                """,
            ),
        ] = None,
        fingerprint: Annotated[
            str | None,
            Doc(
                """
                Default payload fingerprint applied to every call.

                A per-call `fingerprint=` on `__call__` overrides this. A
                replay with a fingerprint different from the stored one
                raises `IdempotencyConflictError`. When None, no check.
                """,
            ),
        ] = None,
        cache: Annotated[
            TTLCache[T] | None,
            Doc(
                """
                The `TTLCache` used to store responses.

                By default, a `TTLCache` is composed internally and
                resolves the active app's `Cache` component backend.
                """,
            ),
        ] = None,
        serializer: Annotated[
            CacheSerializer[T] | type[T] | None,
            Doc(
                """
                Serialization strategy for stored responses, or a type to
                serialize with `PydanticSerializer`.

                Ignored when an explicit `cache` is given. Otherwise
                passed to the internally composed `TTLCache`. Defaults to
                the type parameter of `Idempotency[T]` when it is one
                Pydantic can adapt, and to `JsonSerializer` otherwise.
                """,
            ),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc(
                """
                The smallest scope the cache backend must reach:
                `"process"`, `"host"` or `"cluster"`. Defaults to
                `"cluster"`, so a retry finds the stored response on
                whichever replica it lands. Lower it to declare a
                single-process or single-host deployment. Checked when the
                app opens, see
                [the backend check](../deployment.md#the-backend-check).
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str | None,
            Doc(
                """
                Override the auto-derived environment variable prefix.

                Default: `GREL_IDEMPOTENCY_` for the default instance,
                `GREL_IDEMPOTENCY_{NAME_UPPER}_` for a named one.
                """,
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                """
                Whether to read environment variables.

                When None (the default), follow the process-wide
                `GREL_ENV_LOAD` flag. Pass True or False to override the
                flag for this construction.

                Pass False when the values here are the whole truth.
                Env reads fill every field not passed, so a config
                half taken from somewhere else silently gets the rest
                from the environment.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the idempotency namespace."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "IDEMPOTENCY", name, env_prefix
        )
        config = resolve_config(
            IdempotencyConfig,
            explicit=None,
            kwargs={"ttl": ttl},
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        self._setup(name, config, fingerprint, cache, serializer, requires)
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        name: Annotated[
            str,
            Doc("The idempotency namespace. Acts as the instance identity."),
        ],
        config: Annotated[
            IdempotencyConfig,
            Doc(
                """
                The pre-built idempotency configuration.

                Use this path when the configuration is assembled at
                startup from a settings tree. The environment path is
                bypassed and the config is used as-is.
                """,
            ),
        ],
        *,
        fingerprint: Annotated[
            str | None,
            Doc("Default payload fingerprint applied to every call."),
        ] = None,
        cache: Annotated[
            TTLCache[T] | None,
            Doc("The `TTLCache` used to store responses."),
        ] = None,
        serializer: Annotated[
            CacheSerializer[T] | type[T] | None,
            Doc(
                "Serialization strategy for stored responses, or a type to"
                " serialize with `PydanticSerializer`."
            ),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc("The smallest scope the cache backend must reach."),
        ] = None,
    ) -> Self:
        """Construct an `Idempotency` from a name and a pre-built config."""
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            name, config, fingerprint, cache, serializer, requires
        )
        return instance

    def _setup(
        self,
        name: str,
        config: IdempotencyConfig,
        fingerprint: str | None,
        cache: TTLCache[T] | None,
        serializer: CacheSerializer[T] | type[T] | None,
        requires: BackendScope | None,
    ) -> None:
        """Wire the validated config and runtime deps onto the instance."""
        from grelmicro.cache.serializers import (  # noqa: PLC0415
            _resolve_serializer,
        )

        self._name = name
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._fingerprint = fingerprint
        self._guard = AsyncStampedeGuard()
        # Resolved here rather than with the cache below so a serializer
        # class passed instead of an instance raises at construction.
        self._serializer: CacheSerializer[T] | None = (
            _resolve_serializer(serializer) if serializer is not None else None
        )
        self._cache: TTLCache[T] | None = cache
        self._requires: BackendScope = required_scope(
            requires, self.default_requires
        )
        binding, lock = self._scope_bindings()
        if binding.backend is None or falls_short(
            binding.backend, self._requires
        ):
            record(self, binding)
        self._lock_requirement = _LockRequirement()
        record(self._lock_requirement, lock)

    @property
    def requires(self) -> BackendScope:
        """The smallest scope the cache and lock backends must reach."""
        return self._requires

    def _scope_bindings(self) -> tuple[Binding, Binding]:
        """Describe the store and the lock this runs through, for the scope check.

        A `TTLCache` holding a backend of its own is checked on it. Any
        other rides the app's `Cache('default')`, or its sole `Cache` when
        none is named `"default"`, which is where it reads. The lock rides
        the app's `Coordination`, and without one it is an `InProcessLock`,
        which reaches the process only.
        """
        cache = self._cache
        backend = cache._backend if cache is not None else None  # noqa: SLF001
        store = (
            Binding(label(self), self._requires, backend=backend, kind="cache")
            if backend is not None
            else Binding(
                label(self),
                self._requires,
                rides=("cache", "default"),
                kind="cache",
            )
        )
        lock = Binding(
            label(self),
            self._requires,
            rides=("coordination", "default"),
            attribute="_lock_backend",
            absent=IN_PROCESS_LOCK,
            kind="coordination",
        )
        return store, lock

    def _get_cache(self) -> TTLCache[T]:
        """Return the response store, composing it on first use.

        Python sets `__orig_class__` after `__init__` returns, so the
        type parameter of `Idempotency[Model]` is first readable here.
        """
        cache = self._cache
        if cache is not None:
            return cache
        from grelmicro.cache.serializers import (  # noqa: PLC0415
            JsonSerializer,
            _infer_serializer_from_class,
            _infer_serializer_from_instance,
        )

        serializer: CacheSerializer[Any] | None = self._serializer
        if serializer is None:
            serializer = _infer_serializer_from_instance(
                self
            ) or _infer_serializer_from_class(type(self), Idempotency)
        if serializer is None:
            serializer = JsonSerializer()
        cache = cast(
            "TTLCache[T]",
            TTLCache(
                ttl=self._config.ttl,
                name=self._name,
                serializer=serializer,
            ),
        )
        self._cache = cache
        return cache

    @property
    def name(self) -> str:
        """Return the idempotency namespace."""
        return self._name

    def __call__(
        self,
        key: Annotated[
            str,
            Doc("The idempotency key derived from the request."),
        ],
        *,
        fingerprint: Annotated[
            str | None,
            Doc(
                """
                Payload fingerprint for this call.

                Overrides the instance-level `fingerprint`. A replay with
                a different fingerprint raises `IdempotencyConflictError`.
                When None, the instance default applies.
                """,
            ),
        ] = None,
        max_wait: Annotated[
            float | None,
            Doc(
                """
                Seconds to wait for a duplicate that is still in flight.

                A duplicate arriving mid-flight waits for the first
                execution to finish, then replays its response. When the
                wait exceeds this many seconds,
                `IdempotencyWaitTimeoutError` is raised instead. When None
                (the default), the wait is unbounded.
                """,
            ),
        ] = None,
    ) -> _Block[T]:
        """Open an idempotent block for `key`.

        Use as an async context manager. The yielded `Operation` carries
        `replayed`, `result()`, and `store(...)`.

        Raises:
            TypeError: If `key` is a function, as when the instance
                decorates one. `@idempotent(idem, key=...)` does that.
        """
        if callable(key):
            msg = (
                f"Idempotency({self._name!r}) takes a key, got the function "
                f"{named(key)}. To make a function idempotent, decorate it "
                "with `@idempotent(idem, key=...)`, where `key` derives the "
                "idempotency key from the call's arguments."
            )
            raise TypeError(msg)
        return _Block(
            self,
            key,
            fingerprint if fingerprint is not None else self._fingerprint,
            max_wait,
        )

    async def run(
        self,
        key: Annotated[
            str,
            Doc("The idempotency key derived from the request."),
        ],
        factory: Annotated[
            Callable[[], T] | Callable[[], Awaitable[T]],
            Doc(
                "Sync or async callable that produces the response on a"
                " first execution. Awaited when it returns a coroutine."
            ),
        ],
        *,
        fingerprint: Annotated[
            str | None,
            Doc(
                """
                Payload fingerprint for this call.

                Overrides the instance-level `fingerprint`. A replay with
                a different fingerprint raises `IdempotencyConflictError`.
                When None, the instance default applies.
                """,
            ),
        ] = None,
        max_wait: Annotated[
            float | None,
            Doc(
                """
                Seconds to wait for a duplicate that is still in flight.

                Past it, `IdempotencyWaitTimeoutError` is raised instead.
                When None (the default), the wait is unbounded.
                """,
            ),
        ] = None,
    ) -> T:
        """Run an operation once for `key`, then replay its response.

        On a first execution the `factory` runs, its result is stored,
        and the result is returned. A later call with the same key within
        `ttl` replays the stored response without running the `factory`
        again. A failing `factory` stores nothing, so a later retry runs
        fresh.
        """
        import inspect  # noqa: PLC0415

        async with self(
            key, fingerprint=fingerprint, max_wait=max_wait
        ) as operation:
            if operation.replayed:
                return operation.result()
            response = factory()
            # `isawaitable`, not `iscoroutine`: the annotation promises any
            # `Awaitable[T]`, and a Future would otherwise be stored
            # unawaited as the idempotent response.
            if inspect.isawaitable(response):
                response = await response
            operation.store(cast("T", response))
            return cast("T", response)

    def _scoped(self, key: str) -> str:
        """Return the namespace-scoped storage key."""
        return f"{self._IDEMPOTENCY_PREFIX}:{self._name}:{key}"

    async def _replay(self, key: str, fingerprint: str | None) -> Any:  # noqa: ANN401
        """Return the stored response, or the miss sentinel.

        Raises `IdempotencyConflictError` when a fingerprint is given and
        the stored fingerprint differs.
        """
        scoped = self._scoped(key)
        cache = self._get_cache()
        stored = await cache.get(scoped, cast("T", _SENTINEL))
        if stored is _SENTINEL:
            return _SENTINEL
        if fingerprint is not None:
            backend = cache._get_backend()  # noqa: SLF001
            saved = await backend.get(
                key=f"{_CACHE_PREFIX}:{_FINGERPRINT_PREFIX}{scoped}"
            )
            if saved is None:
                saved = await backend.get(
                    key=f"{_CACHE_PREFIX}:{scoped}{_OLD_FINGERPRINT_SUFFIX}"
                )
            if saved is not None and saved.decode() != fingerprint:
                raise IdempotencyConflictError(name=self._name, key=key)
        return stored

    async def _persist(
        self,
        key: str,
        response: T,
        fingerprint: str | None,
        ttl: timedelta,
    ) -> None:
        """Store the response and the optional fingerprint under `ttl`."""
        scoped = self._scoped(key)
        cache = self._get_cache()
        if fingerprint is not None:
            # Store the guard first so a response never outlives its check.
            await cache._get_backend().set(  # noqa: SLF001
                key=f"{_CACHE_PREFIX}:{_FINGERPRINT_PREFIX}{scoped}",
                value=fingerprint.encode(),
                ttl=ttl + _FINGERPRINT_MARGIN,
            )
        await cache.set(scoped, response, ttl)
