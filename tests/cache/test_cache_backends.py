"""Tests for Cache Backends (parametrized across all implementations)."""

from asyncio import sleep
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from datetime import timedelta

import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer

from grelmicro.cache._protocol import CacheBackend
from grelmicro.cache.cached import cached
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.postgres import PostgresCacheAdapter
from grelmicro.cache.redis import _DELETE_MANY_BATCH, RedisCacheAdapter
from grelmicro.cache.serializers import _JSON_TAG, JsonSerializer
from grelmicro.cache.sqlite import SQLiteCacheAdapter
from grelmicro.cache.ttl import (
    _STALE_SUFFIX,
    _XFETCH_SUFFIX,
    TTLCache,
    _key_in_0_47,
)
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider
from tests._redis_cluster import (
    CLUSTERS,
    cluster_provider,
    hash_tag_prefix,
    unique_prefix,
)

pytestmark = [pytest.mark.timeout(30, func_only=True)]
"""Thirty seconds of test body, with container startup left to its own wait."""


# --- Fixtures (parametrized across backends) ---


@pytest.fixture(
    params=[
        "memory",
        "sqlite",
        pytest.param("redis", marks=[pytest.mark.integration]),
        pytest.param("valkey", marks=[pytest.mark.integration]),
        *(
            pytest.param(name, marks=[pytest.mark.integration])
            for name in CLUSTERS
        ),
        pytest.param("postgres", marks=[pytest.mark.integration]),
    ],
    scope="module",
)
def backend_name(request: pytest.FixtureRequest) -> str:
    """Backend name."""
    return request.param


@pytest.fixture(scope="module")
def container(
    backend_name: str,
) -> Generator[DockerContainer | None]:
    """Docker container (only for Redis, Valkey and Postgres)."""
    if backend_name == "redis":
        with RedisContainer() as redis_container:
            yield redis_container
    elif backend_name == "valkey":
        with RedisContainer(image="valkey/valkey:8.1") as valkey_container:
            yield valkey_container
    elif backend_name == "postgres":
        with PostgresContainer() as pg_container:
            yield pg_container
    else:
        yield None


@pytest.fixture(scope="module")
async def backend(
    backend_name: str,
    container: DockerContainer | None,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[CacheBackend]:
    """Cache backend instance."""
    if backend_name in CLUSTERS:
        provider = cluster_provider(request, backend_name)
        async with (
            provider,
            RedisCacheAdapter(
                provider=provider, prefix=hash_tag_prefix()
            ) as cluster_backend,
        ):
            yield cluster_backend
    elif backend_name == "redis" and container:
        port = container.get_exposed_port(6379)
        async with RedisCacheAdapter(
            provider=RedisProvider(f"redis://localhost:{port}/0"),
            prefix="test:",
        ) as redis_backend:
            yield redis_backend
    elif backend_name == "valkey" and container:
        port = container.get_exposed_port(6379)
        async with RedisCacheAdapter(
            provider=ValkeyProvider(f"redis://localhost:{port}/0"),
            prefix=unique_prefix(),
        ) as valkey_backend:
            yield valkey_backend
    elif backend_name == "postgres" and container:
        port = container.get_exposed_port(5432)
        provider = PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        )
        async with (
            provider,
            PostgresCacheAdapter(
                provider=provider, prefix="test:"
            ) as pg_backend,
        ):
            yield pg_backend
    elif backend_name == "sqlite":
        path = tmp_path_factory.mktemp("cache") / "cache.db"
        async with (
            SQLiteProvider(str(path)) as provider,
            SQLiteCacheAdapter(
                provider=provider, prefix="test:"
            ) as sqlite_backend,
        ):
            yield sqlite_backend
    elif backend_name == "memory":
        async with MemoryCacheAdapter() as memory_backend:
            yield memory_backend


# --- Shared tests (run against all backends) ---


async def test_get_set_roundtrip(backend: CacheBackend) -> None:
    """Test that bytes written with set are returned unchanged by get."""
    await backend.set(
        key="roundtrip", value=b"hello", ttl=timedelta(seconds=60)
    )

    result = await backend.get(key="roundtrip")

    assert result == b"hello"


