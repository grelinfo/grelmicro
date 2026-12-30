"""Valkey Provider."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self, cast

from pydantic import BeforeValidator, UrlConstraints
from pydantic_core import MultiHostUrl
from typing_extensions import Doc

from grelmicro._unset import UNSET, Unset

# Runtime import: pydantic resolves the annotation on `_ValkeyEnvSettings.url`
# from module globals when it builds the model.
from grelmicro.providers._url import escape_commas
from grelmicro.providers.redis import (
    RedisConfig,
    RedisProvider,
    _checked_prefix,
    _config_timeouts,
    _RedisEnvSettings,
    _resolve_timeouts,
    _resolve_url,
    _sentinel_kwargs,
)
from grelmicro.types import SecretUrl

if TYPE_CHECKING:
    from pydantic import RedisDsn

    from grelmicro.cache.redis import RedisCacheAdapter
    from grelmicro.coordination.redis import (
        RedisLeaderElectionAdapter,
        RedisLockAdapter,
        RedisReadWriteLockAdapter,
        RedisScheduleAdapter,
        RedisSemaphoreAdapter,
    )
    from grelmicro.resilience.circuitbreaker.redis import (
        RedisCircuitBreakerAdapter,
    )
    from grelmicro.resilience.ratelimiter.redis import (
        RedisRateLimiterAdapter,
    )
    from grelmicro.task.redis import RedisJobAdapter


__all__ = [
    "ValkeyConfig",
    "ValkeyProvider",
]


ValkeyAnyDsn = Annotated[
    MultiHostUrl,
    UrlConstraints(
        allowed_schemes=[
            "valkey",
            "valkeys",
            "valkey+sentinel",
            "valkey+cluster",
            "redis",
            "rediss",
            "unix",
            "redis+sentinel",
            "redis+cluster",
        ]
    ),
    BeforeValidator(escape_commas),
]
"""Every URL scheme `ValkeyProvider` understands.

