"""Redis Cache Adapter."""

from __future__ import annotations

import asyncio
import re
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self

from typing_extensions import Doc

from grelmicro._duration import MILLISECOND, round_up
from grelmicro.cache._protocol import CacheBackend
from grelmicro.providers.redis import RedisProvider, store_prefix

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from types import TracebackType

    from grelmicro.types import BackendScope

__all__ = [
    "RedisCacheAdapter",
]


_CLEAR_BATCH_SIZE = 1000
_TAG_SCAN_BATCH_SIZE = 500

_DEFAULT_KEY_PREFIX = "cache:"
"""The key prefix of a cache with no provider prefix and no store prefix."""

_TAG_SEGMENT = "\x1ftag:"
"""The segment after the key prefix that holds the tag sets."""

_RTAG_SEGMENT = "\x1frtag:"
"""The segment after the key prefix that holds the reverse-tag records."""

_GLOB_SPECIAL = re.compile(r"([\\*?\[\]])")
"""The characters that SCAN MATCH reads as a pattern."""


def _key_prefix(provider: RedisProvider, prefix: str) -> str:
    """Return the key prefix of a cache built on `provider`.

    With no provider prefix and no store prefix, the keys go under
    `cache:`, so `clear` reaches the cache keys only.
    """
    return store_prefix(provider, prefix, kind="cache") or _DEFAULT_KEY_PREFIX


# Atomic value write with tag association.
#
# KEYS[1]      value key
# KEYS[2]      reverse-tag set for the value key
# ARGV[1]      serialized value
# ARGV[2]      TTL in milliseconds
# ARGV[3..]    tag set keys to add the value key to
#
# Each tag set lives at least as long as its longest-lived member.
_SET_WITH_TAGS_SCRIPT = """
redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
local old = redis.call('SMEMBERS', KEYS[2])
for i = 1, #old do
    redis.call('SREM', old[i], KEYS[1])
end
redis.call('DEL', KEYS[2])
local px = tonumber(ARGV[2])
for i = 3, #ARGV do
    redis.call('SADD', ARGV[i], KEYS[1])
    redis.call('SADD', KEYS[2], ARGV[i])
    if redis.call('PTTL', ARGV[i]) < px then
        redis.call('PEXPIRE', ARGV[i], px)
    end
end
redis.call('PEXPIRE', KEYS[2], ARGV[2])
return 1
"""

# Delete a value key and clean its reverse-tag membership.
#
# KEYS[1]      value key
# KEYS[2]      reverse-tag set for the value key
_DELETE_WITH_TAGS_SCRIPT = """
local tags = redis.call('SMEMBERS', KEYS[2])
for i = 1, #tags do
    redis.call('SREM', tags[i], KEYS[1])
end
redis.call('UNLINK', KEYS[1], KEYS[2])
return 1
"""

# Delete every member of one tag set, in bounded batches, then drop the
# set. SSCAN keeps memory bounded for large tags, and the whole script
# runs atomically so no member is missed by an interleaving write. A
# member is deleted only while its reverse-tag record still lists the
# tag, so a key rewritten without the tag after it expired stays.
#
# KEYS[1]      tag set key
# ARGV[1]      SSCAN COUNT batch size
# ARGV[2]      key prefix of the value keys
# ARGV[3]      reverse-tag segment after the key prefix
_DELETE_TAG_SCRIPT = """
local skip = #ARGV[2] + 1
local cursor = '0'
repeat
    local res = redis.call('SSCAN', KEYS[1], cursor, 'COUNT', ARGV[1])
    cursor = res[1]
    local members = res[2]
    for i = 1, #members do
        local member = members[i]
        local rtag = ARGV[2] .. ARGV[3] .. string.sub(member, skip)
        if redis.call('SISMEMBER', rtag, KEYS[1]) == 1 then
            local tags = redis.call('SMEMBERS', rtag)
            for j = 1, #tags do
                if tags[j] ~= KEYS[1] then
                    redis.call('SREM', tags[j], member)
                end
            end
            redis.call('UNLINK', member, rtag)
        end
    end
until cursor == '0'
redis.call('DEL', KEYS[1])
return 1
"""