@pytest.mark.parametrize(
    "value", [1.5, 42, "text", None, True, [1, "a"], {"id": 1, "tags": []}]
)
async def test_ttl_cache_default_round_trips_json_values(
    backend: CacheBackend, value: object
) -> None:
    """Test that `TTLCache()` stores a JSON value on the backend and reads it back."""
    cache = TTLCache(ttl=60, backend=backend)

    await cache.set("default-json", value)

    assert await cache.get("default-json", "missing") == value
    stored = await backend.get(key="cache:default-json")
    assert stored is not None
    assert stored.startswith(_JSON_TAG)


async def test_ttl_cache_default_stores_bytes_raw(
    backend: CacheBackend,
) -> None:
    """Test that `TTLCache()` hands bytes to the backend unchanged."""
    cache = TTLCache(ttl=60, backend=backend)

    await cache.set("default-bytes", b'{"a":1}')

    assert await backend.get(key="cache:default-bytes") == b'{"a":1}'
    assert await cache.get("default-bytes") == b'{"a":1}'


async def test_ttl_cache_default_reads_a_raw_entry_as_bytes(
    backend: CacheBackend,
) -> None:
    """Test that a raw entry written by an earlier release reads as bytes."""
    await backend.set(
        key="cache:default-old", value=b"42", ttl=timedelta(seconds=60)
    )
    cache = TTLCache(ttl=60, backend=backend)

    assert await cache.get("default-old") == b"42"


async def test_get_miss_returns_none(backend: CacheBackend) -> None:
    """Test that a nonexistent key returns None."""
    result = await backend.get(key="nonexistent_key_xyz")

    assert result is None


async def test_ttl_expiry(backend: CacheBackend) -> None:
    """Test that a key becomes unavailable after the TTL elapses."""
    await backend.set(
        key="expiring", value=b"temp", ttl=timedelta(milliseconds=500)
    )

    assert await backend.get(key="expiring") == b"temp"

    await sleep(1.0)

    assert await backend.get(key="expiring") is None


async def test_cache_ttl_under_a_millisecond_stored_then_expires(
    backend: CacheBackend,
) -> None:
    """A TTL under a millisecond is stored, never refused as zero."""
    # Arrange
    await backend.set(
        key="tiny", value=b"temp", ttl=timedelta(microseconds=500)
    )

    # Act
    await sleep(0.5)

    # Assert
    assert await backend.get(key="tiny") is None


async def test_cache_set_many_ttl_under_a_millisecond_stored_then_expires(
    backend: CacheBackend,
) -> None:
    """`set_many` stores a TTL under a millisecond, never refused as zero."""
    # Arrange
    await backend.set_many(
        items={"tiny_a": b"a", "tiny_b": b"b"},
        ttl=timedelta(microseconds=500),
    )

    # Act
    await sleep(0.5)

    # Assert
    assert await backend.get_many(keys=["tiny_a", "tiny_b"]) == {}


async def test_cache_ttl_with_a_fraction_of_a_second_still_held_before_it_ends(
    backend: CacheBackend,
) -> None:
    """An entry with a 1.5 second TTL is still there well before it ends."""
    # Arrange
    await backend.set(
        key="fraction", value=b"v", ttl=timedelta(milliseconds=1500)
    )

    # Act
    await sleep(0.5)

    # Assert
    assert await backend.get(key="fraction") == b"v"


async def test_stale_on_error_serves_last_value(backend: CacheBackend) -> None:
    """A failing recompute serves the stale reserve within `stale_ttl`."""
    cache = TTLCache(
        ttl=timedelta(milliseconds=500),
        backend=backend,
        serializer=JsonSerializer(),
    )
    fail = False
    calls = 0

    @cached(cache, stale_ttl=5)
    async def fetch() -> int:
        nonlocal calls
        calls += 1
        if fail:
            msg = "upstream down"
            raise RuntimeError(msg)
        return calls

    assert await fetch() == 1

    fail = True
    await sleep(1.0)  # primary entry expires, stale reserve still lives

    assert await fetch() == 1  # recompute raises, the stale value is served


