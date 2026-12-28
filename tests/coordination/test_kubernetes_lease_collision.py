"""Two names that share one Kubernetes Lease warn until 0.47.0.

A Lease name is the lock name made lowercase, with every other character
than a letter, a digit or a hyphen turned into a hyphen and repeated hyphens
merged. So `jobs:eu`, `jobs/eu`, `jobs.eu` and `Jobs-EU` all reach the same
Lease, and two locks on it block each other. The Lease keeps the name it was
last taken under, so an acquire under another name warns on every replica.
From 0.47.0 that acquire raises `SettingsValidationError`, and every Lease
name stays as it is.
"""

import asyncio
import copy
import dataclasses
import json
import re
import warnings
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta, tzinfo
from http import HTTPStatus
from typing import Any, Literal, Self, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st
from lightkube import AsyncClient
from lightkube.core.exceptions import ApiError
from lightkube.models.coordination_v1 import LeaseSpec
from lightkube.models.meta_v1 import ObjectMeta, Status
from lightkube.resources.coordination_v1 import Lease

from grelmicro._deprecation import COLLIDING_LEASE_NAME
from grelmicro.coordination import (
    CoordinationError,
    LeaderElection,
    Lock,
    LockAcquireError,
    LockExtendError,
    LockNotOwnedError,
    ReadWriteLock,
    TaskLock,
)
from grelmicro.coordination._protocol import LeaderRecord, _held_by
from grelmicro.coordination.kubernetes import (
    _INTENTS_ANNOTATION,
    _OWNER_ANNOTATION,
    _READERS_ANNOTATION,
    KubernetesLeaderElectionAdapter,
    KubernetesLockAdapter,
    KubernetesReadWriteLockAdapter,
    _free,
)
from grelmicro.coordination.memory import (
    MemoryLeaderElectionAdapter,
    MemoryLockAdapter,
)
from grelmicro.errors import (
    Grelmicro047Warning,
    GrelmicroFutureWarning,
    SettingsValidationError,
    WouldBlockError,
    _is_shared_lease,
    _shared_lease_error,
    _shared_lease_warning,
)
from tests._future import SET_WORKER
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10), pytest.mark.filterwarnings(SET_WORKER)]

DURATION = timedelta(seconds=10)

DEEP = "[" * 100_000 + "]" * 100_000
"""A value nested deeper than any JSON reader follows."""

Adapter = (
    KubernetesLockAdapter
    | KubernetesReadWriteLockAdapter
    | KubernetesLeaderElectionAdapter
)


def _api_error(code: HTTPStatus) -> ApiError:
    """Return the error the API server answers with `code`."""
    return ApiError(status=Status(code=code, message="", status="Failure"))


class _Cluster:
    """An API server that keeps Leases and refuses a stale write."""

    def __init__(self) -> None:
        self.leases: dict[str, Lease] = {}
        self.before_next_get: Callable[[], Awaitable[None]] | None = None

    async def get(
        self, _kind: type[Lease], *, name: str, namespace: str
    ) -> Lease:
        """Return a copy of the Lease `name`."""
        del namespace
        hook, self.before_next_get = self.before_next_get, None
        if hook is not None:
            # The read answers as the Lease was, before the hook wrote it.
            await hook()
            raise _api_error(HTTPStatus.NOT_FOUND)
        if name not in self.leases:
            raise _api_error(HTTPStatus.NOT_FOUND)
        return copy.deepcopy(self.leases[name])

    async def create(self, lease: Lease) -> Lease:
        """Store a new Lease, refusing a name already taken."""
        assert lease.metadata
        name = lease.metadata.name or ""
        if name in self.leases:
            raise _api_error(HTTPStatus.CONFLICT)
        stored = copy.deepcopy(lease)
        assert stored.metadata
        stored.metadata.resourceVersion = "1"
        self.leases[name] = stored
        return copy.deepcopy(stored)

    async def replace(self, lease: Lease) -> Lease:
        """Store a Lease written under the version it was read at."""
        assert lease.metadata
        name = lease.metadata.name or ""
        current = self.leases.get(name)
        if current is None:
            raise _api_error(HTTPStatus.NOT_FOUND)
        assert current.metadata
        if lease.metadata.resourceVersion != current.metadata.resourceVersion:
            raise _api_error(HTTPStatus.CONFLICT)
        stored = copy.deepcopy(lease)
        assert stored.metadata
        stored.metadata.resourceVersion = str(
            int(current.metadata.resourceVersion or "0") + 1
        )
        self.leases[name] = stored
        return copy.deepcopy(stored)

    async def close(self) -> None:
        """Close nothing."""


def _on[A: Adapter](cluster: _Cluster, adapter: A) -> A:
    """Connect `adapter` to `cluster`, as one replica of the app."""
    adapter._client = cast("AsyncClient", cluster)
    return adapter


def _lock(cluster: _Cluster, prefix: str = "") -> KubernetesLockAdapter:
    """Return a lock adapter of a new replica on `cluster`."""
    return _on(
        cluster, KubernetesLockAdapter(namespace="default", prefix=prefix)
    )


def _future_warnings(caught: list[warnings.WarningMessage]) -> list[str]:
    """Return the message of each future warning in `caught`."""
    return [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]


async def _take(adapter: Adapter, name: str, token: str | None = None) -> bool:
    """Acquire the Lease of the backend name `name`, returning if it is held."""
    token = token or uuid4().hex
    match adapter:
        case KubernetesLockAdapter():
            fence = await adapter.acquire(
                name=name, token=token, duration=DURATION
            )
            return fence is not None
        case KubernetesReadWriteLockAdapter():
            grant = await adapter.acquire_write(
                name=name, token=token, duration=DURATION
            )
            return grant is not None
        case KubernetesLeaderElectionAdapter():
            record = await adapter.acquire_or_renew(
                name=name, token=token, duration=DURATION
            )
            return record.holder == token


async def _give_back(adapter: Adapter, name: str, token: str) -> None:
    """Release the Lease of `name` that `token` holds."""
    match adapter:
        case KubernetesReadWriteLockAdapter():
            await adapter.release_write(name=name, token=token)
        case _:
            await adapter.release(name=name, token=token)


async def _turn(adapter: Adapter, name: str) -> list[str]:
    """Take and release the Lease of `name`, returning the future warnings."""
    token = uuid4().hex
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await _take(adapter, name, token)
    await _give_back(adapter, name, token)
    return _future_warnings(caught)


SPELLINGS = ("jobs:eu", "jobs/eu", "jobs.eu", "Jobs-EU", "jobs--eu")
"""Spellings of one name that all reach the same Lease."""

COLLIDING_PAIRS = [
    (first, second)
    for index, first in enumerate(SPELLINGS)
    for second in SPELLINGS[index + 1 :]
]


@pytest.mark.parametrize(("first", "second"), COLLIDING_PAIRS)
async def test_lock_names_sharing_a_lease_warn_on_every_replica(
    first: str, second: str
) -> None:
    """An acquire while the other name holds warns, at the line that acquired."""
    # Arrange
    cluster = _Cluster()
    one = Lock(first, backend=_lock(cluster))
    two = Lock(second, backend=_lock(cluster))
    await one.acquire()

    # Act
    with (
        pytest.warns(Grelmicro047Warning) as caught,
        pytest.raises(WouldBlockError),
    ):
        await two.acquire_nowait()
    await one.release()
    await two.acquire()
    with (
        pytest.warns(Grelmicro047Warning) as back,
        pytest.raises(WouldBlockError),
    ):
        await one.acquire_nowait()
    await two.release()

    # Assert
    assert (
        len(without_resource_warnings(caught))
        == len(without_resource_warnings(back))
        == 1
    )
    assert (
        first_warning(caught, Grelmicro047Warning).filename
        == first_warning(back, Grelmicro047Warning).filename
        == __file__
    )
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert message.startswith(
        f"The Lock name {second!r} shares the Lease 'lock-jobs-eu' with "
        f"`Lock({first!r})` on Kubernetes"
    )
    assert "its acquire raises `SettingsValidationError` from 0.47.0" in message
    assert str(first_warning(back, Grelmicro047Warning).message).startswith(
        f"The Lock name {first!r} shares the Lease 'lock-jobs-eu' with "
        f"`Lock({second!r})`"
    )


@pytest.mark.parametrize(
    ("make", "describe", "word"),
    [
        (KubernetesLockAdapter, "Lock", "lock"),
        (KubernetesReadWriteLockAdapter, "ReadWriteLock", "rwlock"),
        (KubernetesLeaderElectionAdapter, "LeaderElection", "leader"),
    ],
)
async def test_every_adapter_warns_for_its_kind(
    make: Callable[..., Adapter], describe: str, word: str
) -> None:
    """A lock, a read-write lock and a leader election each warn."""
    # Arrange
    cluster = _Cluster()
    await _take(_on(cluster, make(namespace="default")), f"{word}:jobs:eu")

    # Act
    caught = await _turn(
        _on(cluster, make(namespace="default")), f"{word}:jobs/eu"
    )

    # Assert
    assert caught == [
        (
            f"The {describe} name 'jobs/eu' shares the Lease '{word}-jobs-eu' "
            f"with `{describe}('jobs:eu')` on Kubernetes, and its acquire raises "
            "`SettingsValidationError` from 0.47.0. Until then both hold that one "
            "Lease, so each blocks the other. Rename one of them."
        )
    ]


async def test_reader_warns() -> None:
    """A read acquire checks the name too."""
    cluster = _Cluster()
    await _take(
        _on(cluster, KubernetesReadWriteLockAdapter(namespace="d")),
        "rwlock:a.b",
    )
    reader = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    with pytest.warns(Grelmicro047Warning, match="ReadWriteLock name 'a/b'"):
        await reader.acquire_read(
            name="rwlock:a/b", token="t", duration=DURATION
        )


async def test_task_lock_names_sharing_a_lease_warn() -> None:
    """A task lock is named as a `TaskLock`."""
    cluster = _Cluster()
    await _take(_lock(cluster), "tasklock:a.b")

    caught = await _turn(_lock(cluster), "tasklock:a/b")

    assert len(caught) == 1
    assert caught[0].startswith("The TaskLock name 'a/b' shares ")
    assert "with `TaskLock('a.b')`" in caught[0]


async def test_kinds_sharing_a_name_warn() -> None:
    """A lock and a read-write lock on one Lease warn, with the same name."""
    cluster = _Cluster()
    await _take(_lock(cluster), "lock:orders")
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="default"))

    caught = await _turn(rwlock, "lock:orders")

    assert len(caught) == 1
    assert caught[0].startswith(
        "The `KubernetesReadWriteLockAdapter` name 'lock:orders' shares "
        "the Lease 'lock-orders' with `Lock('orders')` on Kubernetes"
    )


async def test_prefixes_that_reach_one_lease_warn() -> None:
    """Two adapters whose prefixes lead to one Lease warn."""
    cluster = _Cluster()
    await _take(_lock(cluster, prefix="app-"), "lock:x")

    caught = await _turn(_lock(cluster, prefix="app:"), "lock:x")

    assert caught == [
        (
            "The Lock name 'x' under the prefix 'app:' shares the Lease "
            "'app-lock-x' with `Lock('x')` under the prefix 'app-' on Kubernetes, "
            "and its acquire raises `SettingsValidationError` from 0.47.0. Until "
            "then both hold that one Lease, so each blocks the other. Rename one "
            "of them."
        )
    ]


