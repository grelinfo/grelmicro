"""A coordination name whose Redis key is another lock's key warns until 0.47.0.

Each primitive passes its adapter a name in its own namespace, and the Redis
adapter adds a prefix that depends on the provider `prefix` and on whether
the server is a Redis Cluster. So the check runs in the Redis adapter, the
first time it builds a key for a name, and compares the real keys.

The matrix test builds every primitive's real keys for many names, on each
Redis layout, and asserts that a name warns exactly when one of its keys is
another name's key: a warned name always shares a key, and each pair that
shares a key has a name that warns. A new primitive, key layout or prefix
rule that shares a key without a warning fails it.
"""

import itertools
import re
import warnings
from collections.abc import Awaitable, Callable, Iterator
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest

from grelmicro._deprecation import COLLIDING_COORDINATION_NAME
from grelmicro.coordination import (
    LeaderElection,
    Lock,
    ReadWriteLock,
    TaskLock,
    _shared_keys,
)
from grelmicro.coordination.memory import (
    MemoryReadWriteLockAdapter,
    MemoryScheduleAdapter,
)
from grelmicro.coordination.redis import (
    RedisLeaderElectionAdapter,
    RedisLockAdapter,
    RedisReadWriteLockAdapter,
    RedisScheduleAdapter,
    RedisSemaphoreAdapter,
)
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.providers.redis import RedisConfig, RedisProvider
from grelmicro.task._cron import CronTask
from tests._warnings import first_warning, without_resource_warnings

URL = "redis://localhost:1/0"

DURATION = timedelta(seconds=5)


def _job() -> None:
    """Do nothing, as the body of a task."""


LAYOUTS = [("", False), ("", True), ("app:", False), ("app:", True)]
"""Each Redis layout: the provider prefix, and whether it is a cluster."""

LAYOUT_IDS = ["single", "cluster", "prefix", "prefix-cluster"]


@pytest.fixture(autouse=True)
def _forget_warned() -> Iterator[None]:
    """Let each test see the first warning of each key."""
    _shared_keys._WARNED.clear()
    yield
    _shared_keys._WARNED.clear()


class _Script:
    """A Lua script that returns 1 and runs nothing."""

    def __init__(self, _source: str) -> None:
        pass

    async def __call__(self, **_kwargs: object) -> int:
        return 1


class _Client:
    """A Redis client that registers scripts and answers nothing else."""

    def register_script(self, source: str) -> _Script:
        return _Script(source)


def _provider(prefix: str = "") -> RedisProvider:
    return RedisProvider(URL, prefix=prefix) if prefix else RedisProvider(URL)


@pytest.fixture
def layout(request: pytest.FixtureRequest) -> Iterator[RedisProvider]:
    """Yield a provider for one layout, with a client that needs no server."""
    prefix, cluster = request.param
    with (
        mock.patch.object(
            RedisProvider,
            "is_cluster",
            new_callable=mock.PropertyMock,
            return_value=cluster,
        ),
        mock.patch.object(
            RedisProvider,
            "client",
            new_callable=mock.PropertyMock,
            return_value=_Client(),
        ),
    ):
        yield _provider(prefix)


@pytest.fixture
def client() -> Iterator[None]:
    """Give every provider a client that needs no server."""
    with mock.patch.object(
        RedisProvider,
        "client",
        new_callable=mock.PropertyMock,
        return_value=_Client(),
    ):
        yield


KINDS = ("Lock", "TaskLock", "ReadWriteLock", "LeaderElection", "cron task")

NAMES = [
    f"{start}{stem}{end}"
    for start in (
        "",
        "lock:",
        "tasklock:",
        "rwlock:",
        "leader:",
        "fence:",
        "fence:lock:",
        "fence:tasklock:",
        "le_us:",
        "le_us:leader:",
        "semaphore:",
    )
    for stem in ("orders", "a:r")
    for end in ("", ":r", ":i")
]
"""Names built from every namespace and key part a primitive uses."""


