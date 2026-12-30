"""Command and connect timeouts of the Redis, Valkey and Postgres providers."""

import math
import warnings
from collections.abc import Callable
from typing import Any, cast

import pytest
from pydantic import ValidationError
from redis.asyncio import Redis

from grelmicro._deprecation import NO_COMMAND_TIMEOUT, no_command_timeout
from grelmicro.errors import Grelmicro047Warning, SettingsValidationError
from grelmicro.providers import redis as redis_module
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import RedisConfig, RedisProvider
from grelmicro.providers.valkey import ValkeyConfig, ValkeyProvider
from tests._future import assert_future_warning
from tests._warnings import recorded_warnings

URL = "redis://localhost:6379/0"
PG_URL = "postgresql://user:pass@localhost:5432/db"
REPLY = 2.0
"""A reply timeout the tests set, in seconds."""
CONNECT = 1.0
"""A connect timeout the tests set, in seconds."""


def _pool_kwargs(provider: RedisProvider) -> dict[str, Any]:
    """Return the keywords each connection of `provider` opens with."""
    return dict(provider.client.connection_pool.connection_kwargs)


def _timeouts(kwargs: dict[str, Any]) -> tuple[Any, Any]:
    """Return the reply and connect timeouts in client library `kwargs`."""
    return kwargs.get("socket_timeout"), kwargs.get("socket_connect_timeout")


