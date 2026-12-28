"""Find a coordination name whose Redis key is the key of another lock.

Each primitive passes its adapter a name in its own namespace: `lock:` and
`tasklock:` for a lock, `rwlock:` for a read-write lock, `leader:` for an
election and `semaphore:` for a semaphore. A gated cron task passes its bare
name. The adapter then adds its
prefix, which depends on the provider `prefix` and on whether the server is
a Redis Cluster. So whether two names share a key is only known from the
keys an adapter really builds, when it is first used.

The other families are taken with their default adapter prefix. With that
prefix, a lock or election key starts with its own namespace and never takes
another lock's key, but an adapter given its own `prefix` can.

A name that shares a key with a semaphore is refused at once, since no
release kept a semaphore on such a key. Any other shared key warns until
0.47.0.
"""

from __future__ import annotations

import weakref
from typing import TYPE_CHECKING, Final

from grelmicro.coordination.lock import is_lock_name
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.redis import store_prefix

if TYPE_CHECKING:
    from grelmicro.providers.redis import RedisProvider

LOCK: Final = "lock"
"""The family of `Lock` and `TaskLock` keys, a key and a fence counter."""

READ_WRITE: Final = "rwlock"
"""The family of `ReadWriteLock` keys, a state, readers and intents."""

ELECTION: Final = "election"
"""The family of `LeaderElection` records."""

SCHEDULE: Final = "schedule"
"""The family of gated cron task schedules, under their bare name."""

SEMAPHORE: Final = "semaphore"
"""The family of `Semaphore` keys, one key that holds every permit."""

_LOCK_KINDS: Final = (("lock:", "Lock"), ("tasklock:", "TaskLock"))
"""The namespace each lock kind passes its adapter, and the kind."""

_LOCK_KEYS: Final = (("fence:", "the fence counter"), ("", "the key"))
"""What a lock adds before its name in each of its keys, and that key."""

_READ_WRITE_KEYS: Final = (
    (":r", "the readers key"),
    (":i", "the intents key"),
    ("", "the state"),
)
"""What a read-write lock adds after its name in each key, and that key."""

_ELECTION_RECORD: Final = "le_us:"
"""What an election adds before its name in its record key."""

_WARNED: weakref.WeakKeyDictionary[RedisProvider, set[str]] = (
    weakref.WeakKeyDictionary()
)
"""Each Redis key a shared-key warning was emitted for, per provider.

A key warns once on each provider, so two providers on two servers each warn.
"""


def family_prefixes(
    provider: RedisProvider, family: str, prefix: str
) -> dict[str, str]:
    """Return the key prefix of each lock family on `provider`.

    Each family takes the prefix of an adapter built with no `prefix` of its
    own, except `family`, which takes `prefix`, the one its adapter uses.
    """
    prefixes = {
        LOCK: store_prefix(provider, "", kind="lock"),
        READ_WRITE: store_prefix(provider, "", kind="rwlock"),
        ELECTION: store_prefix(provider, ""),
        SEMAPHORE: store_prefix(provider, "", kind="semaphore", tag=False),
    }
    if family in prefixes:
        prefixes[family] = prefix
    return prefixes


def _lock_at(key: str, prefix: str, own: tuple[str, str]) -> str | None:
    rest = key.removeprefix(prefix)
    if rest == key and prefix:
        return None
    for start, what in _LOCK_KEYS:
        name = rest.removeprefix(start)
        if (name == rest and start) or (LOCK, name) == own:
            continue
        for namespace, kind in _LOCK_KINDS:
            other = name.removeprefix(namespace)
            if other != name and is_lock_name(other):
                return f"{what} of `{kind}({other!r})`"
    return None


def _read_write_at(key: str, prefix: str, own: tuple[str, str]) -> str | None:
    rest = key.removeprefix(prefix)
    if rest == key and prefix:
        return None
    for end, what in _READ_WRITE_KEYS:
        name = rest.removesuffix(end)
        if (name == rest and end) or (READ_WRITE, name) == own:
            continue
        other = name.removeprefix("rwlock:")
        if other != name and is_lock_name(other):
            return f"{what} of `ReadWriteLock({other!r})`"
    return None


