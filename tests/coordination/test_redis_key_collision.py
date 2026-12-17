"""A coordination name that reaches another one's Redis key warns until 0.47.0.

A read-write lock keeps its state in its name, plus `:r` for its readers and
`:i` for its intents. A lock keeps its fence counter in `fence:` plus its
name, and a leader election keeps its record in `le_us:` plus its name. With
no provider prefix every kind shares one keyspace, so a name built that way
lands on the key of another lock. From 0.47.0 such a name raises
`SettingsValidationError`, and every other key stays where it is.
"""

import re
import warnings
from collections.abc import Callable
from datetime import timedelta

import pytest

from grelmicro._deprecation import COLLIDING_COORDINATION_NAME
from grelmicro.coordination import (
    LeaderElection,
    Lock,
    ReadWriteLock,
    TaskLock,
)
from grelmicro.coordination.lock import LockConfig
from grelmicro.coordination.readwritelock import ReadWriteLockConfig
from grelmicro.coordination.redis import (
    RedisLeaderElectionAdapter,
    RedisLockAdapter,
    RedisReadWriteLockAdapter,
    RedisScheduleAdapter,
)
from grelmicro.coordination.tasklock import TaskLockConfig
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.providers.redis import RedisProvider
from grelmicro.task import Tasks
from grelmicro.task._cron import CronTask

URL = "redis://localhost:6379/0"


def _job() -> None:
    """Do nothing, as the body of a task."""


def _cron(name: str) -> CronTask:
    """Build a cron task named `name` that claims each fire."""
    return CronTask(function=_job, expr="* * * * *", name=name, gate="claim")


def _interval(name: str) -> None:
    """Register an interval task named `name` that claims each run."""
    Tasks().every(interval=60, gate="claim", name=name)(_job)


BUILDERS: dict[str, Callable[[str], object]] = {
    "Lock": Lock,
    "Lock.from_config": lambda name: Lock.from_config(name, LockConfig()),
    "ReadWriteLock": ReadWriteLock,
    "ReadWriteLock.from_config": lambda name: ReadWriteLock.from_config(
        name, ReadWriteLockConfig()
    ),
    "TaskLock": TaskLock,
    "TaskLock.from_config": lambda name: TaskLock.from_config(
        name, TaskLockConfig()
    ),
    "interval task": _interval,
    "cron task": _cron,
}
"""Each way to build a name that takes a Redis lock or schedule key."""

COLLIDING: dict[str, str] = {
    "a:r": "the readers key of `ReadWriteLock('a')`",
    "a:i": "the intents key of `ReadWriteLock('a')`",
    "users:42:r": "the readers key of `ReadWriteLock('users:42')`",
    "fence:x": "the fence counter of `Lock('x')`",
    "le_us:x": "the record of `LeaderElection('x')`",
}
"""Each colliding name, and the key it reaches as the warning names it."""

ORDINARY = (
    "a",
    "cart",
    "users:42",
    "payments/eu",
    "a:rw",
    "a:id",
    "a:R",
    "a.r",
    "a/r",
    "r",
    "i",
    "fence",
    "fence:",
    "fence:-x",
    "fenced:x",
    "x:fence:y",
    "le_us",
    "le_us:",
    "jobs:le_us:x",
)
"""Names that reach no other lock's key."""

_LABELS = {
    "Lock": "Lock",
    "Lock.from_config": "Lock",
    "ReadWriteLock": "ReadWriteLock",
    "ReadWriteLock.from_config": "ReadWriteLock",
    "TaskLock": "TaskLock",
    "TaskLock.from_config": "TaskLock",
    "interval task": "TaskLock",
    "cron task": "cron task",
}
"""How the warning names each kind."""


def _future_warnings(build: Callable[[], object]) -> list[str]:
    """Return the message of each future warning `build` emits."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()
    return [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]


@pytest.mark.parametrize("kind", BUILDERS)
@pytest.mark.parametrize("name", COLLIDING)
def test_colliding_name_warns_at_the_line_that_built_it(
    kind: str, name: str
) -> None:
    """The warning names the name, the key it reaches and the release."""
    # Arrange
    build = BUILDERS[kind]

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        build(name)

    # Assert
    assert len(caught) == 1
    warning = caught[0]
    assert warning.filename == __file__
    message = str(warning.message)
    assert f"{_LABELS[kind]} name {name!r}" in message
    assert COLLIDING[name] in message
    assert "0.47.0" in message


@pytest.mark.parametrize("kind", BUILDERS)
@pytest.mark.parametrize("name", ORDINARY)
def test_ordinary_name_does_not_warn(kind: str, name: str) -> None:
    """A name that reaches no other lock's key warns nothing."""
    assert _future_warnings(lambda: BUILDERS[kind](name)) == []


