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

_KEY_SEGMENT = "\x1fkey:"
"""The segment of a key that cannot be stored as is."""

_OLD_TAG_SEGMENT = "cache:tag:"
"""The segment that held the tag sets in 0.45.1 and earlier."""

_OLD_RTAG_SEGMENT = "cache:rtag:"
"""The segment that held the reverse-tag records in 0.45.1 and earlier."""

_TAG_SEGMENT = "\x1ftag:"
"""The segment after the key prefix that holds the tag sets."""

_RTAG_SEGMENT = "\x1frtag:"
"""The segment after the key prefix that holds the reverse-tag records."""

_GLOB_SPECIAL = re.compile(r"([\\*?\[\]])")
"""The characters that SCAN MATCH reads as a pattern."""


def _key_prefix(provider: RedisProvider, prefix: str) -> tuple[str, bool]:
    """Return the key prefix of a cache, and whether one was configured.

    With no provider prefix and no store prefix, the keys go under
    `cache:`, so `clear` reaches the cache keys only.
    """
    composed = store_prefix(provider, prefix, kind="cache")
    return composed or _DEFAULT_KEY_PREFIX, bool(composed)


# Take a value key out of the tags 0.45.1 and earlier gave it.
#
# KEYS[1]      value key
# KEYS[3]      reverse-tag set of 0.45.1 and earlier, when the key had one
_FORGET_OLD_TAGS = """
if KEYS[3] and redis.call('TYPE', KEYS[3]).ok == 'set' then
    local tags = redis.call('SMEMBERS', KEYS[3])
    for i = 1, #tags do
        if redis.call('TYPE', tags[i]).ok == 'set' then
            redis.call('SREM', tags[i], KEYS[1])
        end
    end
    redis.call('UNLINK', KEYS[3])
end
"""

# Atomic value write with tag association.
#
# KEYS[1]      value key
# KEYS[2]      reverse-tag set for the value key
# ARGV[1]      serialized value
# ARGV[2]      TTL in milliseconds
# ARGV[3..]    tag set keys to add the value key to
# KEYS[3]      reverse-tag set of 0.45.1 and earlier, when the key had one
#
# Each tag set lives at least as long as its longest-lived member.
_SET_WITH_TAGS_SCRIPT = f"""
{_FORGET_OLD_TAGS}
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
# KEYS[3]      reverse-tag set of 0.45.1 and earlier, when the key had one
_DELETE_WITH_TAGS_SCRIPT = f"""
{_FORGET_OLD_TAGS}
local tags = redis.call('SMEMBERS', KEYS[2])
for i = 1, #tags do
    redis.call('SREM', tags[i], KEYS[1])
end
redis.call('UNLINK', KEYS[1], KEYS[2])
return 1
"""

_DELETE_MANY_BATCH = 600
"""The most value keys one delete script takes.

A script holds Redis while it runs, so a big batch goes in chunks. 600 is a
multiple of every count of records `TTLCache` deletes for one key in one call,
1 to 6, and it lists them key by key, so no key's records straddle two chunks.
"""

# Delete many value keys and clean their reverse-tag membership, in one
# round trip per chunk of `_DELETE_MANY_BATCH`. Every key of one adapter
# shares its prefix, and on a Redis Cluster that prefix carries one hash
# tag, so all of them sit in one slot.
#
# KEYS         for each value key, in order: the value key, its reverse-tag
#              set, and the reverse-tag set of 0.45.1 and earlier when the
#              key had one
# ARGV[i]      how many of KEYS belong to the i-th value key, 2 or 3
_DELETE_MANY_WITH_TAGS_SCRIPT = """
local at = 1
for n = 1, #ARGV do
    local value, rtag = KEYS[at], KEYS[at + 1]
    if ARGV[n] == '3' and redis.call('TYPE', KEYS[at + 2]).ok == 'set' then
        local old = redis.call('SMEMBERS', KEYS[at + 2])
        for i = 1, #old do
            if redis.call('TYPE', old[i]).ok == 'set' then
                redis.call('SREM', old[i], value)
            end
        end
        redis.call('UNLINK', KEYS[at + 2])
    end
    local tags = redis.call('SMEMBERS', rtag)
    for i = 1, #tags do
        redis.call('SREM', tags[i], value)
    end
    redis.call('UNLINK', value, rtag)
    at = at + tonumber(ARGV[n])