async def test_delete(backend: CacheBackend) -> None:
    """Test that delete removes a key."""
    await backend.set(key="to_delete", value=b"bye", ttl=timedelta(seconds=60))
    assert await backend.get(key="to_delete") == b"bye"

    await backend.delete(key="to_delete")

    assert await backend.get(key="to_delete") is None


async def test_delete_missing_key_is_no_op(backend: CacheBackend) -> None:
    """Test that deleting an absent key does not raise."""
    await backend.delete(key="never_existed_abc")


async def test_clear(backend: CacheBackend) -> None:
    """Test that clear removes all entries."""
    await backend.set(key="clear_a", value=b"a", ttl=timedelta(seconds=60))
    await backend.set(key="clear_b", value=b"b", ttl=timedelta(seconds=60))

    await backend.clear()

    assert await backend.get(key="clear_a") is None
    assert await backend.get(key="clear_b") is None


async def test_overwrite(backend: CacheBackend) -> None:
    """Test that setting the same key overwrites the previous value."""
    await backend.set(key="overwrite", value=b"old", ttl=timedelta(seconds=60))
    await backend.set(key="overwrite", value=b"new", ttl=timedelta(seconds=60))

    result = await backend.get(key="overwrite")

    assert result == b"new"


# --- Batch operations (run against all backends) ---


async def test_get_many_returns_found_only(backend: CacheBackend) -> None:
    """Test that get_many returns only the keys that exist."""
    await backend.set(key="gm_a", value=b"a", ttl=timedelta(seconds=60))
    await backend.set(key="gm_b", value=b"b", ttl=timedelta(seconds=60))

    result = await backend.get_many(keys=["gm_a", "gm_b", "gm_missing"])

    assert result == {"gm_a": b"a", "gm_b": b"b"}


async def test_get_many_empty_keys(backend: CacheBackend) -> None:
    """Test that get_many with no keys returns an empty dict."""
    assert await backend.get_many(keys=[]) == {}


_MANY_KEYS = 40_000
"""More keys than SQLite binds in one statement (32766)."""


async def test_get_many_and_delete_many_take_many_keys(
    backend: CacheBackend,
) -> None:
    """A batch longer than one statement can bind is read and deleted whole."""
    keys = [f"big_{i}" for i in range(_MANY_KEYS)]
    await backend.set(key=keys[0], value=b"first", ttl=timedelta(seconds=60))
    await backend.set(key=keys[-1], value=b"last", ttl=timedelta(seconds=60))

    found = await backend.get_many(keys=keys)
    await backend.delete_many(keys=keys)

    assert found == {keys[0]: b"first", keys[-1]: b"last"}
    assert await backend.get_many(keys=[keys[0], keys[-1]]) == {}


async def test_keys_and_tags_with_a_nul(backend: CacheBackend) -> None:
    """Keys and tags with a NUL, which Postgres text refuses, work as others."""
    ttl = timedelta(seconds=60)
    await backend.set(key="nul\x00a", value=b"a", ttl=ttl, tags=["t\x00"])
    await backend.set_many(items={"nul\x00b": b"b"}, ttl=ttl)

    found = await backend.get_many(keys=["nul\x00a", "nul\x00b", "nul"])
    await backend.delete_tags(tags=["t\x00"])
    await backend.delete_many(keys=["nul\x00b"])

    assert found == {"nul\x00a": b"a", "nul\x00b": b"b"}
    assert await backend.get(key="nul\x00a") is None
    assert await backend.get(key="nul\x00b") is None


async def test_set_many_stores_all(backend: CacheBackend) -> None:
    """Test that set_many writes every key."""
    await backend.set_many(
        items={"sm_a": b"a", "sm_b": b"b"}, ttl=timedelta(seconds=60)
    )

    assert await backend.get(key="sm_a") == b"a"
    assert await backend.get(key="sm_b") == b"b"


async def test_set_many_empty_is_no_op(backend: CacheBackend) -> None:
    """Test that set_many with no items does not raise."""
    await backend.set_many(items={}, ttl=timedelta(seconds=60))