async def test_same_name_on_every_replica_never_warns() -> None:
    """Replicas that share a name are meant to share its Lease."""
    cluster = _Cluster()
    replicas = [_lock(cluster) for _ in range(3)]

    caught = [await _turn(replica, "lock:jobs:eu") for replica in replicas * 2]

    assert caught == [[]] * len(replicas) * 2


async def test_holder_renews_without_a_warning() -> None:
    """A renewal finds its own name on the Lease, under any warning filter."""
    cluster = _Cluster()
    adapter = _lock(cluster)
    await _take(adapter, "lock:jobs:eu", "pod-1")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(3):
            assert await _take(adapter, "lock:jobs:eu", "pod-1")


@pytest.mark.parametrize(
    ("make", "word"),
    [
        (KubernetesLockAdapter, "lock"),
        (KubernetesLeaderElectionAdapter, "leader"),
    ],
)
async def test_names_sharing_a_lease_and_a_worker_warn(
    make: Callable[..., Adapter], word: str
) -> None:
    """Two names with one worker, such as the pod name, still warn."""
    # Arrange
    cluster = _Cluster()
    adapter = _on(cluster, make(namespace="default"))
    await _take(adapter, f"{word}:jobs:eu", "pod-1")

    # Act
    with pytest.warns(Grelmicro047Warning, match="name 'jobs/eu' shares"):
        await _take(adapter, f"{word}:jobs/eu", "pod-1")


async def test_lease_without_the_annotation_never_warns() -> None:
    """A Lease written by 0.45, or by another tool, warns nothing."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["lock-jobs-eu"] = Lease(
        metadata=ObjectMeta(name="lock-jobs-eu", resourceVersion="1"),
        spec=LeaseSpec(leaseTransitions=3),
    )

    # Act
    caught = await _turn(_lock(cluster), "lock:jobs/eu")

    # Assert
    assert caught == []
    metadata = cluster.leases["lock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert json.loads(metadata.annotations[_OWNER_ANNOTATION]) == {
        "adapter": "KubernetesLockAdapter",
        "name": "lock:jobs/eu",
        "prefix": "",
    }


@pytest.mark.parametrize(
    "value",
    ["", "not json", "[]", '{"name": 1}', '{"name": "lock:x"}', DEEP],
    ids=["empty", "text", "list", "number", "partial", "deep"],
)
async def test_unreadable_annotation_never_warns(value: str) -> None:
    """An annotation edited by hand into something else warns nothing."""
    cluster = _Cluster()
    await _take(_lock(cluster), "lock:x", "holder")
    metadata = cluster.leases["lock-x"].metadata
    assert metadata
    metadata.annotations = {_OWNER_ANNOTATION: value}

    assert await _turn(_lock(cluster), "lock:x") == []


@pytest.mark.parametrize(
    ("make", "word"),
    [
        (KubernetesLockAdapter, "lock"),
        (KubernetesReadWriteLockAdapter, "rwlock"),
        (KubernetesLeaderElectionAdapter, "leader"),
    ],
)
async def test_release_keeps_the_name_on_the_lease(
    make: Callable[..., Adapter], word: str
) -> None:
    """A released Lease still names its last holder."""
    cluster = _Cluster()

    await _turn(_on(cluster, make(namespace="d")), f"{word}:jobs:eu")

    metadata = cluster.leases[f"{word}-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert f'"{word}:jobs:eu"' in metadata.annotations[_OWNER_ANNOTATION]


@pytest.mark.parametrize(
    "make",
    [
        KubernetesLockAdapter,
        KubernetesReadWriteLockAdapter,
        KubernetesLeaderElectionAdapter,
    ],
)
async def test_reads_and_releases_never_warn(
    make: Callable[..., Adapter],
) -> None:
    """Only an acquire checks the name, so a read or a release never raises."""
    # Arrange
    cluster = _Cluster()
    word = {
        KubernetesLockAdapter: "lock",
        KubernetesReadWriteLockAdapter: "rwlock",
    }.get(make, "leader")
    await _take(_on(cluster, make(namespace="default")), f"{word}:jobs:eu", "a")
    adapter = _on(cluster, make(namespace="default"))
    name = f"{word}:jobs/eu"

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        match adapter:
            case KubernetesLockAdapter():
                await adapter.locked(name=name)
                await adapter.owned(name=name, token="a")
                await adapter.release(name=name, token="a")
            case KubernetesReadWriteLockAdapter():
                await adapter.state(name=name)
                await adapter.owned_read(name=name, token="a")
                await adapter.owned_write(name=name, token="a")
                await adapter.release_read(name=name, token="a")
                await adapter.cancel_intent(name=name, token="a")
                await adapter.release_write(name=name, token="a")
            case KubernetesLeaderElectionAdapter():
                await adapter.get(name=name)
                await adapter.release(name=name, token="a")


async def test_lock_holder_renews_after_a_colliding_name_with_its_worker() -> (
    None
):
    """A colliding name with the holder's worker leaves the holder's name."""
    # Arrange
    cluster = _Cluster()
    adapter = _lock(cluster)
    await _take(adapter, "lock:jobs:eu", "pod-1")
    with pytest.warns(Grelmicro047Warning):
        await _take(adapter, "lock:jobs/eu", "pod-1")

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _take(adapter, "lock:jobs:eu", "pod-1")


async def test_writer_renews_after_a_colliding_intent() -> None:
    """A writer waiting under another name leaves the holder's name."""
    # Arrange
    cluster = _Cluster()
    holder = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    other = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await holder.acquire_write(
        name="rwlock:jobs:eu", token="w", duration=DURATION
    )
    with pytest.warns(Grelmicro047Warning):
        grant = await other.acquire_write(
            name="rwlock:jobs/eu", token="o", duration=DURATION
        )

    # Act / Assert
    assert grant is None
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        renewed = await holder.acquire_write(
            name="rwlock:jobs:eu", token="w", duration=DURATION
        )
    assert renewed is not None


async def test_reader_renews_after_a_colliding_reader_joins() -> None:
    """A reader refused under another name leaves the first reader's name."""
    # Arrange
    cluster = _Cluster()
    holder = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    other = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await holder.acquire_read(
        name="rwlock:jobs:eu", token="r1", duration=DURATION
    )
    with pytest.warns(Grelmicro047Warning):
        await other.acquire_read(
            name="rwlock:jobs/eu", token="r2", duration=DURATION
        )

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        renewed = await holder.acquire_read(
            name="rwlock:jobs:eu", token="r1", duration=DURATION
        )
    assert renewed is not None


async def test_election_leader_renews_after_a_colliding_candidate() -> None:
    """A candidate under another name leaves the leader's name."""
    # Arrange
    cluster = _Cluster()
    leader = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    other = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    await _take(leader, "leader:jobs:eu", "l")
    with pytest.warns(Grelmicro047Warning):
        await _take(other, "leader:jobs/eu", "l")

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _take(leader, "leader:jobs:eu", "l")


@pytest.mark.parametrize(
    ("make", "word"),
    [
        (KubernetesLockAdapter, "lock"),
        (KubernetesReadWriteLockAdapter, "rwlock"),
        (KubernetesLeaderElectionAdapter, "leader"),
    ],
)
async def test_remaining_name_takes_a_free_lease_after_a_rename(
    make: Callable[..., Adapter], word: str
) -> None:
    """A free Lease never warns, so the name kept after a rename takes it."""
    # Arrange: both names took the Lease, then one was renamed.
    cluster = _Cluster()
    await _turn(_on(cluster, make(namespace="d")), f"{word}:jobs:eu")
    await _turn(_on(cluster, make(namespace="d")), f"{word}:jobs/eu")
    adapter = _on(cluster, make(namespace="d"))

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _take(adapter, f"{word}:jobs:eu")
    metadata = cluster.leases[f"{word}-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert (
        '"' + f"{word}:jobs:eu" + '"' in metadata.annotations[_OWNER_ANNOTATION]
    )


async def test_expired_lease_never_warns() -> None:
    """A Lease whose holder ran out is free, so another name takes it."""
    cluster = _Cluster()
    await _take(_lock(cluster), "lock:jobs:eu", "a")
    lease = cluster.leases["lock-jobs-eu"]
    assert lease.spec
    assert lease.spec.renewTime
    lease.spec.renewTime -= timedelta(hours=1)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _take(_lock(cluster), "lock:jobs/eu", "b")


async def test_lease_that_expires_during_the_read_never_warns() -> None:
    """A lock checks expiry against the time its read of the Lease returned."""
    # Arrange
    cluster = _Cluster()
    await _take(_lock(cluster), "lock:jobs:eu", "a")
    lease = cluster.leases["lock-jobs-eu"]
    assert lease.spec
    lease.spec.renewTime = (
        datetime.now(tz=UTC) - DURATION + timedelta(milliseconds=200)
    )
    get = cluster.get

    async def slow_get(
        kind: type[Lease], *, name: str, namespace: str
    ) -> Lease:
        found = await get(kind, name=name, namespace=namespace)
        await asyncio.sleep(0.4)
        return found

    cluster.get = slow_get  # ty: ignore[invalid-assignment]

    # Act and assert
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _take(_lock(cluster), "lock:jobs/eu", "b")


@pytest.mark.parametrize(
    "adapter",
    [
        lambda: KubernetesLockAdapter(namespace="d", prefix="rwlock-"),
        lambda: KubernetesLeaderElectionAdapter(
            namespace="d", prefix="rwlock-"
        ),
    ],
    ids=["lock", "leader"],
)
async def test_lease_with_live_readers_is_held(
    adapter: Callable[
        [], KubernetesLockAdapter | KubernetesLeaderElectionAdapter
    ],
) -> None:
    """A Lease with live readers and no writer warns and keeps its readers."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await rwlock.acquire_read(
        name="rwlock:lock:jobs", token="r", duration=DURATION
    )

    # Act
    with pytest.warns(
        Grelmicro047Warning, match=r"with `ReadWriteLock\('lock:jobs'\)`"
    ):
        held = await _take(_on(cluster, adapter()), "lock:jobs", "w")

    # Assert
    assert not held
    assert await rwlock.owned_read(name="rwlock:lock:jobs", token="r")


async def test_lock_with_live_readers_reads_as_locked() -> None:
    """`locked()` agrees with acquire on a Lease that live readers hold."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    lock = _on(cluster, KubernetesLockAdapter(namespace="d", prefix="rwlock-"))
    await rwlock.acquire_read(
        name="rwlock:lock:jobs", token="r", duration=DURATION
    )

    # Act
    locked = await lock.locked(name="lock:jobs")

    # Assert
    assert locked
    await rwlock.release_read(name="rwlock:lock:jobs", token="r")
    assert not await lock.locked(name="lock:jobs")


