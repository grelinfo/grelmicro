"""A leader election whose `worker` is set, and the 0.47.0 holder suffix.

A leader election holds its lease as its `worker` alone. Every process
given the same value, such as replicas that read one
`GREL_LEADERELECTION_WORKER`, is then one holder, and each leads. From 0.47.0
the lease is held as the worker plus a suffix of its own process. A lock, a
read-write lock and a task lock add an identity of their own task to the
worker already, so they never share a holder and never warn.
"""

import asyncio
import warnings
from datetime import timedelta

import pytest

from grelmicro.coordination import (
    Lock,
    ReadWriteLock,
    TaskLock,
    WouldBlockError,
)
from grelmicro.coordination.leaderelection import (
    LeaderElection,
    LeaderElectionConfig,
)
from grelmicro.coordination.memory import (
    MemoryLeaderElectionAdapter,
    MemoryLockAdapter,
)
from grelmicro.errors import Grelmicro047Warning

pytestmark = [pytest.mark.timeout(10)]


async def test_probe_two_processes_with_one_worker_both_lead() -> None:
    """Two holders that present one worker both hold the lease today."""
    backend = MemoryLeaderElectionAdapter()
    lease = timedelta(seconds=15)

    first = await backend.acquire_or_renew(
        name="election", token="web", duration=lease
    )
    second = await backend.acquire_or_renew(
        name="election", token="web", duration=lease
    )

    # The second replica reads the record as its own, and leads too.
    assert first.holder == second.holder == "web"


def test_a_worker_in_code_warns_once_at_the_caller() -> None:
    """A `worker=` warns at the line that built the election."""
    with pytest.warns(Grelmicro047Warning) as caught:
        LeaderElection("election", worker="web", env_load=False)

    assert len(caught) == 1
    message = str(caught[0].message)
    assert "`LeaderElection 'election'`" in message
    assert "`web.<suffix>`" in message
    assert "from 0.47.0" in message
    assert "both lead" in message
    assert "Leave `worker` unset" in message
    assert caught[0].filename == __file__


@pytest.mark.parametrize(
    "variable",
    ["GREL_LEADERELECTION_WORKER", "GREL_LEADERELECTION_ELECTION_WORKER"],
)
def test_a_worker_from_the_environment_warns(
    monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    """A worker one variable gives every replica warns, kind-wide or named."""
    monkeypatch.setenv(variable, "web")

    with pytest.warns(Grelmicro047Warning, match="`web.<suffix>`"):
        LeaderElection("election")


def test_a_worker_in_a_config_warns() -> None:
    """`from_config` warns for a config that sets the worker."""
    config = LeaderElectionConfig(worker="web")

    with pytest.warns(Grelmicro047Warning, match="`LeaderElection 'election'`"):
        LeaderElection.from_config("election", config)


def test_a_generated_worker_does_not_warn() -> None:
    """A worker left unset is unique to its election, and warns nothing."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        LeaderElection("election", env_load=False)
        LeaderElection.from_config("election", LeaderElectionConfig())


def test_locks_with_one_worker_do_not_warn() -> None:
    """A lock, a read-write lock and a task lock never share a holder."""
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        Lock("cart", worker="web", backend=MemoryLockAdapter(), env_load=False)
        ReadWriteLock("cart", worker="web", env_load=False)
        TaskLock("cart", worker="web", env_load=False)


async def test_locks_with_one_worker_still_exclude_each_other() -> None:
    """Two locks given one worker hold different tokens, so one waits."""
    backend = MemoryLockAdapter()
    first = Lock("cart", worker="web", backend=backend, env_load=False)
    second = Lock("cart", worker="web", backend=backend, env_load=False)

    async with first:
        # Another task stands in for another process with the same worker.
        with pytest.raises(WouldBlockError):
            await asyncio.create_task(second.acquire_nowait())
