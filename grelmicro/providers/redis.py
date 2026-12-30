"""Redis Provider."""

from __future__ import annotations

import math
import re
from importlib.metadata import version as _version
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self, cast
from urllib.parse import SplitResult, parse_qs, urlsplit, urlunsplit

from pydantic import (
    BeforeValidator,
    ConfigDict,
    RedisDsn,
    SecretStr,
    ValidationError,
)
from pydantic.networks import UrlConstraints
from pydantic_core import MultiHostUrl, Url
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from redis.asyncio.client import Redis
from redis.asyncio.cluster import RedisCluster
from redis.asyncio.sentinel import Sentinel
from typing_extensions import Doc

from grelmicro._config import refuse_link_shaped_port, settings_sources
from grelmicro._diagnostics import SENTINEL_PASSWORD, diagnostic
from grelmicro._redact import MASK, redact_url
from grelmicro._unset import UNSET, Unset
from grelmicro.errors import (
    SentinelPasswordWarning,
    SettingsValidationError,
)
from grelmicro.providers._base import Provider
from grelmicro.providers._url import (
    ResolvedUrl,
    composed,
    escape_commas,
    quote_credential,
    quote_literal,
    resolve_url,
    resolved,
)
from grelmicro.types import SecretUrl, _InputHidingModel

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from types import TracebackType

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
    "RedisConfig",
    "RedisProvider",
]


RedisAnyDsn = Annotated[
    MultiHostUrl,
    UrlConstraints(
        allowed_schemes=[
            "redis",
            "rediss",
            "unix",
            "redis+sentinel",
            "redis+cluster",
        ]
    ),
    BeforeValidator(escape_commas),
]
"""Every Redis URL scheme the provider understands.

Multi-host so `redis+sentinel://a:26379,b:26379/mymaster/0` and
`redis+cluster://a:6379,b:6379` validate, and the same type serves the
constructor, `RedisConfig`, and the environment so all three accept the same
URLs.
"""


def _refuse_bool(value: object) -> object:
    """Refuse a bool, which a float field would turn into 1.0 or 0.0."""
    if isinstance(value, bool):
        msg = "a timeout takes a number of seconds, not True or False"
        raise ValueError(msg)  # noqa: TRY004 - pydantic reports a ValueError
    return value


class RedisConfig(_InputHidingModel):
    """Redis connection settings.

    Plain `BaseModel` (env-free). Pass to `RedisProvider.from_config(cfg)`
    or build a `RedisProvider` directly from kwargs. The env path lives
    on the provider, not the config.

    A rejected value is never echoed back: a mistyped URL would carry the
    password into the `ValidationError` text.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    url: SecretUrl[RedisAnyDsn] | None = None
    host: str | None = None
    port: int = 6379
    db: int = 0
    password: SecretStr | None = None
    sentinel_password: SecretStr | None = None
    socket_timeout: Annotated[float | None, BeforeValidator(_refuse_bool)] = (
        None
    )
    connect_timeout: Annotated[float | None, BeforeValidator(_refuse_bool)] = (
        None
    )
    prefix: str = ""


class _RedisEnvSettings(BaseSettings):
    """Read Redis settings from the environment (env_prefix-driven)."""

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    url: SecretUrl[RedisAnyDsn] | None = None
    host: str | None = None
    port: int = 6379
    db: int = 0
    password: SecretStr | None = None
    sentinel_password: SecretStr | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Read a Kubernetes service link in `{env_prefix}PORT` as unset."""
        return settings_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )


class _RedisTimeoutEnvSettings(BaseSettings):
    """Read only the timeouts from the environment.

    Kept apart from `_RedisEnvSettings` so a provider given a URL never
    validates an unrelated `{env_prefix}URL` set in the environment.
    """

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    socket_timeout: float | None = None
    connect_timeout: float | None = None


_DRIVER_KEYWORDS: Mapping[str, str] = {
    "socket_timeout": "socket_timeout",
    "connect_timeout": "socket_connect_timeout",
}
"""The client library keyword of each provider timeout keyword."""

_BOUNDING_RELEASES: Mapping[str, tuple[int, int]] = {
    "redis": (8, 0),
    "valkey": (6, 1),
}
"""The first release of each client library that bounds a reply by default.

Both then wait 5 s for a reply. Earlier releases wait with no limit.
"""


