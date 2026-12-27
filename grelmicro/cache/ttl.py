"""TTL Cache."""

from __future__ import annotations

import functools
import inspect
import re
import typing
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import timedelta
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Generic,
    Self,
    TypeVar,
    cast,
)
from weakref import WeakKeyDictionary

from pydantic import (
    BaseModel,
    NonNegativeInt,
    ValidationError,
)
from typing_extensions import Doc

from grelmicro._app import resolve_ambient
from grelmicro._duration import Duration, check_duration
from grelmicro.cache._stampede import (
    _SENTINEL,
    AsyncStampedeGuard,
    Fold,
    check_fold,
    compute_with_stampede,
)
from grelmicro.cache.serializers import (
    _DEFAULT_SERIALIZER,
    _infer_serializer_from_class,
    _infer_serializer_from_instance,
    _resolve_serializer,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.metrics import _emit
from grelmicro.types import BackendScope

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Hashable,
        Iterable,
        Mapping,
        Sequence,
    )

    from grelmicro.cache._protocol import CacheBackend
    from grelmicro.cache.serializers import CacheSerializer

T = TypeVar("T", default=Any)


_CACHE_KEY: Final = ("cache", "default")
"""The component a `TTLCache` with no `backend=` resolves through."""

_NO_BACKEND: Final = (
    "TTLCache resolved no backend.",
    (
        "Pass backend= (MemoryCacheAdapter() for a per-process cache), register "
        "a Cache component, or run the call inside `async with micro:`."
    ),
)
"""What `backend` raises when no `backend=` was passed and none resolves.

The lead names the miss, and the fix is given when no app is bound.
"""


class TTLCacheConfig(BaseModel, frozen=True, extra="forbid"):
    """Frozen snapshot of the `TTLCache` declarative settings.

    Carries the settings that round-trip in serialized form. Runtime
    dependencies (`backend`, `serializer`) stay as constructor kwargs
    on `TTLCache` since they are object references, not values.
    """

    maxsize: Annotated[
        NonNegativeInt,
        Doc(
            """
            Maximum number of entries tracked locally for LRU eviction.
            `0` disables the cap and the LRU bookkeeping. Only enforced
            in-process: a shared backend may still hold more entries.
            """,
        ),
    ] = 0

    ttl: Annotated[
        Duration,
        Doc(
            """
            Default TTL applied when `set` is called without a per-entry
            override, in whole seconds or as a `timedelta`.

            A float is refused. Use a `timedelta` for a TTL under a
            second, such as `timedelta(milliseconds=500)`. From text it
            reads whole seconds (`"60"`) or an ISO 8601 duration
            (`"PT0.5S"`). It reads back as a `timedelta`, and is at most
            100 years.
            """,
        ),
    ] = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class CacheInfo:
    """Cache statistics snapshot.

    Attributes:
        hits: Number of cache hits.
        misses: Number of cache misses.
        maxsize: Maximum number of entries (``0`` means unlimited).
        currsize: Current number of tracked entries.
        evictions: Number of entries evicted to make room.
    """

    hits: int
    misses: int
    maxsize: int
    currsize: int
    evictions: int


_CACHE_PREFIX = "cache"

# Suffix for the stale-reserve copy stored next to a value. The copy
# outlives the value by `stale_ttl` so `get_or_set` and `@cached`
# can serve it when a later recompute fails. `_stored_key` keeps any key
# from ending with it. Unlike `\x00`, the `\x1f` separator is valid in a
# Postgres text key.
_STALE_SUFFIX = "\x1fst"

# Suffix for the XFetch metadata sidecar written by `@cached(early=...)`.
# It carries the last recompute timing next to a value and shares the
# same `\x1f` separator.
_XFETCH_SUFFIX = "\x1fxf"

_ESCAPE = "\x1f\x1e"

_RECORD_SHAPED_START = re.compile(r"(?:\x1f\x1e)*fp\x1f")
"""A key that starts like the fingerprint record of `Idempotency`."""

_RECORD_SHAPED_END = re.compile(r"\x1f(?:st|xf|fp)(?:\x1f\x1e)*\Z")
"""A key that ends like a record stored beside a value.

`fp` is how 0.45.1 ended a fingerprint record.
"""


def _stored_key(key: str) -> str:
    """Return the backend key of `key`.

    A key that starts or ends like a record stored beside a value gets
    `U+001F U+001E` on that side, so no key can name such a record. Any
    other key is stored as is.
    """
    if "\x1f" in key:
        if _RECORD_SHAPED_START.match(key):
            key = f"{_ESCAPE}{key}"
        if _RECORD_SHAPED_END.search(key):
            key = f"{key}{_ESCAPE}"
    return f"{_CACHE_PREFIX}:{key}"


