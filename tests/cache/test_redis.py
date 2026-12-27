"""Tests for RedisCacheAdapter."""

from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import ANY, AsyncMock, MagicMock

import pytest

from grelmicro.cache.redis import _DELETE_MANY_BATCH, RedisCacheAdapter
from grelmicro.cache.ttl import (
    _STALE_SUFFIX,
    _XFETCH_SUFFIX,
    TTLCache,
    _key_in_0_47,
    _stored_key,
)
from grelmicro.providers.redis import RedisProvider

pytestmark = [pytest.mark.timeout(5)]

URL = "redis://:test_password@test_host:1234/0"


def _build(prefix: str = "") -> tuple[RedisCacheAdapter, MagicMock]:
    """Return an adapter wired to a mocked Redis client via a provider."""
    provider = RedisProvider(URL)
    mock_client = MagicMock()
    provider._client = mock_client
    backend = RedisCacheAdapter(provider=provider, prefix=prefix)
    return backend, mock_client


class TestRedisCacheAdapterConstructor:
    """Tests for `RedisCacheAdapter` constructor behavior."""

    def test_explicit_provider_is_borrowed(self) -> None:
        """An explicit `provider=` is borrowed, not owned."""
        provider = RedisProvider(URL)

        backend = RedisCacheAdapter(provider=provider)

        assert backend.provider is provider
        assert backend._owns_provider is False

    def test_no_provider_builds_implicit_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without `provider=`, the adapter builds its own from env vars."""
        monkeypatch.setenv("REDIS_URL", URL)

        backend = RedisCacheAdapter()

        assert backend.provider.url == URL
        assert backend._owns_provider is True

    def test_env_prefix_reaches_implicit_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`env_prefix=` reaches the implicit provider."""
        monkeypatch.setenv("CACHE_REDIS_URL", URL)

        backend = RedisCacheAdapter(env_prefix="CACHE_REDIS_")

        assert backend.provider.url == URL
        assert backend.provider.env_prefix == "CACHE_REDIS_"

    def test_prefix_stored(self) -> None:
        """`prefix=` is stored on the adapter."""
        backend, _ = _build(prefix="myns:")

        assert backend._key_prefix == "myns:"