class RedisProvider(Provider):
    """Redis connection provider.

    Holds the resolved URL and an async Redis client. Adapters
    (`RedisLockAdapter`, `RedisCacheAdapter`, ...) borrow the client
    from a provider instead of opening their own pool, so multiple
    components against the same Redis share one connection.

    Construction forms (FastStream-style):

    ```python
    RedisProvider("redis://localhost:6379")     # positional URL
    RedisProvider(url="redis://...")            # keyword URL
    RedisProvider(host="x", port=6379, db=0)    # decomposed kwargs
    RedisProvider()                             # env-driven (REDIS_*)
    RedisProvider(env_prefix="CACHE_REDIS_")    # custom env prefix
    RedisProvider.from_config(RedisConfig(...)) # from a config object
    RedisProvider.from_client(client)           # bring-your-own client
    ```

    The provider is an async context manager: enter it to open the
    Redis client, exit to close it. Adapters delegate their lifecycle
    to the provider when one is supplied.

    Read more in the [Providers](../providers/index.md) docs.
    """

    short_name: ClassVar[str] = "redis"

    _entered: int = 0
    """How many open scopes hold this provider, read by `_is_open`."""

    _prefix: str = ""
    """Namespace every store built on this provider writes under."""

    _redis_class: ClassVar[type[Any]] = Redis
    _cluster_class: ClassVar[type[Any]] = RedisCluster
    _sentinel_class: ClassVar[type[Any]] = Sentinel
    _distribution: ClassVar[str] = "redis"
    """The client library, whose release says if it bounds a reply."""
    _public_name: ClassVar[str] = "RedisProvider"
    """The name the warning for a missing command timeout gives."""

    def __init__(  # noqa: PLR0913
        self,
        url: Annotated[
            RedisDsn | str | None,
            Doc(
                """
                The Redis URL. Mutually exclusive with `host`.
                """,
            ),
        ] = None,
        *,
        host: Annotated[
            str | None,
            Doc("Redis host. Mutually exclusive with `url`."),
        ] = None,
        port: Annotated[int | None, Doc("Redis port.")] = None,
        db: Annotated[int | None, Doc("Redis database index.")] = None,
        password: Annotated[str | None, Doc("Redis password.")] = None,
        sentinel_password: Annotated[
            str | None,
            Doc(
                """
                Password for the Sentinel servers themselves, when they run
                with `requirepass`. Applies only to a `redis+sentinel://`
                URL, and only when set: `AUTH` against a server without
                `requirepass` fails, so the data password is never reused
                here.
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
                redis-py 8, none before. `None` waits with no limit.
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
                Environment variable prefix. Defaults to `REDIS_` so
                `REDIS_URL`, `REDIS_HOST`, ... are read out of the box.
                Override to split pools: `CACHE_REDIS_`, `SESSION_REDIS_`.
                """,
            ),
        ] = "REDIS_",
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
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = env_prefix
        resolved, resolved_sentinel_password = _resolve_url(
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
        self._sentinel: Sentinel | None = None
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
        self._instrumentor: Any = None
        self._own = True

    def _build_client(
        self,
        url: str,
        *,
        sentinel_kwargs: Mapping[str, Any] | None = None,
        composed: bool = False,
        timeouts: Mapping[str, float | None],
    ) -> Any:  # noqa: ANN401
        """Build the async client matching the URL scheme.

        `redis://`, `rediss://`, and `unix://` open a plain client.
        `redis+sentinel://` opens a `Sentinel` and returns its master
        proxy. `redis+cluster://` opens a `RedisCluster`.

        `composed` says that the URL was put together from separate
        settings, so the master name may hold any character.

        `timeouts` holds the client library keywords of the timeouts set in
        code or the environment. A Sentinel takes them for its own
        connections too, unless `sentinel_kwargs` sets them.

        Warns when no command timeout is set and the client library waits
        for a reply with no limit.
        """
        scheme = url.split("://", 1)[0].lower() if "://" in url else ""
        # A Sentinel URL takes no query: `_check_sentinel_url` refuses one.
        options = (
            {}
            if _is_sentinel(scheme)
            else parse_qs(
                url.partition("?")[2].partition("#")[0], keep_blank_values=True
            )
        )
        query = set(options)
        # Checked on every URL kind: an empty value would be dropped.
        url_timeouts = _query_timeouts(options)
        for key, value in timeouts.items():
            if value is not None and not _usable_timeout(value):
                name = {v: k for k, v in _DRIVER_KEYWORDS.items()}[key]
                msg = (
                    f"{name} is set to a value that is not a positive number. "
                    "Pass the seconds to wait, or None to wait with no limit."
                )
                raise SettingsValidationError(msg)
        if in_url := sorted(query & set(timeouts)):
            msg = (
                f"the Redis URL already sets {', '.join(in_url)}, so a "
                "timeout set beside it is refused. Set it in one place."
            )
            raise SettingsValidationError(msg)
        if "socket_timeout" not in {
            *timeouts,
            *query,
        } and not _driver_bounds_replies(self._distribution):
            # Imported here: a provider that sets its timeouts never loads it.
            from grelmicro._deprecation import no_command_timeout  # noqa: PLC0415

            no_command_timeout(self._public_name).warn(outside=True)
        if _is_sentinel(scheme):
            if not composed:
                _check_sentinel_url(url)
            parts = _parse_multihost_url(url)
            self._sentinel = self._sentinel_class(
                parts.hosts,
                username=parts.username,
                password=parts.password,
                sentinel_kwargs={**timeouts, **sentinel_kwargs}
                if sentinel_kwargs is not None
                else None,
                **timeouts,
            )
            return self._sentinel.master_for(
                parts.service_name,
                db=parts.db,
                username=parts.username,
                password=parts.password,
            )
        if _is_cluster(scheme):
            import importlib  # noqa: PLC0415

            cluster_node = importlib.import_module(
                self._cluster_class.__module__
            ).ClusterNode
            parts = _parse_multihost_url(url)
            first_host, first_port = parts.hosts[0]
            # The cluster client reads no URL query, so the timeouts it sets
            # are passed as keywords, as `from_url` does on one server.
            timeouts = {**timeouts, **url_timeouts}
            return self._cluster_class(
                host=first_host,
                port=first_port,
                startup_nodes=[
                    cluster_node(host, port) for host, port in parts.hosts
                ],
                username=parts.username,
                password=parts.password,
                **timeouts,
            )
        _check_port(url)
        try:
            return self._redis_class.from_url(url, **timeouts)
        except ValueError as error:
            # It names the option it refuses. Its own cause quotes the value.
            msg = str(error)
        raise SettingsValidationError(msg)

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            RedisConfig,
            Doc("Pre-built `RedisConfig` carrying the connection settings."),
        ],
        *,
        env_prefix: str = "REDIS_",
    ) -> Self:
        """Build a provider from a `RedisConfig` instance.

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
        client: Annotated[
            Redis,
            Doc("A pre-built `redis.asyncio.Redis` client."),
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

        Use this when you already own a Redis client (custom retry,
        sentinel, auth, testcontainers fixture, ...) and want
        grelmicro components to use it.
        """
        self = cls.__new__(cls)
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = "REDIS_"
        self._url = self._safe_url = ""
        self._sentinel = None
        self._client = client
        self._instrumentor = None
        self._own = own
        return self

    @classmethod
    def sentinel(
        cls,
        *,
        sentinels: Annotated[
            Sequence[tuple[str, int]],
            Doc("Sentinel `(host, port)` pairs to query for the master."),
        ],
        service_name: Annotated[
            str,
            Doc("The Sentinel master group name to resolve."),
        ],
        db: Annotated[int, Doc("Database index for data connections.")] = 0,
        password: Annotated[
            str | None,
            Doc(
                """
                Password for the data connections only. Pass
                `sentinel_kwargs={"password": ...}` when the Sentinels
                need one.
                """,
            ),
        ] = None,
        sentinel_kwargs: Annotated[
            Mapping[str, Any] | None,
            Doc(
                """
                Extra keyword arguments passed to the Sentinel
                connections only (not the data connections). Use it for a
                distinct Sentinel password or TLS settings.
                """,
            ),
        ] = None,
        socket_timeout: Annotated[
            float | Unset | None,
            Doc("Seconds to wait for each reply. `None` waits with no limit."),
        ] = UNSET,
        connect_timeout: Annotated[
            float | Unset | None,
            Doc("Seconds to wait for a connection to open."),
        ] = UNSET,
        prefix: Annotated[
            str,
            Doc("Namespace for every key the provider's stores write."),
        ] = "",
        env_prefix: Annotated[
            str,
            Doc("Environment variable prefix recorded on the provider."),
        ] = "REDIS_",
    ) -> Self:
        """Build a provider backed by Redis Sentinel.

        Resolves the master through Sentinel and routes every command to
        it. The client re-resolves the master on failover, so wrap calls
        in the resilience patterns to survive the brief window where
        in-flight commands can error.
        """
        url = _compose_sentinel_url(
            sentinels=sentinels,
            service_name=service_name,
            db=db,
            password=password,
        )
        self = cls.__new__(cls)
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = env_prefix
        self._url = url
        self._safe_url = redact_url(url)
        self._sentinel = None
        self._client = self._build_client(
            url,
            sentinel_kwargs=sentinel_kwargs,
            composed=True,
            timeouts=_given_timeouts(socket_timeout, connect_timeout),
        )
        self._instrumentor = None
        self._own = True
        return self

    @classmethod
    def cluster(
        cls,
        *,
        nodes: Annotated[
            Sequence[tuple[str, int]],
            Doc("Cluster seed `(host, port)` pairs for node discovery."),
        ],
        password: Annotated[
            str | None,
            Doc("Password applied to every cluster connection."),
        ] = None,
        socket_timeout: Annotated[
            float | Unset | None,
            Doc("Seconds to wait for each reply. `None` waits with no limit."),
        ] = UNSET,
        connect_timeout: Annotated[
            float | Unset | None,
            Doc("Seconds to wait for a connection to open."),
        ] = UNSET,
        prefix: Annotated[
            str,
            Doc("Namespace for every key the provider's stores write."),
        ] = "",
        env_prefix: Annotated[
            str,
            Doc("Environment variable prefix recorded on the provider."),
        ] = "REDIS_",
    ) -> Self:
        """Build a provider backed by a Redis Cluster.

        The cluster client discovers the full topology from the seed
        nodes and routes each key to its owning slot. A store that touches
        several keys at once keeps them in one slot under a hash tag: see
        the hash-tag rule in the [Redis](../providers/redis.md) docs.
        """
        url = _compose_cluster_url(nodes=nodes, password=password)
        self = cls.__new__(cls)
        self._prefix = _checked_prefix(prefix)
        self._env_prefix = env_prefix
        self._url = url
        self._safe_url = redact_url(url)
        self._sentinel = None
        self._client = self._build_client(
            url, timeouts=_given_timeouts(socket_timeout, connect_timeout)
        )
        self._instrumentor = None
        self._own = True
        return self

    @property
    def url(self) -> str:
        """Resolved Redis URL (empty for `from_client` providers).

        !!! warning
            The string may contain the password in the userinfo section
            (`redis://:secret@host`). Treat the result as a credential.
            Do not log it. Use `safe_url` for any operator-facing output.
        """
        return self._url

    @property
    def safe_url(self) -> str:
        """Resolved Redis URL with the password redacted.

        Safe to log or include in operator-facing diagnostics. The
        password is replaced with `***` whenever present.
        """
        return self._safe_url

    def __repr__(self) -> str:
        """Return a safe representation that never exposes the password."""
        cls = type(self).__name__
        return f"{cls}(url={self.safe_url!r})"

    @property
    def env_prefix(self) -> str:
        """Environment variable prefix used to resolve missing kwargs."""
        return self._env_prefix

    @property
    def prefix(self) -> str:
        """Namespace every store built on this provider writes under.

        Each store puts it before its own `prefix`. Empty by default.
        """
        return self._prefix

    @property
    def is_cluster(self) -> bool:
        """Whether the underlying client is a Redis Cluster client.

        A store that touches several keys at once reads it to keep them
        in one slot under a hash tag.
        """
        return isinstance(self._client, RedisCluster)

    @property
    def client(self) -> Any:  # noqa: ANN401
        """The underlying async Redis client.

        A `redis.asyncio.Redis` for standalone and Sentinel URLs (the
        Sentinel form returns the master proxy), or a
        `redis.asyncio.cluster.RedisCluster` for cluster URLs.

        Raises:
            OutOfContextError: While `micro.fake()` leaves this Provider
                closed.
        """
        if self._skips:
            self._refuse_if_left_closed()
        return self._client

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
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisReadWriteLockAdapter,
        )

        return RedisReadWriteLockAdapter(provider=self, **kwargs)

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

    async def check(self) -> None:
        """`PING` Redis to prove the connection is reachable."""
        await self.client.ping()

    def instrument(self, tracer_provider: Any) -> bool:  # noqa: ANN401
        """Attach the Redis OpenTelemetry instrumentor to this client.

        Uses per-instance `instrument_client`, so only this provider's client
        is traced, not every Redis client in the process. Returns `False` when
        `opentelemetry-instrumentation-redis` is not installed.
        """
        try:
            from opentelemetry.instrumentation.redis import (  # noqa: PLC0415
                RedisInstrumentor,
            )
        except ImportError:  # pragma: no cover
            return False
        self._instrumentor = RedisInstrumentor()
        self._instrumentor.instrument_client(
            self._client, tracer_provider=tracer_provider
        )
        return True

    def uninstrument(self) -> None:
        """Detach the Redis instrumentor from this client."""
        if self._instrumentor is not None:
            self._instrumentor.uninstrument_client(self._client)
            self._instrumentor = None

    def _is_open(self) -> bool:
        """Return whether something entered this provider."""
        return self._entered > 0

    async def __aenter__(self) -> Self:
        """Open the provider. The client is already constructed eagerly."""
        self._entered += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the client when the provider owns it."""
        self._entered -= 1
        if self._own:
            await self._client.aclose()
            if self._sentinel is not None:
                for sentinel in self._sentinel.sentinels:
                    await sentinel.aclose()


def _resolve_url(
    *,
    url: RedisDsn | str | None,
    host: str | None,
    port: int | None,
    db: int | None,
    password: str | None,
    sentinel_password: str | None,
    env_prefix: str,
    env_load: bool,
    settings_cls: type[_RedisEnvSettings] = _RedisEnvSettings,
) -> tuple[ResolvedUrl, str | None]:
    """Resolve the connection URL and Sentinel password from kwargs and env.

    `settings_cls` carries the URL type both paths validate against, so
    `ValkeyProvider` reads `valkey://` where `RedisProvider` does not, and a
    URL passed to the constructor is accepted or refused exactly as the same
    URL set in the environment.
    """
    if url is not None and host is not None:
        msg = "pass either `url` or `host`, not both"
        raise SettingsValidationError(msg)

    if url is not None:
        try:
            validated = resolve_url(url, settings_cls=settings_cls)
        except ValidationError as error:
            raise SettingsValidationError(error) from None
        return (
            _apply_password(validated, password, source="`password`"),
            sentinel_password,
        )

    if host is not None:
        return (
            _compose_url(
                host=host, port=port or 6379, db=db or 0, password=password
            ),
            sentinel_password,
        )

    if not env_load:
        msg = "no `url` or `host` provided and env_load is False"
        raise SettingsValidationError(msg)

    try:
        # `_env_prefix` is a pydantic-settings runtime kwarg that overrides
        # `model_config["env_prefix"]` per call. The stubs do not expose it,
        # so static checkers reject it even though the runtime accepts it.
        settings = settings_cls(_env_prefix=env_prefix)
    except ValidationError as error:
        refuse_link_shaped_port(error, {"port": (f"{env_prefix}PORT",)})
        raise SettingsValidationError(error) from None

    if settings.url is not None and settings.host is not None:
        msg = f"set either {env_prefix}URL or {env_prefix}HOST, not both"
        raise SettingsValidationError(msg)
    # `is not None`, not `or`: an explicitly passed empty string is a value
    # the caller chose, and falling through to the environment would invert
    # the precedence every other field follows.
    resolved_sentinel = (
        sentinel_password
        if sentinel_password is not None
        else (
            settings.sentinel_password.get_secret_value()
            if settings.sentinel_password
            else None
        )
    )
    if settings.url is not None:
        return (
            _apply_password(
                resolved(settings.url),
                settings.password.get_secret_value()
                if settings.password
                else None,
                source=f"{env_prefix}PASSWORD",
            ),
            resolved_sentinel,
        )
    if settings.host is not None:
        # A kwarg passed beside the env host wins over its env variable.
        return (
            _compose_url(
                host=settings.host,
                port=port if port is not None else settings.port,
                db=db if db is not None else settings.db,
                password=(
                    password
                    if password is not None
                    else (
                        settings.password.get_secret_value()
                        if settings.password
                        else None
                    )
                ),
            ),
            resolved_sentinel,
        )
    msg = f"either {env_prefix}URL or {env_prefix}HOST must be set"
    raise SettingsValidationError(msg)


def _config_timeouts(config: RedisConfig) -> dict[str, float | Unset | None]:
    """Return the timeouts of `config`, with one it leaves out as `UNSET`."""
    return {
        name: getattr(config, name)
        if name in config.model_fields_set
        else UNSET
        for name in _DRIVER_KEYWORDS
    }


def _query_timeouts(options: Mapping[str, list[str]]) -> dict[str, float]:
    """Return the timeouts a URL query sets, as client library keywords.

    Raises:
        SettingsValidationError: If one is set twice or is not a positive
            number. The value is not echoed, since the URL may hold a password.
    """
    timeouts: dict[str, float] = {}
    for key in _DRIVER_KEYWORDS.values():
        if key not in options:
            continue
        if len(options[key]) > 1:
            # The client library reads the first one, a check the last.
            msg = f"the Redis URL sets {key} more than once. Set it once."
            raise SettingsValidationError(msg)
        try:
            value = float(options[key][0])
        except ValueError:
            value = math.nan
        if not _usable_timeout(value):
            msg = f"the Redis URL sets {key} to a value that is not a positive number"
            raise SettingsValidationError(msg)
        timeouts[key] = value
    return timeouts


def _usable_timeout(value: object) -> bool:
    """Return whether the client library can wait `value` seconds.

    A bool or a number written as text is refused: Python counts the one as a
    number, and the client library cannot use the other.
    """
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _given_timeouts(
    socket_timeout: float | Unset | None, connect_timeout: float | Unset | None
) -> dict[str, float | None]:
    """Return the client library keywords of the timeouts passed in code."""
    given = {
        "socket_timeout": socket_timeout,
        "connect_timeout": connect_timeout,
    }
    return {
        _DRIVER_KEYWORDS[name]: value
        for name, value in given.items()
        if not isinstance(value, Unset)
    }


def _resolve_timeouts(
    *,
    socket_timeout: float | Unset | None,
    connect_timeout: float | Unset | None,
    env_prefix: str,
    env_load: bool,
) -> dict[str, float | None]:
    """Return the client library keywords of the timeouts set in code or env.

    A keyword wins over its `{env_prefix}SOCKET_TIMEOUT` or
    `{env_prefix}CONNECT_TIMEOUT`. A timeout set nowhere is left out, so the
    client library's default applies.
    """
    timeouts = _given_timeouts(socket_timeout, connect_timeout)
    if not env_load or len(timeouts) == len(_DRIVER_KEYWORDS):
        return timeouts
    try:
        # `_env_prefix` is a pydantic-settings runtime kwarg, as in
        # `_resolve_url`.
        settings = _RedisTimeoutEnvSettings(_env_prefix=env_prefix)
    except ValidationError as error:
        raise SettingsValidationError(error) from None
    for name in settings.model_fields_set:
        timeouts.setdefault(_DRIVER_KEYWORDS[name], getattr(settings, name))
    return timeouts


def _driver_bounds_replies(distribution: str) -> bool:
    """Return whether the installed `distribution` bounds a reply by default."""
    release = tuple(
        int(part) for part in re.findall(r"\d+", _version(distribution))[:2]
    )
    return release >= _BOUNDING_RELEASES[distribution]


def _sentinel_kwargs(
    url: str, sentinel_password: str | None, *, env_prefix: str
) -> dict[str, Any] | None:
    """Build the Sentinel connection kwargs for a resolved URL.

    Returns `None` unless a Sentinel password is configured, so the argument
    is absent rather than empty for every other deployment.

    A Sentinel password with a non-Sentinel URL is reported rather than
    dropped. It is a warning and not an error because one environment often
    serves several services, only some of which talk to Sentinel, and the
    variable being present is not itself a mistake.
    """
    if sentinel_password is None:
        return None
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if not _is_sentinel(scheme):
        import warnings  # noqa: PLC0415

        msg = (
            f"a Sentinel password is configured but the URL scheme is "
            f"{scheme!r}, so it was not applied. It configures the Sentinel "
            f"servers, which only a {_SENTINEL_SCHEME}:// URL connects to. "
            f"Set it with `sentinel_password=` or "
            f"{env_prefix}SENTINEL_PASSWORD."
        )
        warnings.warn(
            diagnostic(SENTINEL_PASSWORD, msg),
            SentinelPasswordWarning,
            stacklevel=4,
        )
        return None
    return {"password": sentinel_password}


def _apply_password(
    resolved: ResolvedUrl, password: str | None, *, source: str
) -> ResolvedUrl:
    """Fold a separately configured password into a URL that carries none.

    A URL in one variable and a password in another is the usual split on
    Kubernetes, where the host comes from a ConfigMap and the credential from
    a Secret. Both halves are kept.

    Raises:
        SettingsValidationError: If the URL already carries credentials and a
            password is configured too, since the two may disagree and picking
            one silently is how a wrong credential reaches the server.
    """
    if password is None:
        return resolved
    # Split properly rather than on the first `/`: a URL with a query and no
    # path would otherwise fold the query into the authority, and a query
    # value containing `@` would read as userinfo.
    try:
        parts = urlsplit(resolved.url)
    except ValueError:
        # Several hosts, one of them in brackets.
        scheme, _, rest = resolved.url.partition("://")
        netloc = re.split(r"[/?#]", rest, maxsplit=1)[0]
        parts = SplitResult(scheme, netloc, rest[len(netloc) :], "", "")
    if not parts.netloc and parts.scheme.lower() != "unix":
        return resolved
    if "@" in parts.netloc:
        msg = (
            f"the Redis URL already carries credentials, so {source} is "
            f"ambiguous. Keep the password in the URL userinfo or drop it "
            f"from the URL, not both."
        )
        raise SettingsValidationError(msg)
    netloc = f":{quote_literal(password)}@{parts.netloc}"
    applied = urlunsplit(parts._replace(netloc=netloc))
    shown_scheme, separator, shown_rest = resolved.shown.partition("://")
    if not separator:
        return ResolvedUrl(applied, redact_url(applied))
    return ResolvedUrl(applied, f"{shown_scheme}://:{MASK}@{shown_rest}")


def _check_port(url: str) -> None:
    """Refuse a port that is not one, which the driver would quote.

    Raises:
        SettingsValidationError: If the host or the port of `url` cannot be
            read. The error names neither.
    """
    try:
        parts = urlsplit(url)
        # A socket has no port, so its URL is read without one.
        _ = parts.scheme != "unix" and parts.port
    except ValueError:
        msg = (
            "invalid host or port in the URL. If it is part of the password, "
            "percent-encode the password."
        )
    else:
        return
    raise SettingsValidationError(msg)


def _compose_url(
    *, host: str, port: int, db: int, password: str | None
) -> ResolvedUrl:
    """Compose a `redis://` URL from decomposed parts."""
    return composed(
        lambda: Url.build(
            scheme="redis",
            host=host,
            port=port,
            path=str(db),
            password=quote_credential(password),
        )
    )


_SENTINEL_SCHEME = "redis+sentinel"
_CLUSTER_SCHEME = "redis+cluster"

_SENTINEL_SCHEMES = frozenset({_SENTINEL_SCHEME, "valkey+sentinel"})
"""Every scheme naming a Sentinel URL, across both vendors."""

_CLUSTER_SCHEMES = frozenset({_CLUSTER_SCHEME, "valkey+cluster"})
"""Every scheme naming a Cluster URL, across both vendors."""


def _is_sentinel(scheme: str) -> bool:
    """Return whether `scheme` names a Sentinel URL, whichever vendor wrote it.

    `ValkeyProvider` accepts `valkey+sentinel://` alongside
    `redis+sentinel://`, and both reach the same Sentinel client.
    """
    return scheme in _SENTINEL_SCHEMES


def _is_cluster(scheme: str) -> bool:
    """Return whether `scheme` names a Cluster URL, whichever vendor wrote it."""
    return scheme in _CLUSTER_SCHEMES


_DEFAULT_SENTINEL_PORT = 26379
_DEFAULT_REDIS_PORT = 6379


class _MultiHostUrl:
    """Parsed parts of a multi-host `redis+sentinel`/`redis+cluster` URL."""

    __slots__ = ("db", "hosts", "password", "service_name", "username")

    def __init__(
        self,
        *,
        hosts: list[tuple[str, int]],
        username: str | None,
        password: str | None,
        service_name: str,
        db: int,
    ) -> None:
        self.hosts = hosts
        self.username = username
        self.password = password
        self.service_name = service_name
        self.db = db


_HOSTS_END = re.compile(r"[?#]")


def _check_sentinel_url(url: str) -> None:
    """Refuse a Sentinel URL whose master name may hold a credential.

    The driver names the master it cannot find.

    Raises:
        SettingsValidationError: If `url` has a query or a fragment, or an
            `@` after its hosts. The error carries no part of `url`.
    """
    authority, _, path = url.partition("://")[2].partition("/")
    if _HOSTS_END.search(f"{authority.rpartition('@')[2]}/{path}"):
        msg = (
            "a Sentinel URL takes no `?` query and no `#` fragment. Put the "
            "password before the hosts, and percent-encode it."
        )
        raise SettingsValidationError(msg)
    if "@" in path:
        msg = (
            "the master service name in a Sentinel URL cannot hold `@`. If it "
            "is part of the password, percent-encode the password."
        )
        raise SettingsValidationError(msg)


def _parse_multihost_url(url: str) -> _MultiHostUrl:
    """Parse a `redis+sentinel`/`redis+cluster` multi-host URL.

    Authority is a comma-separated `host:port` list. For sentinel the
    first path segment is the master service name and an optional second
    segment is the database index. Userinfo credentials apply to every
    connection.
    """
    from urllib.parse import unquote  # noqa: PLC0415

    scheme, _, rest = url.partition("://")
    scheme = scheme.lower()
    default_port = (
        _DEFAULT_SENTINEL_PORT if _is_sentinel(scheme) else _DEFAULT_REDIS_PORT
    )

    authority, _, path = rest.partition("/")
    username: str | None = None
    password: str | None = None
    if "@" in authority:
        userinfo, _, authority = authority.rpartition("@")
        user_part, sep, pass_part = userinfo.partition(":")
        username = unquote(user_part) or None
        password = unquote(pass_part) if sep else None

    # What follows a `?` or a `#` names no host.
    authority = _HOSTS_END.split(authority, maxsplit=1)[0]
    hosts: list[tuple[str, int]] = []
    for item in authority.split(","):
        if not item:
            continue
        hosts.append(_parse_host(item, default_port, scheme=scheme))
    if not hosts:
        msg = f"{scheme} URL must list at least one host"
        raise SettingsValidationError(msg)

    service_name, db = (
        _parse_sentinel_path(path) if _is_sentinel(scheme) else ("", 0)
    )

    return _MultiHostUrl(
        hosts=hosts,
        username=username,
        password=password,
        service_name=service_name,
        db=db,
    )


def _parse_host(
    item: str, default_port: int, *, scheme: str
) -> tuple[str, int]:
    """Return the host and the port of one `host:port` in a multi-host URL."""
    try:
        parsed = urlsplit(f"//{item}")
        host, port = parsed.hostname, parsed.port
    except ValueError:
        msg = f"invalid host or port in {scheme} URL"
    else:
        if host:
            return host, port or default_port
        msg = f"missing host in {scheme} URL"
    raise SettingsValidationError(msg)


def _parse_sentinel_path(path: str) -> tuple[str, int]:
    """Return the master service name and the database index in a Sentinel path."""
    segments = [segment for segment in path.split("/") if segment]
    if not segments:
        msg = "redis+sentinel URL must name the master service"
        raise SettingsValidationError(msg)
    if len(segments) == 1:
        return segments[0], 0
    try:
        return segments[0], int(segments[1])
    except ValueError:
        msg = "the database index in a Sentinel URL must be an integer"
    raise SettingsValidationError(msg)


def _compose_sentinel_url(
    *,
    sentinels: Sequence[tuple[str, int]],
    service_name: str,
    db: int,
    password: str | None,
) -> str:
    """Compose a `redis+sentinel://` URL from decomposed parts."""
    authority = ",".join(_host_port(host, port) for host, port in sentinels)
    userinfo = f":{_quote_credential(password)}@" if password else ""
    return f"{_SENTINEL_SCHEME}://{userinfo}{authority}/{service_name}/{db}"


def _compose_cluster_url(
    *,
    nodes: Sequence[tuple[str, int]],
    password: str | None,
) -> str:
    """Compose a `redis+cluster://` URL from decomposed parts."""
    authority = ",".join(_host_port(host, port) for host, port in nodes)
    userinfo = f":{_quote_credential(password)}@" if password else ""
    return f"{_CLUSTER_SCHEME}://{userinfo}{authority}"


def _host_port(host: str, port: int) -> str:
    """Return `host:port`, with an IPv6 host in brackets."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _quote_credential(value: str) -> str:
    """Percent-encode a credential for safe inclusion in URL userinfo."""
    return quote_literal(value)


