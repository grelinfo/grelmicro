"""The key a named `TTLCache` takes in 0.47.0, and how 0.46 keeps it fresh.

From 0.47.0 a named cache keeps its keys under its name. During a rolling
deploy, replicas on 0.46 and on 0.47.0 then read different keys for one
entry. Only a 0.46 replica can reach both, so each of its writes also
deletes the copy a 0.47.0 replica reads. A 0.47.0 replica is simulated by
writing its key on the backend directly.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.ttl import (
    _STALE_SUFFIX,
    _XFETCH_SUFFIX,
    TTLCache,
    _key_in_0_47,
    _stored_key,
)

_MINUTE = timedelta(minutes=1)


@pytest.mark.parametrize(
    ("name", "key", "stored"),
    [
        ("users", "42", "cache.users:42"),
        ("a:b%", "k", "cache.a%3Ab%25:k"),
        ("users", "x:y", "cache.users:x:y"),
        ("users", "x\x1fst", "cache.users:x\x1fst\x1f\x1e"),
        ("users", "fp\x1fx", "cache.users:\x1f\x1efp\x1fx"),
        ("default", "42", "cache:42"),
    ],
)
def test_the_0_47_key_format_is_fixed(name: str, key: str, stored: str) -> None:
    """The name, escaped, then the key escaped as 0.46 stores it.

    The cache named `default` keeps its key.
    """
    assert _key_in_0_47(name, key) == stored


@given(name=st.text(), key=st.text(), other=st.text())
def test_a_0_47_key_never_names_a_0_46_entry(
    name: str, key: str, other: str
) -> None:
    """A 0.46 write that deletes a 0.47 key never deletes a 0.46 entry."""
    if name == "default":
        return
    assert _key_in_0_47(name, key) != _stored_key(other)
    assert not _key_in_0_47(name, key).startswith("cache:")


@given(
    first=st.tuples(st.text(), st.text()),
    second=st.tuples(st.text(), st.text()),
)
def test_two_names_never_share_a_0_47_key(
    first: tuple[str, str], second: tuple[str, str]
) -> None:
    """Escaping the name keeps `a:b` + `c` apart from `a` + `b:c`."""
    if first != second and "default" not in (first[0], second[0]):
        assert _key_in_0_47(*first) != _key_in_0_47(*second)


async def _seed(backend: MemoryCacheAdapter, name: str, key: str) -> list[str]:
    """Write what a 0.47.0 replica stores for `key`, and return its keys."""
    stored = _key_in_0_47(name, key)
    keys = [stored, f"{stored}{_STALE_SUFFIX}", f"{stored}{_XFETCH_SUFFIX}"]
    for record in keys:
        await backend.set(key=record, value=b"0.47", ttl=_MINUTE)
    return keys


async def test_a_store_keeps_the_0_47_key_of_its_name_alone() -> None:
    """An `Idempotency` or `CachedResponses` cache keeps its keys in 0.47.0."""
    backend = MemoryCacheAdapter()
    cache = TTLCache(name="users", ttl=60, backend=backend)
    cache._as_store("`Idempotency 'default'`")
    seeded = await _seed(backend, "users", "42")

    await cache.set("42", b"0.46")
    await cache.delete("42")

    assert [await backend.get(key=record) for record in seeded] == [b"0.47"] * 3


async def test_the_default_cache_has_no_other_key_to_delete() -> None:
    """A cache left at `default` deletes only the key it stores."""
    backend = MemoryCacheAdapter()
    cache = TTLCache(ttl=60, backend=backend)
    seeded = await _seed(backend, "users", "42")

    await cache.set("42", b"0.46")
    await cache.delete("42")

    assert [await backend.get(key=record) for record in seeded] == [b"0.47"] * 3


async def _both_keys(backend: MemoryCacheAdapter, name: str, key: str) -> set:
    """Return the values under the key of 0.46 and the key of 0.47.0."""
    return {
        await backend.get(key=_stored_key(key)),
        await backend.get(key=_key_in_0_47(name, key)),
    }


async def test_a_write_on_either_side_of_the_switch_leaves_one_current_copy() -> (
    None
):
    """After a write, the key the other version reads holds no old value.

    It holds until 0.48.0, on both sides of the 0.47.0 switch: 0.46 deletes
    the key of 0.47.0, and 0.47.0 must delete the key of 0.46. A switch that
    moves the keys without that half fails here, since the key it no longer
    writes still holds the old value.
    """
    backend = MemoryCacheAdapter()
    cache = TTLCache(name="users", ttl=60, backend=backend)
    for record in (_stored_key("42"), _key_in_0_47("users", "42")):
        await backend.set(key=record, value=b"old", ttl=_MINUTE)

    await cache.set("42", b"new")
    after_set = await _both_keys(backend, "users", "42")
    await cache.delete("42")

    assert after_set == {b"new", None}
    assert await _both_keys(backend, "users", "42") == {None}