end
return 1
"""

# Delete every member of one tag set, in bounded batches, then drop the
# set. SSCAN keeps memory bounded for large tags, and the whole script
# runs atomically so no member is missed by an interleaving write. A
# member is deleted only while its reverse-tag record still lists the
# tag, so a key rewritten without the tag after it expired stays.
#
# The entries tagged by 0.45.1 and earlier are deleted the same way. Their
# tag set and reverse-tag records sit at plain keys that a value of that
# version can also use, so each is read only when it holds a set.
#
# KEYS[1]      tag set key
# KEYS[2]      tag set key of 0.45.1 and earlier
# ARGV[1]      SSCAN COUNT batch size
# ARGV[2]      key prefix of the value keys
# ARGV[3]      reverse-tag segment after the key prefix
# ARGV[4]      reverse-tag key prefix of 0.45.1 and earlier
# ARGV[5]      key prefix of the value keys in 0.45.1 and earlier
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
if redis.call('TYPE', KEYS[2]).ok == 'set' then
    local old_skip = #ARGV[5] + 1
    cursor = '0'
    repeat
        local res = redis.call('SSCAN', KEYS[2], cursor, 'COUNT', ARGV[1])
        cursor = res[1]
        local members = res[2]
        for i = 1, #members do
            local member = members[i]
            local rtag = ARGV[4] .. string.sub(member, old_skip)
            if redis.call('TYPE', rtag).ok == 'set'
                and redis.call('SISMEMBER', rtag, KEYS[2]) == 1 then
                local tags = redis.call('SMEMBERS', rtag)
                for j = 1, #tags do
                    if tags[j] ~= KEYS[2]
                        and redis.call('TYPE', tags[j]).ok == 'set' then
                        redis.call('SREM', tags[j], member)
                    end
                end
                redis.call('UNLINK', member, rtag)
            end
        end
    until cursor == '0'
    redis.call('DEL', KEYS[2])
end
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
                every key stays under `cache:`.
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
        self._key_prefix, self._prefixed = _key_prefix(self._provider, prefix)
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> RedisProvider:
        """The bound `RedisProvider`."""
        return self._provider

    def _rebind_provider(self, provider: RedisProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False
        self._key_prefix, self._prefixed = _key_prefix(provider, self._prefix)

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
        """Return the Redis key for a fully qualified cache key.

        With no prefix at all, a key already under `cache:` is stored as
        is. A key that is not, or that would meet a tag record, goes in a
        segment of its own, so two keys never share one Redis key.
        """
        plain = f"{self._old_key_prefix}{key}"
        if (
            not plain.startswith(self._key_prefix)
            or plain.startswith("\x1f", len(self._key_prefix))
            or key.startswith((_OLD_TAG_SEGMENT, _OLD_RTAG_SEGMENT))
        ):
            return f"{self._key_prefix}{_KEY_SEGMENT}{key}"
        return plain

    @property
    def _old_key_prefix(self) -> str:
        """The key prefix of 0.45.1 and earlier."""
        return self._key_prefix if self._prefixed else ""

    def _record_keys(self, key: str) -> list[str]:
        """Return the value key, its reverse-tag key, and the old one if any."""
        full, old_prefix = self._full(key), self._old_key_prefix
        keys = [full, self._rtag_key(key)]
        if full == f"{old_prefix}{key}":
            keys.append(f"{old_prefix}{_OLD_RTAG_SEGMENT}{key}")
        return keys

    def _tag_key(self, tag: str) -> str:
        """Return the Redis set key holding the members of a tag."""
        return f"{self._key_prefix}{_TAG_SEGMENT}{tag}"

    def _rtag_key(self, key: str) -> str:
        """Return the Redis set key holding the tags of a value key."""
        member = self._full(key)[len(self._key_prefix) :]
        return f"{self._key_prefix}{_RTAG_SEGMENT}{member}"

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
        px = round_up(ttl, MILLISECOND)
        records = self._record_keys(key)
        # Always reconcile tags, even when empty, so re-setting a previously
        # tagged key drops its stale tag membership. The script handles the
        # no-tag case (it clears the old reverse-tag set and adds nothing).
        await self._run_script(
            _SET_WITH_TAGS_SCRIPT,
            len(records),
            *records,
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
            records = self._record_keys(key)
            await self._run_script(
                _SET_WITH_TAGS_SCRIPT,
                len(records),
                *records,
                value,
                str(px),
                *tag_keys,
            )

    async def delete(self, *, key: str) -> None:
        """Delete a key and clean its tag membership (no-op if absent)."""
        records = self._record_keys(key)
        await self._run_script(_DELETE_WITH_TAGS_SCRIPT, len(records), *records)

    async def delete_many(self, *, keys: Sequence[str]) -> None:
        """Delete many keys and clean their tag membership.

        One round trip per `_DELETE_MANY_BATCH` keys, in order. Each chunk
        is atomic, and the batch is not: a chunk that fails leaves the
        chunks after it in place.
        """
        keys = list(keys)
        for start in range(0, len(keys), _DELETE_MANY_BATCH):
            groups = [
                self._record_keys(key)
                for key in keys[start : start + _DELETE_MANY_BATCH]
            ]
            await self._run_script(
                _DELETE_MANY_WITH_TAGS_SCRIPT,
                sum(len(group) for group in groups),
                *(record for group in groups for record in group),
                *(str(len(group)) for group in groups),
            )

    async def delete_tags(self, *, tags: Sequence[str]) -> None:
        """Delete every key associated with any of the given tags."""
        old_prefix = self._old_key_prefix
        for tag in tags:
            await self._run_script(
                _DELETE_TAG_SCRIPT,
                2,
                self._tag_key(tag),
                f"{old_prefix}{_OLD_TAG_SEGMENT}{tag}",
                str(_TAG_SCAN_BATCH_SIZE),
                self._key_prefix,
                _RTAG_SEGMENT,
                f"{old_prefix}{_OLD_RTAG_SEGMENT}",
                old_prefix,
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