@pytest.mark.parametrize("name", [*COLLIDING, *ORDINARY])
def test_leader_election_name_does_not_warn(name: str) -> None:
    """An election's own key always starts with `le_us:`.

    A name that reaches it starts with `le_us:` and warns where it is built.
    """
    assert _future_warnings(lambda: LeaderElection(name)) == []


def test_cron_task_without_a_gate_does_not_warn() -> None:
    """A cron task with no gate keeps no Redis key."""
    assert (
        _future_warnings(
            lambda: CronTask(function=_job, expr="* * * * *", name="a:r")
        )
        == []
    )


def test_task_lock_without_a_name_warns_when_it_takes_the_task_name() -> None:
    """A lock without a name warns once it is named after its task."""
    # Arrange
    lock = TaskLock(min_hold_duration=timedelta(seconds=60))

    # Act
    with pytest.warns(Grelmicro047Warning, match=re.escape("'fence:x'")):
        Tasks().every(interval=60, gate=lock, name="fence:x")(_job)

    # Assert
    assert lock.name == "fence:x"


def test_message() -> None:
    """The message says what the name reaches, what 0.47.0 does and what to do."""
    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        Lock("a:r")

    # Assert
    assert str(caught[0].message) == (
        "The Lock name 'a:r' reaches the readers key of `ReadWriteLock('a')` "
        "on Redis, and raises `SettingsValidationError` from 0.47.0. "
        "Until then both can take the same Redis key and break each other. "
        "Rename the lock."
    )
    assert COLLIDING_COORDINATION_NAME.category is Grelmicro047Warning


def test_cron_message_asks_to_rename_the_task() -> None:
    """A cron task is renamed, not a lock."""
    with pytest.warns(Grelmicro047Warning, match=r"Rename the task\.$"):
        _cron("fence:x")


def _redis() -> RedisProvider:
    """Return a provider with no prefix, so every kind shares one keyspace."""
    return RedisProvider(URL)


@pytest.mark.parametrize(
    ("key", "reached"),
    [
        (
            RedisLockAdapter(provider=_redis())._key("a:r"),
            RedisReadWriteLockAdapter(provider=_redis())._keys("a")[1],
        ),
        (
            RedisLockAdapter(provider=_redis())._key("a:i"),
            RedisReadWriteLockAdapter(provider=_redis())._keys("a")[2],
        ),
        (
            RedisReadWriteLockAdapter(provider=_redis())._keys("a:r")[0],
            RedisReadWriteLockAdapter(provider=_redis())._keys("a")[1],
        ),
        (
            RedisScheduleAdapter(provider=_redis())._key("a:r"),
            RedisReadWriteLockAdapter(provider=_redis())._keys("a")[1],
        ),
        (
            RedisLockAdapter(provider=_redis())._key("fence:x"),
            RedisLockAdapter(provider=_redis())._fence_key("x"),
        ),
        (
            RedisReadWriteLockAdapter(provider=_redis())._keys("fence:x")[0],
            RedisLockAdapter(provider=_redis())._fence_key("x"),
        ),
        (
            RedisLockAdapter(provider=_redis())._key("le_us:x"),
            RedisLeaderElectionAdapter(provider=_redis())._key("x"),
        ),
    ],
    ids=[
        "lock-readers",
        "lock-intents",
        "rwlock-readers",
        "schedule-readers",
        "lock-fence",
        "rwlock-fence",
        "lock-election",
    ],
)
def test_warned_names_reach_that_key_on_redis(key: str, reached: str) -> None:
    """Each warned spelling lands on the key the warning names."""
    assert key == reached


def test_fence_collision_holds_under_a_provider_prefix() -> None:
    """A lock's own fence counter is reached whatever the prefix."""
    provider = RedisProvider(URL, prefix="app:")
    adapter = RedisLockAdapter(provider=provider)

    assert adapter._key("fence:x") == adapter._fence_key("x")