@pytest.fixture
def unbounded_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand for a client library with no default reply timeout."""
    monkeypatch.setattr(redis_module, "_driver_bounds_replies", lambda _: False)


class TestRedisTimeouts:
    """The keywords and the environment reach the client pool."""

    def test_keywords_reach_the_pool(self) -> None:
        """Both keywords reach every connection."""
        provider = RedisProvider(
            URL, socket_timeout=REPLY, connect_timeout=CONNECT
        )
        assert _timeouts(_pool_kwargs(provider)) == (REPLY, CONNECT)

    def test_the_environment_reaches_the_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`REDIS_SOCKET_TIMEOUT` and `REDIS_CONNECT_TIMEOUT` are read."""
        monkeypatch.setenv("REDIS_URL", URL)
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", str(REPLY))
        monkeypatch.setenv("REDIS_CONNECT_TIMEOUT", str(CONNECT))
        assert _timeouts(_pool_kwargs(RedisProvider())) == (REPLY, CONNECT)

    def test_the_environment_is_read_beside_a_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A URL passed in code still takes the timeouts of the environment."""
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", str(REPLY))
        assert _timeouts(_pool_kwargs(RedisProvider(URL))) == (REPLY, None)

    def test_a_timeout_the_environment_cannot_read_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A variable that is not a number raises, without its value."""
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", "soon")
        with pytest.raises(SettingsValidationError) as caught:
            RedisProvider(URL)
        assert "soon" not in str(caught.value)

    def test_a_keyword_wins_over_the_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A keyword passed beside its variable wins."""
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", "9")
        provider = RedisProvider(URL, socket_timeout=REPLY)
        assert _timeouts(_pool_kwargs(provider)) == (REPLY, None)

    def test_env_load_false_reads_no_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With `env_load=False` the environment is never read."""
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", "9")
        provider = RedisProvider(URL, socket_timeout=REPLY, env_load=False)
        assert _timeouts(_pool_kwargs(provider)) == (REPLY, None)

    def test_nothing_set_leaves_the_driver_default(self) -> None:
        """No timeout set passes none, so the library's default applies."""
        kwargs = _pool_kwargs(RedisProvider(URL))
        assert "socket_timeout" not in kwargs
        assert "socket_connect_timeout" not in kwargs

    def test_a_timeout_in_the_url_and_a_keyword_is_refused(self) -> None:
        """The URL and a keyword never both set the same timeout."""
        with pytest.raises(SettingsValidationError, match="socket_timeout"):
            RedisProvider(f"{URL}?socket_timeout=3", socket_timeout=REPLY)

    def test_the_config_reaches_the_pool(self) -> None:
        """`RedisConfig` carries both timeouts."""
        provider = RedisProvider.from_config(
            RedisConfig(url=URL, socket_timeout=REPLY, connect_timeout=CONNECT)
        )
        assert _timeouts(_pool_kwargs(provider)) == (REPLY, CONNECT)

    def test_valkey_reads_its_own_environment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`ValkeyProvider` reads `VALKEY_SOCKET_TIMEOUT` and its pair."""
        monkeypatch.setenv("VALKEY_URL", "valkey://localhost:6379/0")
        monkeypatch.setenv("VALKEY_SOCKET_TIMEOUT", str(REPLY))
        monkeypatch.setenv("VALKEY_CONNECT_TIMEOUT", str(CONNECT))
        assert _timeouts(_pool_kwargs(ValkeyProvider())) == (REPLY, CONNECT)

    def test_cluster_takes_the_keywords(self) -> None:
        """A cluster client opens every node with both timeouts."""
        provider = RedisProvider.cluster(
            nodes=[("localhost", 7000)],
            socket_timeout=REPLY,
            connect_timeout=CONNECT,
        )
        assert _timeouts(provider.client.connection_kwargs) == (REPLY, CONNECT)

    def test_a_cluster_url_takes_its_timeouts(self) -> None:
        """The query of a Cluster URL reaches every node, as on one server."""
        provider = RedisProvider(
            "redis+cluster://localhost:7000?socket_timeout=2&socket_connect_timeout=1"
        )
        assert _timeouts(provider.client.connection_kwargs) == (REPLY, CONNECT)

    def test_a_cluster_url_timeout_and_a_keyword_is_refused(self) -> None:
        """A Cluster URL and a keyword never both set the same timeout."""
        with pytest.raises(SettingsValidationError, match="socket_timeout"):
            RedisProvider(
                "redis+cluster://localhost:7000?socket_timeout=3",
                socket_timeout=REPLY,
            )

    def test_a_cluster_url_timeout_that_is_no_number_is_refused(self) -> None:
        """A timeout the URL gives as text raises, without its value."""
        with pytest.raises(SettingsValidationError) as caught:
            RedisProvider("redis+cluster://localhost:7000?socket_timeout=soon")
        assert "soon" not in str(caught.value)

    @pytest.mark.parametrize(
        "url",
        [
            "redis+cluster://localhost:7000?socket_timeout=",
            "redis://localhost:6379?socket_connect_timeout=",
            "redis+cluster://localhost:7000?socket_timeout=nan",
            "redis://localhost:6379?socket_timeout=inf",
            "redis://localhost:6379?socket_timeout=-1",
            "redis+cluster://localhost:7000?socket_connect_timeout=0",
        ],
    )
    def test_a_url_timeout_that_is_no_positive_number_is_refused(
        self, url: str
    ) -> None:
        """An empty, infinite, NaN, zero or negative URL timeout raises."""
        with pytest.raises(
            SettingsValidationError, match="not a positive number"
        ):
            RedisProvider(url)

    @pytest.mark.parametrize(
        "url",
        [
            "redis://localhost:6379?socket_timeout=nan&socket_timeout=5",
            "redis://localhost:6379?socket_timeout=5&socket_timeout=5",
            "redis+cluster://localhost:7000?socket_connect_timeout=1&socket_connect_timeout=2",
        ],
    )
    def test_a_url_timeout_given_twice_is_refused(self, url: str) -> None:
        """The client library reads the first value, so a repeat is refused."""
        with pytest.raises(SettingsValidationError, match="more than once"):
            RedisProvider(url)

    def test_a_sentinel_url_refuses_a_timeout_query(self) -> None:
        """A Sentinel URL takes no query, so its timeouts go in keywords."""
        with pytest.raises(SettingsValidationError, match="query"):
            RedisProvider(
                "redis+sentinel://localhost:26379/m/0?socket_timeout=2"
            )

    def test_sentinel_takes_the_keywords(self) -> None:
        """The master and the Sentinel connections both take the timeouts."""
        provider = RedisProvider.sentinel(
            sentinels=[("localhost", 26379)],
            service_name="mymaster",
            socket_timeout=REPLY,
            connect_timeout=CONNECT,
        )
        assert provider._sentinel is not None
        sentinel = provider._sentinel.sentinels[0]
        assert _timeouts(_pool_kwargs(provider)) == (REPLY, CONNECT)
        assert _timeouts(sentinel.connection_pool.connection_kwargs) == (
            REPLY,
            CONNECT,
        )

    def test_a_sentinel_password_keeps_the_timeouts(self) -> None:
        """Keywords for the Sentinels alone still take the timeouts."""
        provider = RedisProvider.sentinel(
            sentinels=[("localhost", 26379)],
            service_name="mymaster",
            sentinel_kwargs={"password": "s"},
            socket_timeout=REPLY,
        )
        assert provider._sentinel is not None
        kwargs = provider._sentinel.sentinels[
            0
        ].connection_pool.connection_kwargs
        assert kwargs["socket_timeout"] == REPLY
        assert kwargs["password"] == "s"


@pytest.mark.usefixtures("unbounded_driver")
class TestNoCommandTimeoutWarning:
    """A provider that would wait for a reply with no limit warns once."""

    def test_redis_warns_without_a_socket_timeout(self) -> None:
        """Nothing set warns, and `socket_timeout=None` keeps it quiet."""
        assert_future_warning(
            no_command_timeout("RedisProvider"),
            default=lambda: RedisProvider(URL),
            explicit=lambda: RedisProvider(URL, socket_timeout=None),
        )

    def test_a_timeout_in_the_url_counts(self) -> None:
        """A `socket_timeout` in the URL query is a timeout set."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            RedisProvider(f"{URL}?socket_timeout=2")

    def test_a_timeout_in_the_environment_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`REDIS_SOCKET_TIMEOUT` is a timeout set."""
        monkeypatch.setenv("REDIS_URL", URL)
        monkeypatch.setenv("REDIS_SOCKET_TIMEOUT", str(REPLY))
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            RedisProvider()

    def test_valkey_warns_with_its_own_name(self) -> None:
        """The warning names `ValkeyProvider`."""
        assert_future_warning(
            no_command_timeout("ValkeyProvider"),
            default=lambda: ValkeyProvider(URL),
            explicit=lambda: ValkeyProvider(URL, socket_timeout=REPLY),
        )

    def test_a_config_without_a_timeout_warns(self) -> None:
        """A `RedisConfig` that sets `socket_timeout=None` keeps it quiet."""
        assert_future_warning(
            no_command_timeout("RedisProvider"),
            default=lambda: RedisProvider.from_config(RedisConfig(url=URL)),
            explicit=lambda: RedisProvider.from_config(
                RedisConfig(url=URL, socket_timeout=None)
            ),
        )

    def test_a_timeout_in_a_cluster_url_counts(self) -> None:
        """A `socket_timeout` in a Cluster URL query is a timeout set."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            RedisProvider("redis+cluster://localhost:7000?socket_timeout=2")

    def test_cluster_warns(self) -> None:
        """A cluster built with no timeout warns."""
        assert_future_warning(
            no_command_timeout("RedisProvider"),
            default=lambda: RedisProvider.cluster(nodes=[("localhost", 7000)]),
            explicit=lambda: RedisProvider.cluster(
                nodes=[("localhost", 7000)], socket_timeout=None
            ),
        )

    def test_sentinel_warns(self) -> None:
        """A Sentinel provider built with no timeout warns."""
        assert_future_warning(
            no_command_timeout("RedisProvider"),
            default=lambda: RedisProvider.sentinel(
                sentinels=[("localhost", 26379)], service_name="m"
            ),
            explicit=lambda: RedisProvider.sentinel(
                sentinels=[("localhost", 26379)],
                service_name="m",
                socket_timeout=None,
            ),
        )

    def test_a_client_of_your_own_does_not_warn(self) -> None:
        """A client passed in keeps the timeouts it was built with."""
        client = RedisProvider(URL, socket_timeout=REPLY).client
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            RedisProvider.from_client(client)

    def test_the_warning_points_at_the_caller(self) -> None:
        """The warning reports the line that built the provider."""
        with recorded_warnings() as caught:
            warnings.simplefilter("always")
            RedisProvider(URL)
        assert [(w.category, w.filename) for w in caught] == [
            (Grelmicro047Warning, __file__)
        ]