async def test_reader_under_another_name_renews_after_the_first_leaves() -> (
    None
):
    """A name refused while another reads takes the Lease once it is free."""
    # Arrange
    cluster = _Cluster()
    first = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    second = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await first.acquire_read(
        name="rwlock:jobs:eu", token="a", duration=DURATION
    )
    with pytest.warns(Grelmicro047Warning):
        await second.acquire_read(
            name="rwlock:jobs/eu", token="b", duration=DURATION
        )

    # Act
    await first.release_read(name="rwlock:jobs:eu", token="a")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        renewed = [
            await second.acquire_read(
                name="rwlock:jobs/eu", token="b", duration=DURATION
            )
            for _ in range(3)
        ]

    # Assert
    assert None not in renewed
    metadata = cluster.leases["rwlock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert '"rwlock:jobs/eu"' in metadata.annotations[_OWNER_ANNOTATION]


async def test_two_replicas_racing_to_create_the_lease() -> None:
    """The replica that loses the create reads the winner's name next time."""
    # Arrange
    cluster = _Cluster()
    winner, loser = _lock(cluster), _lock(cluster)

    async def winner_creates_first() -> None:
        await _take(winner, "lock:jobs:eu", "w")

    cluster.before_next_get = winner_creates_first

    # Act
    with warnings.catch_warnings(record=True) as first:
        warnings.simplefilter("always")
        lost = await _take(loser, "lock:jobs/eu", "l")
    later = await _turn(loser, "lock:jobs/eu")

    # Assert
    assert lost is False
    assert _future_warnings(first) == []
    assert len(later) == 1


async def test_promoted_warning_raises_on_every_acquire() -> None:
    """A warning turned into an error raises before the Lease is taken."""
    # Arrange
    cluster = _Cluster()
    await Lock("jobs:eu", backend=_lock(cluster)).acquire()
    other = Lock("jobs/eu", backend=_lock(cluster))

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        for _ in range(2):
            with pytest.raises(Grelmicro047Warning):
                await other.acquire()
    metadata = cluster.leases["lock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert '"lock:jobs:eu"' in metadata.annotations[_OWNER_ANNOTATION]


async def test_nested_reads_under_colliding_names_warn() -> None:
    """A read under another name warns even when its token already reads."""
    # Arrange
    cluster = _Cluster()
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await adapter.acquire_read(
        name="rwlock:jobs:eu", token="t", duration=DURATION
    )

    # Act
    with pytest.warns(Grelmicro047Warning, match="name 'jobs/eu' shares"):
        await adapter.acquire_read(
            name="rwlock:jobs/eu", token="t", duration=DURATION
        )

    # Assert: a renewal under the same name stays quiet.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await adapter.acquire_read(
            name="rwlock:jobs:eu", token="t", duration=DURATION
        )


@pytest.mark.parametrize("refusal", [_shared_lease_error("shared"), None])
async def test_lock_and_task_lock_pass_the_refusal_through(
    refusal: Exception | None,
) -> None:
    """The refusal reaches the caller as itself, not as `LockAcquireError`."""
    # Arrange
    cluster = _Cluster()
    held = _lock(cluster)
    await _take(held, "lock:jobs:eu", "a")
    await _take(held, "tasklock:jobs:eu", "a")
    adapter = _lock(cluster)
    if refusal is not None:
        adapter.acquire = AsyncMock(side_effect=refusal)
    expected = type(refusal) if refusal is not None else Grelmicro047Warning
    lock = Lock("jobs/eu", backend=adapter)
    task_lock = TaskLock(
        "jobs/eu", backend=adapter, min_hold_duration=timedelta(seconds=1)
    )

    # Act / Assert
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        with pytest.raises(expected):
            await lock.acquire_nowait()
        with pytest.raises(expected):
            async with task_lock:
                pass


async def test_read_write_lock_passes_the_refusal_through() -> None:
    """A read or a write refused for a shared Lease raises the refusal itself."""
    adapter = _on(_Cluster(), KubernetesReadWriteLockAdapter(namespace="d"))
    adapter.acquire_read = AsyncMock(side_effect=_shared_lease_error("shared"))
    adapter.acquire_write = AsyncMock(side_effect=_shared_lease_error("shared"))
    lock = ReadWriteLock("jobs", backend=adapter)

    with pytest.raises(SettingsValidationError):
        await lock.read.acquire()
    with pytest.raises(SettingsValidationError):
        await lock.write.acquire()


SHARED_REFUSALS: list[Callable[[str], Exception]] = [
    _shared_lease_warning,
    _shared_lease_error,
]
"""A shared Lease refused under the error filter, and from 0.47.0."""

REFUSED = (Grelmicro047Warning, SettingsValidationError)
"""What a shared-Lease refusal is raised as."""


@pytest.mark.parametrize("refusal", SHARED_REFUSALS)
async def test_extend_reports_the_refusal_as_a_lost_lease(
    refusal: Callable[[str], Exception],
) -> None:
    """A renewal refused for a shared Lease loses the lease at once."""
    # Arrange
    cluster = _Cluster()
    lock_adapter = _lock(cluster)
    rw_adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    lock = Lock("jobs", backend=lock_adapter)
    task_lock = TaskLock(
        "tasks", backend=lock_adapter, min_hold_duration=timedelta(seconds=1)
    )
    reads = ReadWriteLock("reads", backend=rw_adapter)
    writes = ReadWriteLock("writes", backend=rw_adapter)
    real_acquire = lock_adapter.acquire
    await lock.acquire()
    await reads.read.acquire()
    await writes.write.acquire()
    refused = AsyncMock(side_effect=refusal("shared"))
    lock_adapter.acquire = refused  # type: ignore[method-assign]
    rw_adapter.acquire_read = refused  # type: ignore[method-assign]
    rw_adapter.acquire_write = refused  # type: ignore[method-assign]

    # Act / Assert
    extends: list[Callable[[], Awaitable[object]]] = [
        lock.extend,
        reads.read.extend,
        writes.write.extend,
    ]
    for extend in extends:
        with pytest.raises(LockNotOwnedError) as raised:
            await extend()
        assert _is_shared_lease(raised.value.__cause__)
    for extend in extends[1:]:
        with pytest.raises(LockNotOwnedError):
            await extend()
    lock_adapter.acquire = real_acquire  # type: ignore[method-assign]
    async with task_lock:
        lock_adapter.acquire = refused  # type: ignore[method-assign]
        with pytest.raises(LockNotOwnedError) as raised:
            await task_lock.extend()
        assert _is_shared_lease(raised.value.__cause__)
        lock_adapter.acquire = real_acquire  # type: ignore[method-assign]


@pytest.mark.parametrize("refusal", SHARED_REFUSALS)
@pytest.mark.parametrize("mode", ["read", "write", "task"])
async def test_lease_lost_to_a_refusal_never_extends_again(
    refusal: Callable[[str], Exception], mode: str
) -> None:
    """After a refused renewal, a later extend never asks the backend.

    That holds once the other name has released the Lease too.
    """
    # Arrange
    cluster = _Cluster()
    rw_adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    lock_adapter = _lock(cluster)
    rwlock = ReadWriteLock("jobs", backend=rw_adapter)
    task_lock = TaskLock(
        "jobs", backend=lock_adapter, min_hold_duration=timedelta(seconds=1)
    )
    attribute = {"read": "acquire_read", "write": "acquire_write"}.get(
        mode, "acquire"
    )
    adapter: Adapter = lock_adapter if mode == "task" else rw_adapter
    real = getattr(adapter, attribute)

    async def extend() -> None:
        if mode == "task":
            await task_lock.extend()
        else:
            await getattr(rwlock, mode).extend()

    async def run() -> None:
        setattr(adapter, attribute, AsyncMock(side_effect=refusal("shared")))
        with pytest.raises(LockNotOwnedError):
            await extend()
        backend_call = AsyncMock(side_effect=real)
        setattr(adapter, attribute, backend_call)

        # Act / Assert
        with pytest.raises(LockNotOwnedError):
            await extend()
        assert backend_call.await_count == 0

    # Act / Assert
    if mode == "task":
        with suppress(LockNotOwnedError):
            async with task_lock:
                await run()
    else:
        guard = await getattr(rwlock, mode).acquire()
        await run()
        assert not guard.valid
        assert not await getattr(rwlock, mode).owned()
        with pytest.raises(LockNotOwnedError):
            await guard.extend()


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_thread_lease_lost_to_a_refusal_is_forgotten(mode: str) -> None:
    """A worker thread whose renewal is refused no longer holds the lock."""
    # Arrange
    cluster = _Cluster()
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    adapter._loop = asyncio.get_running_loop()
    rwlock = ReadWriteLock("jobs", backend=adapter)
    side = getattr(rwlock, mode).from_thread
    attribute = f"acquire_{mode}"
    real = getattr(adapter, attribute)

    def work() -> None:
        side.acquire()
        setattr(
            adapter, attribute, AsyncMock(side_effect=_shared_lease_error("x"))
        )
        with pytest.raises(LockNotOwnedError):
            side.extend()
        backend_call = AsyncMock(side_effect=real)
        setattr(adapter, attribute, backend_call)

        # Act / Assert
        with pytest.raises(LockNotOwnedError):
            side.extend()
        with pytest.raises(LockNotOwnedError):
            side.release()
        assert backend_call.await_count == 0

    # Act / Assert
    await asyncio.to_thread(work)


@pytest.mark.parametrize("refusal", SHARED_REFUSALS)
async def test_held_lock_whose_renewal_is_refused_is_lost_at_once(
    refusal: Callable[[str], Exception],
) -> None:
    """A refused renewal cancels the body at once, without a retry."""
    # Arrange
    adapter = _lock(_Cluster())
    lock = Lock("jobs", backend=adapter, lease_duration=3)
    refused = AsyncMock(side_effect=refusal("shared"))
    body_cancelled = False

    async def hold() -> None:
        nonlocal body_cancelled
        async with lock.hold(timeout=1, auto_extend=True):
            adapter.acquire = refused  # type: ignore[method-assign]
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                body_cancelled = True
                raise

    # Act
    with pytest.raises(LockNotOwnedError):
        # The first renewal comes after a third of the lease. A retry
        # would keep the body running until the lease runs out.
        await asyncio.wait_for(hold(), 2)

    # Assert
    assert body_cancelled
    assert refused.await_count == 1


def _owner_value(name: str) -> str:
    """Return the owner annotation value of the read-write lock `name`."""
    return json.dumps(
        {
            "adapter": "KubernetesReadWriteLockAdapter",
            "name": name,
            "prefix": "",
        },
        separators=(",", ":"),
    )


def _leader(cluster: _Cluster, name: str) -> LeaderElection:
    """Return an election of the worker `pod-1` on `cluster`."""
    return LeaderElection(
        name,
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="pod-1",
        retry_interval=0.05,
        backend_timeout=1,
    )


async def test_leading_election_that_ends_on_a_shared_lease_releases_it() -> (
    None
):
    """A leader refused while the Lease still names it gives the Lease back."""
    # Arrange
    cluster = _Cluster()
    election = _leader(cluster, "jobs:eu")
    running = asyncio.create_task(election())
    async with asyncio.timeout(5):
        await election.wait_for_leader()
    backend = election.backend
    assert isinstance(backend, KubernetesLeaderElectionAdapter)
    backend.acquire_or_renew = AsyncMock(  # type: ignore[method-assign]
        side_effect=_shared_lease_error("shared")
    )

    # Act
    with pytest.raises(SettingsValidationError):
        async with asyncio.timeout(5):
            await running

    # Assert
    spec = cluster.leases["leader-jobs-eu"].spec
    assert spec
    assert spec.holderIdentity is None


async def test_leader_whose_lease_was_taken_under_another_name_keeps_off() -> (
    None
):
    """A stale leader never releases a Lease another name took since."""
    # Arrange
    cluster = _Cluster()
    election = _leader(cluster, "jobs:eu")
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        running = asyncio.create_task(election())
        async with asyncio.timeout(5):
            await election.wait_for_leader()
        # The Lease expired, and `leader:jobs/eu` of the same worker took it.
        lease = cluster.leases["leader-jobs-eu"]
        assert lease.metadata
        assert lease.metadata.annotations
        lease.metadata.annotations[_OWNER_ANNOTATION] = json.dumps(
            {
                "adapter": "KubernetesLeaderElectionAdapter",
                "name": "leader:jobs/eu",
                "prefix": "",
            }
        )

        # Act
        with pytest.raises(Grelmicro047Warning):
            async with asyncio.timeout(5):
                await running

    # Assert
    spec = cluster.leases["leader-jobs-eu"].spec
    assert spec
    assert spec.holderIdentity == "pod-1"


async def test_nested_locks_under_colliding_names_keep_the_outer_lease() -> (
    None
):
    """An inner acquire refused for a shared Lease leaves the outer one held."""
    # Arrange
    cluster = _Cluster()
    adapter = _lock(cluster)
    outer = Lock("jobs:eu", backend=adapter, worker="pod-1")
    inner = Lock("jobs/eu", backend=adapter, worker="pod-1")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with outer:
            # Act
            with pytest.raises(Grelmicro047Warning):
                await inner.acquire(timeout=1)

            # Assert
            spec = cluster.leases["lock-jobs-eu"].spec
            assert spec
            assert spec.holderIdentity is not None
            await outer.extend()


@pytest.mark.parametrize("nowait", [False, True])
async def test_nested_reads_under_colliding_names_keep_the_outer_lease(
    *, nowait: bool
) -> None:
    """An inner read refused for a shared Lease leaves the outer read held."""
    # Arrange
    cluster = _Cluster()
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    outer = ReadWriteLock("jobs:eu", backend=adapter, worker="pod-1")
    inner = ReadWriteLock("jobs/eu", backend=adapter, worker="pod-1")
    acquire = inner.read.acquire_nowait if nowait else inner.read.acquire

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with outer.read:
            # Act
            with pytest.raises(Grelmicro047Warning):
                await acquire()

            # Assert
            annotations = cluster.leases["rwlock-jobs-eu"].metadata
            assert annotations
            assert annotations.annotations
            assert json.loads(annotations.annotations[_READERS_ANNOTATION])
            await outer.read.extend()


async def test_election_metadata_and_readers_stay_apart() -> None:
    """The name annotation is not election metadata, nor a reader."""
    # Arrange
    cluster = _Cluster()
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    record = await election.acquire_or_renew(
        name="leader:x", token="t", duration=DURATION, metadata={"pod": "a"}
    )
    await rwlock.acquire_read(name="rwlock:x", token="r", duration=DURATION)
    fetched = await election.get(name="leader:x")
    state = await rwlock.state(name="rwlock:x")

    # Assert
    assert record.metadata == {"pod": "a"}
    assert fetched is not None
    assert fetched.metadata == {"pod": "a"}
    assert state.readers == 1
    metadata = cluster.leases["rwlock-x"].metadata
    assert metadata
    assert metadata.annotations
    assert set(json.loads(metadata.annotations[_READERS_ANNOTATION])) == {"r"}


@pytest.mark.parametrize("readers", ["primary", "[1]", json.dumps({"r": 1e12})])
async def test_leader_with_readers_metadata_keeps_renewing(
    readers: str,
) -> None:
    """Election metadata named `readers` is not a read-write lock's readers."""
    # Arrange
    cluster = _Cluster()
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    metadata = {"readers": readers}
    await election.acquire_or_renew(
        name="leader:x", token="t", duration=DURATION, metadata=metadata
    )

    # Act
    record = await election.acquire_or_renew(
        name="leader:x", token="t", duration=DURATION, metadata=metadata
    )

    # Assert
    assert record.holder == "t"
    assert record.metadata == metadata


@pytest.mark.parametrize("readers", ["primary", "[1]", '{"r": "soon"}'])
@pytest.mark.parametrize("kind", ["lock", "leader"])
async def test_unreadable_readers_never_hold_the_lease(
    readers: str, kind: str
) -> None:
    """Reader state that does not read back counts as no readers."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["rwlock-x"] = Lease(
        metadata=ObjectMeta(
            name="rwlock-x",
            resourceVersion="1",
            annotations={
                _OWNER_ANNOTATION: _owner_value("rwlock:x"),
                _READERS_ANNOTATION: readers,
            },
        ),
        spec=LeaseSpec(leaseTransitions=1),
    )
    adapter = (
        _lock(cluster)
        if kind == "lock"
        else _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    )

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        acquired = await _take(adapter, "rwlock:x", "t")

    # Assert
    assert acquired


@pytest.mark.parametrize("readers", [json.dumps({"r": 1e12}), "active"])
async def test_waiting_writer_never_ends_a_leadership(readers: str) -> None:
    """A waiting writer leaves a leader's Lease and its metadata as they are."""
    # Arrange
    cluster = _Cluster()
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    metadata = {"readers": readers}
    await election.acquire_or_renew(
        name="leader:x", token="t", duration=DURATION, metadata=metadata
    )
    before = copy.deepcopy(cluster.leases)
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await rwlock.acquire_write(
            name="leader:x", token="w", duration=DURATION, intent=True
        )
    assert cluster.leases == before

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        record = await election.acquire_or_renew(
            name="leader:x", token="t", duration=DURATION, metadata=metadata
        )
        locked = await _lock(cluster).locked(name="leader:x")

    # Assert
    assert record.holder == "t"
    assert locked


@pytest.mark.parametrize("mode", ["read", "write"])
async def test_expired_leader_metadata_is_not_reader_state(mode: str) -> None:
    """A read-write lock takes a free leader Lease whatever its metadata."""
    # Arrange
    cluster = _Cluster()
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    await election.acquire_or_renew(
        name="leader:x",
        token="t",
        duration=DURATION,
        metadata={
            "readers": json.dumps({"r": 1e12}),
            "intents": json.dumps({"i": 1e12}),
        },
    )
    lease = cluster.leases["leader-x"]
    assert lease.spec
    assert lease.spec.renewTime
    lease.spec.renewTime -= timedelta(hours=1)
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        if mode == "read":
            granted = await rwlock.acquire_read(
                name="leader:x", token="w", duration=DURATION
            )
        else:
            granted = await rwlock.acquire_write(
                name="leader:x", token="w", duration=DURATION
            )

    # Assert
    assert granted is not None


def _lease_without_owner(
    annotations: dict[str, str], *, renewed: datetime
) -> Lease:
    """Return a Lease as 0.45 wrote it, with no owner annotation."""
    return Lease(
        metadata=ObjectMeta(
            name="leader-x", resourceVersion="1", annotations=annotations
        ),
        spec=LeaseSpec(
            holderIdentity="old",
            leaseDurationSeconds=10,
            acquireTime=renewed,
            renewTime=renewed,
            leaseTransitions=1,
        ),
    )


@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param({"readers": json.dumps({"r": 1e12})}, id="readers"),
        pytest.param({"intents": json.dumps({"i": 1e12})}, id="intents"),
        pytest.param(
            {"readers": json.dumps({"r": 1e12}), "pod": "a"}, id="with-other"
        ),
    ],
)
async def test_expired_leader_lease_without_owner_is_taken_over(
    metadata: dict[str, str],
) -> None:
    """A 0.45 leader's metadata named `readers` or `intents` holds nothing."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["leader-x"] = _lease_without_owner(
        {f"grelmicro.io/{key}": value for key, value in metadata.items()},
        renewed=datetime.now(UTC) - timedelta(hours=1),
    )
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))

    # Act
    acquired = await _take(election, "leader:x", "t")

    # Assert
    assert acquired


async def test_lease_without_owner_with_reader_state_is_still_held() -> None:
    """A 0.45 read-write lock's live readers still hold its Lease."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["leader-x"] = _lease_without_owner(
        {
            _READERS_ANNOTATION: json.dumps({"r": 1e12}),
            _INTENTS_ANNOTATION: json.dumps({}),
        },
        renewed=datetime.now(UTC) - timedelta(hours=1),
    )
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))

    # Act
    acquired = await _take(election, "leader:x", "t")

    # Assert
    assert not acquired