async def test_delete_many_removes_all(backend: CacheBackend) -> None:
    """Test that delete_many removes every listed key."""
    await backend.set(key="dm_a", value=b"a", ttl=timedelta(seconds=60))
    await backend.set(key="dm_b", value=b"b", ttl=timedelta(seconds=60))

    await backend.delete_many(keys=["dm_a", "dm_b", "dm_missing"])

    assert await backend.get(key="dm_a") is None
    assert await backend.get(key="dm_b") is None


async def test_delete_many_deletes_a_batch_over_one_script(
    backend: CacheBackend,
) -> None:
    """A batch bigger than one Redis delete script still deletes every key."""
    keys = [f"big-{i}" for i in range(2 * _DELETE_MANY_BATCH + 7)]
    await backend.set_many(
        items=dict.fromkeys(keys, b"v"), ttl=timedelta(seconds=60), tags=["big"]
    )

    await backend.delete_many(keys=keys)

    assert await backend.get_many(keys=keys) == {}


async def test_delete_many_empty_is_no_op(backend: CacheBackend) -> None:
    """Test that delete_many with no keys does not raise."""
    await backend.delete_many(keys=[])


# --- Tags (run against all backends) ---


async def test_delete_tags_empty_is_no_op(backend: CacheBackend) -> None:
    """Test that delete_tags with no tags does not raise."""
    await backend.delete_tags(tags=[])


async def test_set_with_tags_then_delete_tags(backend: CacheBackend) -> None:
    """Test that delete_tags invalidates every key sharing a tag."""
    await backend.set(
        key="tg_a", value=b"a", ttl=timedelta(seconds=60), tags=["group"]
    )
    await backend.set(
        key="tg_b", value=b"b", ttl=timedelta(seconds=60), tags=["group"]
    )
    await backend.set(
        key="tg_c", value=b"c", ttl=timedelta(seconds=60), tags=["other"]
    )

    await backend.delete_tags(tags=["group"])

    assert await backend.get(key="tg_a") is None
    assert await backend.get(key="tg_b") is None
    assert await backend.get(key="tg_c") == b"c"


async def test_delete_cleans_tag_membership(backend: CacheBackend) -> None:
    """Test that deleting a key leaves its tag empty of that key."""
    await backend.set(
        key="dc_a", value=b"a", ttl=timedelta(seconds=60), tags=["g"]
    )
    await backend.set(
        key="dc_b", value=b"b", ttl=timedelta(seconds=60), tags=["g"]
    )

    await backend.delete(key="dc_a")
    await backend.delete_tags(tags=["g"])

    assert await backend.get(key="dc_b") is None


async def test_set_many_with_tags_then_delete_tags(
    backend: CacheBackend,
) -> None:
    """Test that set_many tags are invalidated by delete_tags."""
    await backend.set_many(
        items={"smt_a": b"a", "smt_b": b"b"},
        ttl=timedelta(seconds=60),
        tags=["bulk"],
    )

    await backend.delete_tags(tags=["bulk"])

    assert await backend.get(key="smt_a") is None
    assert await backend.get(key="smt_b") is None


async def test_overwrite_replaces_tags(backend: CacheBackend) -> None:
    """Test that re-setting a key with new tags drops the old tag link."""
    await backend.set(
        key="rt_k", value=b"v", ttl=timedelta(seconds=60), tags=["old"]
    )
    await backend.set(
        key="rt_k", value=b"v2", ttl=timedelta(seconds=60), tags=["new"]
    )

    await backend.delete_tags(tags=["old"])

    assert await backend.get(key="rt_k") == b"v2"

    await backend.delete_tags(tags=["new"])

    assert await backend.get(key="rt_k") is None


async def test_overwrite_with_empty_tags_clears_tags(
    backend: CacheBackend,
) -> None:
    """Re-setting a tagged key with no tags drops the old tag link."""
    await backend.set(
        key="et_k", value=b"v", ttl=timedelta(seconds=60), tags=["old"]
    )
    await backend.set(
        key="et_k", value=b"v2", ttl=timedelta(seconds=60)
    )  # no tags

    await backend.delete_tags(tags=["old"])

    # The key carries no tags now, so deleting "old" must not remove it.
    assert await backend.get(key="et_k") == b"v2"