class RedisCacheAdapter(CacheBackend):
    """Redis cache storage backend.

    Wraps a `RedisProvider` and implements the cache protocol:
    `get`, `set` (with per-entry TTL via `SET ... PX`), `delete`,
    batch operations, tag-based invalidation, and a prefix-scoped
    `clear`. Pass an explicit `provider=` to share a pool with other
    components, or rely on the default `env_prefix=` to build one from
    environment variables.

    Each tag holds the fully qualified keys tagged with it. A reverse
    record next to each value lists the value's tags and self-expires
    with the value, so an expired key never leaves a stale tag entry
    behind. Both live under the cache prefix, so `clear` sweeps them too.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    def __init__(
        self,
        *,
        provider: Annotated[
            RedisProvider | None,
            Doc(
                """
                A pre-built `RedisProvider`. When set, the adapter
                borrows the provider's client and does not manage
                its lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `RedisProvider` when `provider` is not set. Defaults
                to `REDIS_`. Use a custom prefix to split pools.
                """,
            ),
        ] = "REDIS_",
        prefix: Annotated[
            str,
            Doc(
                """
                Prefix for every Redis key (cache namespace), after the provider's
                `prefix`. On a Redis Cluster with no hash tag in either, the
                keys go under `{<prefix>cache}:`. With neither prefix set,
                the keys go under `cache:`.
                """
            ),
        ] = "",
    ) -> None:
        """Initialize the Redis cache backend."""
        if provider is None:
            self._provider = RedisProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._prefix = prefix
        self._key_prefix = _key_prefix(self._provider, prefix)
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> RedisProvider:
        """The bound `RedisProvider`."""
        return self._provider

    def _rebind_provider(self, provider: RedisProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False
        self._key_prefix = _key_prefix(provider, self._prefix)

    async def __aenter__(self) -> Self:
        """Open the cache connection."""
        self._loop = asyncio.get_running_loop()
        if self._owns_provider:
            await self._provider.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    def _full(self, key: str) -> str:
        """Return the Redis key for a fully qualified cache key."""
        return f"{self._key_prefix}{key}"

    def _tag_key(self, tag: str) -> str:
        """Return the Redis set key holding the members of a tag."""
        return f"{self._key_prefix}{_TAG_SEGMENT}{tag}"

    def _rtag_key(self, key: str) -> str:
        """Return the Redis set key holding the tags of a value key."""
        return f"{self._key_prefix}{_RTAG_SEGMENT}{key}"

    async def _run_script(
        self, script: str, numkeys: int, *args: str | bytes
    ) -> object:
        """Run a server-side script through the Redis client."""
        return await self._provider.client.eval(script, numkeys, *args)

    async def get(self, *, key: str) -> bytes | None:
        """Get raw bytes by key.

        Returns None if the key is missing or expired.
        """
        return await self._provider.client.get(self._full(key))

    async def set(
        self,
        *,
        key: str,
        value: bytes,
        ttl: timedelta,
        tags: Sequence[str] = (),
    ) -> None:
        """Store raw bytes with a TTL and optional tags.

        The TTL is rounded up to the millisecond.
        """
        full_key = self._full(key)
        px = round_up(ttl, MILLISECOND)
        # Always reconcile tags, even when empty, so re-setting a previously
        # tagged key drops its stale tag membership. The script handles the
        # no-tag case (it clears the old reverse-tag set and adds nothing).
        await self._run_script(
            _SET_WITH_TAGS_SCRIPT,
            2,
            full_key,
            self._rtag_key(key),
            value,
            str(px),
            *(self._tag_key(tag) for tag in tags),
        )

    async def get_many(self, *, keys: Sequence[str]) -> dict[str, bytes]:
        """Get raw bytes for many keys, returning only found entries."""
        keys = list(keys)
        if not keys:
            return {}
        values = await self._provider.client.mget(
            [self._full(key) for key in keys]
        )
        return {
            key: value
            for key, value in zip(keys, values, strict=True)
            if value is not None
        }

    async def set_many(
        self,
        *,
        items: Mapping[str, bytes],
        ttl: timedelta,
        tags: Sequence[str] = (),
    ) -> None:
        """Store many keys with one TTL and optional tags.

        The TTL is rounded up to the millisecond.
        """
        if not items:
            return
        px = round_up(ttl, MILLISECOND)
        tag_keys = [self._tag_key(tag) for tag in tags]
        # Reconcile tags per key, even when empty, so re-setting a previously
        # tagged key without tags drops its stale membership. The script
        # clears the old reverse-tag set and adds only the new tags.
        for key, value in items.items():
            await self._run_script(
                _SET_WITH_TAGS_SCRIPT,
                2,
                self._full(key),
                self._rtag_key(key),
                value,
                str(px),
                *tag_keys,
            )

    async def delete(self, *, key: str) -> None:
        """Delete a key and clean its tag membership (no-op if absent)."""
        await self._run_script(
            _DELETE_WITH_TAGS_SCRIPT,
            2,
            self._full(key),
            self._rtag_key(key),
        )

    async def delete_many(self, *, keys: Sequence[str]) -> None:
        """Delete many keys and clean their tag membership."""
        for key in keys:
            await self.delete(key=key)

    async def delete_tags(self, *, tags: Sequence[str]) -> None:
        """Delete every key associated with any of the given tags."""
        for tag in tags:
            await self._run_script(
                _DELETE_TAG_SCRIPT,
                1,
                self._tag_key(tag),
                str(_TAG_SCAN_BATCH_SIZE),
                self._key_prefix,
                _RTAG_SEGMENT,
            )

    async def clear(self) -> None:
        """Remove all entries matching the configured prefix.

        Uses SCAN to iterate keys without blocking Redis, then
        deletes in batches. Tag and reverse-tag sets live under the
        same prefix, so this sweeps them too.
        """
        pattern = _GLOB_SPECIAL.sub(r"\\\1", self._key_prefix)
        batch: list[Any] = []
        async for redis_key in self._provider.client.scan_iter(
            match=f"{pattern}*"
        ):
            batch.append(redis_key)
            if len(batch) >= _CLEAR_BATCH_SIZE:
                await self._provider.client.delete(*batch)
                batch = []
        if batch:
            await self._provider.client.delete(*batch)