class _Keys:
    """The real keys and the check of each primitive on one provider."""

    def __init__(self, provider: RedisProvider) -> None:
        self.lock = RedisLockAdapter(provider=provider)
        self.rw = RedisReadWriteLockAdapter(provider=provider)
        self.schedule = RedisScheduleAdapter(provider=provider)
        self.election = RedisLeaderElectionAdapter(provider=provider)

    def of(self, kind: str, name: str) -> set[str]:
        """Return every key `kind` keeps for `name`."""
        if kind in {"Lock", "TaskLock"}:
            given = f"{kind.lower()}:{name}"
            return {self.lock._key(given), self.lock._fence_key(given)}
        if kind == "ReadWriteLock":
            return set(self.rw._keys(f"rwlock:{name}"))
        if kind == "LeaderElection":
            return {self.election._key(f"leader:{name}")}
        return {self.schedule._key(name)}

    def warns(self, kind: str, name: str) -> bool:
        """Return whether the adapter warns the first time it takes `name`."""
        adapter: Any
        if kind in {"Lock", "TaskLock"}:
            adapter, given = self.lock, f"{kind.lower()}:{name}"
            key = adapter._key(given)
        elif kind == "ReadWriteLock":
            adapter, given = self.rw, f"rwlock:{name}"
            key = adapter._keys(given)[0]
        elif kind == "LeaderElection":
            adapter, given = self.election, f"leader:{name}"
            key = adapter._key(given)
        else:
            adapter, given = self.schedule, name
            key = adapter._key(given)
        adapter._checked.clear()
        _shared_keys._WARNED.clear()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            adapter._warn_if_shared(given, key)
        return any(
            issubclass(warning.category, Grelmicro047Warning)
            for warning in without_resource_warnings(caught)
        )


def _items() -> list[tuple[str, str]]:
    return [(kind, name) for kind in KINDS for name in NAMES]


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
def test_a_warned_name_shares_a_key(layout: RedisProvider) -> None:
    """No name warns unless one of its keys is another name's key."""
    keys = _Keys(layout)
    items = _items()

    false = [
        (kind, name)
        for kind, name in items
        if keys.warns(kind, name)
        and not any(
            keys.of(kind, name) & keys.of(other_kind, other)
            for other_kind, other in items
            if (other_kind, other) != (kind, name)
        )
    ]

    assert false == []


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
def test_each_shared_key_has_a_name_that_warns(layout: RedisProvider) -> None:
    """Two names on one key always leave a warning on one of them."""
    keys = _Keys(layout)
    warned = {item for item in _items() if keys.warns(*item)}

    missed = [
        (first, second)
        for first, second in itertools.combinations(_items(), 2)
        if keys.of(*first) & keys.of(*second)
        and first not in warned
        and second not in warned
    ]

    assert missed == []


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
def test_a_read_write_lock_name_ending_in_r_or_i_warns_on_every_layout(
    layout: RedisProvider,
) -> None:
    """A read-write lock adds `:r` and `:i` after its key on every layout."""
    keys = _Keys(layout)

    assert [
        keys.warns("ReadWriteLock", name) for name in ("a:r", "a:i", "a")
    ] == [
        True,
        True,
        False,
    ]


@pytest.mark.parametrize(
    ("layout", "outcome"),
    [
        (("", False), "warns"),
        (("", True), "silent"),
        (("app:", False), "silent"),
        (("app:", True), "silent"),
    ],
    ids=LAYOUT_IDS,
    indirect=["layout"],
)
def test_a_cron_task_reaches_a_lock_only_on_a_single_server_with_no_prefix(
    layout: RedisProvider, outcome: str
) -> None:
    """A cluster tags lock keys, and a prefix puts schedules under their kind."""
    warned = _Keys(layout).warns("cron task", "lock:orders")

    assert ("warns" if warned else "silent") == outcome


@pytest.mark.usefixtures("client")
async def test_a_read_write_lock_warns_once_at_the_line_that_took_it() -> None:
    """The first acquire warns at the caller's line, a later one warns nothing."""
    # Arrange
    adapter = RedisReadWriteLockAdapter(provider=_provider())
    duration = timedelta(seconds=5)

    # Act
    with pytest.warns(Grelmicro047Warning) as caught:
        await adapter.acquire_read(
            name="rwlock:a:r", token="t", duration=duration
        )
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await adapter.acquire_read(
            name="rwlock:a:r", token="t", duration=duration
        )

    # Assert
    assert len(without_resource_warnings(caught)) == 1
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


