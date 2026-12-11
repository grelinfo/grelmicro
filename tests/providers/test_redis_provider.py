"""Tests for `RedisProvider`."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from redis.asyncio.client import Redis
from redis.asyncio.cluster import RedisCluster
from redis.asyncio.sentinel import Sentinel

from grelmicro import Grelmicro, GrelmicroConfigWarning, GrelmicroError
from grelmicro.cache.redis import RedisCacheAdapter
from grelmicro.coordination.redis import (
    RedisLockAdapter,
    RedisReadWriteLockAdapter,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.redis import (
    RedisConfig,
    RedisProvider,
)
from grelmicro.resilience.circuitbreaker.redis import (
    RedisCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.redis import RedisRateLimiterAdapter

pytestmark = [pytest.mark.timeout(5)]

URL = "redis://:test_password@test_host:1234/0"
_TWO_HOSTS = 2
_DEFAULT_SENTINEL_PORT = 26379


class TestConstruction:
    """Tests for `RedisProvider` construction forms."""

    def test_positional_url(self) -> None:
        """Positional URL is accepted."""
        provider = RedisProvider(URL)
        assert provider.url == URL

    def test_keyword_url(self) -> None:
        """Keyword `url=` is accepted."""
        provider = RedisProvider(url=URL)
        assert provider.url == URL

    def test_decomposed_kwargs(self) -> None:
        """Decomposed `host`, `port`, `db`, `password` are composed into a URL."""
        provider = RedisProvider(
            host="test_host",
            port=1234,
            db=0,
            password="test_password",
        )
        assert provider.url == URL

    def test_url_and_host_mutually_exclusive(self) -> None:
        """Passing both `url` and `host` raises."""
        with pytest.raises(SettingsValidationError, match="not both"):
            RedisProvider(url=URL, host="test_host")

    def test_env_load_disabled_requires_kwargs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With `env_load=False` and no kwargs, construction raises."""
        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.delenv("REDIS_HOST", raising=False)

        with pytest.raises(SettingsValidationError):
            RedisProvider(env_load=False)

    @pytest.mark.parametrize(
        ("environs", "expected_url"),
        [
            ({"REDIS_URL": URL}, URL),
            (
                {
                    "REDIS_PASSWORD": "test_password",
                    "REDIS_HOST": "test_host",
                    "REDIS_PORT": "1234",
                    "REDIS_DB": "0",
                },
                URL,
            ),
            ({"REDIS_HOST": "test_host"}, "redis://test_host:6379/0"),
        ],
    )
    def test_env_driven(
        self,
        environs: dict[str, str],
        expected_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Env vars under `REDIS_` populate the URL."""
        for key, value in environs.items():
            monkeypatch.setenv(key, value)

        provider = RedisProvider()

        assert provider.url == expected_url

    def test_a_kubernetes_service_link_in_the_port_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Service named `redis` injects `REDIS_PORT`, and the URL still wins."""
        monkeypatch.delenv("REDIS_HOST", raising=False)
        monkeypatch.setenv("REDIS_URL", URL)
        monkeypatch.setenv("REDIS_PORT", "tcp://10.0.0.5:6379")
        monkeypatch.setenv("REDIS_PORT_6379_TCP", "tcp://10.0.0.5:6379")

        assert RedisProvider().url == URL

    def test_a_service_link_beside_a_host_leaves_the_default_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The link is read as unset, so the default port applies."""
        for name in ("URL", "USER", "PASSWORD", "DB", "DATABASE"):
            monkeypatch.delenv(f"REDIS_{name}", raising=False)
        monkeypatch.setenv("REDIS_HOST", "test_host")
        monkeypatch.setenv("REDIS_PORT", "tcp://10.0.0.5:9999")
        monkeypatch.setenv("REDIS_PORT_9999_TCP", "tcp://10.0.0.5:9999")

        assert RedisProvider().url == "redis://test_host:6379/0"

    def test_a_password_reaches_a_unix_socket_url(self) -> None:
        """`password=` is applied to a `unix://` URL too."""
        provider = RedisProvider("unix:///run/redis.sock", password="pw")

        kwargs = provider._client.connection_pool.connection_kwargs
        assert kwargs["password"] == "pw"
        assert kwargs["path"] == "/run/redis.sock"

    def test_kwargs_beside_an_env_host_win_over_the_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A db or port passed without `host` is still applied."""
        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
        monkeypatch.setenv("REDIS_HOST", "cache")
        monkeypatch.setenv("REDIS_PORT", "1111")
        monkeypatch.setenv("REDIS_DB", "1")

        provider = RedisProvider(db=3, port=2222)

        assert provider.url == "redis://cache:2222/3"

    def test_a_link_kubernetes_did_not_set_names_the_fix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without its companion, a link-shaped port is refused clearly."""
        monkeypatch.setenv("REDIS_HOST", "test_host")
        monkeypatch.setenv("REDIS_PORT", "tcp://10.0.0.5:1")

        with pytest.raises(SettingsValidationError) as caught:
            RedisProvider()

        message = str(caught.value)
        assert "REDIS_PORT: looks like a Kubernetes service link" in message
        assert "10.0.0.5" not in message

    def test_a_plain_port_is_still_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A port number in `REDIS_PORT` is not mistaken for a service link."""
        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.setenv("REDIS_HOST", "test_host")
        monkeypatch.setenv("REDIS_PORT", "1234")

        assert ":1234" in RedisProvider().url

    @pytest.mark.parametrize(
        "scheme_url",
        [
            "redis://test_host:6379/0",
            "rediss://test_host:6379/0",
            "redis+sentinel://a:26379,b:26379/mymaster/0",
            "redis+cluster://a:6379,b:6379",
        ],
    )
    def test_env_accepts_every_constructor_scheme(
        self,
        scheme_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """`REDIS_URL` accepts every URL the constructor accepts."""
        monkeypatch.delenv("REDIS_HOST", raising=False)
        # An ambient password would reach the env path and not the kwarg one.
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
        monkeypatch.setenv("REDIS_URL", scheme_url)

        assert RedisProvider().url == RedisProvider(scheme_url).url

    def test_password_applies_to_url_with_query_and_no_path(self) -> None:
        """A query string is preserved and never mistaken for userinfo."""
        provider = RedisProvider(
            "redis://test_host?client_name=a@b",
            password="test_password",
            env_load=False,
        )

        assert provider.url == (
            "redis://:test_password@test_host?client_name=a@b"
        )

    def test_env_password_applies_to_url_without_credentials(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`REDIS_PASSWORD` next to `REDIS_URL` reaches the connection."""
        monkeypatch.delenv("REDIS_HOST", raising=False)
        monkeypatch.setenv("REDIS_URL", "redis://test_host:6379/0")
        monkeypatch.setenv("REDIS_PASSWORD", "test_password")

        provider = RedisProvider()

        assert provider.url == "redis://:test_password@test_host:6379/0"
        assert "test_password" not in provider.safe_url

    def test_password_applies_to_url_kwarg_without_credentials(self) -> None:
        """The `password=` kwarg reaches a URL that carries no userinfo."""
        provider = RedisProvider(
            "redis://test_host:6379/0",
            password="test_password",
            env_load=False,
        )

        assert provider.url == "redis://:test_password@test_host:6379/0"

    @pytest.mark.parametrize(
        "environs",
        [
            {},
            {"REDIS_URL": "test://h:1/0"},
            {"REDIS_URL": URL, "REDIS_HOST": "test_host"},
            # A password in the URL and in its own variable may disagree.
            {
                "REDIS_URL": "redis://:in_url@test_host:6379/0",
                "REDIS_PASSWORD": "test_password",
            },
        ],
    )
    def test_env_validation_errors(
        self,
        environs: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Invalid env combinations raise `SettingsValidationError`."""
        monkeypatch.delenv("REDIS_URL", raising=False)
        monkeypatch.delenv("REDIS_HOST", raising=False)
        for key, value in environs.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(SettingsValidationError):
            RedisProvider()

    def test_custom_env_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A custom `env_prefix` reads from a different env namespace."""
        monkeypatch.setenv("CACHE_REDIS_URL", URL)

        provider = RedisProvider(env_prefix="CACHE_REDIS_")

        assert provider.url == URL
        assert provider.env_prefix == "CACHE_REDIS_"


class TestFromConfig:
    """Tests for `RedisProvider.from_config`."""

    def test_from_config_uses_config_values(self) -> None:
        """`from_config` builds the URL from the config kwargs."""
        cfg = RedisConfig(
            host="cfg_host",
            port=4321,
            db=2,
            password="cfg_pw",
        )

        provider = RedisProvider.from_config(cfg)

        assert "cfg_host" in provider.url
        assert "4321" in provider.url

    def test_from_config_ignores_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`from_config` is authoritative and ignores the environment."""
        monkeypatch.setenv("REDIS_URL", "redis://env_host:9999/0")
        cfg = RedisConfig(host="cfg_host")

        provider = RedisProvider.from_config(cfg)

        assert "cfg_host" in provider.url
        assert "env_host" not in provider.url


class TestFromClient:
    """Tests for `RedisProvider.from_client`."""

    async def test_borrowed_client_not_closed(self) -> None:
        """`own=False` leaves the client alone on exit."""
        client = MagicMock()
        client.aclose = AsyncMock()

        async with RedisProvider.from_client(client) as provider:
            assert provider.client is client

        client.aclose.assert_not_awaited()

    async def test_owned_client_closed(self) -> None:
        """`own=True` closes the client on exit."""
        client = MagicMock()
        client.aclose = AsyncMock()

        async with RedisProvider.from_client(client, own=True):
            pass

        client.aclose.assert_awaited_once()


class TestCheck:
    """Tests for `RedisProvider.check` readiness probe."""

    async def test_check_pings(self) -> None:
        """`check` pings the client and returns None on success."""
        client = MagicMock()
        client.ping = AsyncMock()

        provider = RedisProvider.from_client(client)
        assert await provider.check() is None
        client.ping.assert_awaited_once()

    async def test_check_propagates_failure(self) -> None:
        """A ping failure surfaces from `check`."""
        client = MagicMock()
        client.ping = AsyncMock(side_effect=ConnectionError("down"))

        provider = RedisProvider.from_client(client)
        with pytest.raises(ConnectionError):
            await provider.check()


class TestSafeUrl:
    """`safe_url` and `repr` must redact passwords."""

    def test_safe_url_redacts_password(self) -> None:
        """The password in the URL is replaced with `***`."""
        provider = RedisProvider(URL)
        assert provider.safe_url == "redis://:***@test_host:1234/0"

    def test_safe_url_passthrough_when_no_password(self) -> None:
        """URLs without a password are returned unchanged."""
        provider = RedisProvider("redis://test_host:6379/0")
        assert provider.safe_url == "redis://test_host:6379/0"

    def test_safe_url_empty_string_returned_as_is(self) -> None:
        """An empty URL (e.g. `from_client` providers) is returned unchanged."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert redact_url("") == ""

    def test_safe_url_invalid_url_returned_as_is(self) -> None:
        """A non-URL string with no userinfo falls back to the input."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert redact_url("not-a-valid-url") == "not-a-valid-url"

    def test_safe_url_malformed_with_password_still_redacted(self) -> None:
        """A malformed URL that still contains a password is redacted by regex."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert (
            redact_url("redis://:secret@bad host:6379/0")
            == "redis://:***@bad host:6379/0"
        )

    def test_safe_url_malformed_with_query_credential_is_redacted(self) -> None:
        """A malformed URL still redacts credential-like query values."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert (
            redact_url("redis://bad host?accessToken=sensitive")
            == "redis://bad host?accessToken=***"
        )

    def test_safe_url_query_credentials_redacted(self) -> None:
        """Credential-like query params (password, token, ...) are redacted."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert (
            redact_url("redis://host/0?password=secret&db=1")
            == "redis://host/0?password=***&db=1"
        )
        assert (
            redact_url("redis://host/0?TOKEN=abc") == "redis://host/0?TOKEN=***"
        )

    def test_safe_url_query_without_credentials_passthrough(self) -> None:
        """A URL with a query but no credential keys is returned unchanged."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert redact_url("redis://host/0?foo=bar") == "redis://host/0?foo=bar"

    def test_repr_never_exposes_password(self) -> None:
        """`repr()` uses the redacted URL form."""
        provider = RedisProvider(URL)
        assert "test_password" not in repr(provider)
        assert "***" in repr(provider)


class TestBuilders:
    """Pure-sugar `.lock_backend()` / `.cache_backend()` builders."""

    def test_lock_builder_binds_provider(self) -> None:
        """`provider.lock_backend()` returns an adapter borrowing the provider."""
        provider = RedisProvider(URL)

        adapter = provider.lock_backend()

        assert isinstance(adapter, RedisLockAdapter)
        assert adapter.provider is provider
        assert adapter._owns_provider is False

    def test_cache_builder_binds_provider(self) -> None:
        """`provider.cache_backend()` returns an adapter borrowing the provider."""
        provider = RedisProvider(URL)

        adapter = provider.cache_backend(prefix="ns:")

        assert isinstance(adapter, RedisCacheAdapter)
        assert adapter.provider is provider
        assert adapter._key_prefix == "ns:"

    def test_ratelimiter_builder_binds_provider(self) -> None:
        """`provider.ratelimiter_backend()` returns an adapter borrowing the provider."""
        provider = RedisProvider(URL)

        adapter = provider.ratelimiter_backend(prefix="rl:")

        assert isinstance(adapter, RedisRateLimiterAdapter)
        assert adapter.provider is provider
        assert adapter._prefix == "rl:"

    def test_circuitbreaker_factory(self) -> None:
        """`provider.circuitbreaker_backend()` returns the matching Redis adapter."""
        provider = RedisProvider(URL)

        adapter = provider.circuitbreaker_backend(prefix="cb:")

        assert isinstance(adapter, RedisCircuitBreakerAdapter)
        assert adapter.provider is provider
        assert adapter._prefix == "cb:"

    def test_leaderelection_builder_binds_provider(self) -> None:
        """`provider.leaderelection_backend()` returns a backend borrowing it."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisLeaderElectionAdapter,
        )

        provider = RedisProvider(URL)

        adapter = provider.leaderelection_backend()

        assert isinstance(adapter, RedisLeaderElectionAdapter)
        assert adapter.provider is provider

    def test_schedule_builder_binds_provider(self) -> None:
        """`provider.schedule_backend()` returns a `RedisScheduleAdapter`."""
        from grelmicro.coordination.redis import (  # noqa: PLC0415
            RedisScheduleAdapter,
        )

        provider = RedisProvider(URL)

        adapter = provider.schedule_backend()

        assert isinstance(adapter, RedisScheduleAdapter)
        assert adapter.provider is provider


class TestRebindProvider:
    """`_rebind_provider` swaps the bound provider on every Redis adapter."""

    def test_sync_adapter_rebind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """RedisLockAdapter rebinds to a new provider and re-registers scripts."""
        monkeypatch.setenv("REDIS_URL", URL)
        adapter = RedisLockAdapter()
        assert adapter._owns_provider is True
        owned = RedisProvider(URL)

        adapter._rebind_provider(owned)

        assert adapter.provider is owned
        assert adapter._owns_provider is False

    def test_cache_adapter_rebind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RedisCacheAdapter rebinds to a new provider."""
        monkeypatch.setenv("REDIS_URL", URL)
        adapter = RedisCacheAdapter()
        assert adapter._owns_provider is True
        owned = RedisProvider(URL)

        adapter._rebind_provider(owned)

        assert adapter.provider is owned
        assert adapter._owns_provider is False

    async def test_rate_limiter_owned_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RedisRateLimiterAdapter opens and closes the provider it owns."""
        monkeypatch.setenv("REDIS_URL", URL)
        from grelmicro.resilience.ratelimiter.redis import (  # noqa: PLC0415
            RedisRateLimiterAdapter,
        )

        backend = RedisRateLimiterAdapter()
        backend.provider._client = MagicMock(aclose=AsyncMock())

        async with backend:
            pass

        backend.provider._client.aclose.assert_awaited_once()

    async def test_circuit_breaker_owned_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RedisCircuitBreakerAdapter opens and closes the provider it owns."""
        monkeypatch.setenv("REDIS_URL", URL)

        backend = RedisCircuitBreakerAdapter()
        backend.provider._client = MagicMock(aclose=AsyncMock())

        async with backend:
            pass

        backend.provider._client.aclose.assert_awaited_once()

    def test_circuit_breaker_rebind(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RedisCircuitBreakerAdapter rebinds to a new provider."""
        monkeypatch.setenv("REDIS_URL", URL)

        owned = RedisProvider(URL)
        backend = RedisCircuitBreakerAdapter()
        assert backend._owns_provider is True

        backend._rebind_provider(owned)

        assert backend.provider is owned
        assert backend._owns_provider is False

    def test_rate_limiter_rebind(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """RedisRateLimiterAdapter rebinds to a new provider."""
        monkeypatch.setenv("REDIS_URL", URL)
        from grelmicro.resilience.ratelimiter.redis import (  # noqa: PLC0415
            RedisRateLimiterAdapter,
        )

        owned = RedisProvider(URL)
        backend = RedisRateLimiterAdapter()
        assert backend._owns_provider is True

        backend._rebind_provider(owned)

        assert backend.provider is owned
        assert backend._owns_provider is False


class TestSharingCache:
    """`Grelmicro` dedupes implicit providers by `(class, env_prefix)`."""

    async def test_two_adapters_same_env_prefix_share_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two adapters with the same default env_prefix share one provider."""
        monkeypatch.setenv("REDIS_URL", URL)

        sync_adapter = RedisLockAdapter()
        cache_adapter = RedisCacheAdapter()
        assert sync_adapter.provider is not cache_adapter.provider

        from grelmicro.cache._component import Cache  # noqa: PLC0415
        from grelmicro.coordination._component import (  # noqa: PLC0415
            Coordination,
        )

        for ad in (sync_adapter, cache_adapter):
            ad.provider._client = MagicMock(aclose=AsyncMock())

        micro = Grelmicro(
            uses=[Coordination(lock=sync_adapter), Cache(cache_adapter)]
        )
        async with micro:
            assert sync_adapter.provider is cache_adapter.provider
            assert sync_adapter._owns_provider is True
            assert cache_adapter._owns_provider is False

    async def test_different_env_prefixes_keep_separate_providers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Distinct env_prefixes keep distinct providers."""
        monkeypatch.setenv("CACHE_REDIS_URL", URL)
        monkeypatch.setenv("SESSION_REDIS_URL", URL)

        cache_adapter = RedisCacheAdapter(env_prefix="CACHE_REDIS_")
        sync_adapter = RedisLockAdapter(env_prefix="SESSION_REDIS_")
        for ad in (cache_adapter, sync_adapter):
            ad.provider._client = MagicMock(aclose=AsyncMock())

        from grelmicro.cache._component import Cache  # noqa: PLC0415
        from grelmicro.coordination._component import (  # noqa: PLC0415
            Coordination,
        )

        micro = Grelmicro(
            uses=[Cache(cache_adapter), Coordination(lock=sync_adapter)]
        )
        async with micro:
            assert cache_adapter.provider is not sync_adapter.provider


class TestSentinelUrl:
    """`redis+sentinel://` URLs build a Sentinel master proxy."""

    def test_sentinel_url_builds_master_proxy(self) -> None:
        """The scheme opens a Sentinel and returns a plain `Redis` client."""
        provider = RedisProvider(
            "redis+sentinel://h1:26379,h2:26379/mymaster/0"
        )

        assert isinstance(provider.client, Redis)
        assert not isinstance(provider.client, RedisCluster)
        assert provider.is_cluster is False
        assert isinstance(provider._sentinel, Sentinel)
        assert [str(s) for s in provider._sentinel.sentinels] != []
        assert sum(1 for _ in provider._sentinel.sentinels) == _TWO_HOSTS

    def test_sentinel_url_default_port(self) -> None:
        """Hosts without a port default to the Sentinel port."""
        provider = RedisProvider("redis+sentinel://h1,h2/mymaster")

        assert isinstance(provider._sentinel, Sentinel)
        ports = {
            s.connection_pool.connection_kwargs["port"]
            for s in provider._sentinel.sentinels
        }
        assert ports == {_DEFAULT_SENTINEL_PORT}

    def test_sentinel_url_requires_service_name(self) -> None:
        """A sentinel URL with no path segment raises."""
        with pytest.raises(SettingsValidationError, match="master service"):
            RedisProvider("redis+sentinel://h1:26379,h2:26379")

    def test_sentinel_url_invalid_db(self) -> None:
        """A non-integer db segment raises."""
        with pytest.raises(SettingsValidationError, match="database index"):
            RedisProvider("redis+sentinel://h1:26379/mymaster/abc")

    def test_sentinel_url_no_host(self) -> None:
        """An authority with an empty host entry raises."""
        with pytest.raises(SettingsValidationError):
            RedisProvider("redis+sentinel://:26379/mymaster")

    def test_sentinel_url_safe_redacts_password(self) -> None:
        """`safe_url` redacts the multi-host userinfo password."""
        provider = RedisProvider(
            "redis+sentinel://:secret@h1:26379,h2:26379/mymaster/0"
        )

        assert provider.safe_url == (
            "redis+sentinel://:***@h1:26379,h2:26379/mymaster/0"
        )
        assert "secret" not in repr(provider)

    def test_sentinel_url_with_empty_authority_item_raises(self) -> None:
        """A trailing comma in the authority leaves a host empty and raises."""
        with pytest.raises(SettingsValidationError, match="empty host"):
            RedisProvider("redis+sentinel://h1:26379,/mymaster")

    def test_cluster_url_with_no_hosts_raises(self) -> None:
        """An authority with only separators raises."""
        with pytest.raises(SettingsValidationError, match="empty host"):
            RedisProvider("redis+cluster://,")

    def test_sentinel_factory_without_hosts_raises(self) -> None:
        """The factory composes a host-less URL, which the parser refuses."""
        with pytest.raises(SettingsValidationError, match="at least one host"):
            RedisProvider.sentinel(sentinels=[], service_name="mymaster")

    def test_factories_accept_an_ipv6_host(self) -> None:
        """An IPv6 seed is written in brackets and read back as given."""
        sentinel = RedisProvider.sentinel(
            sentinels=[("2001:db8::1", 26379)], service_name="m"
        )
        cluster = RedisProvider.cluster(nodes=[("::1", 7000)])

        assert sentinel.url == "redis+sentinel://[2001:db8::1]:26379/m/0"
        assert cluster.url == "redis+cluster://[::1]:7000"

    def test_cluster_factory_with_an_empty_host_raises(self) -> None:
        """A node with no host name is refused rather than silently dropped."""
        with pytest.raises(SettingsValidationError, match="missing host"):
            RedisProvider.cluster(nodes=[("", 6379)])

    async def test_sentinel_provider_closes_sentinels_on_exit(self) -> None:
        """Owned sentinel providers close every Sentinel connection on exit."""
        provider = RedisProvider.sentinel(
            sentinels=[("a", 26379), ("b", 26379)], service_name="svc"
        )
        provider._client = MagicMock(aclose=AsyncMock())
        sentinel_mocks = [MagicMock(aclose=AsyncMock()) for _ in range(2)]
        provider._sentinel = MagicMock(sentinels=sentinel_mocks)

        async with provider:
            pass

        provider._client.aclose.assert_awaited_once()
        for sentinel in sentinel_mocks:
            sentinel.aclose.assert_awaited_once()


class TestClusterUrl:
    """`redis+cluster://` URLs build a `RedisCluster` client."""

    def test_cluster_url_builds_cluster_client(self) -> None:
        """The scheme returns a `RedisCluster` and flags `is_cluster`."""
        provider = RedisProvider("redis+cluster://h1:6379,h2:6379")

        assert isinstance(provider.client, RedisCluster)
        assert provider.is_cluster is True

    def test_cluster_url_safe_redacts_password(self) -> None:
        """`safe_url` redacts the multi-host userinfo password."""
        provider = RedisProvider("redis+cluster://:secret@h1:6379,h2:6379")

        assert provider.safe_url == "redis+cluster://:***@h1:6379,h2:6379"
        assert "secret" not in repr(provider)


class TestSentinelFactory:
    """`RedisProvider.sentinel(...)` composes the URL and client."""

    def test_factory_composes_url_and_client(self) -> None:
        """The factory builds the URL and a Sentinel master proxy."""
        provider = RedisProvider.sentinel(
            sentinels=[("a", 26379), ("b", 26379)],
            service_name="svc",
            db=2,
            password="secret",
        )

        assert provider.url == (
            "redis+sentinel://:secret@a:26379,b:26379/svc/2"
        )
        assert provider.safe_url == (
            "redis+sentinel://:***@a:26379,b:26379/svc/2"
        )
        assert isinstance(provider.client, Redis)
        assert isinstance(provider._sentinel, Sentinel)

    def test_factory_passes_sentinel_kwargs(self) -> None:
        """`sentinel_kwargs` reaches the Sentinel connections."""
        provider = RedisProvider.sentinel(
            sentinels=[("a", 26379)],
            service_name="svc",
            sentinel_kwargs={"password": "sentinel_pw"},
        )

        assert isinstance(provider._sentinel, Sentinel)
        # Newer redis-py adds its own defaults, such as `retry`, beside these.
        assert provider._sentinel.sentinel_kwargs["password"] == "sentinel_pw"

    def test_factory_password_reaches_the_data_connections_only(self) -> None:
        """`password=` authenticates the data connections and not the Sentinels."""
        provider = RedisProvider.sentinel(
            sentinels=[("a", 26379), ("b", 26379)],
            service_name="svc",
            password="data_pw",
        )

        assert isinstance(provider._sentinel, Sentinel)
        data_kwargs = provider.client.connection_pool.connection_kwargs
        sentinel_passwords = [
            s.connection_pool.connection_kwargs.get("password")
            for s in provider._sentinel.sentinels
        ]
        assert data_kwargs["password"] == "data_pw"
        assert sentinel_passwords == [None, None]


class TestClusterFactory:
    """`RedisProvider.cluster(...)` composes the URL and client."""

    def test_factory_composes_url_and_client(self) -> None:
        """The factory builds the URL and a `RedisCluster` client."""
        provider = RedisProvider.cluster(
            nodes=[("a", 6379), ("b", 6379)],
            password="secret",
        )

        assert provider.url == "redis+cluster://:secret@a:6379,b:6379"
        assert provider.safe_url == "redis+cluster://:***@a:6379,b:6379"
        assert isinstance(provider.client, RedisCluster)
        assert provider.is_cluster is True


class TestClusterHashTag:
    """Multi-key adapters keep their keys in one slot on Cluster."""

    @pytest.fixture
    def cluster_provider(self) -> RedisProvider:
        """Return a provider whose client is a `RedisCluster`."""
        return RedisProvider("redis+cluster://h1:6379,h2:6379")

    def test_cache_without_hash_tag_takes_its_own(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A tag-less cache prefix goes under the cache's own tag."""
        adapter = RedisCacheAdapter(provider=cluster_provider, prefix="cache")

        assert adapter._full("k") == "{cachecache}:k"

    def test_cache_with_hash_tag_passes(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A prefix carrying a hash tag is used unchanged on Cluster."""
        adapter = RedisCacheAdapter(
            provider=cluster_provider, prefix="{myapp}cache"
        )

        assert adapter._full("k") == "{myapp}cachek"

    def test_lock_without_hash_tag_takes_its_own(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A tag-less lock prefix goes under the lock's own tag."""
        adapter = RedisLockAdapter(provider=cluster_provider, prefix="lock:")

        assert adapter._key("cart") == "{lock:lock}:cart"

    def test_lock_with_hash_tag_passes(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A prefix carrying a hash tag is used unchanged on Cluster."""
        adapter = RedisLockAdapter(provider=cluster_provider, prefix="{app}")

        assert adapter._key("cart") == "{app}cart"

    def test_rwlock_without_hash_tag_takes_its_own(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A tag-less read-write lock prefix goes under its own tag."""
        adapter = RedisReadWriteLockAdapter(
            provider=cluster_provider, prefix="rwlock:"
        )

        assert adapter._keys("cart")[0] == "{rwlock:rwlock}:cart"

    def test_rwlock_with_hash_tag_passes(
        self, cluster_provider: RedisProvider
    ) -> None:
        """A prefix carrying a hash tag is used unchanged on Cluster."""
        adapter = RedisReadWriteLockAdapter(
            provider=cluster_provider, prefix="{app}"
        )

        assert adapter._keys("cart")[0] == "{app}cart"

    def test_standalone_needs_no_hash_tag(self) -> None:
        """Standalone keys take the prefix as it is."""
        provider = RedisProvider(URL)

        cache = RedisCacheAdapter(provider=provider, prefix="cache")
        lock = RedisLockAdapter(provider=provider, prefix="lock:")

        assert cache._full("k") == "cachek"
        assert lock._key("cart") == "lock:cart"


class TestConfigRedaction:
    """`RedisConfig` must not expose the credential embedded in the URL."""

    def test_repr_redacts_url_password(self) -> None:
        """`repr()` shows the DSN with the password replaced."""
        config = RedisConfig(url=URL)

        assert "test_password" not in repr(config)
        assert "***" in repr(config)

    def test_json_dump_redacts_url_password(self) -> None:
        """`model_dump_json()` emits the redacted DSN."""
        config = RedisConfig(url=URL)

        assert "test_password" not in config.model_dump_json()

    def test_python_dump_does_not_leak(self) -> None:
        """`model_dump()` keeps the wrapper, so printing it stays safe."""
        config = RedisConfig(url=URL)

        assert "test_password" not in repr(config.model_dump())

    def test_provider_still_receives_the_real_url(self) -> None:
        """The provider built from the config connects with the real DSN."""
        provider = RedisProvider.from_config(RedisConfig(url=URL))

        assert provider.url == URL


class TestRedactUrlEdgeCases:
    """Cases the structured parser alone does not cover."""

    def test_comma_in_password_is_redacted(self) -> None:
        """A comma inside the password must not defeat the fallback regex."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert (
            redact_url("redis://user:hun,ter2@:6379/0")
            == "redis://user:***@:6379/0"
        )

    def test_scheme_less_userinfo_is_redacted(self) -> None:
        """A `user:password@host:port` string hides its password in the path."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        assert (
            redact_url("user:hunter2@collector:4317")
            == "user:***@collector:4317"
        )

    def test_url_without_credentials_is_returned_unchanged(self) -> None:
        """Nothing to redact means the exact input comes back, unnormalized."""
        from grelmicro._redact import redact_url  # noqa: PLC0415

        for url in (
            "http://otel-collector:4318",
            "https://example.com?x=1",
            "redis://user@host:6379/0",
        ):
            assert redact_url(url) == url


class TestValidationErrors:
    """A rejected value must never carry its credential into the error."""

    def test_invalid_url_does_not_echo_the_password(self) -> None:
        """A wrong scheme reports the failure without the input."""
        with pytest.raises(ValidationError) as excinfo:
            RedisConfig(url="https://usr:test_password@h/0")

        assert "test_password" not in str(excinfo.value)

    def test_malformed_url_does_not_echo_the_password(self) -> None:
        """A URL that cannot be parsed reports the failure without the input."""
        with pytest.raises(ValidationError) as excinfo:
            RedisConfig(url="redis://usr:test_password@h:notaport/0")

        assert "test_password" not in str(excinfo.value)


BAD_URLS = [
    "anything://test_host:6379/0",
    "https://test_host:6379/0",
    "redis://test_host:notaport/0",
    "not a url",
    "redis+sentinel://h1:26379,/mymaster",
]


class TestUrlValidationParity:
    """The constructor, the environment, and the config accept one set."""

    @pytest.mark.parametrize("url", BAD_URLS)
    def test_constructor_refuses_what_the_environment_refuses(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both paths reject the same URL, and with the same error."""
        monkeypatch.setenv("REDIS_URL", url)

        with pytest.raises(SettingsValidationError) as from_env:
            RedisProvider()
        with pytest.raises(SettingsValidationError) as from_kwarg:
            RedisProvider(url, env_load=False)

        assert str(from_kwarg.value) == str(from_env.value)

    @pytest.mark.parametrize("url", BAD_URLS)
    def test_the_config_refuses_it_too(self, url: str) -> None:
        """`RedisConfig` rejects every URL the other two paths reject."""
        with pytest.raises(ValidationError):
            RedisConfig(url=url)

    def test_a_rejected_constructor_url_is_a_grelmicro_error(self) -> None:
        """The failure is catchable as `GrelmicroError`, not a client error."""
        with pytest.raises(GrelmicroError):
            RedisProvider("anything://test_host:6379/0", env_load=False)

    def test_a_rejected_constructor_url_does_not_echo_the_password(
        self,
    ) -> None:
        """A wrong scheme reports the failure without the credential."""
        with pytest.raises(SettingsValidationError) as excinfo:
            RedisProvider("https://usr:test_password@h/0", env_load=False)

        assert "test_password" not in str(excinfo.value)

    def test_an_uppercase_scheme_resolves_the_same_from_both_paths(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A scheme is case-insensitive, and both paths lowercase it."""
        monkeypatch.setenv("REDIS_URL", "REDIS://test_host:6379/0")

        assert RedisProvider().url == "redis://test_host:6379/0"
        assert (
            RedisProvider("REDIS://test_host:6379/0", env_load=False).url
            == "redis://test_host:6379/0"
        )


class TestSentinelPassword:
    """Tests for authenticating against the Sentinel servers themselves."""

    SENTINEL_URL = "redis+sentinel://a:26379,b:26379/mymaster/0"

    def test_env_sentinel_password_reaches_the_sentinel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`REDIS_SENTINEL_PASSWORD` authenticates the Sentinel connections."""
        monkeypatch.delenv("REDIS_HOST", raising=False)
        monkeypatch.setenv("REDIS_URL", self.SENTINEL_URL)
        monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "sentinel_password")

        provider = RedisProvider()

        sentinel = provider._sentinel
        assert sentinel is not None
        assert sentinel.sentinel_kwargs["password"] == "sentinel_password"

    def test_kwarg_sentinel_password_reaches_the_sentinel(self) -> None:
        """The `sentinel_password=` kwarg does the same without the environment."""
        provider = RedisProvider(
            self.SENTINEL_URL,
            sentinel_password="sentinel_password",
            env_load=False,
        )

        sentinel = provider._sentinel
        assert sentinel is not None
        assert sentinel.sentinel_kwargs["password"] == "sentinel_password"

    def test_data_password_is_never_reused_for_the_sentinel(self) -> None:
        """`AUTH` against a Sentinel without `requirepass` fails, so never infer."""
        provider = RedisProvider(
            self.SENTINEL_URL, password="data_password", env_load=False
        )

        sentinel = provider._sentinel
        assert sentinel is not None
        assert "password" not in sentinel.sentinel_kwargs

    def test_from_config_carries_the_sentinel_password(self) -> None:
        """`from_config` is authoritative and must not drop it."""
        provider = RedisProvider.from_config(
            RedisConfig(
                url=self.SENTINEL_URL, sentinel_password="sentinel_password"
            )
        )

        sentinel = provider._sentinel
        assert sentinel is not None
        assert sentinel.sentinel_kwargs["password"] == "sentinel_password"

    def test_non_sentinel_scheme_reports_rather_than_dropping(self) -> None:
        """A password that cannot apply is said out loud, not discarded."""
        with pytest.warns(
            GrelmicroConfigWarning, match="Sentinel password is configured"
        ):
            provider = RedisProvider(
                "redis://host:6379/0",
                sentinel_password="sentinel_password",
                env_load=False,
            )

        assert provider._sentinel is None

    def test_explicit_empty_password_wins_over_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A value the caller passed outranks the environment, empty included."""
        monkeypatch.setenv("REDIS_SENTINEL_PASSWORD", "from_env")

        provider = RedisProvider(self.SENTINEL_URL, sentinel_password="")

        sentinel = provider._sentinel
        assert sentinel is not None
        assert sentinel.sentinel_kwargs["password"] == ""

    def test_no_sentinel_password_leaves_kwargs_absent(self) -> None:
        """The argument stays absent for every deployment that does not need it."""
        provider = RedisProvider(self.SENTINEL_URL, env_load=False)

        sentinel = provider._sentinel
        assert sentinel is not None
        assert "password" not in sentinel.sentinel_kwargs
