"""Caches and stores that share one backend, and the 0.47.0 key change.

Until 0.47.0 every `TTLCache` on one backend shares one keyspace: two caches
with different names read each other's keys, and `clear()` removes every
entry on the backend, the records of an `Idempotency` included. The probes
pin that behavior, and the other tests pin the warnings that announce it.
"""

from __future__ import annotations

import warnings
from typing import ClassVar

import pytest

from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.ttl import TTLCache
from grelmicro.errors import Grelmicro047Warning
from grelmicro.idempotency import Idempotency
from grelmicro.types import BackendScope
from tests._warnings import first_warning

pytestmark = [pytest.mark.timeout(10)]


class _ClusterAdapter(MemoryCacheAdapter):
    """A memory backend that says it is shared beyond the process."""

    scope: ClassVar[BackendScope] = "cluster"


class _UnhashableAdapter(MemoryCacheAdapter):
    """A memory backend a weak mapping cannot key, so it is never recorded."""

    __hash__ = None  # type: ignore[assignment]


async def test_probe_clear_removes_the_records_of_an_idempotency() -> None:
    """A cache's `clear()` removes the records of another component today."""
    backend = MemoryCacheAdapter()
    records: TTLCache[int] = TTLCache(name="payments", backend=backend)
    idem = Idempotency("charge", ttl=3600, cache=records)
    users: TTLCache[int] = TTLCache(name="users", backend=backend)
    calls: list[int] = []

    async def charge() -> int:
        calls.append(1)
        return 1

    async with idem("order-1", max_wait=1.0) as op:
        if not op.replayed:
            op.store(await charge())
    with pytest.warns(Grelmicro047Warning, match="records of `Idempotency"):
        await users.clear()
    async with idem("order-1", max_wait=1.0) as op:
        if not op.replayed:
            op.store(await charge())

    # The record is gone, so the second request charged again.
    assert calls == [1, 1]


async def test_probe_two_named_caches_collide_on_one_key() -> None:
    """Two caches with different names read and overwrite one key today."""
    backend = MemoryCacheAdapter()
    users: TTLCache[str] = TTLCache(name="users", backend=backend)
    orders: TTLCache[str] = TTLCache(name="orders", backend=backend)

    await users.set("42", "alice")
    await orders.set("42", "order 42")

    assert await users.get("42") == "order 42"


async def test_two_named_caches_on_one_backend_do_not_warn() -> None:
    """Two names on one backend warn nothing, only a `clear()` beside them does.

    The guide recommends a name per cache, and from 0.47.0 their keys simply
    stop sharing entries, so there is nothing to silence until a `clear()`
    removes the entries of the other.
    """
    backend = MemoryCacheAdapter()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await TTLCache(name="users", backend=backend).set("k", "a")
        await TTLCache(name="orders", backend=backend).get("k")


async def test_caches_with_one_name_do_not_warn() -> None:
    """Caches that share a name keep sharing their keys, and stay silent."""
    backend = MemoryCacheAdapter()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await TTLCache(name="users", backend=backend).get("k")
        await TTLCache(name="users", backend=backend).get("k")
        await TTLCache(backend=MemoryCacheAdapter()).get("k")


async def test_clear_on_a_backend_of_its_own_does_not_warn() -> None:
    """A cache alone on a process-local backend removes only its own entries."""
    cache: TTLCache[int] = TTLCache(name="users", backend=MemoryCacheAdapter())
    await cache.set("a", 1)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await cache.clear()

    assert await cache.get("a") is None


async def test_clear_beside_another_cache_warns_once() -> None:
    """`clear()` warns the first time only, and still clears everything."""
    backend = MemoryCacheAdapter()
    users: TTLCache[int] = TTLCache(name="users", backend=backend)
    orders: TTLCache[int] = TTLCache(name="orders", backend=backend)
    await users.get("u")
    await orders.set("o", 1)

    with pytest.warns(
        Grelmicro047Warning, match="entries of `TTLCache 'orders'`"
    ) as caught:
        await users.clear()
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await users.clear()

    assert "`delete_many` or `delete_tags`" in str(
        first_warning(caught, Grelmicro047Warning).message
    )
    assert first_warning(caught, Grelmicro047Warning).filename == __file__
    assert await orders.get("o") is None


async def test_clear_on_a_shared_backend_warns() -> None:
    """A backend shared beyond the process may hold other processes' entries."""
    cache: TTLCache[int] = TTLCache(name="users", backend=_ClusterAdapter())

    with pytest.warns(Grelmicro047Warning, match="other processes"):
        await cache.clear()


async def test_idempotency_never_warns() -> None:
    """An `Idempotency` beside named caches keeps its keys, and stays silent."""
    backend = MemoryCacheAdapter()
    await TTLCache(name="users", backend=backend).get("k")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        records: TTLCache[int] = TTLCache(name="charge", backend=backend)
        idem = Idempotency("charge", ttl=3600, cache=records)
        async with idem("order-1", max_wait=1.0) as op:
            op.store(1)
        async with idem("order-1", max_wait=1.0) as op:
            assert op.replayed


async def test_a_cache_taken_by_an_idempotency_after_use_stops_counting() -> (
    None
):
    """A cache used before an `Idempotency` took it no longer counts as a cache."""
    backend = MemoryCacheAdapter()
    records: TTLCache[int] = TTLCache(name="charge", backend=backend)
    await records.get("k")
    Idempotency("charge", ttl=3600, cache=records)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await TTLCache(name="users", backend=backend).get("k")


async def test_clear_beside_the_idempotency_store_of_the_app_warns() -> None:
    """An `Idempotency` with no cache stores on the app's cache backend."""
    from grelmicro import Grelmicro  # noqa: PLC0415
    from grelmicro.cache import Cache  # noqa: PLC0415

    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idem = Idempotency("charge", ttl=3600)
    users: TTLCache[int] = TTLCache(name="users")
    async with micro:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            async with idem("order-1", max_wait=1.0) as op:
                op.store(1)
            await users.set("u", 1)
        with pytest.warns(Grelmicro047Warning, match="`Idempotency 'charge'`"):
            await users.clear()


async def test_a_backend_that_cannot_be_recorded_is_left_unchecked() -> None:
    """A backend no weak mapping can key warns nothing, for caches and stores."""
    backend = _UnhashableAdapter()
    users: TTLCache[str] = TTLCache(name="users", backend=backend)
    orders: TTLCache[str] = TTLCache(name="orders", backend=backend)
    records: TTLCache[int] = TTLCache(name="payments", backend=backend)
    Idempotency("charge", ttl=3600, cache=records)

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        await users.set("42", "ada")
        await orders.set("42", "order")
        await records.set("1", 1)

    assert await orders.get("42") == "order"


async def test_the_clear_of_a_store_cache_never_warns() -> None:
    """A cache an `Idempotency` or `CachedResponses` owns clears its own store."""
    backend = MemoryCacheAdapter()
    store = TTLCache(name="records", ttl=60, backend=backend)
    TTLCache(name="users", ttl=60, backend=backend)
    store._as_store("`Idempotency 'default'`")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await store.clear()