_DEFAULT_NAME: Final = "default"
"""The name of a `TTLCache` built without one."""

_PREFIX_IN_0_47 = "cache."
"""The start of every key a named cache stores from 0.47.0.

No key stored before 0.47.0 starts with it: each starts with `cache:`.
"""


def _key_in_0_47(name: str, key: str) -> str:
    """Return the backend key 0.47.0 stores `key` of the cache `name` under.

    It is `cache.<name>:<key>`, with `%` and `:` in the name escaped as
    `%25` and `%3A`, so two names never share a key, and with `key` escaped
    as `_stored_key` escapes it. The cache named `default` keeps the key it
    has today, and so do the caches of `Idempotency` and `CachedResponses`.

    Until 0.47.0 each write of a named cache also deletes this key, so a
    replica on 0.47.0 never reads a value a 0.46 replica replaced or deleted.
    From 0.47.0, for one minor, each write deletes the `_stored_key` of 0.46
    in turn: `CACHE_CLEAR_SCOPED` tracks it.
    """
    stored = _stored_key(key)
    if name == _DEFAULT_NAME:
        return stored
    escaped = name.replace("%", "%25").replace(":", "%3A")
    return f"{_PREFIX_IN_0_47}{escaped}:{stored[len(_CACHE_PREFIX) + 1 :]}"


_POSITIONAL: Final = ("maxsize", "ttl")
"""The arguments `TTLCache` takes by position until 0.47.0, in order."""


def _warns_positional_size[F: Callable[..., None]](init: F) -> F:
    """Warn after `init` when the call passed `maxsize` or `ttl` by position.

    From 0.47.0 `TTLCache` takes only its name by position. The warning
    reports the line that built the cache, past a `TTLCache[User](...)`
    call in `typing`. A call `init` refuses warns nothing. The signature
    `inspect` reads stays the one of `init`.
    """

    @functools.wraps(init)
    def wrapper(self: object, *args: object, **kwargs: object) -> None:
        init(self, *args, **kwargs)
        if args:
            # Loaded only for a call that warns, so building a cache by
            # keyword loads no more modules than before.
            from grelmicro._deprecation import (  # noqa: PLC0415
                positional_cache_size,
            )
            from grelmicro._unset import call_site  # noqa: PLC0415

            passed = dict(zip(_POSITIONAL, args, strict=False))
            positional_cache_size(passed).warn_at(
                call_site(skip=(typing.__file__,))
            )

    return cast("F", wrapper)


# Which caches and stores share one cache backend, for the 0.47.0 key change.
#
# From 0.47.0 a `TTLCache` keeps its keys under its name and its `clear()`
# removes only its own entries. Until then every cache on one backend shares
# one keyspace. The functions below record, per backend, the names of the
# caches that used it in this process, so a `clear()` that removes more than
# the cache's own entries warns once. Two names on one backend warn nothing:
# the guide asks for a name per cache, and their keys only move apart.
#
# A store that already scopes its keys, such as `Idempotency`, registers as a
# store. It keeps its keys in 0.47.0, so it never warns, but a `clear()` of a
# cache beside it does, because that `clear()` removes its records too.


@dataclass(slots=True)
class _Users:
    """The caches and stores seen on one backend."""

    caches: dict[str, None] = field(default_factory=dict)
    """The names of the caches, in the order they were first seen."""

    stores: dict[str, None] = field(default_factory=dict)
    """The names of the stores that scope their own keys."""


_users: WeakKeyDictionary[object, _Users] = WeakKeyDictionary()
"""The users of each backend, dropped with the backend."""


def _users_of(backend: CacheBackend) -> _Users | None:
    """Return the record of `backend`, or None when it cannot be keyed."""
    try:
        users = _users.get(backend)
        if users is None:
            users = _Users()
            _users[backend] = users
    except TypeError:
        # An unhashable or non-weakrefable backend is left unchecked.
        return None
    return users


def _note_cache(backend: CacheBackend, name: str) -> None:
    """Record the cache `name` on `backend`, for a later `clear()` to read.

    Called once per cache and backend, never on a read or a write.
    """
    users = _users_of(backend)
    if users is not None:
        users.caches.setdefault(name, None)