def _breaks_a_tag(prefix: str) -> bool:
    """Return whether `prefix` has a brace that opens or closes no hash tag.

    Redis Cluster hashes what sits between the first `{` and the first `}`
    after it, when that is not empty. Otherwise it hashes the whole key, so
    the keys under the prefix spread over many slots. A `}` with no `{`
    before it closes no tag, and reads as part of the next store's tag.
    """
    start = prefix.find("{")
    if start >= 0 and prefix.find("}", start + 1) <= start + 1:
        return True
    depth = 0
    for char in prefix:
        if char == "{":
            depth += 1
        elif char == "}":
            if depth == 0:
                return True
            depth -= 1
    return False


def _checked_prefix(prefix: str) -> str:
    """Return a provider `prefix` once its braces are known to be sound.

    Raises:
        SettingsValidationError: If `prefix` has a `{` with no matching `}`
            around a non-empty tag, or a `}` that closes no `{`.
    """
    if _breaks_a_tag(prefix):
        msg = (
            f"the provider prefix {prefix!r} has a brace that opens or "
            f"closes no hash tag, so Redis Cluster would spread its keys over "
            f"many slots. Put a name between a `{{` and a `}}`, such as "
            f"`{{myapp}}:`, or drop the brace."
        )
        raise SettingsValidationError(msg)
    return prefix