async def test_rwlock_lease_without_owner_keeps_its_readers() -> None:
    """A Lease written by a 0.45 read-write lock still counts its readers."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await rwlock.acquire_read(name="rwlock:x", token="r", duration=DURATION)
    metadata = cluster.leases["rwlock-x"].metadata
    assert metadata
    assert metadata.annotations
    del metadata.annotations[_OWNER_ANNOTATION]

    # Act
    grant = await rwlock.acquire_write(
        name="rwlock:x", token="w", duration=DURATION, intent=False
    )

    # Assert
    assert grant is None


@pytest.mark.parametrize("readers", ["primary", "[1]", '{"r": "soon"}'])
@pytest.mark.parametrize("owned", [True, False])
async def test_unreadable_reader_state_refuses_a_write(
    readers: str, *, owned: bool
) -> None:
    """On its own Lease, a read-write lock refuses reader state it cannot read."""
    # Arrange
    annotations = {_READERS_ANNOTATION: readers}
    if owned:
        annotations[_OWNER_ANNOTATION] = _owner_value("rwlock:x")
    cluster = _Cluster()
    cluster.leases["rwlock-x"] = Lease(
        metadata=ObjectMeta(
            name="rwlock-x", resourceVersion="1", annotations=annotations
        ),
        spec=LeaseSpec(leaseTransitions=1),
    )
    lock = ReadWriteLock(
        "x", backend=_on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    )

    # Act / Assert
    with pytest.raises(LockAcquireError):
        await lock.write.acquire(timeout=1)


@pytest.mark.parametrize("readers", ["primary", json.dumps({"r": 1e12})])
async def test_leader_metadata_never_blocks_a_read_write_lock(
    readers: str,
) -> None:
    """Leader metadata named `readers`, readable or not, is no reader state."""
    # Arrange
    cluster = _Cluster()
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    await election.acquire_or_renew(
        name="leader:x",
        token="t",
        duration=DURATION,
        metadata={"readers": readers},
    )
    lease = cluster.leases["leader-x"]
    assert lease.spec
    assert lease.spec.renewTime
    lease.spec.renewTime -= timedelta(hours=1)
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    grant = await rwlock.acquire_write(
        name="leader:x", token="w", duration=DURATION
    )

    # Assert
    assert grant is not None


async def test_read_write_lock_never_takes_a_lock_lease_with_its_token() -> (
    None
):
    """A read-write lock leaves a Lease a `Lock` holds, even with its token."""
    # Arrange
    cluster = _Cluster()
    lock = _on(cluster, KubernetesLockAdapter(namespace="d", prefix="rwlock-"))
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await lock.acquire(name="lock:x", token="t", duration=DURATION)
    before = copy.deepcopy(cluster.leases)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        grant = await rwlock.acquire_write(
            name="rwlock:lock:x", token="t", duration=DURATION, intent=False
        )
        read = await rwlock.acquire_read(
            name="rwlock:lock:x", token="t", duration=DURATION
        )
        downgraded = await rwlock.downgrade(
            name="rwlock:lock:x", token="t", duration=DURATION
        )

    # Assert
    assert (grant, read, downgraded) == (None, None, None)
    assert cluster.leases == before
    assert await lock.owned(name="lock:x", token="t")


async def test_election_with_an_empty_worker_never_leads_a_read_lease() -> None:
    """A Lease live readers hold is no leadership, even for the worker `""`."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await rwlock.acquire_read(name="leader:x", token="r", duration=DURATION)
    election = LeaderElection(
        "x",
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="",
    )

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        await election._try_acquire_or_renew(election._config)

    # Assert
    assert not election.is_leader()
    assert await rwlock.owned_read(name="leader:x", token="r")
    spec = cluster.leases["leader-x"].spec
    assert spec
    assert spec.holderIdentity is None