@pytest.mark.usefixtures("client")
async def test_a_cron_task_warns_and_names_the_task() -> None:
    """A schedule is claimed by the scheduler, so the message names the task."""
    adapter = RedisScheduleAdapter(provider=_provider())

    with pytest.warns(
        Grelmicro047Warning, match=r"Rename the task\.$"
    ) as caught:
        await adapter.claim("lock:orders", 0.0)

    assert "The cron task name 'lock:orders' reaches the key of " in str(
        first_warning(caught, Grelmicro047Warning).message
    )


@pytest.mark.usefixtures("client")
async def test_a_lock_and_an_election_take_no_shared_key() -> None:
    """With their default prefix, their first use warns nothing."""
    provider = _provider()
    duration = timedelta(seconds=5)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for name in ("lock:a:r", "lock:fence:x", "tasklock:le_us:x"):
            await RedisLockAdapter(provider=provider).acquire(
                name=name, token="t", duration=duration
            )


@pytest.mark.usefixtures("client")
async def test_redis_prefix_in_the_environment_moves_no_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`REDIS_PREFIX` is never read, so the name still shares a key and warns."""
    monkeypatch.setenv("REDIS_URL", URL)
    monkeypatch.setenv("REDIS_PREFIX", "app:")
    adapter = RedisScheduleAdapter(provider=RedisProvider())

    with pytest.warns(Grelmicro047Warning):
        await adapter.claim("lock:orders", 0.0)

    assert adapter._key("lock:orders") == "lock:orders"


@pytest.mark.usefixtures("client")
async def test_a_prefix_from_a_config_counts() -> None:
    """A `RedisConfig` prefix puts schedules under their kind."""
    provider = RedisProvider.from_config(RedisConfig(url=URL, prefix="app:"))
    adapter = RedisScheduleAdapter(provider=provider)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await adapter.claim("lock:orders", 0.0)


@pytest.mark.usefixtures("client")
async def test_a_rebound_provider_counts() -> None:
    """`Grelmicro()` can rebind an adapter to a shared provider with a prefix."""
    adapter = RedisScheduleAdapter(provider=_provider())
    adapter._rebind_provider(_provider("app:"))

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await adapter.claim("lock:orders", 0.0)


@pytest.mark.usefixtures("client")
async def test_a_name_is_checked_again_after_a_rebind() -> None:
    """A rebind to a provider with no prefix can make a name shared."""
    adapter = RedisScheduleAdapter(provider=_provider("app:"))
    await adapter.claim("lock:orders", 0.0)
    adapter._rebind_provider(_provider())

    with pytest.warns(Grelmicro047Warning):
        await adapter.claim("lock:orders", 0.0)


async def test_other_backends_never_warn() -> None:
    """On memory, as on Postgres and SQLite, no name shares a key."""
    duration = timedelta(seconds=5)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        async with MemoryReadWriteLockAdapter() as rw:
            await rw.acquire_read(name="rwlock:a", token="t", duration=duration)
            await rw.acquire_write(
                name="rwlock:a:r", token="u", duration=duration
            )
        async with MemoryScheduleAdapter() as schedule:
            await schedule.claim("lock:orders", 0.0)


@pytest.mark.parametrize(
    "build",
    [
        lambda: ReadWriteLock("a:r"),
        lambda: CronTask(
            function=_job, expr="* * * * *", name="lock:x", gate="claim"
        ),
        lambda: Lock("fence:x"),
        lambda: TaskLock("le_us:x"),
        lambda: LeaderElection("a:r"),
    ],
    ids=["ReadWriteLock", "cron task", "Lock", "TaskLock", "LeaderElection"],
)
def test_building_an_object_warns_nothing(build: Callable[[], object]) -> None:
    """The backend is not known when an object is built, so nothing is checked."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()

    assert [
        w
        for w in without_resource_warnings(caught)
        if issubclass(w.category, GrelmicroFutureWarning)
    ] == []