class TestDriverDefault:
    """A client library that bounds each reply itself warns nothing."""

    def test_a_bounding_driver_does_not_warn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """redis-py 8 waits 5 s for a reply, so nothing warns."""
        monkeypatch.setattr(
            redis_module, "_driver_bounds_replies", lambda _: True
        )
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            RedisProvider(URL)

    @pytest.mark.parametrize(
        ("distribution", "version", "bounds"),
        [
            ("redis", "7.4.0", False),
            ("redis", "8.0.0", True),
            ("redis", "8.2.0b1", True),
            ("valkey", "6.0.2", False),
            ("valkey", "6.1.0", True),
        ],
    )
    def test_the_versions_that_bound_a_reply(
        self,
        monkeypatch: pytest.MonkeyPatch,
        distribution: str,
        version: str,
        *,
        bounds: bool,
    ) -> None:
        """redis-py from 8.0 and valkey-py from 6.1 bound a reply."""
        monkeypatch.setattr(redis_module, "_version", lambda _: version)
        assert redis_module._driver_bounds_replies(distribution) is bounds


class TestPostgresCommandTimeout:
    """A Postgres provider with no command timeout warns once."""

    def test_warns_without_a_command_timeout(self) -> None:
        """Nothing set warns, and `command_timeout=None` keeps it quiet."""
        assert_future_warning(
            no_command_timeout("PostgresProvider"),
            default=lambda: PostgresProvider(PG_URL),
            explicit=lambda: PostgresProvider(PG_URL, command_timeout=None),
        )

    def test_the_environment_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`POSTGRES_COMMAND_TIMEOUT` is a timeout set."""
        monkeypatch.setenv("POSTGRES_COMMAND_TIMEOUT", str(REPLY))
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            assert PostgresProvider(PG_URL).command_timeout == REPLY

    def test_a_config_without_a_command_timeout_warns(self) -> None:
        """A `PostgresConfig` that sets `command_timeout=None` keeps it quiet."""
        assert_future_warning(
            no_command_timeout("PostgresProvider"),
            default=lambda: PostgresProvider.from_config(
                PostgresConfig(url=PG_URL)
            ),
            explicit=lambda: PostgresProvider.from_config(
                PostgresConfig(url=PG_URL, command_timeout=None)
            ),
        )

    def test_unset_reads_back_as_none(self) -> None:
        """A provider left without a timeout still reads back `None`."""
        with pytest.warns(Grelmicro047Warning):
            provider = PostgresProvider(PG_URL)
        assert provider.command_timeout is None


def test_the_message_names_the_new_default_and_how_to_keep_it() -> None:
    """Each message names the 0.47 default and the setting that keeps today's."""
    assert NO_COMMAND_TIMEOUT.switch_in == "0.47.0"
    redis_message = no_command_timeout("RedisProvider").message
    assert "`socket_timeout=None`" in redis_message
    assert "`socket_timeout=5`" in redis_message
    postgres_message = no_command_timeout("PostgresProvider").message
    assert "`command_timeout=None`" in postgres_message
    assert "`command_timeout=30`" in postgres_message


