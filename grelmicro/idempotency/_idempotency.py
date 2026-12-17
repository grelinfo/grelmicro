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
    new_from_config,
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
from grelmicro.cache.ttl import _CACHE_PREFIX, TTLCache, _stored_key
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

    import asyncpg

    from grelmicro.cache._protocol import CacheBackend
    from grelmicro.cache.serializers import CacheSerializer
    from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter

T = TypeVar("T", default=Any)

_SENTINEL = object()

_FINGERPRINT_PREFIX = "fp\x1f"
"""What the storage key of a fingerprint record of 0.45.3 and earlier starts with.

It comes before the scoped key. `TTLCache` never stores a value under a key
that starts with it. The `\x1f` separator is valid in a Postgres text key.
"""

_RECORD_PREFIX = f"{_FINGERPRINT_PREFIX}rec\x1f"
"""What the storage key of a record starts with, before the scoped key.

A record holds a response and its fingerprint. A scoped key starts with
`idempotency:`, so no fingerprint record of 0.45.3 has this storage key.
"""

_OLD_FINGERPRINT_SUFFIX = "\x1ffp"
"""What 0.45.1 and earlier put after the scoped key of a fingerprint record.

`TTLCache` never stores a value under a key that ends with it.
"""

_OLD_FINGERPRINT_MARGIN = timedelta(seconds=1)
"""How much longer 0.45.3 keeps a fingerprint than the response it guards."""

_RECORD_VERSION = 1
"""The first byte of a record, which names its layout."""


def _record_keys(scoped: str) -> tuple[str, str, str]:
    """Return the backend keys of the record, and of the fingerprint and response of 0.45.3."""
    return (
        f"{_CACHE_PREFIX}:{_RECORD_PREFIX}{scoped}",
        f"{_CACHE_PREFIX}:{_FINGERPRINT_PREFIX}{scoped}",
        _stored_key(scoped),
    )


def _encode_record(fingerprint: str | None, response: bytes) -> bytes:
    """Return the record of `response` and its optional `fingerprint`.

    The record is the version byte, a byte that is 1 when a fingerprint
    follows and 0 otherwise, then the fingerprint as a 4-byte big-endian
    length and its UTF-8 bytes, then the response.
    """
    if fingerprint is None:
        return bytes((_RECORD_VERSION, 0)) + response
    encoded = fingerprint.encode()
    return (
        bytes((_RECORD_VERSION, 1))
        + len(encoded).to_bytes(4, "big")
        + encoded
        + response
    )


def _decode_record(raw: bytes | None) -> tuple[str | None, bytes] | None:
    """Return the fingerprint and the response of a record.

    Returns None for no record, for a record of another version, and for
    a record that does not decode cleanly.
    """
    if raw is None or raw[:1] != bytes((_RECORD_VERSION,)):
        return None
    flag = raw[1:2]
    if flag == b"\x00":
        return None, raw[2:]
    if flag != b"\x01" or len(raw) < 6:  # noqa: PLR2004
        return None
    end = 6 + int.from_bytes(raw[2:6], "big")
    if end > len(raw):
        return None
    try:
        return raw[6:end].decode(), raw[end:]
    except UnicodeDecodeError:
        return None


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


class _TransactionalOperation(Operation[T]):
    """`Operation` of a first execution in `within`.

    `store` checks that the transaction is still open, so a commit inside
    the block raises there rather than at the end of the block.
    """

    def __init__(self, check: Callable[[], None]) -> None:
        """Initialize a first execution that checks the transaction on store."""
        super().__init__(replayed=False, response=None)
        self._check = check

    def store(
        self,
        response: Annotated[
            T,
            Doc("The response to store and replay on later calls."),
        ],
    ) -> None:
        """Record the response, written when the block ends.

        Raises:
            IdempotencyTransactionError: If the transaction is no longer
                open.
        """
        self._check()
        super().store(response)


def _count(name: str, outcome: str) -> None:
    """Count one operation of `name` with its `outcome`."""
    _emit.incr(
        "grelmicro.idempotency.operations",
        {"grelmicro.idempotency.name": name, "grelmicro.outcome": outcome},
        unit="{operation}",
    )