def _has_hash_tag(prefix: str) -> bool:
    """Return whether Redis Cluster hashes `prefix` by a tag.

    Redis Cluster hashes what sits between the first `{` and the first `}`
    after it, when that is not empty.
    """
    start = prefix.find("{")
    return start >= 0 and prefix.find("}", start + 1) > start + 1


def store_prefix(
    provider: RedisProvider,
    prefix: str,
    *,
    kind: str | None = None,
    tag: bool = True,
) -> str:
    """Return the key prefix a store built on `provider` writes under.

    The provider's `prefix` comes first, then the store's own. A store with
    no marker of its own on its keys passes its `kind`, such as `"lock"`.
    When the provider has a prefix, such a store adds `<kind>:` after both,
    so no store reaches into the keys of another.

    On a Redis Cluster, when the prefix has no brace, a store with a `kind`
    writes under `{<prefix><kind>}:` instead, so its keys share one slot and
    the stores spread across shards. A `{name}` in either prefix is kept.
    A store that touches one key per call passes `tag=False`, so its keys
    never take a tag. Standalone and Sentinel keys never take a tag.

    Raises:
        SettingsValidationError: On a Redis Cluster, if a store with a `kind`
            and a tag has braces in its prefix but no `{name}`.
    """
    return kind_prefix(provider, prefix, kind=kind, tag=tag)[0]


def kind_prefix(
    provider: RedisProvider,
    prefix: str,
    *,
    kind: str | None = None,
    tag: bool = True,
) -> tuple[str, bool]:
    """Return `store_prefix`, and whether it already names the `kind`.

    A store whose keys carry no other marker adds its own when the prefix
    does not name its kind.
    """
    composed = f"{provider.prefix}{prefix}"
    if kind is None:
        return composed, False
    segment = (
        (f"{composed}{kind}:", True) if provider.prefix else (composed, False)
    )
    if not tag or not provider.is_cluster or _has_hash_tag(composed):
        return segment
    if "{" in composed or "}" in composed:
        msg = (
            f"the {kind} prefix {composed!r} has braces but no hash tag, so "
            f"Redis Cluster would spread its keys over many slots. Put a name "
            f"between a `{{` and a `}}`, such as `{{myapp}}:`, or drop the "
            f"braces."
        )
        raise SettingsValidationError(msg)
    return f"{{{composed}{kind}}}:", True