def _retries(client: Redis) -> int:
    """Return how many times a redis-py client retries a failed command."""
    retry = client.get_retry()
    return 0 if retry is None else retry.get_retries()


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda: RedisProvider(URL, socket_timeout=REPLY), id="url"
        ),
        pytest.param(
            lambda: RedisProvider(host="localhost", socket_timeout=REPLY),
            id="host",
        ),
        pytest.param(
            lambda: RedisProvider.sentinel(
                sentinels=[("localhost", 26379)],
                service_name="mymaster",
                socket_timeout=REPLY,
            ),
            id="sentinel",
        ),
    ],
)
def test_a_client_grelmicro_builds_retries_nothing(
    build: Callable[[], RedisProvider],
) -> None:
    """A write that timed out is never sent again by the client."""
    assert _retries(build().client) == 0


def _timeout(name: str, value: float | None) -> dict[str, Any]:
    """Return one timeout as keyword arguments."""
    return {name: value}


_NOT_POSITIVE = [math.nan, math.inf, 0.0, -1.0]
"""Timeouts the client library cannot use."""

_ENTRY_POINTS: dict[str, Callable[[str, float | None], object]] = {
    "keyword": lambda name, v: RedisProvider(URL, **_timeout(name, v)),
    "sentinel": lambda name, v: RedisProvider.sentinel(
        sentinels=[("localhost", 26379)],
        service_name="mymaster",
        **_timeout(name, v),
    ),
    "cluster": lambda name, v: RedisProvider.cluster(
        nodes=[("localhost", 7000)], **_timeout(name, v)
    ),
    "config": lambda name, v: RedisProvider.from_config(
        RedisConfig(url=URL, **_timeout(name, v))
    ),
    "valkey keyword": lambda name, v: ValkeyProvider(URL, **_timeout(name, v)),
    "valkey sentinel": lambda name, v: ValkeyProvider.sentinel(
        sentinels=[("localhost", 26379)],
        service_name="mymaster",
        **_timeout(name, v),
    ),
    "valkey cluster": lambda name, v: ValkeyProvider.cluster(
        nodes=[("localhost", 7000)], **_timeout(name, v)
    ),
    "valkey config": lambda name, v: ValkeyProvider.from_config(
        ValkeyConfig(url=URL, **_timeout(name, v))
    ),
}
"""Every way to pass a timeout in code, by name."""