async def test_election_with_an_empty_worker_leads_on_memory() -> None:
    """The worker `""` still leads where nothing else holds the lock."""
    election = LeaderElection(
        "x", backend=MemoryLeaderElectionAdapter(), worker=""
    )

    await election._try_acquire_or_renew(election._config)

    assert election.is_leader()


async def test_record_nobody_holds_reads_as_before() -> None:
    """A collision record keeps the empty holder and equals a plain record."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await rwlock.acquire_read(name="leader:x", token="r", duration=DURATION)
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        record = await election.acquire_or_renew(
            name="leader:x", token="", duration=DURATION
        )

    # Assert
    assert record.holder == ""
    assert record == dataclasses.replace(record)
    assert type(record) is LeaderRecord
    assert "x00" not in repr(record)


async def test_deep_reader_state_refuses_a_write() -> None:
    """Reader state nested too deep to read refuses a write, as unreadable."""
    cluster = _Cluster()
    cluster.leases["rwlock-x"] = Lease(
        metadata=ObjectMeta(
            name="rwlock-x",
            resourceVersion="1",
            annotations={_READERS_ANNOTATION: DEEP},
        ),
        spec=LeaseSpec(leaseTransitions=1),
    )
    lock = ReadWriteLock(
        "x", backend=_on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    )

    with pytest.raises(LockAcquireError):
        await lock.write.acquire(timeout=1)


@pytest.mark.parametrize("error", [False, True])
async def test_election_that_loses_the_create_race_checks_the_owner(
    *, error: bool
) -> None:
    """A colliding name that loses the create race warns, as on any acquire."""
    # Arrange
    cluster = _Cluster()
    winner = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    loser = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))

    async def win() -> None:
        await winner.acquire_or_renew(
            name="leader:jobs:eu", token="pod-1", duration=DURATION
        )

    cluster.before_next_get = win

    # Act
    record = None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error" if error else "always")
        try:
            record = await loser.acquire_or_renew(
                name="leader:jobs/eu", token="pod-1", duration=DURATION
            )
        except Grelmicro047Warning as raised:
            refused = raised
        else:
            refused = None

    # Assert
    if error:
        assert refused is not None
    else:
        assert len(_future_warnings(caught)) == 1
        assert record is not None
        assert not _held_by(record, "pod-1")
        assert record.holder == ""


@pytest.mark.parametrize(
    ("first", "second"), [("jobs:eu", "jobs/eu"), ("jobs/eu", "jobs:eu")]
)
async def test_colliding_name_never_leads_with_the_same_worker(
    first: str, second: str
) -> None:
    """Two names on one Lease with one worker never both lead."""
    # Arrange
    cluster = _Cluster()
    leader = LeaderElection(
        first,
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="pod-1",
    )
    other = LeaderElection(
        second,
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="pod-1",
    )

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await leader._try_acquire_or_renew(leader._config)
        for _ in range(attempts := 2):
            await other._try_acquire_or_renew(other._config)
            await leader._try_acquire_or_renew(leader._config)

    # Assert
    assert leader.is_leader()
    assert not other.is_leader()
    assert len(_future_warnings(caught)) == attempts
    record = other.record
    assert record is not None
    assert record.holder == ""


async def _hold(
    primitive: str, adapter: Adapter, name: str, token: str
) -> None:
    """Make `name` hold its Lease with `token` as `primitive`."""
    match adapter:
        case KubernetesLockAdapter():
            assert await adapter.acquire(
                name=name, token=token, duration=DURATION
            )
        case KubernetesReadWriteLockAdapter() if primitive == "read":
            assert (
                await adapter.acquire_read(
                    name=name, token=token, duration=DURATION
                )
                is not None
            )
        case KubernetesReadWriteLockAdapter():
            assert await adapter.acquire_write(
                name=name, token=token, duration=DURATION, intent=False
            )
        case KubernetesLeaderElectionAdapter():
            record = await adapter.acquire_or_renew(
                name=name, token=token, duration=DURATION
            )
            assert record.holder == token


async def _acquire(
    primitive: str, adapter: Adapter, name: str, token: str
) -> bool:
    """Acquire as `primitive`, returning whether `name` now holds."""
    match adapter:
        case KubernetesLockAdapter():
            return (
                await adapter.acquire(name=name, token=token, duration=DURATION)
                is not None
            )
        case KubernetesReadWriteLockAdapter() if primitive == "read":
            return (
                await adapter.acquire_read(
                    name=name, token=token, duration=DURATION
                )
                is not None
            )
        case KubernetesReadWriteLockAdapter():
            return (
                await adapter.acquire_write(
                    name=name,
                    token=token,
                    duration=DURATION,
                    intent=primitive == "intent",
                )
                is not None
            )
        case KubernetesLeaderElectionAdapter():
            record = await adapter.acquire_or_renew(
                name=name, token=token, duration=DURATION
            )
            return _held_by(record, token)


async def _release(
    primitive: str, adapter: Adapter, name: str, token: str
) -> bool:
    """Release as `primitive`, returning whether anything was released."""
    match adapter:
        case KubernetesReadWriteLockAdapter() if primitive == "read":
            return await adapter.release_read(name=name, token=token)
        case KubernetesReadWriteLockAdapter() if primitive == "downgrade":
            return (
                await adapter.downgrade(
                    name=name, token=token, duration=DURATION
                )
                is not None
            )
        case KubernetesReadWriteLockAdapter() if primitive == "intent":
            return await adapter.cancel_intent(name=name, token=token)
        case KubernetesReadWriteLockAdapter():
            return await adapter.release_write(name=name, token=token)
        case _:
            return await adapter.release(name=name, token=token)


async def _owned(
    primitive: str, adapter: Adapter, name: str, token: str
) -> bool:
    """Return whether `name` reports that `token` holds it."""
    match adapter:
        case KubernetesLockAdapter():
            return await adapter.owned(name=name, token=token)
        case KubernetesReadWriteLockAdapter() if primitive == "read":
            return await adapter.owned_read(name=name, token=token)
        case KubernetesReadWriteLockAdapter():
            return await adapter.owned_write(name=name, token=token)
        case KubernetesLeaderElectionAdapter():
            # An election reports leadership from its acquire only.
            return False


MATRIX_PRIMITIVES = {
    "lock": (KubernetesLockAdapter, "lock", "lock"),
    "read": (KubernetesReadWriteLockAdapter, "rwlock", "read"),
    "write": (KubernetesReadWriteLockAdapter, "rwlock", "write"),
    "leader": (KubernetesLeaderElectionAdapter, "leader", "leader"),
}
"""Each primitive, as its adapter, its name segment and how it holds."""


@pytest.mark.parametrize("filter_", ["always", "error"])
@pytest.mark.parametrize("same_worker", [True, False], ids=["same", "other"])
@pytest.mark.parametrize(
    ("primitive", "operation"),
    [
        ("lock", "acquire"),
        ("lock", "renew"),
        ("lock", "release"),
        ("read", "acquire"),
        ("read", "renew"),
        ("read", "release"),
        ("write", "acquire"),
        ("write", "renew"),
        ("write", "intent"),
        ("write", "release"),
        ("write", "downgrade"),
        ("write", "cancel-intent"),
        ("leader", "acquire"),
        ("leader", "renew"),
        ("leader", "release"),
    ],
)
async def test_colliding_name_never_touches_the_lease(
    primitive: str,
    operation: str,
    filter_: Literal["always", "error"],
    *,
    same_worker: bool,
) -> None:
    """A name that collides with the holder's changes nothing and holds nothing."""
    # Arrange
    make, word, holds = MATRIX_PRIMITIVES[primitive]
    cluster = _Cluster()
    holder = _on(cluster, make(namespace="d"))
    other = _on(cluster, make(namespace="d"))
    first, second = f"{word}:jobs:eu", f"{word}:jobs/eu"
    token = "pod-1"
    await _hold(holds, holder, first, token)
    if operation == "cancel-intent":
        # The holder also reads, and waits to write under the same token.
        await _release("write", holder, first, token)
        await _hold("read", holder, first, "r")
        assert not await _acquire("intent", holder, first, token)
    theirs = token if same_worker else "pod-2"
    before = copy.deepcopy(cluster.leases)

    # Act
    held = False
    released = False
    with warnings.catch_warnings(record=True):
        warnings.simplefilter(filter_, Grelmicro047Warning)
        try:
            match operation:
                case "acquire" | "intent":
                    kind = "intent" if operation == "intent" else holds
                    held = await _acquire(kind, other, second, theirs)
                case "renew":
                    held = await _acquire(holds, other, second, theirs)
                    held = held or await _acquire(holds, other, second, theirs)
                case "release":
                    released = await _release(holds, other, second, theirs)
                case "downgrade":
                    released = await _release(
                        "downgrade", other, second, theirs
                    )
                case _:
                    released = await _release("intent", other, second, theirs)
        except Grelmicro047Warning:
            assert filter_ == "error"
            assert operation in {"acquire", "intent", "renew"}

    # Assert
    assert cluster.leases == before
    assert not held
    assert not released
    assert not await _owned(holds, other, second, theirs)


def _rwlock_lease_045(*, reader: bool) -> Lease:
    """Return a Lease a 0.45 read-write lock holds, without the annotation."""
    now = datetime.now(tz=UTC)
    return Lease(
        metadata=ObjectMeta(
            name="rwlock-jobs-eu",
            resourceVersion="1",
            annotations={
                _READERS_ANNOTATION: json.dumps(
                    {"old": (now + DURATION).timestamp()} if reader else {}
                ),
                _INTENTS_ANNOTATION: json.dumps({}),
            },
        ),
        spec=LeaseSpec(
            holderIdentity=None if reader else "old",
            leaseDurationSeconds=None if reader else 10,
            acquireTime=None if reader else now,
            renewTime=None if reader else now,
            leaseTransitions=1,
        ),
    )