async def test_clear_sweeps_tags(backend: CacheBackend) -> None:
    """Test that clear removes tagged entries and their tag bookkeeping."""
    await backend.set(
        key="ct_a", value=b"a", ttl=timedelta(seconds=60), tags=["g"]
    )

    await backend.clear()

    assert await backend.get(key="ct_a") is None
    # A fresh entry under the same tag is not haunted by stale members.
    await backend.set(
        key="ct_b", value=b"b", ttl=timedelta(seconds=60), tags=["g"]
    )
    await backend.delete_tags(tags=["g"])
    assert await backend.get(key="ct_b") is None


async def test_a_value_key_shaped_like_a_tag_set_keeps_tags_working(
    backend: CacheBackend,
) -> None:
    """A value key that spells a tag record never breaks that tag."""
    await backend.set(
        key="cache:tag:tv_users", value=b"x", ttl=timedelta(seconds=60)
    )
    await backend.set(
        key="tv_k", value=b"v", ttl=timedelta(seconds=60), tags=["tv_users"]
    )

    await backend.delete_tags(tags=["tv_users"])

    assert await backend.get(key="tv_k") is None
    assert await backend.get(key="cache:tag:tv_users") == b"x"


async def test_delete_tags_spares_a_rewrite_after_the_tagged_entry_expired(
    backend: CacheBackend,
) -> None:
    """An entry rewritten without a tag after it expired survives that tag."""
    await backend.set(
        key="expired_k",
        value=b"old",
        ttl=timedelta(milliseconds=100),
        tags=["expired"],
    )
    await sleep(0.3)
    await backend.set(key="expired_k", value=b"new", ttl=timedelta(seconds=60))

    await backend.delete_tags(tags=["expired"])

    assert await backend.get(key="expired_k") == b"new"


# --- Rolling deploy to 0.47.0 (run against all backends) ---


async def _seed_0_47(backend: CacheBackend, name: str, key: str) -> list[str]:
    """Write what a 0.47.0 replica stores for `key`, and return its keys."""
    stored = _key_in_0_47(name, key)
    records = [stored, f"{stored}{_STALE_SUFFIX}", f"{stored}{_XFETCH_SUFFIX}"]
    for record in records:
        await backend.set(
            key=record, value=b"0.47", ttl=timedelta(seconds=60), tags=["r047"]
        )
    return records


async def _write_set(cache: TTLCache, key: str) -> None:
    await cache.set(key, b"0.46")


async def _write_set_stale(cache: TTLCache, key: str) -> None:
    await cache.set(key, b"0.46", stale_ttl=60)


async def _write_set_many(cache: TTLCache, key: str) -> None:
    await cache.set_many({key: b"0.46", f"{key}-other": b"0.46"})


async def _write_get_or_set(cache: TTLCache, key: str) -> None:
    async def load() -> bytes:
        return b"0.46"

    await cache.get_or_set(key, load)


async def _write_delete(cache: TTLCache, key: str) -> None:
    await cache.delete(key)


async def _write_delete_many(cache: TTLCache, key: str) -> None:
    await cache.delete_many([key, f"{key}-other"])


_WRITES: dict[str, Callable[[TTLCache, str], Awaitable[None]]] = {
    "set": _write_set,
    "set-stale": _write_set_stale,
    "set_many": _write_set_many,
    "get_or_set": _write_get_or_set,
    "delete": _write_delete,
    "delete_many": _write_delete_many,
}