def _election_at(key: str, prefix: str, own: tuple[str, str]) -> str | None:
    record = f"{prefix}{_ELECTION_RECORD}"
    name = key.removeprefix(record)
    if name == key or (ELECTION, name) == own:
        return None
    other = name.removeprefix("leader:")
    if other != name and is_lock_name(other):
        return f"the record of `LeaderElection({other!r})`"
    return None


def _semaphore_at(key: str, prefix: str, own: tuple[str, str]) -> str | None:
    rest = key.removeprefix(prefix)
    if (rest == key and prefix) or (SEMAPHORE, rest) == own:
        return None
    other = rest.removeprefix("semaphore:")
    if other != rest and is_lock_name(other):
        return f"the key of `Semaphore({other!r})`"
    return None


def other_lock_at(
    key: str, prefixes: dict[str, str], own: tuple[str, str]
) -> str | None:
    """Return the key of another lock that `key` is, or None.

    `key` is the main key an adapter built for a name, `prefixes` the key
    prefix of each lock family, and `own` the family and the name that
    built `key`, which is never another lock.
    """
    return (
        _lock_at(key, prefixes[LOCK], own)
        or _read_write_at(key, prefixes[READ_WRITE], own)
        or _election_at(key, prefixes[ELECTION], own)
        or _semaphore_at(key, prefixes[SEMAPHORE], own)
    )


def _label(family: str, name: str) -> tuple[str, str]:
    """Return what took `name`, and the name as it was given."""
    if family == SCHEDULE:
        return "cron task", name
    if family == READ_WRITE:
        return "ReadWriteLock", name.removeprefix("rwlock:")
    if family == ELECTION:
        return "LeaderElection", name.removeprefix("leader:")
    if family == SEMAPHORE:
        return "Semaphore", name.removeprefix("semaphore:")
    for namespace, kind in _LOCK_KINDS:
        if name.startswith(namespace):
            return kind, name.removeprefix(namespace)
    return "Lock", name


def warn_if_shared(
    provider: RedisProvider,
    *,
    family: str,
    prefix: str,
    name: str,
    key: str,
) -> None:
    """Warn once when `key`, the main key of `name`, is another lock's key.

    `family` is the family of the adapter that built `key`, and `prefix`
    the key prefix it uses. The warning reports the first line outside
    grelmicro, which is the caller's line for a lock and a line of the
    scheduler for a cron task, so the message names the task. The key
    counts as warned only once the warning was emitted, so a warning turned
    into an error raises again on the next use.

    Raises:
        SettingsValidationError: If `key` is a semaphore's key, or `family`
            is the semaphore family and `key` is another lock's key.
    """
    prefixes = family_prefixes(provider, family, prefix)
    own = (family, name)
    semaphore = _semaphore_at(key, prefixes[SEMAPHORE], own)
    if semaphore is not None or family == SEMAPHORE:
        reached = semaphore or other_lock_at(key, prefixes, own)
        if reached is not None:
            _refuse(family, name, reached)
        return
    warned = _WARNED.setdefault(provider, set())
    if key in warned:
        return
    reached = other_lock_at(key, prefixes, own)
    if reached is None:
        return
    from grelmicro._deprecation import colliding_coordination_name  # noqa: PLC0415
    from grelmicro._warn_once import warn_once  # noqa: PLC0415

    kind, given = _label(family, name)
    warn_once(
        warned,
        key,
        colliding_coordination_name(given, kind=kind, reached=reached).warn,
        outside=True,
    )


def _refuse(family: str, name: str, reached: str) -> None:
    """Raise for `name`, which takes `reached`, a key a semaphore shares."""
    kind, given = _label(family, name)
    renamed = {"cron task": "task", "Semaphore": "semaphore"}.get(kind, "lock")
    msg = (
        f"The {kind} name {given!r} reaches {reached} on Redis, and is "
        "refused: both would take the same Redis key and break each other. "
        f"Rename the {renamed}."
    )
    raise SettingsValidationError(msg)