@pytest.mark.parametrize("name", ["rwlock:jobs:eu", "rwlock:jobs/eu"])
@pytest.mark.parametrize(
    ("reader", "operation"),
    [(True, "read"), (True, "intent"), (False, "intent")],
    ids=["reader-read", "reader-intent", "writer-intent"],
)
async def test_live_lease_of_045_keeps_no_name(
    name: str, operation: str, *, reader: bool
) -> None:
    """Joining or waiting on a 0.45 holder's Lease writes no name on it."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["rwlock-jobs-eu"] = _rwlock_lease_045(reader=reader)
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        if operation == "read":
            assert (
                await adapter.acquire_read(
                    name=name, token="new", duration=DURATION
                )
                is not None
            )
        else:
            assert (
                await adapter.acquire_write(
                    name=name, token="new", duration=DURATION, intent=True
                )
                is None
            )

    # Assert
    metadata = cluster.leases["rwlock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert _OWNER_ANNOTATION not in metadata.annotations
    if reader:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            if operation == "intent":
                assert await adapter.cancel_intent(name=name, token="new")
            assert await adapter.acquire_read(
                name="rwlock:jobs:eu", token="r46", duration=DURATION
            )
            assert await adapter.release_read(
                name="rwlock:jobs:eu", token="r46"
            )


def _rwlock_lease_045_held_by(holding: str) -> Lease:
    """Return a 0.45 read-write lock Lease with one live reader, writer or intent."""
    if holding == "writer":
        return _rwlock_lease_045(reader=False)
    lease = _rwlock_lease_045(reader=True)
    if holding == "intent":
        assert lease.metadata
        assert lease.metadata.annotations
        annotations = lease.metadata.annotations
        annotations[_INTENTS_ANNOTATION] = annotations[_READERS_ANNOTATION]
        annotations[_READERS_ANNOTATION] = json.dumps({})
    return lease


@pytest.mark.parametrize("holding", ["reader", "writer", "intent"])
@pytest.mark.parametrize("primitive", list(MATRIX_PRIMITIVES))
async def test_every_primitive_respects_a_live_lease_of_045(
    primitive: str, holding: str
) -> None:
    """A live 0.45 read-write lock Lease is held for every 0.46 primitive.

    The read-write lock keeps its own rules: a reader joins a reader, and a
    writer passes a waiting writer. No primitive writes its name on the
    Lease.
    """
    # Arrange
    make, _word, holds = MATRIX_PRIMITIVES[primitive]
    cluster = _Cluster()
    cluster.leases["rwlock-jobs-eu"] = _rwlock_lease_045_held_by(holding)
    before = copy.deepcopy(cluster.leases)
    adapter = _on(cluster, make(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        held = await _acquire(holds, adapter, "rwlock:jobs:eu", "new")
        locked = await _lock(cluster).locked(name="rwlock:jobs:eu")

    # Assert
    assert held == (
        (primitive, holding) in {("read", "reader"), ("write", "intent")}
    )
    assert locked
    metadata = cluster.leases["rwlock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert _OWNER_ANNOTATION not in metadata.annotations
    if primitive in {"lock", "leader"}:
        assert cluster.leases == before


EXPIRY = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
"""The instant the Lease of `_lease_at_expiry` expires."""

TAKEN_OVER = 2
"""The fencing token of the first take after the Lease's one transition."""


def _lease_at_expiry(holding: str) -> Lease:
    """Return a Lease whose holder, reader or waiting writer expires at `EXPIRY`.

    The `vacant` Lease has no holder but a renewal that lasts past `EXPIRY`,
    as a release leaves it.
    """
    expired = json.dumps({"old": EXPIRY.timestamp()})
    held = holding == "holder"
    renewed = {"holder": EXPIRY - DURATION, "vacant": EXPIRY}.get(holding)
    return Lease(
        metadata=ObjectMeta(
            name="x",
            resourceVersion="1",
            annotations={
                _OWNER_ANNOTATION: _owner_value(
                    "rwlock:x" if not held else "x"
                ),
                _READERS_ANNOTATION: expired if holding == "reader" else "{}",
                _INTENTS_ANNOTATION: expired if holding == "intent" else "{}",
            },
        ),
        spec=LeaseSpec(
            holderIdentity="old" if held else None,
            leaseDurationSeconds=None if renewed is None else 10,
            acquireTime=renewed,
            renewTime=renewed,
            leaseTransitions=1,
        ),
    )


class _AtExpiry(datetime):
    """A clock that always reads `EXPIRY`."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:  # noqa: ARG003
        return cls.fromtimestamp(EXPIRY.timestamp(), tz=UTC)


@pytest.mark.parametrize("holding", ["holder", "reader", "intent", "vacant"])
@pytest.mark.parametrize(
    "operation",
    ["free", "locked", "acquire", "release", "owned", "leader", "write"],
)
async def test_lease_at_its_exact_expiry_is_free_everywhere(
    monkeypatch: pytest.MonkeyPatch, operation: str, holding: str
) -> None:
    """At the instant it expires, every operation reads the Lease as free.

    So does a Lease with no holder whose renewal still lasts.
    """
    # Arrange
    monkeypatch.setattr("grelmicro.coordination.kubernetes.datetime", _AtExpiry)
    cluster = _Cluster()
    cluster.leases["x"] = _lease_at_expiry(holding)
    lock = _lock(cluster)
    election = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        match operation:
            case "free":
                outcome: object = _free(cluster.leases["x"], EXPIRY)
            case "locked":
                outcome = not await lock.locked(name="x")
            case "acquire":
                outcome = await lock.acquire(
                    name="x", token="new", duration=DURATION
                )
            case "release":
                outcome = not await lock.release(name="x", token="old")
            case "owned":
                outcome = not await lock.owned(name="x", token="old")
            case "leader":
                record = await election.acquire_or_renew(
                    name="x", token="new", duration=DURATION
                )
                outcome = _held_by(record, "new")
            case _:
                grant = await rwlock.acquire_write(
                    name="x", token="new", duration=DURATION
                )
                outcome = (
                    grant is not None and grant.fencing_token == TAKEN_OVER
                )

    # Assert
    assert outcome == (TAKEN_OVER if operation == "acquire" else True)


@pytest.mark.parametrize("refusal", SHARED_REFUSALS)
async def test_shared_lease_error_ends_leadership_before_it_raises(
    refusal: Callable[[str], Exception],
) -> None:
    """A refused renewal leaves no leadership for a guard to pass on."""
    # Arrange
    cluster = _Cluster()
    election = _leader(cluster, "jobs:eu")
    await election._try_acquire_or_renew(election._config)
    assert election.is_leader()
    backend = election.backend
    assert isinstance(backend, KubernetesLeaderElectionAdapter)
    backend.acquire_or_renew = AsyncMock(  # type: ignore[method-assign]
        side_effect=refusal("shared")
    )

    # Act
    with pytest.raises(REFUSED):
        await election._try_acquire_or_renew(election._config)

    # Assert
    assert not election.is_leader()


async def test_writer_never_names_a_lease_another_writer_waits_on() -> None:
    """A writer that takes a 0.45 Lease another writer waits on writes no name."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["rwlock-jobs-eu"] = _rwlock_lease_045(reader=True)
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    waiting = await adapter.acquire_write(
        name="rwlock:jobs:eu", token="a", duration=DURATION, intent=True
    )
    assert waiting is None
    assert await adapter.release_read(name="rwlock:jobs:eu", token="old")

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        grant = await adapter.acquire_write(
            name="rwlock:jobs/eu", token="b", duration=DURATION, intent=False
        )

    # Assert
    assert grant is not None
    metadata = cluster.leases["rwlock-jobs-eu"].metadata
    assert metadata
    assert metadata.annotations
    assert _OWNER_ANNOTATION not in metadata.annotations
    assert await adapter.cancel_intent(name="rwlock:jobs:eu", token="a")


async def test_lock_with_a_waiting_writer_reads_as_locked() -> None:
    """`locked()` counts a waiting writer, as acquire does."""
    # Arrange
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    lock = _on(cluster, KubernetesLockAdapter(namespace="d", prefix="rwlock-"))
    await rwlock.acquire_read(
        name="rwlock:lock:jobs", token="r", duration=DURATION
    )
    await rwlock.acquire_write(
        name="rwlock:lock:jobs", token="w", duration=DURATION, intent=True
    )
    await rwlock.release_read(name="rwlock:lock:jobs", token="r")

    # Act
    locked = await lock.locked(name="lock:jobs")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        acquired = await lock.acquire(
            name="lock:jobs", token="t", duration=DURATION
        )

    # Assert
    assert locked
    assert acquired is None


async def test_reader_state_sits_in_one_annotation() -> None:
    """A read-write lock keeps its readers in one annotation only."""
    cluster = _Cluster()
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    await rwlock.acquire_read(name="rwlock:x", token="r", duration=DURATION)

    metadata = cluster.leases["rwlock-x"].metadata
    assert metadata
    assert metadata.annotations
    assert "coordination.grelmicro.io/readers" not in metadata.annotations


async def test_every_pattern_on_one_backend_never_warns() -> None:
    """A lock, a task lock, a read-write lock and an election never meet."""
    # Arrange
    cluster = _Cluster()
    lock = _lock(cluster)
    rwlock = _on(cluster, KubernetesReadWriteLockAdapter(namespace="default"))
    election = _on(
        cluster, KubernetesLeaderElectionAdapter(namespace="default")
    )
    task_lock = TaskLock("jobs", min_hold_duration=timedelta(seconds=1))

    # Act
    caught = [
        await _turn(lock, Lock("jobs")._lock_name),
        await _turn(lock, task_lock._key),
        await _turn(rwlock, ReadWriteLock("jobs")._lock_name),
        await _turn(election, LeaderElection("jobs")._lock_name),
    ]

    # Assert
    assert caught == [[], [], [], []]
    assert set(cluster.leases) == {
        "lock-jobs",
        "tasklock-jobs",
        "rwlock-jobs",
        "leader-jobs",
    }


async def test_message_category() -> None:
    """The warning is given under the 0.47.0 category itself."""
    assert COLLIDING_LEASE_NAME.category is Grelmicro047Warning


async def test_election_ends_and_wakes_its_waiters_on_a_promoted_warning() -> (
    None
):
    """A promoted warning ends the election, and a waiter gets it too."""
    # Arrange
    cluster = _Cluster()
    await _take(
        _on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        "leader:jobs:eu",
    )
    election = LeaderElection(
        "jobs/eu",
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
    )

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        waiter = asyncio.create_task(election.wait_for_leader())
        await asyncio.sleep(0)
        with pytest.raises(Grelmicro047Warning):
            async with asyncio.timeout(5):
                await election()
        async with asyncio.timeout(5):
            with pytest.raises(CoordinationError) as raised:
                await waiter
        assert isinstance(raised.value.__cause__, Grelmicro047Warning)

    # Assert: a waiter that starts after the run ended waits for the next.
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await election.wait_for_leader()


async def test_colliding_election_with_the_same_worker_leaves_the_leader() -> (
    None
):
    """The election that ends on a shared Lease never releases the leader's."""
    # Arrange
    cluster = _Cluster()
    leader = LeaderElection(
        "jobs:eu",
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="pod-1",
        retry_interval=0.5,
        backend_timeout=1,
    )
    other = LeaderElection(
        "jobs/eu",
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        worker="pod-1",
        retry_interval=0.05,
        backend_timeout=1,
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with asyncio.TaskGroup() as group:
            running = group.create_task(leader())
            async with asyncio.timeout(5):
                await leader.wait_for_leader()

            # Act
            with pytest.raises(Grelmicro047Warning):
                async with asyncio.timeout(5):
                    await other()
            held = cluster.leases["leader-jobs-eu"].spec
            await asyncio.sleep(1.2)

            # Assert
            assert held
            assert held.holderIdentity == "pod-1"
            assert leader.is_leader()
            renewed = cluster.leases["leader-jobs-eu"].spec
            assert renewed
            assert renewed.renewTime != held.renewTime
            running.cancel()


async def test_restarted_election_forgets_the_last_crash() -> None:
    """After a crash, a new run starts clean, and its waiters lead."""
    # Arrange
    election = LeaderElection(
        "jobs",
        backend=MemoryLeaderElectionAdapter(),
        retry_interval=0.05,
        backend_timeout=1,
    )
    real_update = election._update_state
    election._update_state = _crash  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="boom"):
        async with asyncio.timeout(5):
            await election()
    election._update_state = real_update  # type: ignore[method-assign]

    # Act
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0.05)
    assert not waiter.done()
    async with asyncio.TaskGroup() as group:
        running = group.create_task(election())
        async with asyncio.timeout(5):
            await waiter
        running.cancel()

    # Assert
    assert waiter.exception() is None


