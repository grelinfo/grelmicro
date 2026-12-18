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
import json
import re
import warnings
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import cast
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
    LockExtendError,
    LockNotOwnedError,
    ReadWriteLock,
    TaskLock,
)
from grelmicro.coordination.kubernetes import (
    _INTENTS_ANNOTATION,
    _OWNER_ANNOTATION,
    _READER_NAMES_ANNOTATION,
    _READERS_ANNOTATION,
    KubernetesLeaderElectionAdapter,
    KubernetesLockAdapter,
    KubernetesReadWriteLockAdapter,
)
from grelmicro.coordination.memory import MemoryLeaderElectionAdapter
from grelmicro.errors import (
    Grelmicro047Warning,
    GrelmicroFutureWarning,
    SettingsValidationError,
    WouldBlockError,
    _SharedLeaseError,
)

pytestmark = [pytest.mark.timeout(10)]

DURATION = timedelta(seconds=10)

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
    assert len(caught) == len(back) == 1
    assert caught[0].filename == back[0].filename == __file__
    message = str(caught[0].message)
    assert message.startswith(
        f"The Lock name {second!r} shares the Lease 'lock-jobs-eu' with "
        f"`Lock({first!r})` on Kubernetes"
    )
    assert "its acquire raises `SettingsValidationError` from 0.47.0" in message
    assert str(back[0].message).startswith(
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
    ["", "not json", "[]", '{"name": 1}', '{"name": "lock:x"}'],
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
    """A reader joining under another name leaves the first reader's name."""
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


async def test_reader_under_another_name_renews_after_the_first_leaves() -> (
    None
):
    """A reader that joined under another name warns once, then renews quietly."""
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


async def test_reader_renewal_never_warns_while_the_first_reader_stays() -> (
    None
):
    """A reader that joined under another name renews without a warning."""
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

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(3):
            assert (
                await second.acquire_read(
                    name="rwlock:jobs/eu", token="b", duration=DURATION
                )
                is not None
            )
            assert (
                await first.acquire_read(
                    name="rwlock:jobs:eu", token="a", duration=DURATION
                )
                is not None
            )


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


@pytest.mark.parametrize("refusal", [_SharedLeaseError("shared"), None])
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
    adapter.acquire_read = AsyncMock(side_effect=_SharedLeaseError("shared"))
    adapter.acquire_write = AsyncMock(side_effect=_SharedLeaseError("shared"))
    lock = ReadWriteLock("jobs", backend=adapter)

    with pytest.raises(_SharedLeaseError):
        await lock.read.acquire()
    with pytest.raises(_SharedLeaseError):
        await lock.write.acquire()


async def test_extend_reports_the_refusal_as_an_extend_error() -> None:
    """A renewal refused for a shared Lease is a failed extend, never unwrapped."""
    # Arrange
    cluster = _Cluster()
    lock_adapter = _lock(cluster)
    rw_adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))
    lock = Lock("jobs", backend=lock_adapter)
    task_lock = TaskLock(
        "tasks", backend=lock_adapter, min_hold_duration=timedelta(seconds=1)
    )
    rwlock = ReadWriteLock("jobs", backend=rw_adapter)
    real_acquire = lock_adapter.acquire
    await lock.acquire()
    await rwlock.read.acquire()
    refused = AsyncMock(side_effect=_SharedLeaseError("shared"))

    # Act / Assert
    lock_adapter.acquire = refused  # type: ignore[method-assign]
    rw_adapter.acquire_read = refused  # type: ignore[method-assign]
    with pytest.raises(LockExtendError) as raised:
        await lock.extend()
    assert isinstance(raised.value.__cause__, _SharedLeaseError)
    with pytest.raises(LockExtendError) as raised:
        await rwlock.read.extend()
    assert isinstance(raised.value.__cause__, _SharedLeaseError)
    lock_adapter.acquire = real_acquire  # type: ignore[method-assign]
    async with task_lock:
        lock_adapter.acquire = refused  # type: ignore[method-assign]
        with pytest.raises(LockExtendError) as raised:
            await task_lock.extend()
        assert isinstance(raised.value.__cause__, _SharedLeaseError)
        lock_adapter.acquire = real_acquire  # type: ignore[method-assign]


async def test_held_lock_whose_renewal_is_refused_is_lost() -> None:
    """A refused renewal counts as a lost lease, so the body is cancelled."""
    # Arrange
    adapter = _lock(_Cluster())
    lock = Lock("jobs", backend=adapter, lease_duration=1)
    body_cancelled = False

    async def hold() -> None:
        nonlocal body_cancelled
        async with lock.hold(timeout=1, auto_extend=True):
            adapter.acquire = AsyncMock(  # type: ignore[method-assign]
                side_effect=_SharedLeaseError("shared")
            )
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                body_cancelled = True
                raise

    # Act
    with pytest.raises(LockNotOwnedError):
        await asyncio.wait_for(hold(), 5)

    # Assert
    assert body_cancelled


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