def _note_store(
    backend: CacheBackend, label: str, *, was_cache: str | None = None
) -> None:
    """Record the store `label`, which scopes its own keys, on `backend`.

    `label` names the store as a message names it, such as
    "`Idempotency 'pay'`". `was_cache` is the cache name it was recorded
    under before a store took the cache, which no longer counts as a cache.
    """
    users = _users_of(backend)
    if users is not None:
        users.stores[label] = None
        if was_cache is not None:
            users.caches.pop(was_cache, None)


def _warn_clear(backend: CacheBackend, name: str) -> None:
    """Warn when `clear()` on the cache `name` removes more than its own entries.

    It does when another cache or a store used `backend` in this process,
    or when the backend is shared beyond this process.
    """
    users = _users_of(backend)
    others = (
        [other for other in users.caches if other != name]
        if users is not None
        else []
    )
    stores = list(users.stores) if users is not None else []
    if stores:
        shared_with = f"such as the records of {stores[0]}"
    elif others:
        shared_with = f"such as the entries of `TTLCache {others[0]!r}`"
    elif getattr(backend, "scope", "process") != "process":
        shared_with = "such as the entries other processes stored there"
    else:
        return
    from grelmicro._deprecation import cache_clear_scoped  # noqa: PLC0415

    cache_clear_scoped(name, shared_with).warn(outside=True)