@pytest.mark.usefixtures("client")
async def test_message() -> None:
    """The message says what the name reaches, what 0.47.0 does and what to do."""
    adapter = RedisReadWriteLockAdapter(provider=_provider())

    with pytest.warns(Grelmicro047Warning) as caught:
        await adapter.acquire_read(
            name="rwlock:a:r", token="t", duration=timedelta(seconds=5)
        )

    assert str(first_warning(caught, Grelmicro047Warning).message) == (
        "The ReadWriteLock name 'a:r' reaches the readers key of "
        "`ReadWriteLock('a')` on Redis, and is refused from 0.47.0. Until "
        "then both can take the same Redis key and break each other. Rename "
        "the lock."
    )
    assert COLLIDING_COORDINATION_NAME.category is Grelmicro047Warning
    assert re.search(
        r"0\.47\.0", str(first_warning(caught, Grelmicro047Warning).message)
    )


@pytest.mark.parametrize(
    ("family", "name", "label"),
    [
        (_shared_keys.SCHEDULE, "lock:x", ("cron task", "lock:x")),
        (_shared_keys.READ_WRITE, "rwlock:a:r", ("ReadWriteLock", "a:r")),
        (_shared_keys.ELECTION, "leader:main", ("LeaderElection", "main")),
        (_shared_keys.LOCK, "lock:x", ("Lock", "x")),
        (_shared_keys.LOCK, "tasklock:x", ("TaskLock", "x")),
        (_shared_keys.LOCK, "x", ("Lock", "x")),
    ],
)
def test_a_warning_names_the_object_as_it_was_built(
    family: str, name: str, label: tuple[str, str]
) -> None:
    """The adapter name loses the namespace its primitive added."""
    assert _shared_keys._label(family, name) == label


@pytest.mark.usefixtures("client")
async def test_a_key_warns_once_across_adapters() -> None:
    """Two adapters on one key of one provider leave one warning."""
    provider = _provider()

    with pytest.warns(Grelmicro047Warning):
        await RedisScheduleAdapter(provider=provider).claim("lock:x", 0.0)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        await RedisScheduleAdapter(provider=provider).claim("lock:x", 0.0)


@pytest.mark.usefixtures("client")
async def test_each_provider_warns_for_its_own_keys() -> None:
    """Two providers on two servers each keep their own keys, so each warns."""
    for url in (URL, "redis://otherhost:1/0"):
        adapter = RedisScheduleAdapter(provider=RedisProvider(url))
        with pytest.warns(Grelmicro047Warning):
            await adapter.claim("lock:x", 0.0)


@pytest.mark.usefixtures("client")
def test_an_adapter_prefix_can_reach_another_lock() -> None:
    """A lock or election adapter with its own prefix can take a lock's key."""
    provider = _provider()
    keys = _Keys(provider)
    lock = RedisLockAdapter(provider=provider, prefix="rwlock:")
    election = RedisLeaderElectionAdapter(provider=provider, prefix="lock:")

    assert lock._key("lock:x") in keys.of("ReadWriteLock", "lock:x")
    assert election._key("leader:main") in keys.of("Lock", "le_us:leader:main")


def _lock(provider: RedisProvider) -> Callable[[], Awaitable[object]]:
    adapter = RedisLockAdapter(provider=provider, prefix="rwlock:")
    return lambda: adapter.acquire(name="lock:x", token="t", duration=DURATION)


def _read_write(provider: RedisProvider) -> Callable[[], Awaitable[object]]:
    adapter = RedisReadWriteLockAdapter(provider=provider)
    return lambda: adapter.acquire_read(
        name="rwlock:a:r", token="t", duration=DURATION
    )


def _schedule(provider: RedisProvider) -> Callable[[], Awaitable[object]]:
    adapter = RedisScheduleAdapter(provider=provider)
    return lambda: adapter.claim("lock:x", 0.0)


def _election(provider: RedisProvider) -> Callable[[], Awaitable[object]]:
    adapter = RedisLeaderElectionAdapter(provider=provider, prefix="lock:")
    return lambda: adapter.acquire_or_renew(
        name="leader:main", token="t", duration=DURATION
    )