class TestRedisCacheAdapterAsyncMethods:
    """Tests for `RedisCacheAdapter` async methods using a mocked Redis client."""

    async def test_get_hit(self) -> None:
        """`get` returns the stored bytes when the key exists."""
        backend, client = _build()
        client.get = AsyncMock(return_value=b"value")

        result = await backend.get(key="mykey")

        assert result == b"value"
        client.get.assert_awaited_once_with("cache:\x1fkey:mykey")

    async def test_get_miss_returns_none(self) -> None:
        """`get` returns None for a missing key."""
        backend, client = _build()
        client.get = AsyncMock(return_value=None)

        result = await backend.get(key="missing")

        assert result is None

    async def test_get_with_prefix(self) -> None:
        """`get` prepends the configured prefix."""
        backend, client = _build(prefix="ns:")
        client.get = AsyncMock(return_value=b"v")

        await backend.get(key="k")

        client.get.assert_awaited_once_with("ns:k")

    async def test_set_passes_key_value_ttl(self) -> None:
        """`set` runs the reconcile script with the prefixed key, value, TTL."""
        backend, client = _build(prefix="p:")
        client.eval = AsyncMock()

        await backend.set(key="key", value=b"value", ttl=timedelta(seconds=30))

        # script, numkeys, value key, reverse-tag set, value, px.
        client.eval.assert_awaited_once_with(
            ANY,
            3,
            "p:key",
            "p:\x1frtag:key",
            "p:cache:rtag:key",
            b"value",
            "30000",
        )

    async def test_set_without_prefix(self) -> None:
        """`set` puts the key under `cache:` when no prefix is configured."""
        backend, client = _build()
        client.eval = AsyncMock()

        await backend.set(key="bare", value=b"data", ttl=timedelta(seconds=60))

        client.eval.assert_awaited_once_with(
            ANY,
            2,
            "cache:\x1fkey:bare",
            "cache:\x1frtag:\x1fkey:bare",
            b"data",
            "60000",
        )

    async def test_stored_key_is_unchanged_without_prefix(self) -> None:
        """A key already under `cache:` is read where 0.45.1 stored it."""
        backend, client = _build()
        client.get = AsyncMock(return_value=b"stored by 0.45.1")

        result = await backend.get(key="cache:idempotency:pay:k1")

        assert result == b"stored by 0.45.1"
        client.get.assert_awaited_once_with("cache:idempotency:pay:k1")

    def test_keys_never_collide_without_prefix(self) -> None:
        """Different keys keep different Redis keys, all under `cache:`."""
        backend, _ = _build()
        keys = [
            "x",
            "cache:x",
            "cache:cache:x",
            "\x1fkey:x",
            "cache:\x1fkey:x",
            "cache:\x1fkey:cache:\x1fkey:x",
            "cache:\x1ftag:x",
            "cache:\x1frtag:x",
        ]

        stored = [backend._full(key) for key in keys]
        reserved = [backend._tag_key("x"), backend._rtag_key("x")]

        assert len({*stored, *reserved}) == len(stored) + len(reserved)
        assert len({backend._rtag_key(key) for key in keys}) == len(keys)
        assert all(key.startswith("cache:") for key in stored)

    @pytest.mark.parametrize("prefix", ["", "p:"])
    @pytest.mark.parametrize("kind", ["tag", "rtag"])
    def test_key_never_meets_a_tag_record_of_0_45_1(
        self, prefix: str, kind: str
    ) -> None:
        """A key that spells an old tag record is stored apart from it."""
        backend, _ = _build(prefix=prefix)

        assert backend._full(f"cache:{kind}:x") != f"{prefix}cache:{kind}:x"

    def test_keys_never_collide_with_prefix(self) -> None:
        """Different keys keep different Redis keys under a prefix."""
        backend, _ = _build(prefix="p:")
        keys = [
            "x",
            "cache:x",
            "cache:tag:x",
            "cache:rtag:x",
            "\x1fkey:x",
            "\x1fkey:cache:tag:x",
            "\x1ftag:x",
            "\x1frtag:x",
        ]

        stored = [backend._full(key) for key in keys]
        reserved = [backend._tag_key("x"), backend._rtag_key("x")]

        assert len({*stored, *reserved}) == len(stored) + len(reserved)

    async def test_set_float_ttl(self) -> None:
        """`set` passes fractional TTL values through to Redis."""
        backend, client = _build()
        client.eval = AsyncMock()

        await backend.set(key="k", value=b"v", ttl=timedelta(milliseconds=500))

        client.eval.assert_awaited_once_with(
            ANY, 2, "cache:\x1fkey:k", "cache:\x1frtag:\x1fkey:k", b"v", "500"
        )

    async def test_delete(self) -> None:
        """`delete` runs the delete-with-tags script on the prefixed key."""
        backend, client = _build(prefix="p:")
        client.eval = AsyncMock()

        await backend.delete(key="key")

        # script, numkeys, value key, reverse-tag set.
        client.eval.assert_awaited_once_with(
            ANY, 3, "p:key", "p:\x1frtag:key", "p:cache:rtag:key"
        )

    async def test_delete_many_runs_one_script_for_every_key(self) -> None:
        """`delete_many` deletes every key in one round trip.

        Every key of one adapter shares its prefix, and on a Redis Cluster
        that prefix carries one hash tag, so one script reaches them all.
        """
        backend, client = _build(prefix="p:")
        client.eval = AsyncMock()

        await backend.delete_many(keys=["a", "\x1fb"])

        client.eval.assert_awaited_once_with(
            ANY,
            5,
            "p:a",
            "p:\x1frtag:a",
            "p:cache:rtag:a",
            "p:\x1fkey:\x1fb",
            "p:\x1frtag:\x1fkey:\x1fb",
            "3",
            "2",
        )

    async def test_delete_many_sends_a_big_batch_in_bounded_scripts(
        self,
    ) -> None:
        """A batch over the limit takes one script per chunk of value keys.

        One script holds Redis while it runs, so none takes more than
        `_DELETE_MANY_BATCH` value keys.
        """
        backend, client = _build(prefix="p:")
        client.eval = AsyncMock()
        keys = [f"k{i}" for i in range(_DELETE_MANY_BATCH + 1)]

        await backend.delete_many(keys=keys)

        sent = [call.args for call in client.eval.await_args_list]
        assert [args[1] for args in sent] == [_DELETE_MANY_BATCH * 3, 3]
        assert [len(args) - 2 - args[1] for args in sent] == [
            _DELETE_MANY_BATCH,
            1,
        ]

    async def test_a_cache_key_never_straddles_two_scripts(self) -> None:
        """Each record a named cache deletes for one key goes in one script.

        So a failed chunk never leaves one version's copy deleted and the
        other's in place.
        """
        backend, client = _build(prefix="p:")
        client.eval = AsyncMock()
        cache = TTLCache(name="users", ttl=60, backend=backend)
        keys = [f"k{i}" for i in range(_DELETE_MANY_BATCH // 5 + 80)]

        await cache.delete_many(keys)

        sent = [
            {str(key) for key in call.args[2 : 2 + call.args[1]]}
            for call in client.eval.await_args_list
        ]
        assert len(sent) == -(-len(keys) * 5 // _DELETE_MANY_BATCH)
        for key in keys:
            old, new = _stored_key(key), _key_in_0_47("users", key)
            records = {
                backend._full(record)
                for record in (
                    old,
                    f"{old}{_STALE_SUFFIX}",
                    new,
                    f"{new}{_STALE_SUFFIX}",
                    f"{new}{_XFETCH_SUFFIX}",
                )
            }
            assert [bool(records & chunk) for chunk in sent].count(True) == 1

    async def test_delete_many_with_no_key_sends_nothing(self) -> None:
        """An empty `delete_many` makes no round trip."""
        backend, client = _build()
        client.eval = AsyncMock()

        await backend.delete_many(keys=[])

        client.eval.assert_not_awaited()

    async def test_delete_missing_key_is_no_op(self) -> None:
        """`delete` on a missing key does not raise."""
        backend, client = _build()
        client.eval = AsyncMock(return_value=1)

        await backend.delete(key="nonexistent")

        client.eval.assert_awaited_once_with(
            ANY,
            2,
            "cache:\x1fkey:nonexistent",
            "cache:\x1frtag:\x1fkey:nonexistent",
        )

    async def test_clear(self) -> None:
        """`clear` deletes every key matching the configured prefix."""
        backend, client = _build(prefix="p:")
        client.delete = AsyncMock()

        async def mock_scan_iter(*, match: str) -> AsyncIterator[bytes]:  # noqa: ARG001
            for key in [b"p:a", b"p:b"]:
                yield key

        client.scan_iter = mock_scan_iter

        await backend.clear()

        client.delete.assert_awaited_once_with(b"p:a", b"p:b")

    async def test_clear_scans_the_cache_keys_when_no_prefix_is_set(
        self,
    ) -> None:
        """`clear` with no prefix at all scans `cache:*`, never every key."""
        backend, client = _build()
        client.delete = AsyncMock()
        patterns: list[str] = []

        async def mock_scan_iter(*, match: str) -> AsyncIterator[bytes]:
            patterns.append(match)
            return
            yield

        client.scan_iter = mock_scan_iter

        await backend.clear()

        assert patterns == ["cache:*"]

    async def test_clear_matches_glob_characters_in_the_prefix_literally(
        self,
    ) -> None:
        """`clear` escapes `*`, `?`, `[`, `]` and backslash in the prefix."""
        backend, client = _build(prefix="t[ab]*?\\:")
        client.delete = AsyncMock()
        patterns: list[str] = []

        async def mock_scan_iter(*, match: str) -> AsyncIterator[bytes]:
            patterns.append(match)
            return
            yield

        client.scan_iter = mock_scan_iter

        await backend.clear()

        assert patterns == ["t\\[ab\\]\\*\\?\\\\:*"]

    async def test_clear_large_batch(self) -> None:
        """`clear` deletes in batches when keys exceed batch size."""
        backend, client = _build(prefix="p:")
        client.delete = AsyncMock()

        keys = [f"p:key{i}".encode() for i in range(1500)]

        async def mock_scan_iter(*, match: str) -> AsyncIterator[bytes]:  # noqa: ARG001
            for key in keys:
                yield key

        client.scan_iter = mock_scan_iter

        await backend.clear()

        expected_batches = 2
        assert client.delete.await_count == expected_batches

    async def test_clear_empty_store(self) -> None:
        """`clear` on an empty store issues no delete calls."""
        backend, client = _build(prefix="p:")
        client.delete = AsyncMock()

        async def mock_scan_iter(*, match: str) -> AsyncIterator[bytes]:  # noqa: ARG001
            return
            yield  # make it an async generator

        client.scan_iter = mock_scan_iter

        await backend.clear()

        client.delete.assert_not_awaited()

    async def test_context_manager_closes_provider_client(self) -> None:
        """Owning the implicit provider, `__aexit__` closes the Redis client."""
        backend, client = _build()
        backend._owns_provider = True
        client.aclose = AsyncMock()

        async with backend:
            pass

        client.aclose.assert_awaited_once()

    async def test_context_manager_returns_self(self) -> None:
        """`__aenter__` returns the adapter."""
        backend, client = _build()
        client.aclose = AsyncMock()

        async with backend as entered:
            assert entered is backend