async def test_waiter_keeps_waiting_through_an_ordinary_crash() -> None:
    """An ordinary crash keeps waiters waiting, as in 0.45, until a restart."""
    # Arrange
    election = LeaderElection(
        "jobs",
        backend=MemoryLeaderElectionAdapter(),
        retry_interval=0.05,
        backend_timeout=1,
    )
    real_update = election._update_state
    election._update_state = _crash  # type: ignore[method-assign]
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)

    # Act
    with pytest.raises(RuntimeError, match="boom"):
        async with asyncio.timeout(5):
            await election()
    await asyncio.sleep(0.05)
    still_waiting = not waiter.done()
    election._update_state = real_update  # type: ignore[method-assign]
    async with asyncio.TaskGroup() as group:
        running = group.create_task(election())
        async with asyncio.timeout(5):
            await waiter
        running.cancel()

    # Assert
    assert still_waiting
    assert waiter.exception() is None


async def test_waiter_gets_the_shared_lease_failure() -> None:
    """A shared Lease that ends the loop wakes the waiters with it."""
    # Arrange
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    adapter.acquire_or_renew = AsyncMock(
        side_effect=_shared_lease_error("shared")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)

    # Act
    with pytest.raises(SettingsValidationError):
        async with asyncio.timeout(5):
            await election()

    # Assert
    async with asyncio.timeout(5):
        with pytest.raises(CoordinationError) as raised:
            await waiter
    assert _is_shared_lease(raised.value.__cause__)
    other = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)
    assert not other.done()
    other.cancel()


@pytest.mark.parametrize("cleanup", [0, 0.05], ids=["quick", "slow"])
async def test_lead_repeat_gets_the_failure_of_the_run_it_led_in(
    cleanup: float,
) -> None:
    """A run that ends on a shared Lease while leading ends `lead` too."""
    # Arrange
    backend = MemoryLeaderElectionAdapter()
    election = LeaderElection(
        "jobs", backend=backend, retry_interval=0.05, backend_timeout=1
    )
    leading = asyncio.Event()

    async def work() -> None:
        leading.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(cleanup)

    # Act
    async with backend, asyncio.timeout(5):
        running = asyncio.create_task(election())
        lead = asyncio.create_task(election.lead(work, repeat=True))
        await leading.wait()
        backend.acquire_or_renew = AsyncMock(  # type: ignore[method-assign]
            side_effect=_shared_lease_error("shared")
        )
        await asyncio.wait({running, lead})

    # Assert
    assert isinstance(running.exception(), SettingsValidationError)
    failure = lead.exception()
    assert isinstance(failure, CoordinationError)
    assert _is_shared_lease(failure.__cause__)


async def test_restart_keeps_the_failure_of_the_run_that_ended() -> None:
    """A run that starts does not erase the failure of the run before it."""
    # Arrange
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    refusal = _shared_lease_error("shared")
    adapter.acquire_or_renew = AsyncMock(side_effect=refusal)
    election = LeaderElection("jobs", backend=adapter)
    with pytest.raises(SettingsValidationError):
        await election()
    gate = asyncio.Event()

    async def blocked(**_kwargs: object) -> None:
        await gate.wait()

    adapter.acquire_or_renew = AsyncMock(side_effect=blocked)

    # Act
    restarted = asyncio.create_task(election())
    await asyncio.sleep(0.01)

    # Assert
    assert election._failure is not None
    assert election._failure[1] is refusal
    restarted.cancel()
    with suppress(asyncio.CancelledError):
        await restarted


def test_waiter_never_gets_a_system_exit() -> None:
    """An exit that ends the loop is not kept for the waiters."""
    # Arrange
    adapter = KubernetesLeaderElectionAdapter(namespace="d")
    election = LeaderElection("jobs", backend=adapter)

    async def leave(**_kwargs: object) -> None:
        raise SystemExit(3)

    election._update_state = leave  # type: ignore[method-assign]

    async def run() -> None:
        _on(_Cluster(), adapter)
        await election()

    # Act
    with pytest.raises(SystemExit):
        asyncio.run(run())

    # Assert
    assert election._failure is None


async def test_each_waiter_gets_its_own_error() -> None:
    """Two waiters get two errors, both chained to the one that ended the loop."""
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    adapter.acquire_or_renew = AsyncMock(
        side_effect=_shared_lease_error("shared")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiters = [
        asyncio.create_task(election.wait_for_leader()) for _ in range(2)
    ]
    await asyncio.sleep(0)

    with pytest.raises(SettingsValidationError):
        await election()
    errors = [
        error
        for error in await asyncio.gather(*waiters, return_exceptions=True)
        if isinstance(error, CoordinationError)
    ]

    assert len(errors) == len(waiters)
    assert errors[0] is not errors[1]
    assert errors[0].__cause__ is errors[1].__cause__


async def _crash(**_kwargs: object) -> None:
    """Fail as a broken state update would."""
    msg = "boom"
    raise RuntimeError(msg)


async def test_election_ends_and_wakes_its_waiters_on_the_refusal() -> None:
    """The 0.47.0 refusal of a shared Lease ends the election like the warning."""
    # Arrange
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    adapter.acquire_or_renew = AsyncMock(
        side_effect=_shared_lease_error("shared Lease")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)

    # Act
    with pytest.raises(SettingsValidationError):
        async with asyncio.timeout(5):
            await election()

    # Assert
    async with asyncio.timeout(5):
        with pytest.raises(CoordinationError) as raised:
            await waiter
    assert _is_shared_lease(raised.value.__cause__)


@pytest.mark.parametrize(
    "error",
    [
        Grelmicro047Warning("another change"),
        SettingsValidationError("another setting"),
    ],
    ids=["future-warning", "settings-error"],
)
async def test_election_retries_on_other_errors(error: Exception) -> None:
    """Only a shared Lease ends an election, other errors retry."""
    # Arrange
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    failing = AsyncMock(side_effect=error)
    adapter.acquire_or_renew = failing
    election = LeaderElection(
        "jobs", backend=adapter, retry_interval=0.01, backend_timeout=1
    )

    # Act
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.3):
            await election()

    # Assert
    assert failing.await_count > 1


PINNED = {
    "lock:simple": "lock-simple",
    "lock:jobs:eu": "lock-jobs-eu",
    "lock:jobs/eu": "lock-jobs-eu",
    "lock:jobs.eu": "lock-jobs-eu",
    "lock:Jobs-EU": "lock-jobs-eu",
    "lock:users:42": "lock-users-42",
    "lock:payments/eu": "lock-payments-eu",
    "lock:a--b": "lock-a-b",
    "lock:A_B.c/D": "lock-a-b-c-d",
    "tasklock:nightly": "tasklock-nightly",
    "rwlock:orders": "rwlock-orders",
    "leader:jobs:eu": "leader-jobs-eu",
    "election:my-service": "election-my-service",
    "UPPER_CASE": "upper-case",
    "---leading-trailing---": "leading-trailing",
    "lock:" + "a" * 300: "lock-" + "a" * 248,
}
"""Lease names as 0.45 builds them, with no prefix."""


def _lease_045(name: str) -> str:
    """Build a Lease name exactly as 0.45 does."""
    sanitized = re.sub(r"[^a-z0-9-]", "-", name.lower())
    sanitized = re.sub(r"-{2,}", "-", sanitized)
    return sanitized[:253].strip("-")


async def _lease_of(adapter: Adapter, name: str) -> str:
    """Return the Lease name `adapter` takes for the backend name `name`."""
    cluster = _Cluster()
    _on(cluster, adapter)
    await _take(adapter, name)
    (lease,) = cluster.leases
    return lease


@pytest.mark.parametrize(
    "make",
    [
        KubernetesLockAdapter,
        KubernetesReadWriteLockAdapter,
        KubernetesLeaderElectionAdapter,
    ],
)
@pytest.mark.parametrize(("name", "lease"), PINNED.items())
async def test_lease_names_stay_as_they_are(
    make: Callable[..., Adapter], name: str, lease: str
) -> None:
    """Every adapter takes the same Lease as 0.45, with and without a prefix."""
    adapter = make(namespace="default")
    prefixed = make(namespace="default", prefix="myapp-")

    assert await _lease_of(adapter, name) == lease
    assert await _lease_of(prefixed, name) == _lease_045(f"myapp-{name}")


_NAME_CHARS = st.sampled_from("abcXYZ019-._:/ !@")


@given(
    name=st.text(_NAME_CHARS, min_size=1, max_size=300).filter(
        lambda name: _lease_045(name) != ""
    ),
    prefix=st.sampled_from(["", "myapp-", "App:"]),
)
def test_any_lease_name_stays_as_it_is(name: str, prefix: str) -> None:
    """Any name and prefix reach the Lease 0.45 reaches."""
    adapter = KubernetesLockAdapter(namespace="pinned", prefix=prefix)

    lease = asyncio.run(_lease_of(adapter, name))

    assert lease == _lease_045(f"{prefix}{name}")


@pytest.mark.integration
@pytest.mark.timeout(60, func_only=True)
@pytest.mark.xdist_group("k3s")
async def test_two_processes_see_the_collision_on_a_cluster(
    k3s_kubeconfig: str,
) -> None:
    """A second adapter reads the first one's name off the Lease and warns."""
    # Arrange
    suffix = uuid4().hex
    first = KubernetesLockAdapter(
        namespace="default", kubeconfig=k3s_kubeconfig
    )
    second = KubernetesLockAdapter(
        namespace="default", kubeconfig=k3s_kubeconfig
    )
    async with first, second:
        token = uuid4().hex
        await first.acquire(
            name=f"lock:jobs:{suffix}",
            token=token,
            duration=timedelta(seconds=30),
        )

        # Act
        with pytest.warns(Grelmicro047Warning, match=f"lock-jobs-{suffix}"):
            fence = await second.acquire(
                name=f"lock:Jobs/{suffix.upper()}",
                token=uuid4().hex,
                duration=timedelta(seconds=30),
            )
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            renewed = await first.acquire(
                name=f"lock:jobs:{suffix}",
                token=token,
                duration=timedelta(seconds=30),
            )
            await first.release(name=f"lock:jobs:{suffix}", token=token)

    # Assert
    assert fence is None
    assert renewed is not None


def test_a_holder_at_its_exact_expiry_is_not_live() -> None:
    """`_free` agrees with the takeover check: expiry at `now` is expired."""
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    from grelmicro.coordination import kubernetes  # noqa: PLC0415

    now = datetime(2026, 1, 1, tzinfo=UTC)
    lease = kubernetes.Lease(
        metadata=kubernetes.ObjectMeta(name="x"),
        spec=kubernetes.LeaseSpec(
            holderIdentity="pod-1",
            renewTime=now - timedelta(seconds=10),
            leaseDurationSeconds=10,
        ),
    )

    assert kubernetes._free(lease, now)