@pytest.mark.usefixtures("client")
@pytest.mark.parametrize(
    "use",
    [_lock, _read_write, _schedule, _election],
    ids=["Lock", "ReadWriteLock", "cron task", "LeaderElection"],
)
async def test_a_warning_turned_into_an_error_raises_on_every_use(
    use: Callable[[RedisProvider], Callable[[], Awaitable[object]]],
) -> None:
    """A name and its key count as warned only once the warning was emitted."""
    # Arrange
    first_use = use(_provider())
    uses = 2
    raised = 0

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        for _ in range(uses):
            try:
                await first_use()
            except Grelmicro047Warning:
                raised += 1

    # Assert
    assert raised == uses


def test_a_cron_task_without_a_gate_warns_nothing() -> None:
    """A cron task with no gate keeps no Redis key."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        CronTask(function=_job, expr="* * * * *", name="lock:orders")


PREFIXES = {
    "default": {},
    "myapp everywhere": dict.fromkeys(
        ("lock", "rw", "schedule", "election", "semaphore"), "myapp:"
    ),
    "myapp on semaphore and cron": {
        "semaphore": "myapp:",
        "schedule": "myapp:",
    },
    "myapp on semaphore and lock": {"semaphore": "myapp:", "lock": "myapp:"},
    "cron under semaphore": {"schedule": "semaphore:"},
    "semaphore under lock": {"semaphore": "lock:"},
    "semaphore under rwlock": {"semaphore": "rwlock:"},
    "semaphore under leader": {"semaphore": "le_us:"},
}
"""Adapter `prefix` setups, keyed by what they put together."""


@pytest.mark.parametrize("setup", list(PREFIXES), ids=list(PREFIXES))
@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
def test_no_coordination_name_reaches_a_semaphore_key(
    layout: RedisProvider, setup: str
) -> None:
    """Every family's keys for every name stay off every semaphore key."""
    prefixes = PREFIXES[setup]
    lock = RedisLockAdapter(provider=layout, prefix=prefixes.get("lock", ""))
    rw = RedisReadWriteLockAdapter(
        provider=layout, prefix=prefixes.get("rw", "")
    )
    schedule = RedisScheduleAdapter(
        provider=layout, prefix=prefixes.get("schedule", "")
    )
    election = RedisLeaderElectionAdapter(
        provider=layout, prefix=prefixes.get("election", "")
    )
    semaphore = RedisSemaphoreAdapter(
        provider=layout, prefix=prefixes.get("semaphore", "")
    )

    ours = {semaphore._key(f"semaphore:{name}") for name in NAMES}
    theirs: set[str] = set()
    for name in NAMES:
        for kind in ("lock", "tasklock"):
            theirs |= {
                lock._key(f"{kind}:{name}"),
                lock._fence_key(f"{kind}:{name}"),
            }
        theirs |= set(rw._keys(f"rwlock:{name}"))
        theirs.add(election._key(f"leader:{name}"))
        theirs.add(schedule._key(name))

    assert len(ours) == len(NAMES)
    assert not ours & theirs
    assert all(key.endswith("|") for key in ours)
    assert not any(key.endswith("|") for key in theirs)


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
async def test_a_cron_task_named_like_a_semaphore_key_still_fires(
    layout: RedisProvider,
) -> None:
    """A cron task named `semaphore:<name>` claims its fire, with no warning."""
    adapter = RedisScheduleAdapter(provider=layout)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        for _ in range(2):
            assert await adapter.claim("semaphore:exports", 0.0)

    assert adapter._key("semaphore:exports") != RedisSemaphoreAdapter(
        provider=layout
    )._key("semaphore:exports")


@pytest.mark.parametrize("layout", LAYOUTS, ids=LAYOUT_IDS, indirect=True)
async def test_a_semaphore_takes_a_permit_with_no_warning(
    layout: RedisProvider,
) -> None:
    """A semaphore is never compared with other families: its key is its own."""
    adapter = RedisSemaphoreAdapter(provider=layout, prefix="lock:")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert await adapter.acquire_permit(
            name="semaphore:x", token="t", limit=1, duration=DURATION
        )
