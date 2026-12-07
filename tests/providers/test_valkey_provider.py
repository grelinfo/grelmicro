"""Tests for `ValkeyProvider`."""

from importlib.metadata import entry_points
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from grelmicro.cache.redis import RedisCacheAdapter
from grelmicro.coordination.redis import (
    RedisLeaderElectionAdapter,
    RedisLockAdapter,
    RedisScheduleAdapter,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.redis import (
    RedisConfig,
    RedisProvider,
)
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from grelmicro.resilience.circuitbreaker.redis import (
    RedisCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.redis import RedisRateLimiterAdapter

# 5s, not 1s: pytest-timeout measures wall-clock, and under CPU-oversubscribed
# parallel CI even a trivial construction test can be starved past a 1s budget.
# The timeout only guards against a genuine hang.
pytestmark = [pytest.mark.timeout(5)]

URL = "redis://:test_password@test_host:1234/0"


class TestConstruction:
    """Tests for `ValkeyProvider` construction forms."""

    def test_positional_url(self) -> None:
        """Positional URL is accepted."""
        provider = ValkeyProvider(URL)
        assert provider.url == URL

    def test_keyword_url(self) -> None:
        """Keyword `url=` is accepted."""
        provider = ValkeyProvider(url=URL)
        assert provider.url == URL

    def test_decomposed_kwargs(self) -> None:
        """Decomposed `host`, `port`, `db`, `password` are composed into a URL."""
        provider = ValkeyProvider(
            host="test_host",
            port=1234,
            db=0,
            password="test_password",
        )
        assert provider.url == URL

    def test_url_and_host_mutually_exclusive(self) -> None:
        """Passing both `url` and `host` raises."""
        with pytest.raises(SettingsValidationError, match="not both"):
            ValkeyProvider(url=URL, host="test_host")

    def test_env_load_disabled_requires_kwargs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With `env_load=False` and no kwargs, construction raises."""
        monkeypatch.delenv("VALKEY_URL", raising=False)
        monkeypatch.delenv("VALKEY_HOST", raising=False)

        with pytest.raises(SettingsValidationError):
            ValkeyProvider(env_load=False)

    @pytest.mark.parametrize(
        ("environs", "expected_url"),
        [
            ({"VALKEY_URL": URL}, URL),
            (
                {
                    "VALKEY_PASSWORD": "test_password",
                    "VALKEY_HOST": "test_host",
                    "VALKEY_PORT": "1234",
                    "VALKEY_DB": "0",
                },
                URL,
            ),
            ({"VALKEY_HOST": "test_host"}, "redis://test_host:6379/0"),
        ],
    )
    def test_env_driven(
        self,
        environs: dict[str, str],
        expected_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Env vars under `VALKEY_` populate the URL."""
        for key, value in environs.items():
            monkeypatch.setenv(key, value)

        provider = ValkeyProvider()

        assert provider.url == expected_url

    def test_a_kubernetes_service_link_in_the_port_is_ignored(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A Service named `valkey` injects `VALKEY_PORT`, and the URL still wins."""
        monkeypatch.delenv("VALKEY_HOST", raising=False)
        monkeypatch.setenv("VALKEY_URL", URL)
        monkeypatch.setenv("VALKEY_PORT", "tcp://10.0.0.5:6379")
        monkeypatch.setenv("VALKEY_PORT_6379_TCP", "tcp://10.0.0.5:6379")

        assert ValkeyProvider().url == URL

    def test_a_service_link_beside_a_host_leaves_the_default_port(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The link is read as unset, so the default port applies."""
        for name in ("URL", "USER", "PASSWORD", "DB", "DATABASE"):
            monkeypatch.delenv(f"VALKEY_{name}", raising=False)
        monkeypatch.setenv("VALKEY_HOST", "test_host")
        monkeypatch.setenv("VALKEY_PORT", "tcp://10.0.0.5:9999")
        monkeypatch.setenv("VALKEY_PORT_9999_TCP", "tcp://10.0.0.5:9999")

        assert ValkeyProvider().url.endswith("test_host:6379/0")

    def test_a_link_kubernetes_did_not_set_names_the_fix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without its companion, a link-shaped port is refused clearly."""
        monkeypatch.setenv("VALKEY_HOST", "test_host")
        monkeypatch.setenv("VALKEY_PORT", "tcp://10.0.0.5:1")

        with pytest.raises(SettingsValidationError) as caught:
            ValkeyProvider()

        message = str(caught.value)
        assert "VALKEY_PORT: looks like a Kubernetes service link" in message
        assert "10.0.0.5" not in message

    def test_a_plain_port_is_still_read(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A port number in `VALKEY_PORT` is not mistaken for a service link."""
        monkeypatch.delenv("VALKEY_URL", raising=False)
        monkeypatch.setenv("VALKEY_HOST", "test_host")
        monkeypatch.setenv("VALKEY_PORT", "1234")

        assert ":1234" in ValkeyProvider().url

    def test_kwargs_beside_an_env_host_win_over_the_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A db, port or password passed without `host` is still applied."""
        monkeypatch.delenv("VALKEY_URL", raising=False)
        monkeypatch.setenv("VALKEY_HOST", "cache")
        monkeypatch.setenv("VALKEY_PORT", "1111")
        monkeypatch.setenv("VALKEY_DB", "1")
        monkeypatch.setenv("VALKEY_PASSWORD", "env_password")

        provider = ValkeyProvider(db=3, port=2222, password="my_password")

        assert provider.url == "redis://:my_password@cache:2222/3"

    @pytest.mark.parametrize(
        "environs",
        [
            {},
            {"VALKEY_URL": "test://h:1/0"},
            {"VALKEY_URL": URL, "VALKEY_HOST": "test_host"},
        ],
    )
    def test_env_validation_errors(
        self,
        environs: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Invalid env combinations raise `SettingsValidationError`."""
        monkeypatch.delenv("VALKEY_URL", raising=False)
        monkeypatch.delenv("VALKEY_HOST", raising=False)
        for key, value in environs.items():
            monkeypatch.setenv(key, value)

        with pytest.raises(SettingsValidationError):
            ValkeyProvider()

    def test_default_env_prefix_is_valkey(self) -> None:
        """`ValkeyProvider` defaults to `VALKEY_` as its env prefix."""
        provider = ValkeyProvider(URL)
        assert provider.env_prefix == "VALKEY_"

    def test_custom_env_prefix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A custom `env_prefix` reads from a different env namespace."""
        monkeypatch.setenv("CACHE_VALKEY_URL", URL)

        provider = ValkeyProvider(env_prefix="CACHE_VALKEY_")

        assert provider.url == URL
        assert provider.env_prefix == "CACHE_VALKEY_"

    def test_client_is_valkey_asyncio(self) -> None:
        """The underlying client comes from `valkey.asyncio`, not `redis.asyncio`."""
        from valkey.asyncio.client import Valkey  # noqa: PLC0415

        provider = ValkeyProvider(URL)

        assert isinstance(provider.client, Valkey)

    def test_is_subclass_of_redis_provider(self) -> None:
        """`ValkeyProvider` is a subclass of `RedisProvider`."""
        from grelmicro.providers.redis import RedisProvider  # noqa: PLC0415

        assert issubclass(ValkeyProvider, RedisProvider)


class TestFromConfig:
    """Tests for `ValkeyProvider.from_config`."""

    def test_from_config_uses_config_values(self) -> None:
        """`from_config` builds the URL from the config kwargs."""
        cfg = RedisConfig(
            host="cfg_host",
            port=4321,
            db=2,
            password="cfg_pw",
        )

        provider = ValkeyProvider.from_config(cfg)

        assert "cfg_host" in provider.url
        assert "4321" in provider.url

    def test_from_config_ignores_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`from_config` is authoritative and ignores the environment."""
        monkeypatch.setenv("VALKEY_URL", "redis://env_host:9999/0")
        cfg = RedisConfig(host="cfg_host")

        provider = ValkeyProvider.from_config(cfg)

        assert "cfg_host" in provider.url
        assert "env_host" not in provider.url

    def test_from_config_default_env_prefix_is_valkey(self) -> None:
        """`from_config` defaults env_prefix to `VALKEY_`."""
        cfg = RedisConfig(host="cfg_host")
        provider = ValkeyProvider.from_config(cfg)
        assert provider.env_prefix == "VALKEY_"

    def test_from_config_takes_a_valkey_url(self) -> None:
        """`ValkeyConfig` carries the schemes the provider accepts."""
        cfg = ValkeyConfig(url="valkey://cfg_host:6379/0")

        provider = ValkeyProvider.from_config(cfg)

        assert provider.url == "valkey://cfg_host:6379/0"

    async def test_sentinel_provider_closes_sentinels_on_exit(self) -> None:
        """An owned Sentinel provider closes every Sentinel connection."""
        provider = ValkeyProvider.sentinel(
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

    def test_a_redis_config_refuses_a_valkey_url(self) -> None:
        """`RedisConfig` keeps the Redis schemes, so `ValkeyConfig` exists."""
        with pytest.raises(ValidationError):
            RedisConfig(url="valkey://cfg_host:6379/0")

    def test_from_config_carries_the_sentinel_password(self) -> None:
        """`from_config` is authoritative and must not drop it."""
        provider = ValkeyProvider.from_config(
            ValkeyConfig(
                url="valkey+sentinel://a:26379,b:26379/mymaster/0",
                sentinel_password="sentinel_password",
            )
        )

        sentinel = provider._sentinel
        assert sentinel is not None
        assert sentinel.sentinel_kwargs == {"password": "sentinel_password"}


class TestFromClient:
    """Tests for `ValkeyProvider.from_client`."""

    async def test_borrowed_client_not_closed(self) -> None:
        """`own=False` leaves the client alone on exit."""
        client = MagicMock()
        client.aclose = AsyncMock()

        async with ValkeyProvider.from_client(client) as provider:
            assert provider.client is client

        client.aclose.assert_not_awaited()

    async def test_owned_client_closed(self) -> None:
        """`own=True` closes the client on exit."""
        client = MagicMock()
        client.aclose = AsyncMock()

        async with ValkeyProvider.from_client(client, own=True):
            pass

        client.aclose.assert_awaited_once()


class TestCheck:
    """`ValkeyProvider` inherits the Redis `PING` readiness probe."""

    async def test_check_pings(self) -> None:
        """`check` pings the client and returns None on success."""
        client = MagicMock()
        client.ping = AsyncMock()

        provider = ValkeyProvider.from_client(client)
        assert await provider.check() is None
        client.ping.assert_awaited_once()


class TestSafeUrl:
    """`safe_url` and `repr` must redact passwords."""

    def test_safe_url_redacts_password(self) -> None:
        """The password in the URL is replaced with `***`."""
        provider = ValkeyProvider(URL)
        assert provider.safe_url == "redis://:***@test_host:1234/0"

    def test_repr_never_exposes_password(self) -> None:
        """`repr()` uses the redacted URL form."""
        provider = ValkeyProvider(URL)
        assert "test_password" not in repr(provider)
        assert "***" in repr(provider)

    def test_repr_includes_class_name(self) -> None:
        """`repr()` names the class `ValkeyProvider`."""
        provider = ValkeyProvider(URL)
        assert repr(provider).startswith("ValkeyProvider(")


class TestBuilders:
    """Pure-sugar `.lock_backend()` / `.cache_backend()` builders."""

    def test_lock_builder_binds_provider(self) -> None:
        """`provider.lock_backend()` returns a `RedisLockAdapter` borrowing the provider."""
        provider = ValkeyProvider(URL)

        adapter = provider.lock_backend()

        assert isinstance(adapter, RedisLockAdapter)
        assert adapter.provider is provider
        assert adapter._owns_provider is False

    def test_cache_builder_binds_provider(self) -> None:
        """`provider.cache_backend()` returns a `RedisCacheAdapter` borrowing the provider."""
        provider = ValkeyProvider(URL)

        adapter = provider.cache_backend(prefix="ns:")

        assert isinstance(adapter, RedisCacheAdapter)
        assert adapter.provider is provider
        assert adapter._key_prefix == "ns:"

    def test_ratelimiter_builder_binds_provider(self) -> None:
        """`provider.ratelimiter_backend()` returns a `RedisRateLimiterAdapter`."""
        provider = ValkeyProvider(URL)

        adapter = provider.ratelimiter_backend(prefix="rl:")

        assert isinstance(adapter, RedisRateLimiterAdapter)
        assert adapter.provider is provider
        assert adapter._prefix == "rl:"

    def test_circuitbreaker_factory(self) -> None:
        """`provider.circuitbreaker_backend()` returns a `RedisCircuitBreakerAdapter`."""
        provider = ValkeyProvider(URL)

        adapter = provider.circuitbreaker_backend(prefix="cb:")

        assert isinstance(adapter, RedisCircuitBreakerAdapter)
        assert adapter.provider is provider
        assert adapter._prefix == "cb:"

    def test_leaderelection_builder_binds_provider(self) -> None:
        """`provider.leaderelection_backend()` returns a `RedisLeaderElectionAdapter`."""
        provider = ValkeyProvider(URL)

        adapter = provider.leaderelection_backend()

        assert isinstance(adapter, RedisLeaderElectionAdapter)
        assert adapter._provider is provider
        assert adapter._owns_provider is False

    def test_schedule_builder_binds_provider(self) -> None:
        """`provider.schedule_backend()` returns a `RedisScheduleAdapter` borrowing the provider."""
        provider = ValkeyProvider(URL)

        adapter = provider.schedule_backend()

        assert isinstance(adapter, RedisScheduleAdapter)
        assert adapter._provider is provider
        assert adapter._owns_provider is False


class TestSentinelAndCluster:
    """`ValkeyProvider` supports the sentinel and cluster URL schemes."""

    def test_sentinel_url_builds_valkey_master_proxy(self) -> None:
        """A `redis+sentinel://` URL opens a Valkey Sentinel client."""
        from valkey.asyncio.client import Valkey  # noqa: PLC0415
        from valkey.asyncio.sentinel import Sentinel  # noqa: PLC0415

        provider = ValkeyProvider(
            "redis+sentinel://h1:26379,h2:26379/mymaster/0"
        )

        assert isinstance(provider.client, Valkey)
        assert isinstance(provider._sentinel, Sentinel)
        assert provider.is_cluster is False

    def test_cluster_url_builds_valkey_cluster(self) -> None:
        """A `redis+cluster://` URL opens a `ValkeyCluster` client."""
        from valkey.asyncio.cluster import ValkeyCluster  # noqa: PLC0415

        provider = ValkeyProvider("redis+cluster://h1:6379,h2:6379")

        assert isinstance(provider.client, ValkeyCluster)
        assert provider.is_cluster is True

    def test_sentinel_factory(self) -> None:
        """`ValkeyProvider.sentinel(...)` composes the URL and client."""
        from valkey.asyncio.client import Valkey  # noqa: PLC0415

        provider = ValkeyProvider.sentinel(
            sentinels=[("a", 26379)], service_name="svc", db=1
        )

        assert provider.url == "redis+sentinel://a:26379/svc/1"
        assert isinstance(provider.client, Valkey)

    def test_cluster_factory(self) -> None:
        """`ValkeyProvider.cluster(...)` composes the URL and client."""
        from valkey.asyncio.cluster import ValkeyCluster  # noqa: PLC0415

        provider = ValkeyProvider.cluster(nodes=[("a", 6379)])

        assert provider.url == "redis+cluster://a:6379"
        assert isinstance(provider.client, ValkeyCluster)
        assert provider.is_cluster is True

    def test_cluster_hash_tag(self) -> None:
        """A cache on a Valkey cluster takes a tag only when it has none."""
        provider = ValkeyProvider("redis+cluster://h1:6379,h2:6379")

        untagged = RedisCacheAdapter(provider=provider, prefix="cache:")
        tagged = RedisCacheAdapter(provider=provider, prefix="{myapp}cache")

        assert untagged._full("k") == "{cache:cache}:k"
        assert tagged._full("k") == "{myapp}cachek"


class TestEntryPoint:
    """Entry-point discovery resolves the `valkey` short name."""

    def test_entry_point_resolves_valkey_provider(self) -> None:
        """The `valkey` entry point resolves to `ValkeyProvider`."""
        eps = entry_points(group="grelmicro.providers")
        names = {ep.name: ep for ep in eps}
        assert "valkey" in names
        loaded = names["valkey"].load()
        assert loaded is ValkeyProvider


class TestValkeySchemes:
    """`valkey://` is what a Valkey deployment writes, so it is accepted."""

    @pytest.mark.parametrize(
        "url",
        [
            "valkey://localhost:6379/0",
            "valkeys://localhost:6379/0",
            "redis://localhost:6379/0",
            "rediss://localhost:6379/0",
        ],
    )
    def test_both_vendors_schemes_are_read_from_the_environment(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The env path accepts every scheme the constructor accepts.

        A URL that builds a client when passed in code has to build one when
        it arrives as `VALKEY_URL`, or the deployment path fails on the value
        the development path took.
        """
        monkeypatch.setenv("VALKEY_URL", url)

        provider = ValkeyProvider()

        assert provider.url == url
        assert ValkeyProvider(url, env_load=False).url == url

    @pytest.mark.parametrize(
        "url",
        [
            "valkey+sentinel://a:26379,b:26379/mymaster/0",
            "valkey+cluster://a:6379,b:6379",
        ],
    )
    def test_valkey_sentinel_and_cluster_schemes_build_their_clients(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The Valkey spellings reach the same clients as the Redis ones."""
        monkeypatch.setenv("VALKEY_URL", url)

        provider = ValkeyProvider()

        assert provider.client is not None

    def test_redis_keeps_its_own_schemes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`RedisProvider` does not learn Valkey's schemes, on either path."""
        monkeypatch.setenv("REDIS_URL", "valkey://localhost:6379/0")

        with pytest.raises(SettingsValidationError):
            RedisProvider()
        with pytest.raises(SettingsValidationError):
            RedisProvider("valkey://localhost:6379/0", env_load=False)

    @pytest.mark.parametrize(
        "url",
        [
            "foo+sentinel://a:26379,b:26379/mymaster/0",
            "foo+cluster://a:6379,b:6379",
        ],
    )
    def test_an_unknown_vendor_prefix_is_not_a_sentinel_or_cluster_url(
        self, url: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only the two vendors' spellings reach the Sentinel and Cluster clients."""
        monkeypatch.setenv("VALKEY_URL", url)

        with pytest.raises(SettingsValidationError):
            ValkeyProvider()