def test_only_the_refusal_reads_as_a_shared_lease() -> None:
    """A `SettingsValidationError` of its own is never the shared-Lease refusal."""
    assert _is_shared_lease(_shared_lease_error("shared"))
    assert _is_shared_lease(_shared_lease_warning("shared"))
    assert not _is_shared_lease(Grelmicro047Warning("shared"))
    assert not _is_shared_lease(SettingsValidationError("shared"))
    assert not _is_shared_lease(ValueError("shared"))
    assert not _is_shared_lease(None)


async def test_own_settings_error_is_never_taken_for_the_refusal() -> None:
    """A backend or body raising its own `SettingsValidationError` keeps 0.45 behavior."""
    # Arrange
    cluster = _Cluster()
    adapter = _lock(cluster)
    lock = Lock("jobs", backend=adapter)
    election = _leader(cluster, "leader")
    election_backend = election.backend
    assert isinstance(election_backend, KubernetesLeaderElectionAdapter)
    own = SettingsValidationError("own")
    real_acquire = adapter.acquire

    # Act / Assert
    adapter.acquire = AsyncMock(side_effect=own)  # type: ignore[method-assign]
    with pytest.raises(LockAcquireError) as acquired:
        await lock.acquire_nowait()
    assert acquired.value.__cause__ is own
    adapter.acquire = real_acquire  # type: ignore[method-assign]
    await lock.acquire()
    adapter.acquire = AsyncMock(side_effect=own)  # type: ignore[method-assign]
    with pytest.raises(LockExtendError) as extended:
        await lock.extend()
    assert extended.value.__cause__ is own
    adapter.acquire = real_acquire  # type: ignore[method-assign]
    assert await lock.owned()
    election_backend.acquire_or_renew = AsyncMock(  # type: ignore[method-assign]
        side_effect=own
    )
    await election._try_acquire_or_renew(election._config)
    assert election._failure is None

    async def body() -> None:
        async with lock.hold(timeout=1, auto_extend=True):
            raise own

    await lock.release()
    with pytest.raises(SettingsValidationError) as raised:
        await body()
    assert raised.value is own


class _Contended(KubernetesReadWriteLockAdapter):
    """Loses every write of an extension while `conflicts`, as busy readers do.

    It counts the releases that reach the backend.
    """

    conflicts = False
    refused = False
    releases = 0

    async def _write(self, *args: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        if self.refused:
            msg = "shared"
            raise _shared_lease_error(msg)
        if self.conflicts:
            return False
        return await super()._write(*args, **kwargs)

    async def release_read(self, *, name: str, token: str) -> bool:
        self.releases += 1
        return await super().release_read(name=name, token=token)

    async def release_write(self, *, name: str, token: str) -> bool:
        self.releases += 1
        return await super().release_write(name=name, token=token)


@pytest.mark.integration
@pytest.mark.timeout(60, func_only=True)
@pytest.mark.xdist_group("k3s")
@pytest.mark.parametrize("mode", ["read", "write"])
async def test_lost_extension_still_releases_at_exit_on_a_cluster(
    k3s_kubeconfig: str, mode: str
) -> None:
    """An extension lost to write races still releases by its token at exit.

    The other side then takes the lock at once.
    """
    # Arrange
    other = "write" if mode == "read" else "read"
    async with _Contended(
        namespace="default", kubeconfig=k3s_kubeconfig
    ) as adapter:
        rwlock = ReadWriteLock(
            f"lost-{uuid4().hex[:8]}", backend=adapter, lease_duration=30
        )
        side = getattr(rwlock, mode)

        # Act
        async def hold() -> None:
            async with side:
                adapter.conflicts = True
                with pytest.raises(LockNotOwnedError):
                    await side.extend()
                adapter.conflicts = False

        await hold()
        released = adapter.releases
        async with asyncio.timeout(3), getattr(rwlock, other):
            pass

    # Assert
    assert released == 1


@pytest.mark.integration
@pytest.mark.timeout(60, func_only=True)
@pytest.mark.xdist_group("k3s")
@pytest.mark.parametrize("mode", ["read", "write"])
async def test_refused_extension_never_releases_at_exit_on_a_cluster(
    k3s_kubeconfig: str, mode: str
) -> None:
    """An extension refused for a shared Lease forgets the lease at once."""
    # Arrange
    async with _Contended(
        namespace="default", kubeconfig=k3s_kubeconfig
    ) as adapter:
        rwlock = ReadWriteLock(
            f"refused-{uuid4().hex[:8]}", backend=adapter, lease_duration=30
        )
        side = getattr(rwlock, mode)

        # Act
        async def hold() -> None:
            async with side:
                adapter.refused = True
                with pytest.raises(LockNotOwnedError):
                    await side.extend()
                adapter.refused = False

        with pytest.raises(LockNotOwnedError):
            await hold()

    # Assert
    assert adapter.releases == 0


@pytest.mark.parametrize("kind", ["lock", "task"])
async def test_ordinary_lost_extension_keeps_main_behavior(kind: str) -> None:
    """A lease lost without a refusal asks the backend again and releases at exit."""
    # Arrange
    backend = MemoryLockAdapter()
    lock: Lock | TaskLock = (
        Lock("jobs", backend=backend)
        if kind == "lock"
        else TaskLock(
            "jobs",
            backend=backend,
            min_hold_duration=timedelta(milliseconds=1),
        )
    )
    real_acquire = backend.acquire
    release = AsyncMock(side_effect=backend.release)
    backend.release = release  # type: ignore[method-assign]

    # Act / Assert
    async with backend, lock:
        backend.acquire = AsyncMock(return_value=None)  # type: ignore[method-assign]
        with pytest.raises(LockNotOwnedError):
            await lock.extend()
        asked = AsyncMock(side_effect=real_acquire)
        backend.acquire = asked  # type: ignore[method-assign]
        await lock.extend()
        assert asked.await_count == 1
        # Past the minimum hold, leaving releases rather than re-acquires.
        await asyncio.sleep(0.01)
    assert release.await_count == 1


def _held_lease_045(lease_name: str, holder: str) -> Lease:
    """Return a Lease 0.45 wrote, held live by `holder`, without the annotation."""
    now = datetime.now(tz=UTC)
    return Lease(
        metadata=ObjectMeta(name=lease_name, resourceVersion="1"),
        spec=LeaseSpec(
            holderIdentity=holder,
            leaseDurationSeconds=10,
            acquireTime=now,
            renewTime=now,
            leaseTransitions=1,
        ),
    )


def _read_lease_045(lease_name: str, reader: str) -> Lease:
    """Return a Lease 0.45 wrote, read live by `reader`, without the annotation."""
    now = datetime.now(tz=UTC)
    return Lease(
        metadata=ObjectMeta(
            name=lease_name,
            resourceVersion="1",
            annotations={
                _READERS_ANNOTATION: json.dumps(
                    {reader: (now + DURATION).timestamp()}
                ),
                _INTENTS_ANNOTATION: json.dumps({}),
            },
        ),
        spec=LeaseSpec(leaseTransitions=1),
    )


async def _renew(adapter: Adapter, name: str, *, read: bool) -> bool:
    """Renew the lease of the worker `pod-0` on `name`, returning if held."""
    if read:
        assert isinstance(adapter, KubernetesReadWriteLockAdapter)
        generation = await adapter.acquire_read(
            name=name, token="pod-0", duration=DURATION
        )
        return generation is not None
    return await _take(adapter, name, "pod-0")


@pytest.mark.parametrize(
    ("make", "word", "read"),
    [
        (KubernetesLockAdapter, "lock", False),
        (KubernetesReadWriteLockAdapter, "rwlock", False),
        (KubernetesReadWriteLockAdapter, "rwlock", True),
        (KubernetesLeaderElectionAdapter, "leader", False),
    ],
    ids=["lock", "writer", "reader", "leader"],
)
async def test_first_name_to_renew_a_lease_of_045_claims_it(
    make: Callable[..., Adapter], word: str, *, read: bool
) -> None:
    """The first name to renew a live 0.45 Lease writes its name on it.

    A colliding name with the same worker is then refused and warns.
    """
    # Arrange
    cluster = _Cluster()
    lease_name = f"{word}-jobs-eu"
    cluster.leases[lease_name] = (
        _read_lease_045(lease_name, "pod-0")
        if read
        else _held_lease_045(lease_name, "pod-0")
    )
    adapter = _on(cluster, make(namespace="d"))

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _renew(adapter, f"{word}:jobs:eu", read=read)
    with pytest.warns(Grelmicro047Warning, match="name 'jobs/eu' shares"):
        refused = await _renew(adapter, f"{word}:jobs/eu", read=read)

    # Assert
    assert not refused
    metadata = cluster.leases[lease_name].metadata
    assert metadata
    assert metadata.annotations
    assert json.loads(metadata.annotations[_OWNER_ANNOTATION])["name"] == (
        f"{word}:jobs:eu"
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await _renew(adapter, f"{word}:jobs:eu", read=read)


ROUNDS = 3
"""The renewals each election makes in turn."""


async def test_colliding_elections_on_a_lease_of_045_lead_once() -> None:
    """Two elections with one worker on a live 0.45 Lease never both lead."""
    # Arrange
    cluster = _Cluster()
    cluster.leases["leader-jobs-eu"] = _held_lease_045(
        "leader-jobs-eu", "pod-0"
    )
    adapter = _on(cluster, KubernetesLeaderElectionAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        leads = [
            _held_by(
                await adapter.acquire_or_renew(
                    name=name, token="pod-0", duration=DURATION
                ),
                "pod-0",
            )
            for _ in range(ROUNDS)
            for name in ("leader:jobs:eu", "leader:jobs/eu")
        ]

    # Assert
    assert leads == [True, False] * ROUNDS
    assert len(_future_warnings(caught)) == ROUNDS


async def test_a_shared_lease_warns_under_the_documented_name() -> None:
    """The warning printed names the class a filter takes."""
    # Arrange
    cluster = _Cluster()
    await _lock(cluster).acquire(
        name="a:x", token="one", duration=timedelta(seconds=30)
    )

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await _lock(cluster).acquire(
            name="a/x", token="two", duration=timedelta(seconds=30)
        )

    # Assert
    assert [
        warning.category for warning in without_resource_warnings(caught)
    ] == [Grelmicro047Warning]


async def test_an_election_on_a_shared_lease_still_records_who_leads() -> None:
    """The record names the worker that leads, and is not held here."""
    # Arrange
    cluster = _Cluster()
    leading = _leader(cluster, "j:x").backend
    follower = _leader(cluster, "j/x").backend
    lease = timedelta(seconds=15)
    await leading.acquire_or_renew(
        name="j:x", token="pod-1", duration=lease, metadata={"zone": "a"}
    )

    # Act
    with pytest.warns(Grelmicro047Warning):
        record = await follower.acquire_or_renew(
            name="j/x", token="pod-2", duration=lease
        )

    # Assert
    assert record.holder == "pod-1"
    assert record.lease_duration == lease
    assert record.metadata == {"zone": "a"}
    assert not _held_by(record, "pod-1")