@pytest.mark.parametrize("op", _WRITES)
async def test_a_named_cache_write_deletes_the_copy_0_47_reads(
    backend: CacheBackend, op: str
) -> None:
    """A 0.46 write leaves no 0.47.0 replica reading the value it replaced."""
    # Until 0.47.0 every name shares one keyspace, so each case has a key
    # of its own.
    name, key, write = "rolling", f"rolling-{op}", _WRITES[op]
    cache = TTLCache(name=name, ttl=60, backend=backend)
    seeded = await _seed_0_47(backend, name, key)
    other = await _seed_0_47(backend, name, f"{key}-other")

    await write(cache, key)

    assert [await backend.get(key=record) for record in seeded] == [None] * 3
    if op in ("set_many", "delete_many"):
        assert [await backend.get(key=record) for record in other] == [None] * 3


async def test_a_0_46_tag_delete_reaches_the_0_47_copy(
    backend: CacheBackend,
) -> None:
    """Tags keep their keys in 0.47.0, so either version's `delete_tags` reaches both."""
    cache = TTLCache(name="rolling-tags", ttl=60, backend=backend)
    seeded = await _seed_0_47(backend, "rolling-tags", "42")
    await cache.set("43", b"0.46", tags=["r047"])

    await cache.delete_tags("r047")

    assert [await backend.get(key=record) for record in seeded] == [None] * 3
    assert await cache.get("43") is None


async def test_clear_reads_glob_characters_in_the_prefix_literally(
    backend: CacheBackend,
) -> None:
    """`clear` under a prefix with `[ab]` leaves the `a` prefix alone."""
    if not isinstance(backend, RedisCacheAdapter):
        pytest.skip("Redis SCAN patterns only")
    globbed = RedisCacheAdapter(provider=backend.provider, prefix="t[ab]:")
    plain = RedisCacheAdapter(provider=backend.provider, prefix="ta:")
    await plain.set(key="k", value=b"a", ttl=timedelta(seconds=60))

    await globbed.clear()

    assert await plain.get(key="k") == b"a"
    await plain.clear()


# --- Redis-specific tests ---


@pytest.mark.integration
async def test_redis_prefix_isolation() -> None:
    """Test that clearing one prefix does not affect another."""
    with RedisContainer() as container:
        port = container.get_exposed_port(6379)
        url = f"redis://localhost:{port}/0"
        async with (
            RedisCacheAdapter(
                provider=RedisProvider(url), prefix="alpha:"
            ) as alpha,
            RedisCacheAdapter(
                provider=RedisProvider(url), prefix="beta:"
            ) as beta,
        ):
            await alpha.set(key="k", value=b"alpha", ttl=timedelta(seconds=60))
            await beta.set(key="k", value=b"beta", ttl=timedelta(seconds=60))

            await alpha.clear()

            assert await alpha.get(key="k") is None
            assert await beta.get(key="k") == b"beta"


@pytest.mark.integration
@pytest.mark.parametrize("store_prefix", ["", "s:"])
@pytest.mark.parametrize("provider_prefix", ["", "app:"])
async def test_redis_reads_and_untags_what_0_45_1_stored(
    provider_prefix: str, store_prefix: str
) -> None:
    """Entries of 0.45.1 are read, and `delete_tags` reaches the tagged ones."""
    base = f"{provider_prefix}{store_prefix}"
    if provider_prefix:
        base += "cache:"
    with RedisContainer() as container:
        port = container.get_exposed_port(6379)
        async with RedisProvider(
            f"redis://localhost:{port}/0", prefix=provider_prefix
        ) as provider:
            client = provider.client
            await client.set(f"{base}cache:idempotency:pay:1", b"done")
            await client.set(f"{base}cache:u1", b"tagged")
            await client.sadd(f"{base}cache:tag:g", f"{base}cache:u1")
            await client.sadd(
                f"{base}cache:rtag:cache:u1", f"{base}cache:tag:g"
            )
            backend = RedisCacheAdapter(provider=provider, prefix=store_prefix)

            before = await backend.get(key="cache:u1")
            await backend.delete_tags(tags=["g"])

            assert before == b"tagged"
            assert await backend.get(key="cache:u1") is None
            assert await backend.get(key="cache:idempotency:pay:1") == b"done"


