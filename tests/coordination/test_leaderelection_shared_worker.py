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
from tests._warnings import first_warning, without_resource_warnings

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

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert "`LeaderElection 'election'`" in message
    assert "`web.<suffix>`" in message
    assert "from 0.47.0" in message
    assert "both lead" in message
    assert "Leave `worker` unset" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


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


def test_the_name_of_its_own_pod_does_not_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Kubernetes, a worker set to the pod's own hostname warns nothing.

    A pod's hostname is its name, so no other pod holds the lease as it.
    """
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr("socket.gethostname", lambda: "orders-7d9f-x2k4q")
    monkeypatch.setenv("GREL_LEADERELECTION_WORKER", "orders-7d9f-x2k4q")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        LeaderElection("election")


@pytest.mark.parametrize(
    "pod",
    [
        pytest.param("orders-7d9f8c6b5-x2k4q", id="Deployment"),
        pytest.param("orders-0", id="StatefulSet"),
        pytest.param("migrate-x2k4q", id="Job"),
    ],
)
def test_a_generated_pod_name_does_not_warn(
    monkeypatch: pytest.MonkeyPatch, pod: str
) -> None:
    """A name Kubernetes generates for each pod is unique, so it is spared."""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr("socket.gethostname", lambda: pod)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        LeaderElection("election", worker=pod, env_load=False)


def test_a_shared_hostname_shaped_like_a_generated_name_is_spared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `spec.hostname` such as `worker-1` reads as a StatefulSet pod name.

    It cannot be told apart from one, so it does not warn, and the guide says
    never to set the worker to a shared `spec.hostname`.
    """
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr("socket.gethostname", lambda: "worker-1")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        LeaderElection("election", worker="worker-1", env_load=False)


@pytest.mark.parametrize("hostname", ["orders", "web-api", "orders-cache"])
def test_a_hostname_set_for_every_pod_still_warns(
    monkeypatch: pytest.MonkeyPatch, hostname: str
) -> None:
    """A Deployment that sets `spec.hostname` gives each pod that one name.

    Such a hostname ends in no suffix Kubernetes generates, so it warns.
    """
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setattr("socket.gethostname", lambda: hostname)

    with pytest.warns(Grelmicro047Warning, match="worker"):
        LeaderElection("election", worker=hostname, env_load=False)


@pytest.mark.parametrize(
    ("kubernetes", "hostname"),
    [
        pytest.param(None, "web", id="hostname outside Kubernetes"),
        pytest.param("10.0.0.1", "orders-7d9f-x2k4q", id="another pod name"),
    ],
)
def test_a_hostname_proves_nothing_outside_its_own_pod(
    monkeypatch: pytest.MonkeyPatch, kubernetes: str | None, hostname: str
) -> None:
    """Outside Kubernetes two processes share a hostname, so it still warns."""
    if kubernetes is None:
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    else:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", kubernetes)
    monkeypatch.setattr("socket.gethostname", lambda: hostname)

    with pytest.warns(Grelmicro047Warning, match="`web.<suffix>`"):
        LeaderElection("election", worker="web", env_load=False)