Valkey's own schemes and Redis's, because `valkey-py` reads both and a
deployment that names the server it runs should not have to say `redis`.
"""


class ValkeyConfig(RedisConfig):
    """Valkey connection settings.

    The same fields as `RedisConfig`, with Valkey's own URL schemes
    accepted alongside Redis's. Pass it to
    `ValkeyProvider.from_config(cfg)`, which also takes a `RedisConfig`.
    """

    url: SecretUrl[ValkeyAnyDsn] | None = None


class _ValkeyEnvSettings(_RedisEnvSettings):
    """Read Valkey settings from the environment, Valkey schemes included."""

    url: SecretUrl[ValkeyAnyDsn] | None = None


class ValkeyProvider(RedisProvider):
    """Valkey connection provider.

    Holds the resolved URL and an async Valkey client. Adapters
    (`RedisLockAdapter`, `RedisCacheAdapter`, ...) borrow the client
    from a provider instead of opening their own pool, so multiple
    components against the same Valkey share one connection.

    `ValkeyProvider` is a subclass of `RedisProvider`. All Redis adapters
    accept it in place of a `RedisProvider`. The underlying client comes
    from `valkey.asyncio` instead of `redis.asyncio`.

    Construction forms (FastStream-style):

    ```python
    ValkeyProvider("valkey://localhost:6379")    # positional URL
    ValkeyProvider(url="redis://...")            # either vendor's scheme
    ValkeyProvider(host="x", port=6379, db=0)   # decomposed kwargs
    ValkeyProvider()                             # env-driven (VALKEY_*)
    ValkeyProvider(env_prefix="CACHE_VALKEY_")  # custom env prefix
    ValkeyProvider.from_config(ValkeyConfig(...))  # from a config object
    ValkeyProvider.from_client(client)           # bring-your-own client
    ```

    The provider is an async context manager: enter it to open the
    Valkey client, exit to close it. Adapters delegate their lifecycle
    to the provider when one is supplied.

    Read more in the [Providers](../providers/index.md) docs.
    """

    short_name: ClassVar[str] = "valkey"
    _distribution: ClassVar[str] = "valkey"
    _public_name: ClassVar[str] = "ValkeyProvider"

    _valkey_bound: ClassVar[bool] = False

    def __init__(  # noqa: PLR0913
        self,
        url: Annotated[
            RedisDsn | str | None,
            Doc(
                """
                The Valkey URL. Mutually exclusive with `host`.
                """,
            ),
        ] = None,
        *,
        host: Annotated[
            str | None,
            Doc("Valkey host. Mutually exclusive with `url`."),
        ] = None,
        port: Annotated[int | None, Doc("Valkey port.")] = None,
        db: Annotated[int | None, Doc("Valkey database index.")] = None,
        password: Annotated[str | None, Doc("Valkey password.")] = None,
        sentinel_password: Annotated[
            str | None,
            Doc(
                """
                Password for the Sentinel servers themselves, when they run
                with `requirepass`. Applies only to a `redis+sentinel://`
                URL, and only when set.
                """
            ),
        ] = None,
        socket_timeout: Annotated[
            float | Unset | None,
            Doc(
                """
                Seconds to wait for each reply. A call to a server that stops
                answering raises `TimeoutError` after it. Reads
                `{env_prefix}SOCKET_TIMEOUT` when left out. Left out
                everywhere, the client library's default applies: 5 s from
                valkey-py 6.1, none before. `None` waits with no limit.
                """
            ),
        ] = UNSET,
        connect_timeout: Annotated[
            float | Unset | None,
            Doc(
                """
                Seconds to wait for a connection to open. Reads
                `{env_prefix}CONNECT_TIMEOUT` when left out. Left out
                everywhere, the client library's default applies.
                """
            ),
        ] = UNSET,
        prefix: Annotated[
            str,
            Doc(
                """
                Namespace for every key the stores built on this provider
                write, such as `"myapp:"`. Each store puts it before its own
                `prefix`. Empty by default, so no key changes.
                """
            ),
        ] = "",
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix. Defaults to `VALKEY_` so
                `VALKEY_URL`, `VALKEY_HOST`, ... are read out of the box.
                Override to split pools: `CACHE_VALKEY_`, `SESSION_VALKEY_`.
                """,
            ),
        ] = "VALKEY_",
        env_load: Annotated[
            bool,
            Doc(
                """
                When True (default), missing kwargs fall back to
                environment variables under `env_prefix`. Set to False
                to use kwargs only and never touch the environment.
                """,
            ),
        ] = True,
    ) -> None:
        """Initialize the provider and resolve the connection URL."""
        self._bind_valkey_classes()
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = env_prefix
        resolved, resolved_sentinel_password = _resolve_url(
            settings_cls=_ValkeyEnvSettings,
            url=url,
            host=host,
            port=port,
            db=db,
            password=password,
            sentinel_password=sentinel_password,
            env_prefix=env_prefix,
            env_load=env_load,
        )
        self._url, self._safe_url = resolved
        self._sentinel = None
        self._client = self._build_client(
            self._url,
            sentinel_kwargs=_sentinel_kwargs(
                self._url, resolved_sentinel_password, env_prefix=env_prefix
            ),
            timeouts=_resolve_timeouts(
                socket_timeout=socket_timeout,
                connect_timeout=connect_timeout,
                env_prefix=env_prefix,
                env_load=env_load,
            ),
        )
        self._own = True

    @classmethod
    def _bind_valkey_classes(cls) -> None:
        """Swap the client classes to their `valkey.asyncio` equivalents.

        Done lazily so importing this module never imports `valkey`.
        `redis+sentinel://` and `redis+cluster://` URLs build a Valkey
        Sentinel or Cluster client exactly as `RedisProvider` does for
        Redis.
        """
        if cls.__dict__.get("_valkey_bound"):
            return
        from valkey.asyncio.client import Valkey  # noqa: PLC0415
        from valkey.asyncio.cluster import ValkeyCluster  # noqa: PLC0415
        from valkey.asyncio.sentinel import Sentinel  # noqa: PLC0415

        cls._redis_class = Valkey
        cls._cluster_class = ValkeyCluster
        cls._sentinel_class = Sentinel
        cls._valkey_bound = True

    @property
    def is_cluster(self) -> bool:
        """Whether the underlying client is a Valkey Cluster client."""
        return isinstance(self._client, self._cluster_class)

    def instrument(self, tracer_provider: Any) -> bool:  # noqa: ANN401
        """Attach grelmicro's first-party Valkey instrumentor.

        valkey-py has no official OpenTelemetry package, so grelmicro ships
        `ValkeyInstrumentor`, which reuses the Redis span factories against the
        `valkey.*` classes. Patching is process-wide (every valkey client),
        matching how the Postgres provider instruments asyncpg.
        """
        from grelmicro.trace._valkey import ValkeyInstrumentor  # noqa: PLC0415

        instrumentor = ValkeyInstrumentor()
        instrumentor.instrument(tracer_provider=tracer_provider)
        self._valkey_instrumentor = instrumentor
        return True

    def uninstrument(self) -> None:
        """Detach the Valkey instrumentor attached by `instrument`."""
        instrumentor = getattr(self, "_valkey_instrumentor", None)
        if instrumentor is not None:
            instrumentor.uninstrument()
            self._valkey_instrumentor = None  # type: ignore[assignment]

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            RedisConfig,
            Doc(
                """
                Pre-built `ValkeyConfig` or `RedisConfig` carrying the
                connection settings.
                """
            ),
        ],
        *,
        env_prefix: str = "VALKEY_",
    ) -> Self:
        """Build a provider from a `ValkeyConfig` or `RedisConfig` instance.

        The config is treated as authoritative: no environment reads.
        """
        return cls(
            # Passed whole, so the provider shows the URL as it was written.
            url=cast("str | None", config.url),
            host=config.host,
            port=config.port,
            db=config.db,
            password=(
                config.password.get_secret_value() if config.password else None
            ),
            sentinel_password=(
                config.sentinel_password.get_secret_value()
                if config.sentinel_password
                else None
            ),
            **_config_timeouts(config),
            prefix=config.prefix,
            env_prefix=env_prefix,
            env_load=False,
        )

    @classmethod
    def from_client(
        cls,
        client: Annotated[  # noqa: ANN401
            Any,
            Doc("A pre-built `valkey.asyncio.Valkey` client."),
        ],
        *,
        own: Annotated[
            bool,
            Doc(
                """
                When True, the provider closes the client on `__aexit__`.
                When False (default), the caller keeps ownership and
                must close the client themselves.
                """,
            ),
        ] = False,
        prefix: Annotated[
            str,
            Doc("Namespace for every key the provider's stores write."),
        ] = "",
    ) -> Self:
        """Build a provider that wraps an existing native client.

        Use this when you already own a Valkey client (custom retry,
        sentinel, auth, testcontainers fixture, ...) and want
        grelmicro components to use it.
        """
        cls._bind_valkey_classes()
        self = cls.__new__(cls)
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = "VALKEY_"
        self._url = self._safe_url = ""
        self._sentinel = None
        self._client = client
        self._own = own
        return self

    @classmethod
    def sentinel(cls, **kwargs: Any) -> Self:  # noqa: ANN401
        """Build a provider backed by Valkey Sentinel."""
        cls._bind_valkey_classes()
        return super().sentinel(**kwargs)

    @classmethod
    def cluster(cls, **kwargs: Any) -> Self:  # noqa: ANN401
        """Build a provider backed by a Valkey Cluster."""
        cls._bind_valkey_classes()
        return super().cluster(**kwargs)

    def lock_backend(self, **kwargs: Any) -> RedisLockAdapter:  # noqa: ANN401
        """Build a `RedisLockAdapter` bound to this provider."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisLockAdapter,
        )

        return RedisLockAdapter(provider=self, **kwargs)

    def readwritelock_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> RedisReadWriteLockAdapter:
        """Return a `RedisReadWriteLockAdapter` bound to this provider."""
        return super().readwritelock_backend(**kwargs)

    def leaderelection_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> RedisLeaderElectionAdapter:
        """Build a `RedisLeaderElectionAdapter` bound to this provider."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisLeaderElectionAdapter,
        )

        return RedisLeaderElectionAdapter(provider=self, **kwargs)

    def schedule_backend(self, **kwargs: Any) -> RedisScheduleAdapter:  # noqa: ANN401
        """Build a `RedisScheduleAdapter` bound to this provider."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisScheduleAdapter,
        )

        return RedisScheduleAdapter(provider=self, **kwargs)

    def job_backend(self, **kwargs: Any) -> RedisJobAdapter:  # noqa: ANN401
        """Build a `RedisJobAdapter` bound to this provider."""
        from grelmicro.task.redis import RedisJobAdapter  # noqa: PLC0415

        return RedisJobAdapter(provider=self, **kwargs)

    def semaphore_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> RedisSemaphoreAdapter:
        """Build a `RedisSemaphoreAdapter` bound to this provider."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisSemaphoreAdapter,
        )

        return RedisSemaphoreAdapter(provider=self, **kwargs)

    def cache_backend(self, **kwargs: Any) -> RedisCacheAdapter:  # noqa: ANN401
        """Build a `RedisCacheAdapter` bound to this provider."""
        from grelmicro.cache.redis import RedisCacheAdapter  # noqa: PLC0415

        return RedisCacheAdapter(provider=self, **kwargs)

    def ratelimiter_backend(self, **kwargs: Any) -> RedisRateLimiterAdapter:  # noqa: ANN401
        """Build a `RedisRateLimiterAdapter` bound to this provider."""
        from grelmicro.resilience.ratelimiter.redis import (  # noqa: PLC0415
            RedisRateLimiterAdapter,
        )

        return RedisRateLimiterAdapter(provider=self, **kwargs)

    def circuitbreaker_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> RedisCircuitBreakerAdapter:
        """Build a `RedisCircuitBreakerAdapter` bound to this provider."""
        from grelmicro.resilience.circuitbreaker.redis import (  # noqa: PLC0415
            RedisCircuitBreakerAdapter,
        )

        return RedisCircuitBreakerAdapter(provider=self, **kwargs)

    async def __aenter__(self) -> Self:
        """Open the provider. The client is already constructed eagerly."""
        self._entered += 1
        return self
