"""Cache component for the Grelmicro app object."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, ClassVar, Self, cast

from typing_extensions import Doc

from grelmicro._backend_kinds import resolve_source
from grelmicro._environment import required_scope
from grelmicro.cache._protocol import CacheBackend
from grelmicro.cache.cached import cached
from grelmicro.cache.ttl import TTLCache
from grelmicro.providers._base import Provider
from grelmicro.types import BackendScope

if TYPE_CHECKING:
    from datetime import timedelta
    from types import TracebackType

    from grelmicro.cache.serializers import CacheSerializer


class Cache:
    """Cache component: wraps a `CacheBackend` and exposes the `TTLCache` factory.

    Registered as `micro.cache` after `Grelmicro.use(Cache(...))`. The
    `ttl(...)` factory builds a `TTLCache` bound to this component's backend so
    users do not need to thread `backend=` on every cache instance.

    Accepts a `Provider` or a `CacheBackend`. When given a Provider, the
    component calls `provider.cache_backend()` to build the matching adapter.

    Example:
        ```python
        from grelmicro import Grelmicro
        from grelmicro.cache import Cache, JsonSerializer
        from grelmicro.providers.redis import RedisProvider

        redis = RedisProvider("redis://localhost:6379/0")
        micro = Grelmicro(uses=[redis, Cache(redis)])
        user_cache = micro.cache.ttl(ttl=300, serializer=JsonSerializer())

        @micro.cache.cached(user_cache)
        async def get_user(user_id: int) -> dict:
            ...

        async with micro:
            user = await get_user(1)
        ```

    Read more in the [Cache](../cache/index.md) docs.
    """

    cached = staticmethod(cached)
    """Re-export of `grelmicro.cache.cached.cached` for app-style ergonomics."""

    kind: ClassVar[str] = "cache"

    default_requires: ClassVar[BackendScope] = "process"
    """Default `requires=`: a cache holds per replica unless told otherwise."""

    def __init__(
        self,
        source: Annotated[
            Provider | CacheBackend | type[Provider | CacheBackend],
            Doc(
                """
                A `Provider` (e.g. `RedisProvider`) or a `CacheBackend`
                instance. When a Provider is given, the component calls
                `provider.cache_backend()` to build the matching adapter. A zero-arg
                class (e.g. `MemoryCacheAdapter`) is instantiated for you.
                """,
            ),
        ],
        *,
        requires: Annotated[
            BackendScope | None,
            Doc(
                """
                The smallest backend scope this component accepts:
                `"process"`, `"host"` or `"cluster"`. Defaults to
                `"process"`, so any cache backend is accepted. Raise it to
                `"cluster"` for the cache an `Idempotency` rides, which has
                to hold the stored response for every replica. Checked when
                the app opens, see
                [the backend check](../deployment.md#the-backend-check).
                """,
            ),
        ] = None,
        name: Annotated[
            str,
            Doc(
                """
                Registration name. Multiple `Cache` components may coexist on
                one `Grelmicro` under different names.
                """,
            ),
        ] = "default",
    ) -> None:
        """Initialize the component with the wrapped backend."""
        self._name = name
        self._requires: BackendScope = required_scope(
            requires, self.default_requires
        )
        resolved = cast(
            "Provider | CacheBackend",
            resolve_source(
                source,
                owner="Cache",
                expects="a CacheBackend",
                protocols=(CacheBackend,),
            ),
        )
        if isinstance(resolved, Provider):
            self._backend = resolved.cache_backend()
        else:
            self._backend = resolved

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def requires(self) -> BackendScope:
        """The smallest backend scope this component accepts."""
        return self._requires

    @property
    def backend(self) -> CacheBackend:
        """The underlying `CacheBackend`."""
        return self._backend

    def ttl[T](
        self,
        *,
        ttl: int | timedelta = 60,
        maxsize: int = 0,
        name: str | None = None,
        serializer: CacheSerializer[T] | type[T] | None = None,
    ) -> TTLCache[T]:
        """Construct a `TTLCache` bound to this component's backend.

        The return type tracks the serializer's type parameter, so passing
        `JsonSerializer[User]()` yields a `TTLCache[User]`.

        Args:
            ttl: Default TTL for cached entries, in whole seconds or as a
                `timedelta`. A float is refused.
            maxsize: Maximum local cache entries (`0` means unlimited).
            name: The cache name, carried by every metric it emits.
                Defaults to this component's registration name. Name each
                cache when an app builds more than one, so a hit rate can
                be read per cache. From 0.47.0 a cache also keeps its keys
                under its name, so caches with different names never share
                an entry, and `clear()` removes only its own.
            serializer: Serialization strategy, or a type to serialize with
                `PydanticSerializer`. By default bytes are stored raw and
                other values as JSON.
        """
        return TTLCache(
            maxsize=maxsize,
            ttl=ttl,
            name=name if name is not None else self._name,
            backend=self._backend,
            serializer=serializer,
        )

    async def __aenter__(self) -> Self:
        """Open the underlying backend."""
        await self._backend.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close the underlying backend."""
        await self._backend.__aexit__(exc_type, exc, tb)
        return None
