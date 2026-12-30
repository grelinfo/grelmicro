"""Chaos: Redis Sentinel master disruption and recovery.

Docs claim (RedisProvider.sentinel): "The client re-resolves the master
on failover, so wrap calls in the resilience patterns to survive the
brief window where in-flight commands can error."

This proves that story end to end:

1. A lock works through a Sentinel-resolved master.
2. The master is disrupted (paused). An in-flight lock op errors.
3. A `retrying(...)` block around the lock op recovers once the master
   is back, exactly as the docs prescribe.

Honesty note: the shared sentinel harness has ONE master and NO replica,
so a real promotion (Sentinel electing a replica) cannot happen. A
single-master setup can only recover the same master. We therefore do a
master pause/unpause (a master restart in effect) rather than a true
replica promotion, and assert the documented "in-flight errors, retry
recovers" behavior. This is the strongest claim a one-master topology
can support, and it is called out as such.
"""

from __future__ import annotations

from contextlib import ExitStack
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from tests._containers import CONTAINER_LOG_TIMEOUT
from tests._redis_cluster import free_ports

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.timeout(120, func_only=True),
]

testcontainers = pytest.importorskip("testcontainers.core.container")

from docker.errors import APIError  # noqa: E402
from testcontainers.core.container import DockerContainer  # noqa: E402
from testcontainers.core.network import Network  # noqa: E402
from testcontainers.core.waiting_utils import wait_for_logs  # noqa: E402

from grelmicro.coordination.errors import LockAcquireError  # noqa: E402
from grelmicro.coordination.lock import Lock  # noqa: E402
from grelmicro.coordination.redis import RedisLockAdapter  # noqa: E402
from grelmicro.providers.redis import RedisProvider  # noqa: E402
from grelmicro.resilience import retrying  # noqa: E402
from grelmicro.resilience.backoffs import ConstantBackoff  # noqa: E402

from .conftest import wait_until  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator

_SERVICE_NAME = "mymaster"

_ATTEMPTS = 5
"""Times to start the pair on new ports when Docker cannot bind one."""

_PORT_TAKEN = ("port is already allocated", "address already in use")
"""How Docker and Podman say a host port is taken."""


def _port_taken(error: APIError) -> bool:
    """Return whether `error` says a host port is taken, so new ports may work."""
    return any(text in str(error).lower() for text in _PORT_TAKEN)


@pytest.fixture(scope="module")
def network() -> Generator[Network]:
    """Shared Docker network for the master and the sentinel."""
    with Network() as net:
        yield net


def _master(network: Network, port: int) -> DockerContainer:
    """Build the master on `port`, bound to the same port on the host."""
    return (
        DockerContainer(
            "bitnami/redis@sha256:4f041bfd31d9be9711b3dc1300b4c1f90dca58c13216c84aa47fa4898945e491"
        )
        .with_env("ALLOW_EMPTY_PASSWORD", "yes")
        .with_env("REDIS_PORT_NUMBER", str(port))
        .with_network(network)
        .with_network_aliases("redis-master-chaos")
        .with_bind_ports(port, port)
    )


def _sentinel(network: Network, port: int, master_port: int) -> DockerContainer:
    """Build the Sentinel on `port` that monitors the master."""
    return (
        DockerContainer(
            "bitnami/redis-sentinel@sha256:eaf106336a4e8b1eb5c11efa9cf5315387c42129669c88f3653351617e703229"
        )
        .with_env("ALLOW_EMPTY_PASSWORD", "yes")
        .with_env("REDIS_MASTER_HOST", "redis-master-chaos")
        .with_env("REDIS_MASTER_PORT_NUMBER", str(master_port))
        .with_env("REDIS_MASTER_SET", _SERVICE_NAME)
        .with_env("REDIS_SENTINEL_QUORUM", "1")
        .with_env("REDIS_SENTINEL_PORT_NUMBER", str(port))
        .with_network(network)
        .with_bind_ports(port, port)
    )