class _WithinBlock(Generic[T]):
    """Async context manager driving one key in the caller's transaction.

    On enter, claims the key on the caller's connection and replays the
    stored response when there is one. On a normal exit of a first
    execution, writes the stored response in the same transaction. An
    exception goes through untouched, and the caller's rollback undoes
    the claim with the work.
    """

    def __init__(
        self,
        idempotency: Idempotency[T],
        backend: PostgresIdempotencyAdapter,
        handle: object,
        key: str,
        fingerprint: str | None,
        max_wait: float | None,
    ) -> None:
        """Initialize the block."""
        self._idempotency = idempotency
        self._backend = backend
        self._handle = handle
        self._key = key
        self._fingerprint = fingerprint
        self._max_wait = max_wait
        self._ttl = idempotency._config.ttl  # noqa: SLF001
        self._conn: asyncpg.Connection | None = None
        self._operation: Operation[T] | None = None

    async def __aenter__(self) -> Operation[T]:
        """Claim the key, then replay or start a first execution.

        Raises:
            OutOfContextError: The store is not open.
            IdempotencyHandleError: The handle is not a connection.
            IdempotencyTransactionError: The connection has no open
                transaction.
            IdempotencyWaitTimeoutError: Another transaction still held the
                key after `max_wait` seconds.
            IdempotencyConflictError: The key was stored with another
                fingerprint.
            IdempotencyStateError: This transaction already claimed the key
                and stored no response yet.
        """
        backend = self._backend
        conn = backend._connection(self._handle)  # noqa: SLF001
        name = self._idempotency.name
        stored = await backend._claim(  # noqa: SLF001
            conn,
            name=name,
            key=self._key,
            fingerprint=self._fingerprint,
            ttl=self._ttl,
            max_wait=self._max_wait,
        )
        self._conn = conn
        if stored is not None:
            serializer = self._idempotency._response_serializer()  # noqa: SLF001
            response = serializer.loads(stored)
            _count(name, "replay")
            self._operation = Operation(replayed=True, response=response)
            return self._operation
        _count(name, "execute")
        self._operation = _TransactionalOperation(
            lambda: backend._check_transaction(conn)  # noqa: SLF001
        )
        return self._operation

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Write the stored response of a first execution that ended normally.

        Raises:
            IdempotencyStateError: A first execution ended without
                `op.store(...)`.
            IdempotencyTransactionError: The transaction is no longer open.
        """
        operation = cast("Operation[T]", self._operation)
        if exc_type is not None or operation.replayed:
            return
        conn = cast("asyncpg.Connection", self._conn)
        self._backend._check_transaction(conn)  # noqa: SLF001
        if not operation._has_store:  # noqa: SLF001
            msg = (
                f"Idempotency({self._idempotency.name!r}) ran the work for "
                f"key {self._key!r} and the block ended without "
                f"op.store(...). Call op.store(response) on a first "
                f"execution. The commit is refused, so the work is undone."
            )
            raise IdempotencyStateError(msg)
        serializer = self._idempotency._response_serializer()  # noqa: SLF001
        await self._backend._store(  # noqa: SLF001
            conn,
            name=self._idempotency.name,
            key=self._key,
            response=serializer.dumps(cast("T", operation._stored)),  # noqa: SLF001
            ttl=self._ttl,
        )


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
        backend: Annotated[
            PostgresIdempotencyAdapter | None,
            Doc(
                """
                A Postgres store that writes each record in your own
                transaction, built with `postgres.idempotency_backend()`.

                With it, use `within` and `run_within`, which take your
                connection first. The cache forms (`idem(key)`, `run`,
                `@idempotent` and `IdempotencyMiddleware`) refuse it, and
                so do `cache=` and `requires=`.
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
                Refused with `backend=`, which every process reaches.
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
        self._setup(
            name, config, fingerprint, cache, serializer, requires, backend
        )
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
        backend: Annotated[
            PostgresIdempotencyAdapter | None,
            Doc("A Postgres store that writes in your own transaction."),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc("The smallest scope the cache backend must reach."),
        ] = None,
    ) -> Self:
        """Construct an `Idempotency` from a name and a pre-built config."""
        instance = new_from_config(cls, config)
        instance._setup(  # noqa: SLF001
            name, config, fingerprint, cache, serializer, requires, backend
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
        backend: PostgresIdempotencyAdapter | None,
    ) -> None:
        """Wire the validated config and runtime deps onto the instance.

        Raises:
            TypeError: If `backend` is given with `cache` or `requires`.
        """
        from grelmicro.cache.serializers import (  # noqa: PLC0415
            _resolve_serializer,
        )

        if backend is not None and cache is not None:
            msg = (
                f"Idempotency({name!r}) takes either backend= or cache=, not "
                f"both. backend= writes each record in your transaction, "
                f"cache= stores responses in a cache."
            )
            raise TypeError(msg)
        if backend is not None and requires is not None:
            msg = (
                f"Idempotency({name!r}) takes either backend= or requires=, "
                f"not both. requires= is checked against the cache, and "
                f"backend= stores in Postgres, which every process reaches."
            )
            raise TypeError(msg)
        self._name = name
        self._backend = backend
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
        self._lock_requirement = _LockRequirement()
        if backend is not None:
            # The store reaches every process and needs neither a cache
            # nor a lock, so there is nothing to check.
            return
        binding, lock = self._scope_bindings()
        if binding.backend is None or falls_short(
            binding.backend, self._requires
        ):
            record(self, binding)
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
        cache = TTLCache(
            ttl=self._config.ttl,
            name=self._name,
            serializer=self._response_serializer(),
        )
        self._cache = cache
        return cache

    def _response_serializer(self) -> CacheSerializer[T]:
        """Return how responses are stored, resolving it on first use.

        `serializer=` wins, then the type parameter of `Idempotency[Model]`,
        then JSON. Python sets `__orig_class__` after `__init__` returns, so
        the type parameter is first readable here.
        """
        serializer = self._serializer
        if serializer is not None:
            return serializer
        from grelmicro.cache.serializers import (  # noqa: PLC0415
            JsonSerializer,
            _infer_serializer_from_class,
            _infer_serializer_from_instance,
        )

        inferred = cast(
            "CacheSerializer[T]",
            _infer_serializer_from_instance(self)
            or _infer_serializer_from_class(type(self), Idempotency)
            or JsonSerializer(),
        )
        self._serializer = inferred
        return inferred

    def _refuse_backend(self, form: str) -> None:
        """Raise when this `Idempotency` has a `backend=` and `form` needs a cache.

        Raises:
            IdempotencyStateError: If a `backend=` was given.
        """
        if self._backend is None:
            return
        msg = (
            f"Idempotency({self._name!r}) has a backend= that writes in your "
            f"transaction, so {form} cannot use it. Use "
            f"within(handle, key) or run_within(handle, key, factory)."
        )
        raise IdempotencyStateError(msg)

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
                decorates one. `@idempotent(idem, key_template=...)` does
                that.
            IdempotencyStateError: If this `Idempotency` has a `backend=`.
                Use `within` instead.
        """
        if callable(key):
            msg = (
                f"Idempotency({self._name!r}) takes a key, got the function "
                f"{named(key)}. To make a function idempotent, decorate it "
                "with `@idempotent(idem, key_template=...)`, which renders "
                "the idempotency key from the call's arguments."
            )
            raise TypeError(msg)
        self._refuse_backend("the block form idem(key)")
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

        Raises:
            IdempotencyStateError: If this `Idempotency` has a `backend=`.
                Use `run_within` instead.
        """
        self._refuse_backend("run()")
        async with self(
            key, fingerprint=fingerprint, max_wait=max_wait
        ) as operation:
            if operation.replayed:
                return operation.result()
            response = cast("T", await _produce(factory))
            operation.store(response)
            return response

    def within(
        self,
        handle: Annotated[
            object,
            Doc(
                """
                Your asyncpg connection, already inside a transaction. The
                record joins that transaction, so it commits with your
                work or not at all.
                """,
            ),
        ],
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
                Seconds to wait for another transaction that holds the key.

                Past it, `IdempotencyWaitTimeoutError` is raised and your
                transaction stays usable. `0` answers at once. When None
                (the default), the wait is unbounded.
                """,
            ),
        ] = None,
    ) -> _WithinBlock[T]:
        """Open an idempotent block for `key` inside your transaction.

        Use as an async context manager. The yielded `Operation` carries
        `replayed`, `result()`, and `store(...)`. On a first execution,
        call `op.store(response)` before the block ends: the response is
        written in your transaction. A block that ends without it raises
        `IdempotencyStateError`, and the commit is refused.

        Raises:
            IdempotencyStateError: If this `Idempotency` has no `backend=`.
        """
        backend = self._backend
        if backend is None:
            msg = (
                f"Idempotency({self._name!r}) has no backend=, so within() "
                f"has no table to write in. Pass "
                f"backend=postgres.idempotency_backend(), or use idem(key) "
                f"and run() with the cache."
            )
            raise IdempotencyStateError(msg)
        return _WithinBlock(
            self,
            backend,
            handle,
            key,
            fingerprint if fingerprint is not None else self._fingerprint,
            max_wait,
        )

    async def run_within(
        self,
        handle: Annotated[
            object,
            Doc("Your asyncpg connection, already inside a transaction."),
        ],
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
                Seconds to wait for another transaction that holds the key.

                Past it, `IdempotencyWaitTimeoutError` is raised. `0`
                answers at once. When None (the default), the wait is
                unbounded.
                """,
            ),
        ] = None,
    ) -> T:
        """Run an operation once for `key` inside your transaction.

        On a first execution the `factory` runs, its result is written in
        your transaction, and the result is returned. A later call with
        the same key within `ttl` replays the stored response without
        running the `factory` again. A failing `factory` raises through,
        and your rollback undoes the claim with the work.

        Raises:
            IdempotencyStateError: If this `Idempotency` has no `backend=`.
        """
        async with self.within(
            handle, key, fingerprint=fingerprint, max_wait=max_wait
        ) as operation:
            if operation.replayed:
                return operation.result()
            response = cast("T", await _produce(factory))
            operation.store(response)
            return response

    def _scoped(self, key: str) -> str:
        """Return the namespace-scoped storage key."""
        return f"{self._IDEMPOTENCY_PREFIX}:{self._name}:{key}"

    async def _replay(self, key: str, fingerprint: str | None) -> Any:  # noqa: ANN401
        """Return the stored response, or the miss sentinel.

        Reads the record of `key` and the response of 0.45.3 and earlier in
        one read, and replays the record when both are there. A record that
        does not decode is read as no record. A response of
        0.45.3 is checked against the fingerprint stored beside it.

        Raises `IdempotencyConflictError` when a fingerprint is given and
        the stored fingerprint differs.
        """
        scoped = self._scoped(key)
        cache = self._get_cache()
        backend = cache._get_backend()  # noqa: SLF001
        records = _record_keys(scoped)
        record_key, _, response_key = records
        found = await backend.get_many(keys=[record_key, response_key])
        record = _decode_record(found.get(record_key))
        if record is not None:
            saved, raw = record
            try:
                stored = cache._deserialize(raw)  # noqa: SLF001
            except Exception:  # noqa: BLE001
                # A record that does not decode is read as no record.
                record = None
            else:
                cache._count_hit(scoped, backend, records)  # noqa: SLF001
        if record is None:
            old = found.get(response_key)
            if old is None:
                cache._count_miss()  # noqa: SLF001
                return _SENTINEL
            cache._count_hit(scoped, backend)  # noqa: SLF001
            stored = cache._deserialize(old)  # noqa: SLF001
            saved = None
            if fingerprint is not None:
                saved = await self._old_fingerprint(backend, scoped)
        if fingerprint is not None and saved not in (None, fingerprint):
            raise IdempotencyConflictError(name=self._name, key=key)
        return stored

    @staticmethod
    async def _old_fingerprint(
        backend: CacheBackend, scoped: str
    ) -> str | None:
        """Return the fingerprint 0.45.3 or earlier stored for `scoped`."""
        saved = await backend.get(
            key=f"{_CACHE_PREFIX}:{_FINGERPRINT_PREFIX}{scoped}"
        )
        if saved is None:
            saved = await backend.get(
                key=f"{_CACHE_PREFIX}:{scoped}{_OLD_FINGERPRINT_SUFFIX}"
            )
        return None if saved is None else saved.decode()

    async def _persist(
        self,
        key: str,
        response: T,
        fingerprint: str | None,
        ttl: timedelta,
    ) -> None:
        """Store the response and the optional fingerprint as one record under `ttl`.

        The fingerprint and the response are written first, as 0.45.3
        stores them, so a replica still on 0.45.3 replays the response and
        checks the fingerprint. That pair can be dropped in 0.46. The
        record is written last, so it expires after the pair and a replay
        never falls back to a response that outlived its fingerprint.
        """
        scoped = self._scoped(key)
        cache = self._get_cache()
        response_raw = cache._serialize(response)  # noqa: SLF001
        record_key, fingerprint_key, response_key = _record_keys(scoped)
        records: dict[str, tuple[bytes, timedelta]] = {}
        if fingerprint is not None:
            records[fingerprint_key] = (
                fingerprint.encode(),
                ttl + _OLD_FINGERPRINT_MARGIN,
            )
        records[response_key] = (response_raw, ttl)
        records[record_key] = (_encode_record(fingerprint, response_raw), ttl)
        await cache._store_records(scoped, records)  # noqa: SLF001


async def _produce(factory: Callable[[], object]) -> object:
    """Call `factory` and await its result when it is awaitable."""
    import inspect  # noqa: PLC0415

    response = factory()
    # `isawaitable`, not `iscoroutine`: the annotation promises any
    # `Awaitable[T]`, and a Future would otherwise be stored unawaited as
    # the idempotent response.
    if inspect.isawaitable(response):
        response = await response
    return response
