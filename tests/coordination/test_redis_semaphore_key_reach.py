"""No name a caller passes reaches a Redis semaphore key without a warning.

A semaphore key ends with `|`. Every Redis adapter class is listed here with
how a caller's name for it is kept off that key: the name is refused, it
warns until 0.47.0, or the store writes it under a prefix of its own that no
semaphore key starts with. A new Redis adapter fails the first test until it
is listed.
"""

import importlib
import inspect
import pkgutil
import warnings
from collections.abc import Callable, Iterator
from unittest import mock

import pytest

import grelmicro
from grelmicro.cache.redis import RedisCacheAdapter
from grelmicro.cache.ttl import _stored_key
from grelmicro.coordination import (
    LeaderElection,
    Lock,
    ReadWriteLock,
    Semaphore,
    TaskLock,
    _shared_keys,
)
from grelmicro.coordination.redis import (
    RedisLeaderElectionAdapter,
    RedisLockAdapter,
    RedisReadWriteLockAdapter,
    RedisScheduleAdapter,
    RedisSemaphoreAdapter,
)
from grelmicro.errors import Grelmicro047Warning, SettingsValidationError
from grelmicro.providers.redis import RedisProvider
from grelmicro.resilience.circuitbreaker.redis import RedisCircuitBreakerAdapter
from grelmicro.resilience.ratelimiter.redis import (
    RedisRateLimiterAdapter,
    _RedisGCRA,
    _RedisTokenBucket,
)
from grelmicro.task.redis import RedisJobAdapter

pytestmark = [pytest.mark.timeout(10)]

NAME = "semaphore:x|"
"""A name that builds the key of `Semaphore("x")` on a bare schedule key."""

LAYOUTS = [("", False), ("", True), ("app:", False), ("app:", True)]
LAYOUT_IDS = ["single", "cluster", "prefix", "prefix-cluster"]


class _Client:
    """A Redis client that registers scripts and answers nothing else."""

    def register_script(self, _source: str) -> Callable[..., object]:
        async def run(**_kwargs: object) -> int:
            return 1

        return run


@pytest.fixture
def layout(request: pytest.FixtureRequest) -> Iterator[RedisProvider]:
    """Yield a provider for one layout, with a client that needs no server."""
    prefix, cluster = request.param
    with (
        mock.patch.object(
            RedisProvider,
            "is_cluster",
            new_callable=mock.PropertyMock,
            return_value=cluster,
        ),
        mock.patch.object(
            RedisProvider,
            "client",
            new_callable=mock.PropertyMock,
            return_value=_Client(),
        ),
    ):
        yield RedisProvider("redis://localhost:1/0", prefix=prefix)


REFUSED: dict[type, tuple[Callable[[str], object], ...]] = {
    RedisLockAdapter: (
        lambda name: Lock(name, env_load=False),
        lambda name: TaskLock(name, env_load=False),
    ),
    RedisReadWriteLockAdapter: (
        lambda name: ReadWriteLock(name, env_load=False),
    ),
    RedisLeaderElectionAdapter: (
        lambda name: LeaderElection(name, env_load=False),
    ),
    RedisSemaphoreAdapter: (
        lambda name: Semaphore(name, limit=1, env_load=False),
    ),
}
"""Adapters whose primitive refuses a name that holds `|`."""

WARNED = (RedisScheduleAdapter,)
"""Adapters that take any name, and warn on one that holds `|`."""


def _cache_keys(provider: RedisProvider) -> set[str]:
    return {RedisCacheAdapter(provider=provider)._full(_stored_key(NAME))}


def _breaker_keys(provider: RedisProvider) -> set[str]:
    return {
        f"{RedisCircuitBreakerAdapter(provider=provider)._key_prefix}{NAME}"
    }


def _limiter_keys(provider: RedisProvider) -> set[str]:
    prefix = RedisRateLimiterAdapter(provider=provider)._store_prefix()
    return {
        f"{prefix}{strategy._ALGO_PREFIX}{NAME}"
        for strategy in (_RedisGCRA, _RedisTokenBucket)
    }


def _job_keys(provider: RedisProvider) -> set[str]:
    adapter = RedisJobAdapter(provider=provider)
    return {*adapter._keys(NAME, NAME), adapter._owned_key(NAME, "owner")}


PREFIXED: dict[type, Callable[[RedisProvider], set[str]]] = {
    RedisCacheAdapter: _cache_keys,
    RedisCircuitBreakerAdapter: _breaker_keys,
    RedisRateLimiterAdapter: _limiter_keys,
    RedisJobAdapter: _job_keys,
}
"""Stores that take any name or key under a prefix of their own."""


def _redis_adapters() -> set[type]:
    """Return every public class the Redis modules of grelmicro define."""
    found: set[type] = set()
    for module_info in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
        name = module_info.name
        if not name.endswith(".redis") or name.startswith(
            "grelmicro.providers."
        ):
            continue
        module = importlib.import_module(name)
        found |= {
            value
            for attribute, value in vars(module).items()
            if inspect.isclass(value)
            and value.__module__ == name
            and not attribute.startswith("_")
        }
    return found


def test_every_redis_adapter_is_listed() -> None:
    """A new Redis adapter is listed here with how it keeps names apart."""
    listed = {*REFUSED, *WARNED, *PREFIXED}

    assert _redis_adapters() == listed


def test_the_check_and_the_adapter_agree_on_the_key_end() -> None:
    """The colliding-name check looks for the `|` the semaphore key ends with."""
    assert _shared_keys.SEMAPHORE_KEY_END == RedisSemaphoreAdapter._KEY_END


@pytest.mark.parametrize(
    "build", [b for builds in REFUSED.values() for b in builds]
)
def test_a_lock_name_with_the_key_end_is_refused(
    build: Callable[[str], object],
) -> None:
    """Lock, read-write lock, election and semaphore names never hold `|`."""
    with pytest.raises(SettingsValidationError):
        build(NAME)


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
@pytest.mark.parametrize("name", [NAME, "a|b", "|"])
async def test_a_cron_task_name_with_the_key_end_warns_and_fires(
    layout: RedisProvider, name: str
) -> None:
    """A cron task name holding `|` keeps firing, and warns once per key."""
    _shared_keys._WARNED.clear()
    adapter = RedisScheduleAdapter(provider=layout)

    with pytest.warns(
        Grelmicro047Warning, match="the `\\|` that ends every `Semaphore` key"
    ):
        assert await adapter.claim(name, 0.0)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await adapter.claim(name, 0.0)
    _shared_keys._WARNED.clear()


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
async def test_a_cron_task_name_without_the_key_end_does_not_warn(
    layout: RedisProvider,
) -> None:
    """Spaces, dots and slashes keep working with no warning."""
    _shared_keys._WARNED.clear()
    adapter = RedisScheduleAdapter(provider=layout)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for name in ("nightly report", "app.reports:send", "reports/eu"):
            assert await adapter.claim(name, 0.0)


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
@pytest.mark.parametrize(
    "keys_of", list(PREFIXED.values()), ids=[c.__name__ for c in PREFIXED]
)
def test_a_store_keeps_any_name_off_a_semaphore_key(
    layout: RedisProvider, keys_of: Callable[[RedisProvider], set[str]]
) -> None:
    """The store's own prefix comes first, and no semaphore key starts so."""
    semaphore = RedisSemaphoreAdapter(provider=layout)._key("semaphore:x")

    keys = keys_of(layout)

    assert semaphore not in keys
    assert not any(
        semaphore.startswith(key.removesuffix(NAME))
        for key in keys
        if key.endswith(NAME)
    )