@pytest.mark.integration
@pytest.mark.parametrize("image", ["redis:8", "valkey/valkey:8.1"])
@pytest.mark.parametrize("prefix", ["", "s:"])
async def test_redis_write_forgets_the_0_45_1_tags(
    prefix: str, image: str
) -> None:
    """A rewrite or a delete takes the entry out of its 0.45.1 tags."""
    ttl = timedelta(seconds=60)
    with RedisContainer(image=image) as container:
        port = container.get_exposed_port(6379)
        async with RedisProvider(f"redis://localhost:{port}/0") as provider:
            client = provider.client
            backend = RedisCacheAdapter(provider=provider, prefix=prefix)
            for key in ("untagged", "retagged", "deleted", "swept"):
                await client.set(f"{prefix}cache:{key}", b"old")
                for tag in ("g", "h"):
                    tag_key = f"{prefix}cache:tag:{tag}"
                    await client.sadd(tag_key, f"{prefix}cache:{key}")
                    await client.sadd(
                        f"{prefix}cache:rtag:cache:{key}", tag_key
                    )

            await backend.set(key="cache:untagged", value=b"new", ttl=ttl)
            await backend.set(
                key="cache:retagged", value=b"new", ttl=ttl, tags=["other"]
            )
            await backend.delete(key="cache:deleted")
            await backend.delete_tags(tags=["g"])

            assert await backend.get(key="cache:untagged") == b"new"
            assert await backend.get(key="cache:retagged") == b"new"
            assert await backend.get(key="cache:swept") is None
            assert await client.exists(f"{prefix}cache:tag:h") == 0


@pytest.mark.integration
@pytest.mark.parametrize("image", ["redis:8", "valkey/valkey:8.1"])
async def test_redis_tag_records_expire_with_their_entry(image: str) -> None:
    """A tagged entry leaves no tag set or reverse record behind once it expires."""
    with RedisContainer(image=image) as container:
        port = container.get_exposed_port(6379)
        async with RedisProvider(f"redis://localhost:{port}/0") as provider:
            backend = RedisCacheAdapter(provider=provider, prefix="exp:")
            await backend.set(
                key="k",
                value=b"v",
                ttl=timedelta(milliseconds=200),
                tags=["t"],
            )
            stored = await provider.client.keys("exp:*")

            await sleep(0.5)

            assert len(stored) > 1
            assert await provider.client.keys("exp:*") == []


@pytest.mark.integration
@pytest.mark.parametrize("prefix", ["", "s:"])
async def test_redis_key_spelling_a_0_45_1_tag_set_is_a_plain_key(
    prefix: str,
) -> None:
    """A key named like an old tag set is read and written beside it."""
    with RedisContainer() as container:
        port = container.get_exposed_port(6379)
        async with RedisProvider(f"redis://localhost:{port}/0") as provider:
            client = provider.client
            await client.set(f"{prefix}cache:u1", b"old")
            await client.sadd(f"{prefix}cache:tag:g", f"{prefix}cache:u1")
            await client.sadd(
                f"{prefix}cache:rtag:cache:u1", f"{prefix}cache:tag:g"
            )
            backend = RedisCacheAdapter(provider=provider, prefix=prefix)
            cache = TTLCache(ttl=60, backend=backend)

            before = await cache.get("tag:g")
            await cache.set("tag:g", b"value")
            await backend.delete_tags(tags=["g"])

            assert before is None
            assert await cache.get("tag:g") == b"value"
            assert await backend.get(key="cache:u1") is None


# --- End-to-end: TTLCache + @cached ---


@pytest.mark.integration
async def test_postgres_prefix_isolation() -> None:
    """Test that clearing one prefix does not affect another."""
    with PostgresContainer() as pg_container:
        port = pg_container.get_exposed_port(5432)
        url = f"postgresql://test:test@localhost:{port}/test"
        async with (
            PostgresProvider(url) as provider,
            PostgresCacheAdapter(provider=provider, prefix="alpha:") as alpha,
            PostgresCacheAdapter(provider=provider, prefix="beta:") as beta,
        ):
            await alpha.set(key="k", value=b"alpha", ttl=timedelta(seconds=60))
            await beta.set(key="k", value=b"beta", ttl=timedelta(seconds=60))

            await alpha.clear()

            assert await alpha.get(key="k") is None
            assert await beta.get(key="k") == b"beta"