def _start_pair(
    stack: ExitStack, network: Network, master_port: int, sentinel_port: int
) -> DockerContainer:
    """Start the master and its Sentinel, stopped with `stack`."""
    master = _master(network, master_port)
    stack.callback(master.stop)
    master.start()
    wait_for_logs(
        master, "Ready to accept connections", timeout=CONTAINER_LOG_TIMEOUT
    )
    sentinel = _sentinel(network, sentinel_port, master_port)
    stack.callback(sentinel.stop)
    sentinel.start()
    wait_for_logs(
        sentinel, "Sentinel new configuration", timeout=CONTAINER_LOG_TIMEOUT
    )
    return master


@pytest.fixture(scope="module")
def sentinel_topology(
    network: Network,
) -> Generator[tuple[RedisProvider, DockerContainer]]:
    """Yield ``(provider, master_container)`` resolved through a Sentinel.

    Both host ports are drawn free. Another worker may take one between the
    probe and the start, so the pair starts again on new ports then.
    """
    for attempt in range(_ATTEMPTS):
        with ExitStack() as stack:
            master_port, sentinel_port = free_ports(2)
            try:
                master = _start_pair(stack, network, master_port, sentinel_port)
            except APIError as error:
                if attempt == _ATTEMPTS - 1 or not _port_taken(error):
                    raise
                continue
            from redis.asyncio.sentinel import Sentinel  # noqa: PLC0415

            sentinel_client = Sentinel(
                [("localhost", sentinel_port)],
                force_master_ip="127.0.0.1",
                socket_timeout=1.0,
                socket_connect_timeout=1.0,
            )
            client = sentinel_client.master_for(
                _SERVICE_NAME,
                db=0,
                socket_timeout=1.0,
                socket_connect_timeout=1.0,
            )
            provider = RedisProvider.from_client(client, own=True)
            yield provider, master
        return


@pytest.fixture
async def lock_backend(
    sentinel_topology: tuple[RedisProvider, DockerContainer],
) -> AsyncGenerator[RedisLockAdapter]:
    """Yield a `RedisLockAdapter` bound to the Sentinel-resolved master."""
    provider, _ = sentinel_topology
    async with RedisLockAdapter(provider=provider) as backend:
        yield backend


async def test_master_disruption_in_flight_errors_retry_recovers(
    sentinel_topology: tuple[RedisProvider, DockerContainer],
    lock_backend: RedisLockAdapter,
) -> None:
    """In-flight commands error on master loss, a Retry block recovers.

    Master pause/unpause stands in for a single-master "restart" (no
    replica to promote). The documented contract is: wrap the call in a
    resilience pattern and it survives the disruption window.
    """
    _, master = sentinel_topology
    name = f"sentinel-chaos-{uuid4().hex}"

    # 1. Healthy: a plain acquire/release works through the master.
    lock = Lock(name, backend=lock_backend, lease_duration=10)
    handle = await lock.acquire_nowait()
    assert handle.fencing_token > 0
    await lock.release()

    wrapped = master.get_wrapped_container()

    # 2. Disrupt the master. An in-flight op errors loudly.
    wrapped.pause()
    try:
        disrupted = Lock(
            f"{name}-disrupted", backend=lock_backend, lease_duration=10
        )
        with pytest.raises(LockAcquireError):
            await disrupted.acquire_nowait()
    finally:
        # 3. Recovery window: bring the master back and let the
        # resilience pattern carry the call through.
        wrapped.unpause()

    # The documented answer: wrap in a Retry. The backoff spans the
    # reconnect window so the lock op eventually succeeds.
    recovered = Lock(
        f"{name}-recovered", backend=lock_backend, lease_duration=10
    )
    backoff = ConstantBackoff(delay=0.5)

    fencing = 0
    async for attempt in retrying(
        when=LockAcquireError, attempts=30, backoff=backoff
    ):
        async with attempt:
            held = await recovered.acquire_nowait()
            fencing = held.fencing_token
            await recovered.release()
    assert fencing > 0, (
        "a Retry-wrapped lock op must recover after the master is back"
    )

    # Sanity: the master is fully serving plain ops again.
    async def plain_works() -> bool:
        probe = Lock(
            f"{name}-final-{uuid4().hex}",
            backend=lock_backend,
            lease_duration=5,
        )
        h = await probe.acquire_nowait()
        await probe.release()
        return h.fencing_token > 0

    assert await wait_until(plain_works, timeout=15)