@pytest.mark.parametrize(
    ("name", "warns"),
    [("rwlock:jobs/eu", False), ("rwlock:jobs:eu", True)],
)
@pytest.mark.parametrize("mode", ["read", "write"])
async def test_owner_whose_reader_expired_is_not_checked(
    name: str, mode: str, *, warns: bool
) -> None:
    """Once the owner's reader expired, the live reader's name is the owner."""
    # Arrange
    now = datetime.now(tz=UTC).timestamp()
    cluster = _Cluster()
    cluster.leases["rwlock-jobs-eu"] = Lease(
        metadata=ObjectMeta(
            name="rwlock-jobs-eu",
            resourceVersion="1",
            annotations={
                _OWNER_ANNOTATION: _owner_value("rwlock:jobs:eu"),
                _READERS_ANNOTATION: json.dumps({"a": now - 60, "b": now + 60}),
                _INTENTS_ANNOTATION: json.dumps({}),
                _READER_NAMES_ANNOTATION: json.dumps(
                    {"b": _owner_value("rwlock:jobs/eu")}
                ),
            },
        ),
        spec=LeaseSpec(leaseTransitions=1),
    )
    adapter = _on(cluster, KubernetesReadWriteLockAdapter(namespace="d"))

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        if mode == "read":
            await adapter.acquire_read(name=name, token="c", duration=DURATION)
        else:
            await adapter.acquire_write(
                name=name, token="c", duration=DURATION, intent=True
            )

    # Assert
    messages = _future_warnings(caught)
    assert len(messages) == int(warns)
    if warns:
        assert "with `ReadWriteLock('jobs/eu')`" in messages[0]


async def test_leading_election_that_ends_on_a_shared_lease_releases_it() -> (
    None
):
    """A leader whose renewal is refused still gives its Lease back."""
    # Arrange
    cluster = _Cluster()
    election = LeaderElection(
        "jobs:eu",
        backend=_on(cluster, KubernetesLeaderElectionAdapter(namespace="d")),
        retry_interval=0.05,
        backend_timeout=1,
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        running = asyncio.create_task(election())
        async with asyncio.timeout(5):
            await election.wait_for_leader()
        # Another name now keeps the Lease, as an edit by hand would.
        metadata = cluster.leases["leader-jobs-eu"].metadata
        assert metadata
        assert metadata.annotations
        metadata.annotations[_OWNER_ANNOTATION] = json.dumps(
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
    assert spec.holderIdentity is None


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
    """The warning is its own subclass of the 0.47.0 category."""
    assert issubclass(COLLIDING_LEASE_NAME.category, Grelmicro047Warning)
    assert COLLIDING_LEASE_NAME.category is not Grelmicro047Warning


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


async def test_colliding_names_with_one_token_release_as_before() -> None:
    """Two colliding names under one token warn once and release as in 0.45."""
    # Arrange
    cluster = _Cluster()
    adapter = _lock(cluster)

    # Act
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("default")
        first = await _take(adapter, "lock:jobs:eu", "task-1")
        second = await _take(adapter, "lock:jobs/eu", "task-1")
        released = await adapter.release(name="lock:jobs/eu", token="task-1")

    # Assert
    assert (first, second, released) == (True, True, True)
    assert len(_future_warnings(caught)) == 1


@pytest.mark.parametrize(
    ("make", "word"),
    [
        (KubernetesLockAdapter, "lock"),
        (KubernetesReadWriteLockAdapter, "rwlock"),
        (KubernetesLeaderElectionAdapter, "leader"),
    ],
)
async def test_holder_token_releases_under_another_name(
    make: Callable[..., Adapter], word: str
) -> None:
    """The holder's token releases, whatever name the annotation keeps."""
    cluster = _Cluster()
    adapter = _on(cluster, make(namespace="d"))
    await _take(adapter, f"{word}:jobs:eu", "pod-1")

    await _give_back(adapter, f"{word}:jobs/eu", "pod-1")

    lease = cluster.leases[f"{word}-jobs-eu"]
    assert lease.spec
    assert lease.spec.holderIdentity is None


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
        side_effect=_SharedLeaseError("shared")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)

    # Act
    with pytest.raises(_SharedLeaseError):
        async with asyncio.timeout(5):
            await election()

    # Assert
    async with asyncio.timeout(5):
        with pytest.raises(CoordinationError) as raised:
            await waiter
    assert isinstance(raised.value.__cause__, _SharedLeaseError)
    other = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)
    assert not other.done()
    other.cancel()


async def test_restart_keeps_the_failure_of_the_run_that_ended() -> None:
    """A run that starts does not erase the failure of the run before it."""
    # Arrange
    adapter = _on(_Cluster(), KubernetesLeaderElectionAdapter(namespace="d"))
    refusal = _SharedLeaseError("shared")
    adapter.acquire_or_renew = AsyncMock(side_effect=refusal)
    election = LeaderElection("jobs", backend=adapter)
    with pytest.raises(_SharedLeaseError):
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
        side_effect=_SharedLeaseError("shared")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiters = [
        asyncio.create_task(election.wait_for_leader()) for _ in range(2)
    ]
    await asyncio.sleep(0)

    with pytest.raises(_SharedLeaseError):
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
        side_effect=_SharedLeaseError("shared Lease")
    )
    election = LeaderElection("jobs", backend=adapter)
    waiter = asyncio.create_task(election.wait_for_leader())
    await asyncio.sleep(0)

    # Act
    with pytest.raises(_SharedLeaseError):
        async with asyncio.timeout(5):
            await election()

    # Assert
    async with asyncio.timeout(5):
        with pytest.raises(CoordinationError) as raised:
            await waiter
    assert isinstance(raised.value.__cause__, _SharedLeaseError)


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