@pytest.mark.integration
async def test_postgres_delete_tags_spares_the_same_tag_under_another_prefix() -> (
    None
):
    """`delete_tags` on one prefix leaves another prefix's tagged entry."""
    with PostgresContainer() as pg_container:
        port = pg_container.get_exposed_port(5432)
        url = f"postgresql://test:test@localhost:{port}/test"
        async with (
            PostgresProvider(url) as provider,
            PostgresCacheAdapter(provider=provider, prefix="a:") as alpha,
            PostgresCacheAdapter(provider=provider, prefix="b:") as beta,
        ):
            ttl = timedelta(seconds=60)
            await alpha.set(key="k", value=b"a", ttl=ttl, tags=["users"])
            await beta.set(key="k", value=b"b", ttl=ttl, tags=["users"])

            await alpha.delete_tags(tags=["users"])

            assert await alpha.get(key="k") is None
            assert await beta.get(key="k") == b"b"


@pytest.mark.integration
async def test_cached_end_to_end_with_postgres() -> None:
    """Test @cached with TTLCache backed by Postgres."""
    with PostgresContainer() as pg_container:
        port = pg_container.get_exposed_port(5432)
        url = f"postgresql://test:test@localhost:{port}/test"
        async with (
            PostgresProvider(url) as provider,
            PostgresCacheAdapter(
                provider=provider, prefix="e2e:"
            ) as pg_backend,
        ):
            cache = TTLCache(
                ttl=timedelta(seconds=60),
                backend=pg_backend,
                serializer=JsonSerializer(),
            )
            call_count = 0

            @cached(cache, lock="process")
            async def fetch_user(user_id: int) -> dict:
                nonlocal call_count
                call_count += 1
                return {"id": user_id}

            first = await fetch_user(1)
            second = await fetch_user(1)

            assert first == {"id": 1}
            assert second == {"id": 1}
            assert call_count == 1


@pytest.mark.integration
async def test_cached_end_to_end_with_redis() -> None:
    """Test @cached with TTLCache backed by Redis."""
    with RedisContainer() as container:
        port = container.get_exposed_port(6379)
        url = f"redis://localhost:{port}/0"
        async with RedisCacheAdapter(
            provider=RedisProvider(url), prefix="e2e:"
        ) as redis_backend:
            cache = TTLCache(
                ttl=timedelta(seconds=60),
                backend=redis_backend,
                serializer=JsonSerializer(),
            )
            call_count = 0

            @cached(cache)
            async def fetch_user(user_id: int) -> dict:
                nonlocal call_count
                call_count += 1
                return {"id": user_id}

            first = await fetch_user(1)
            second = await fetch_user(1)

            assert first == {"id": 1}
            assert second == {"id": 1}
            assert call_count == 1


async def test_cached_end_to_end_with_memory() -> None:
    """Test @cached with TTLCache backed by MemoryCacheAdapter."""
    async with MemoryCacheAdapter() as memory_backend:
        cache = TTLCache(
            ttl=timedelta(seconds=60),
            backend=memory_backend,
            serializer=JsonSerializer(),
        )
        call_count = 0

        @cached(cache)
        async def fetch_user(user_id: int) -> dict:
            nonlocal call_count
            call_count += 1
            return {"id": user_id}

        first = await fetch_user(1)
        second = await fetch_user(1)

        assert first == {"id": 1}
        assert second == {"id": 1}
        assert call_count == 1


@pytest.mark.parametrize(
    "adapter",
    [
        MemoryCacheAdapter,
        RedisCacheAdapter,
        PostgresCacheAdapter,
        SQLiteCacheAdapter,
    ],
)
def test_adapter_subclasses_cache_backend(adapter: type) -> None:
    """Every cache adapter explicitly declares the CacheBackend protocol.

    Checks the MRO, not `issubclass`: a runtime-checkable Protocol matches
    structurally, so `issubclass` would pass without explicit inheritance.
    """
    assert CacheBackend in adapter.__mro__