@pytest.mark.parametrize("value", _NOT_POSITIVE, ids=str)
@pytest.mark.parametrize("name", ["socket_timeout", "connect_timeout"])
@pytest.mark.parametrize("entry", sorted(_ENTRY_POINTS))
def test_a_timeout_in_code_that_is_no_positive_number_is_refused(
    entry: str, name: str, value: float
) -> None:
    """NaN, infinity, zero or a negative timeout raises where it is passed."""
    with pytest.raises(SettingsValidationError, match="not a positive number"):
        _ENTRY_POINTS[entry](name, value)


@pytest.mark.parametrize("value", ["nan", "inf", "0", "-1"])
@pytest.mark.parametrize("variable", ["SOCKET_TIMEOUT", "CONNECT_TIMEOUT"])
@pytest.mark.parametrize(
    ("prefix", "provider"),
    [
        ("REDIS_", RedisProvider),
        ("VALKEY_", ValkeyProvider),
        ("CACHE_REDIS_", RedisProvider),
    ],
    ids=["redis", "valkey", "custom prefix"],
)
def test_a_timeout_variable_that_is_no_positive_number_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    provider: type[RedisProvider],
    variable: str,
    value: str,
) -> None:
    """A timeout variable the client library cannot use raises at build."""
    monkeypatch.setenv(f"{prefix}URL", URL)
    monkeypatch.setenv(f"{prefix}{variable}", value)
    with pytest.raises(SettingsValidationError, match="not a positive number"):
        provider(env_prefix=prefix)


_IN_CODE = sorted(k for k in _ENTRY_POINTS if "config" not in k)
"""The entry points that take a timeout as a keyword argument."""


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("name", ["socket_timeout", "connect_timeout"])
@pytest.mark.parametrize("entry", _IN_CODE)
def test_a_bool_timeout_in_code_is_refused(
    entry: str, name: str, *, value: bool
) -> None:
    """A bool is no number of seconds, though Python counts it as one."""
    with pytest.raises(SettingsValidationError, match="not a positive number"):
        _ENTRY_POINTS[entry](name, value)


@pytest.mark.parametrize("value", [True, False])
@pytest.mark.parametrize("name", ["socket_timeout", "connect_timeout"])
@pytest.mark.parametrize("config", [RedisConfig, ValkeyConfig])
def test_a_bool_timeout_in_config_is_refused(
    config: type[RedisConfig], name: str, *, value: bool
) -> None:
    """The config refuses a bool before it turns into 1.0 or 0.0."""
    with pytest.raises(ValidationError):
        config(url=URL, **_timeout(name, value))


@pytest.mark.parametrize("name", ["socket_timeout", "connect_timeout"])
@pytest.mark.parametrize("entry", sorted(_ENTRY_POINTS))
def test_no_timeout_in_code_stays_valid(entry: str, name: str) -> None:
    """`None` still means wait with no limit."""
    _ENTRY_POINTS[entry](name, None)


@pytest.mark.parametrize("name", ["socket_timeout", "connect_timeout"])
@pytest.mark.parametrize("entry", _IN_CODE)
def test_a_text_timeout_in_code_is_refused(entry: str, name: str) -> None:
    """A number written as text raises the settings error, not a type error."""
    with pytest.raises(SettingsValidationError, match="not a positive number"):
        _ENTRY_POINTS[entry](name, cast("Any", "5"))