class TTLCache(Generic[T]):
    """Cache with per-entry TTL and optional LRU eviction.

    Delegates storage to a ``CacheBackend`` (in-memory, Redis, etc.).
    TTLCache handles maxsize enforcement, LRU eviction, serialization,
    and statistics on top of the backend.

    When no backend is provided, the registered default is used
    (see ``MemoryCacheAdapter`` or ``RedisCacheAdapter``).

    The type parameter ``T`` represents the cached value type.
    Defaults to ``Any`` when unspecified (``TTLCache()``).

    ``TTLCache[User]()`` serializes with ``PydanticSerializer(User)``
    unless a ``serializer`` is given. ``TTLCache()``, ``TTLCache[bytes]()``,
    and any type parameter Pydantic cannot build a schema for store
    ``bytes`` raw and other values as JSON: ``None``, ``bool``, ``int``,
    ``float``, ``str``, and ``list``, ``tuple``, or ``dict`` with ``str``
    keys holding those. They read back as JSON gives them, so a tuple
    comes back as a list. Any other value raises ``TypeError``.

    Raises:
        SettingsValidationError: If `maxsize` is negative, or `ttl` is a
            float, not positive, or over 100 years. It subclasses
            `ValueError`, so an existing `except ValueError:` block still
            catches it.
    """

    def __copy__(self) -> Self:
        """Return this cache, which a copy shares its store with."""
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        """Return this cache, which a deep copy shares its store with."""
        return self

    @_warns_positional_size
    def __init__(
        self,
        maxsize: Annotated[
            int,
            Doc(
                """
                Maximum number of entries. ``0`` means unlimited.
                Only enforced locally (not by the backend).

                Passed by position, it warns with `Grelmicro047Warning`: from
                0.47.0 it is keyword-only, and the first positional argument
                is the name.
                """,
            ),
        ] = 0,
        ttl: Annotated[
            int | timedelta,
            Doc(
                """
                Default TTL for all entries, in whole seconds or as a
                `timedelta`. A float is refused.

                Passed by position, it warns with `Grelmicro047Warning`: from
                0.47.0 it is keyword-only.
                """,
            ),
        ] = 60,
        *,
        name: Annotated[
            str,
            Doc(
                """
                The cache name, carried by every metric this cache emits.

                Name each cache an app builds, so a hit rate can be read
                per cache rather than for the process as a whole. From
                0.47.0 the cache also keeps its keys under its name, so
                caches with different names never share an entry, and
                `clear()` removes only its own.
                """,
            ),
        ] = "default",
        backend: Annotated[
            CacheBackend | None,
            Doc(
                """
                The cache storage backend.

                By default, the registered cache backend is used.
                """,
            ),
        ] = None,
        serializer: Annotated[
            CacheSerializer[T] | type[T] | None,
            Doc(
                """
                Serialization strategy for cached values.

                Any object implementing the ``CacheSerializer`` protocol
                (``dumps`` / ``loads`` methods) can be used.

                Built-in options:

                - ``Model``: A type, wrapped in ``PydanticSerializer``.
                - ``JsonSerializer()``: JSON-native types (dict, list, etc.).
                - ``PickleSerializer()``: Any picklable object. Trusted
                  backends only: deserialization can execute arbitrary code.
                - ``None``: The type parameter of ``TTLCache[T]`` when it
                  is one Pydantic can adapt. Otherwise ``bytes`` are
                  stored raw and other values as JSON.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the cache."""
        try:
            self._config = TTLCacheConfig(maxsize=maxsize, ttl=ttl)
        except ValidationError as error:
            raise SettingsValidationError(error) from None
        # Snapshot the validated config to instance attributes so the
        # hot path (`get`, `set`) reads a single attribute instead of
        # walking through `self._config.<field>`.
        self._maxsize = self._config.maxsize
        self._ttl = self._config.ttl
        self._name = name
        self._metric_attrs: dict[str, Any] = {"grelmicro.cache.name": name}
        # One mapping per outcome, bound once, so a hit or a miss emits
        # without building a dict on the read path.
        self._op_attrs: dict[str, dict[str, Any]] = {
            outcome: {
                "grelmicro.cache.name": name,
                "grelmicro.outcome": outcome,
            }
            for outcome in ("hit", "miss")
        }
        self._backend = backend
        # None until the type parameter of `TTLCache[T](...)` is readable.
        self._serializer: CacheSerializer[T] | None = (
            _resolve_serializer(serializer)
            if serializer is not None
            else cast(
                "CacheSerializer[T] | None",
                _infer_serializer_from_class(type(self), TTLCache),
            )
        )
        self._hits = 0
        self._misses = 0
        # The backend this cache last recorded itself on, for the 0.47.0
        # key change, and the warnings it already gave.
        self._store_label: str | None = None
        self._noted: CacheBackend | None = None
        self._warned: set[Hashable] = set()
        self._evictions = 0
        # LRU tracking (OrderedDict for O(1) move_to_end / popitem). Each
        # key maps to the backend keys of the records stored for it
        # elsewhere, evicted with it.
        self._keys: OrderedDict[str, tuple[str, ...]] = OrderedDict()
        self._keys_backend: CacheBackend | None = None
        # Per-key in-process locks for get_or_set stampede protection.
        self._stampede = AsyncStampedeGuard()
        self._folds: dict[BackendScope, Fold] = {}

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            TTLCacheConfig,
            Doc("The pre-built cache configuration."),
        ],
        *,
        name: Annotated[
            str,
            Doc("The cache name, carried by every metric this cache emits."),
        ] = "default",
        backend: Annotated[
            CacheBackend | None,
            Doc("The cache storage backend."),
        ] = None,
        serializer: Annotated[
            CacheSerializer[T] | type[T] | None,
            Doc("Serialization strategy for cached values."),
        ] = None,
    ) -> Self:
        """Construct a `TTLCache` from a pre-built `TTLCacheConfig`.

        `TTLCache` reads no environment variable, so this differs from the
        constructor only in taking the settings as one object.
        """
        return cls(
            maxsize=config.maxsize,
            ttl=config.ttl,
            name=name,
            backend=backend,
            serializer=serializer,
        )

    @property
    def name(self) -> str:
        """Return the cache name carried by its metrics."""
        return self._name

    @property
    def config(self) -> TTLCacheConfig:
        """Return the frozen config snapshot."""
        return self._config

    def _get_backend(self) -> CacheBackend:
        """Resolve the backend on every call.

        When a backend instance was passed at construction it is
        always returned. Otherwise the active `Grelmicro` app is
        consulted on every access so that
        `micro.override(Cache(...))` blocks take effect.

        Raises:
            OutOfContextError: No backend resolved in this scope. Pass
                `backend=` (a `MemoryCacheAdapter()` for a per-process
                cache), register a `Cache` Component, or run the call
                inside `async with micro:`.
                `micro.install(app)` covers request and message handlers,
                and not a lifespan of your own.
        """
        if self._backend is not None:
            if self._noted is None:
                self._note(self._backend)
            return self._backend
        backend = resolve_ambient(_CACHE_KEY, _NO_BACKEND).backend
        if backend is not self._noted:
            self._note(backend)
        return backend

    def _note(self, backend: CacheBackend) -> None:
        """Record this cache on `backend`, once per backend.

        Done at the first use rather than at construction, so a cache an
        `Idempotency` takes is recorded as its store.
        """
        self._noted = backend
        if self._store_label is not None:
            _note_store(backend, self._store_label)
        else:
            _note_cache(backend, self._name)

    def _as_store(self, label: str) -> None:
        """Mark this cache as the store `label`, which scopes its own keys.

        `Idempotency` and `CachedResponses` call it on the cache they hold.
        Their keys already carry their name, so they keep them in 0.47.0
        and never warn, while a `clear()` beside them still does.
        """
        self._store_label = label
        if self._noted is not None:
            _note_store(self._noted, label, was_cache=self._name)

    def _bind_serializer(self) -> CacheSerializer[T]:
        """Resolve the serializer from the type parameter, once.

        Python sets ``__orig_class__`` after ``__init__`` returns, so the
        parameter of ``TTLCache[User](...)`` is first readable here. With
        no usable parameter, bytes are stored raw and other values as JSON.
        """
        serializer = cast(
            "CacheSerializer[T]",
            _infer_serializer_from_instance(self) or _DEFAULT_SERIALIZER,
        )
        self._serializer = serializer
        return serializer

    def _serialize(self, value: T) -> bytes:
        """Serialize a value to bytes for storage."""
        serializer = self._serializer
        if serializer is None:
            serializer = self._bind_serializer()
        return serializer.dumps(value)

    def _deserialize(self, raw: bytes) -> T:
        """Deserialize bytes from storage."""
        serializer = self._serializer
        if serializer is None:
            serializer = self._bind_serializer()
        return serializer.loads(raw)

    async def get(
        self,
        key: Annotated[str, Doc("The cache key.")],
        default: Annotated[
            T | None,
            Doc("Value to return if the key is missing or expired."),
        ] = None,
    ) -> T | None:
        """Get a value by key.

        Returns the default if the key is missing or expired.
        A hit promotes the key in LRU order.

        """
        backend = self._get_backend()
        raw = await backend.get(key=_stored_key(key))
        if raw is None:
            self._count_miss()
            return default
        self._count_hit(key, backend)
        return self._deserialize(raw)

    def _count_miss(self) -> None:
        """Count one read that found nothing."""
        self._misses += 1
        _emit.incr(
            "grelmicro.cache.operations",
            self._op_attrs["miss"],
            unit="{operation}",
        )

    def _count_hit(
        self, key: str, backend: CacheBackend, records: tuple[str, ...] = ()
    ) -> None:
        """Count one read of `key` that found a value, and promote `key`.

        `records` are the backend keys of records stored for `key` away
        from its own backend key, evicted with it.
        """
        self._hits += 1
        _emit.incr(
            "grelmicro.cache.operations",
            self._op_attrs["hit"],
            unit="{operation}",
        )
        if self._maxsize > 0:
            self._promote_hit(key, backend, records)

    def _fold(self, scope: BackendScope | None) -> Fold | None:
        """Return how far `get_or_set` folds misses, kept per scope."""
        if scope is None:
            return None
        fold = self._folds.get(scope)
        if fold is None:
            fold = self._folds[scope] = Fold("TTLCache.get_or_set", scope)
        return fold

    async def _peek(self, key: str, default: T | None = None) -> T | None:
        """Read a key without recording hit/miss stats or LRU promotion.

        Used for the double-checked recheck inside stampede locks, where
        the lookup is part of an in-flight miss rather than a new access.
        """
        raw = await self._get_backend().get(key=_stored_key(key))
        if raw is None:
            return default
        return self._deserialize(raw)

    async def _read_stale(self, key: str, default: T | None = None) -> T | None:
        """Read the stale-reserve copy of a key, or `default` when absent.

        The copy is written by `set` when `stale_ttl` is given and lives
        `stale_ttl` past the value's TTL. Pass a sentinel as
        `default` to tell a stored `None` apart from an absent copy.
        """
        raw = await self._get_backend().get(
            key=f"{_stored_key(key)}{_STALE_SUFFIX}"
        )
        if raw is None:
            return default
        return self._deserialize(raw)

    async def set(
        self,
        key: Annotated[str, Doc("The cache key.")],
        value: Annotated[
            T,
            Doc(
                "The value to store. With no serializer, bytes or a JSON value."
            ),
        ],
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "Per-entry TTL override, in whole seconds or as a `timedelta`."
                " Uses the default TTL if None."
            ),
        ] = None,
        *,
        tags: Annotated[
            Sequence[str],
            Doc(
                "Tags to associate with the entry. Invalidate every entry"
                " sharing a tag at once with `delete_tags`."
            ),
        ] = (),
        stale_ttl: Annotated[
            int | timedelta | None,
            Doc(
                "Extra time to keep a fallback copy of the value past its"
                " TTL, in whole seconds or as a `timedelta`. When set,"
                " `get_or_set` and `@cached` serve this stale copy if a"
                " later recompute fails, until the extra budget elapses."
                " `None` (the default) keeps no fallback."
            ),
        ] = None,
    ) -> None:
        """Set a value with an optional per-entry TTL override and tags.

        If the cache is full (maxsize > 0), evicts the least recently
        used entry before storing.

        Raises:
            ValueError: If ttl or stale_ttl is a float, not positive, or
                over 100 years.
            TypeError: If the value is neither bytes nor JSON and no
                serializer is set.
        """
        await self._store(
            key,
            value,
            check_duration(ttl, "ttl") if ttl is not None else self._ttl,
            tags=tags,
            stale_ttl=(
                check_duration(stale_ttl, "stale_ttl")
                if stale_ttl is not None
                else None
            ),
        )

    async def _store(
        self,
        key: str,
        value: T,
        ttl: timedelta,
        *,
        tags: Sequence[str],
        stale_ttl: timedelta | None,
    ) -> None:
        """Store a value under durations already checked.

        Also writes the stale-reserve copy for `ttl + stale_ttl` when
        `stale_ttl` is given, under the same tags. Without `stale_ttl`, an
        older stale-reserve copy is deleted.
        """
        raw = self._serialize(value)
        backend = self._get_backend()

        # Evict if at capacity and this is a new key
        if self._maxsize > 0:
            self._track(backend)
            if key not in self._keys:
                while len(self._keys) >= self._maxsize:
                    await self._evict(backend)

        await backend.set(key=_stored_key(key), value=raw, ttl=ttl, tags=tags)
        gone = self._records_in_0_47((key,))
        if stale_ttl is not None:
            # Carry the same tags so `delete_tags` invalidates the reserve
            # alongside the value it shadows.
            await backend.set(
                key=f"{_stored_key(key)}{_STALE_SUFFIX}",
                value=raw,
                ttl=ttl + stale_ttl,
                tags=tags,
            )
        else:
            gone.append(f"{_stored_key(key)}{_STALE_SUFFIX}")
        if gone:
            await backend.delete_many(keys=gone)

        if self._maxsize > 0:
            self._promote(key)

    async def _store_records(
        self, key: str, records: Mapping[str, tuple[bytes, timedelta]]
    ) -> None:
        """Store each record, a backend key to its raw bytes and TTL, as the entry of `key`.

        The records are written in order. With `maxsize`, `key` is tracked
        like a value of its own, and an eviction of `key` deletes every
        record too.
        """
        backend = self._get_backend()
        if self._maxsize > 0:
            self._track(backend)
            if key not in self._keys:
                while len(self._keys) >= self._maxsize:
                    await self._evict(backend)
        for record, (raw, ttl) in records.items():
            await backend.set(key=record, value=raw, ttl=ttl)
        if self._maxsize > 0:
            self._promote(key, tuple(records))

    async def get_or_set(
        self,
        key: Annotated[str, Doc("The cache key.")],
        factory: Annotated[
            Callable[[], T] | Callable[[], Awaitable[T]],
            Doc(
                "Sync or async callable that produces the value on a miss."
                " Awaited when it returns a coroutine."
            ),
        ],
        *,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "Per-entry TTL override, in whole seconds or as a `timedelta`."
                " Uses the default if None."
            ),
        ] = None,
        tags: Annotated[
            Sequence[str],
            Doc("Tags to associate with the entry when it is computed."),
        ] = (),
        stale_ttl: Annotated[
            int | timedelta | None,
            Doc(
                "Extra time to keep a fallback copy past the TTL, in whole"
                " seconds or as a `timedelta`. When set and the ``factory``"
                " raises on a miss, the most recent value is served instead"
                " of propagating the error, until the extra budget elapses."
                " `None` (default) propagates."
            ),
        ] = None,
        lock: Annotated[
            BackendScope | None,
            Doc(
                "How far concurrent misses on `key` share one call of"
                ' `factory`. `"process"` (default) folds them in the'
                ' process. `"host"` or `"cluster"` also folds them'
                " through the lock backend of the app's `Coordination`, the"
                " same as `@cached(lock=...)`. `None` turns folding off."
            ),
        ] = "process",
    ) -> T:
        """Return the cached value, or compute, store, and return it.

        On a hit the cached value is returned and a hit is recorded. On a
        miss the ``factory`` runs once under stampede protection, the
        result is stored with the given ``ttl`` and ``tags``, and a miss
        is recorded by the initial read. Concurrent misses on the same
        key fold into a single computation, as far as ``lock`` says.

        With ``stale_ttl`` set, a ``factory`` that raises on a miss serves
        the most recent value (kept for ``stale_ttl`` past its TTL)
        instead of propagating the error.

        Raises:
            ValueError: If ttl or stale_ttl is a float, not positive, or
                over 100 years.
            SettingsValidationError: If ``lock`` is not a backend scope or
                ``None``.
            OutOfContextError: If ``lock`` reaches past the process and the
                app has no lock backend.
            BackendScopeError: If the app runs in ``staging`` or
                ``production`` and its lock backend reaches less far than
                ``lock``.
        """
        fold = self._fold(check_fold(lock))
        entry_ttl = check_duration(ttl, "ttl") if ttl is not None else self._ttl
        stale_duration = (
            check_duration(stale_ttl, "stale_ttl")
            if stale_ttl is not None
            else None
        )
        result = await self.get(key, cast("T", _SENTINEL))
        if result is not _SENTINEL:
            return cast("T", result)

        async def compute() -> T:
            value = factory()
            # `isawaitable`, not `iscoroutine`: the annotation promises any
            # `Awaitable[T]`, and a Future or custom awaitable would
            # otherwise be stored unawaited.
            if inspect.isawaitable(value):
                value = await value
            await self._store(
                key,
                cast("T", value),
                entry_ttl,
                tags=tags,
                stale_ttl=stale_duration,
            )
            return cast("T", value)

        if stale_duration is None:
            return cast(
                "T",
                await compute_with_stampede(
                    self,
                    key,
                    compute,
                    self._stampede,
                    fold=fold,
                ),
            )

        try:
            return cast(
                "T",
                await compute_with_stampede(
                    self,
                    key,
                    compute,
                    self._stampede,
                    fold=fold,
                ),
            )
        except Exception:  # serve stale on any recompute failure
            stale = await self._read_stale(key, cast("T", _SENTINEL))
            if stale is not _SENTINEL:
                _emit.incr(
                    "grelmicro.cache.stale_serves",
                    self._metric_attrs,
                    unit="{serve}",
                )
                return cast("T", stale)
            raise

    async def get_many(
        self,
        keys: Annotated[Sequence[str], Doc("The cache keys to read.")],
    ) -> dict[str, T]:
        """Return a dict of found values for the given keys.

        Missing or expired keys are absent from the result. Records one
        hit per found key and one miss per absent key.

        """
        keys = list(keys)
        if not keys:
            return {}
        backend = self._get_backend()
        stored = {_stored_key(key): key for key in keys}
        raw = await backend.get_many(keys=list(stored))
        found = {stored[full]: value for full, value in raw.items()}
        result: dict[str, T] = {}
        for key in keys:
            if key not in found:
                self._misses += 1
                _emit.incr(
                    "grelmicro.cache.operations",
                    self._op_attrs["miss"],
                    unit="{operation}",
                )
                continue
            self._hits += 1
            _emit.incr(
                "grelmicro.cache.operations",
                self._op_attrs["hit"],
                unit="{operation}",
            )
            if self._maxsize > 0:
                self._promote_hit(key, backend)
            result[key] = self._deserialize(found[key])
        return result

    async def set_many(
        self,
        mapping: Annotated[
            Mapping[str, T],
            Doc("Key to value pairs to store."),
        ],
        *,
        ttl: Annotated[
            int | timedelta | None,
            Doc(
                "Per-entry TTL override, in whole seconds or as a `timedelta`."
                " Uses the default if None."
            ),
        ] = None,
        tags: Annotated[
            Sequence[str],
            Doc("Tags to associate with every stored entry."),
        ] = (),
    ) -> None:
        """Store many key to value pairs with one TTL and optional tags.

        Drops the stale-reserve copy of each key. With `maxsize`, only the
        keys that fit are stored, the most recent in `mapping` order.

        Raises:
            ValueError: If ttl is a float, not positive, or over 100 years.
            TypeError: If a value is neither bytes nor JSON and no
                serializer is set.
        """
        entry_ttl = check_duration(ttl, "ttl") if ttl is not None else self._ttl
        if not mapping:
            return

        items = {key: self._serialize(value) for key, value in mapping.items()}

        backend = self._get_backend()
        if self._maxsize > 0:
            self._track(backend)
            for key in items:
                if key not in self._keys:
                    while len(self._keys) >= self._maxsize:
                        await self._evict(backend)
                self._promote(key)
            items = {
                key: raw for key, raw in items.items() if key in self._keys
            }

        await backend.set_many(
            items={_stored_key(key): raw for key, raw in items.items()},
            ttl=entry_ttl,
            tags=tags,
        )
        await backend.delete_many(
            keys=[
                record
                for key in items
                for record in (
                    f"{_stored_key(key)}{_STALE_SUFFIX}",
                    *self._records_in_0_47((key,)),
                )
            ]
        )

    async def delete(
        self,
        key: Annotated[str, Doc("The cache key to delete.")],
    ) -> None:
        """Delete a key from the cache.

        Also drops the stale-reserve copy, so an explicit delete is never
        undone by a later stale serve. No-op if the key does not exist.

        """
        await self._get_backend().delete_many(
            keys=[
                _stored_key(key),
                f"{_stored_key(key)}{_STALE_SUFFIX}",
                *self._records_in_0_47((key,)),
            ]
        )
        self._keys.pop(key, None)

    async def delete_many(
        self,
        keys: Annotated[Sequence[str], Doc("The cache keys to delete.")],
    ) -> None:
        """Delete many keys from the cache.

        Keys that do not exist are ignored.

        """
        keys = list(keys)
        if not keys:
            return
        await self._get_backend().delete_many(
            keys=[
                record
                for key in keys
                for record in (
                    _stored_key(key),
                    f"{_stored_key(key)}{_STALE_SUFFIX}",
                    *self._records_in_0_47((key,)),
                )
            ]
        )
        for key in keys:
            self._keys.pop(key, None)

    async def delete_tags(
        self,
        *tags: Annotated[str, Doc("Tags whose every entry should be deleted.")],
    ) -> None:
        """Delete every entry associated with any of the given tags.

        Clears the local LRU bookkeeping, since the deleted keys are not
        known in advance.
        """
        if not tags:
            return
        await self._get_backend().delete_tags(tags=tags)
        self._keys.clear()

    async def clear(self) -> None:
        """Remove all entries from the cache."""
        backend = self._get_backend()
        if self._store_label is None:
            from grelmicro._warn_once import warn_once  # noqa: PLC0415

            warn_once(self._warned, "clear", _warn_clear, backend, self._name)
        await backend.clear()
        self._keys.clear()

    def _records_in_0_47(self, keys: Iterable[str]) -> list[str]:
        """Return the records a 0.47.0 replica keeps for `keys`.

        A write deletes them with the records of today, key by key in one
        `delete_many`, so during a rolling deploy no replica on 0.47.0 reads a value
        this one replaced. None for the cache named `default` and for a
        store, whose keys do not move.
        """
        if self._name == _DEFAULT_NAME or self._store_label is not None:
            return []
        records: list[str] = []
        for key in keys:
            stored = _key_in_0_47(self._name, key)
            records += [
                stored,
                f"{stored}{_STALE_SUFFIX}",
                f"{stored}{_XFETCH_SUFFIX}",
            ]
        return records

    def cache_info(self) -> CacheInfo:
        """Return a snapshot of cache statistics."""
        return CacheInfo(
            hits=self._hits,
            misses=self._misses,
            maxsize=self._maxsize,
            currsize=len(self._keys),
            evictions=self._evictions,
        )

    def _promote(self, key: str, records: tuple[str, ...] = ()) -> None:
        """Move a key to the most-recently-used position.

        `records` are kept with the key. Without them, the key keeps the
        records it had.
        """
        self._keys[key] = records or self._keys.get(key, ())
        self._keys.move_to_end(key)

    def _promote_hit(
        self, key: str, backend: CacheBackend, records: tuple[str, ...] = ()
    ) -> None:
        """Promote a key read from `backend`.

        A key this cache does not track yet starts being tracked only
        while there is room under `maxsize`.
        """
        self._track(backend)
        if key in self._keys or len(self._keys) < self._maxsize:
            self._promote(key, records)

    def _track(self, backend: CacheBackend) -> None:
        """Track keys on `backend`, forgetting those tracked on another one."""
        if backend is not self._keys_backend:
            self._keys.clear()
            self._keys_backend = backend

    async def _evict(self, backend: CacheBackend) -> None:
        """Evict the least recently used entry (first in key list)."""
        if not self._keys:  # pragma: no cover
            return
        lru_key, records = self._keys.popitem(last=False)
        stored = _stored_key(lru_key)
        keys = [stored, f"{stored}{_STALE_SUFFIX}", f"{stored}{_XFETCH_SUFFIX}"]
        keys.extend(record for record in records if record != stored)
        await backend.delete_many(keys=keys)
        self._evictions += 1
