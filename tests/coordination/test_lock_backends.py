"""Test Lock Backends."""

import time as time_module
from asyncio import sleep
from collections.abc import AsyncGenerator, Generator
from datetime import timedelta
from uuid import uuid4

import pytest
from docker.errors import APIError
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer

from grelmicro.coordination._protocol import LockBackend
from grelmicro.coordination.kubernetes import KubernetesLockAdapter
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.coordination.postgres import PostgresLockAdapter
from grelmicro.coordination.redis import RedisLockAdapter
from grelmicro.coordination.sqlite import SQLiteLockAdapter
from grelmicro.errors import WouldBlockError
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider
from tests._redis_cluster import (
    CLUSTERS,
    cluster_provider,
    hash_tag_prefix,
    unique_prefix,
)
from tests._redis_sentinel import SentinelSet
from tests.coordination._k3s import wait_for_k3s
from tests.coordination.utils import LONG_LEASE, sleep_until

LONG = timedelta(seconds=60)

pytestmark = [pytest.mark.timeout(30, func_only=True)]
"""Thirty seconds of test body.

`func_only` keeps container startup out of the budget. A test body is the
only thing this timeout should catch, and a container that will not boot
reports itself through its own wait.
"""


@pytest.fixture(scope="module")
def monkeypatch() -> Generator[pytest.MonkeyPatch]:
    """Monkeypatch Module Scope."""
    monkeypatch = pytest.MonkeyPatch()
    yield monkeypatch
    monkeypatch.undo()


@pytest.fixture(
    params=[
        "memory",
        "sqlite",
        pytest.param("redis", marks=[pytest.mark.integration]),
        pytest.param("valkey", marks=[pytest.mark.integration]),
        pytest.param("redis-sentinel", marks=[pytest.mark.integration]),
        *(
            pytest.param(name, marks=[pytest.mark.integration])
            for name in CLUSTERS
        ),
        pytest.param("postgres", marks=[pytest.mark.integration]),
        pytest.param(
            "kubernetes",
            marks=[
                pytest.mark.integration,
                pytest.mark.xdist_group("k3s"),
            ],
        ),
    ],
    scope="module",
)
def backend_name(request: pytest.FixtureRequest) -> str:
    """Backend Name."""
    return request.param


@pytest.fixture(
    scope="module",
)
def container(
    backend_name: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[DockerContainer | None]:
    """Test Container for each Backend."""
    if backend_name == "redis":
        with RedisContainer() as container:
            yield container
    elif backend_name == "valkey":
        with RedisContainer(image="valkey/valkey:8.1") as container:
            yield container
    elif backend_name == "postgres":
        monkeypatch.setenv("POSTGRES_HOST", "localhost")
        monkeypatch.setenv("POSTGRES_PORT", "5432")
        monkeypatch.setenv("POSTGRES_DB", "test")
        monkeypatch.setenv("POSTGRES_USER", "test")
        monkeypatch.setenv("POSTGRES_PASSWORD", "test")
        with PostgresContainer() as container:
            yield container
    elif backend_name == "kubernetes":
        monkeypatch.setenv(
            "KUBECONFIG", request.getfixturevalue("k3s_kubeconfig")
        )
        monkeypatch.setenv("KUBE_NAMESPACE", "default")
        yield None
    elif backend_name in ("memory", "sqlite", "redis-sentinel", *CLUSTERS):
        yield None


@pytest.fixture(scope="module")
def expire_duration(backend_name: str) -> timedelta:
    """Lock duration for expiration tests, scaled per backend.

    Kubernetes rounds the duration up to whole seconds, and the networked
    backends need enough margin to survive container-side clock drift.
    The in-process Memory and SQLite backends can use a sub-second value.
    """
    if backend_name in ("memory", "sqlite"):
        return timedelta(milliseconds=200)
    return timedelta(seconds=1)


@pytest.fixture(scope="module")
def expire_wait(backend_name: str, expire_duration: timedelta) -> float:
    """Sleep duration to wait past lock expiration."""
    if backend_name == "kubernetes":
        return expire_duration.total_seconds() + 1.0
    return expire_duration.total_seconds() + 0.3


@pytest.fixture(scope="module")
async def backend(
    backend_name: str,
    container: DockerContainer | None,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[LockBackend]:
    """Test Container for each Backend."""
    if backend_name in CLUSTERS:
        provider = cluster_provider(request, backend_name)
        async with (
            provider,
            RedisLockAdapter(
                provider=provider, prefix=hash_tag_prefix()
            ) as backend,
        ):
            yield backend
    elif backend_name == "redis-sentinel":
        sentinel_set: SentinelSet = request.getfixturevalue("redis_sentinel")
        provider = sentinel_set.provider()
        async with (
            provider,
            RedisLockAdapter(
                provider=provider, prefix=unique_prefix()
            ) as backend,
        ):
            yield backend
    elif backend_name == "redis" and container:
        port = container.get_exposed_port(6379)
        provider = RedisProvider(f"redis://localhost:{port}/0")
        async with RedisLockAdapter(provider=provider) as backend:
            yield backend
    elif backend_name == "valkey" and container:
        port = container.get_exposed_port(6379)
        provider = ValkeyProvider(f"redis://localhost:{port}/0")
        async with RedisLockAdapter(
            provider=provider, prefix=unique_prefix()
        ) as backend:
            yield backend
    elif backend_name == "postgres" and container:
        port = container.get_exposed_port(5432)
        provider = PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        )
        async with (
            provider,
            PostgresLockAdapter(
                provider=provider, table_name="locks"
            ) as backend,
        ):
            yield backend
    elif backend_name == "memory":
        async with MemoryLockAdapter() as backend:
            yield backend
    elif backend_name == "sqlite":
        provider = SQLiteProvider(":memory:")
        async with (
            provider,
            SQLiteLockAdapter(provider=provider, table_name="locks") as backend,
        ):
            yield backend
    elif backend_name == "kubernetes":
        # `container` points the adapter at the shared k3s server through
        # the environment, so it is a dependency even though it yields None.
        async with KubernetesLockAdapter(namespace="default") as backend:
            yield backend


async def test_acquire(backend: LockBackend) -> None:
    """Test acquire."""
    # Arrange
    name = "test_acquire"
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    result = await backend.acquire(name=name, token=token, duration=duration)

    # Assert
    assert result


async def test_acquire_reantrant(backend: LockBackend) -> None:
    """Test acquire is reantrant."""
    # Arrange
    name = "test_acquire_reantrant"
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    result1 = await backend.acquire(name=name, token=token, duration=duration)
    result2 = await backend.acquire(name=name, token=token, duration=duration)

    # Assert
    assert result1
    assert result2


async def test_acquire_already_acquired(backend: LockBackend) -> None:
    """Test acquire when already acquired."""
    # Arrange
    name = "test_acquire_already_acquired"
    token1 = uuid4().hex
    token2 = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    result1 = await backend.acquire(name=name, token=token1, duration=duration)
    result2 = await backend.acquire(name=name, token=token2, duration=duration)

    # Assert
    assert token1 != token2
    assert result1
    assert not result2


async def test_acquire_expired(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """Test acquire when expired."""
    # Arrange
    name = "test_acquire_expired"
    token = uuid4().hex

    # Act
    result = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )
    await sleep(expire_wait)
    result2 = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )

    # Assert
    assert result
    assert result2


async def test_acquire_already_acquired_expired(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """Test acquire when already acquired but expired."""
    # Arrange
    name = "test_acquire_already_acquired_expired" + uuid4().hex
    token1 = uuid4().hex
    token2 = uuid4().hex

    # Act
    result = await backend.acquire(
        name=name, token=token1, duration=expire_duration
    )
    await sleep(expire_wait)
    result2 = await backend.acquire(
        name=name, token=token2, duration=expire_duration
    )

    # Assert
    assert token1 != token2
    assert result
    assert result2


async def test_release_not_acquired(backend: LockBackend) -> None:
    """Test release when not acquired."""
    # Arrange
    name = "test_release" + uuid4().hex
    token = uuid4().hex

    # Act
    result = await backend.release(name=name, token=token)

    # Assert
    assert not result


async def test_release_acquired(backend: LockBackend) -> None:
    """Test release when acquired."""
    # Arrange
    name = "test_release_acquired" + uuid4().hex
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    result1 = await backend.acquire(name=name, token=token, duration=duration)
    result2 = await backend.release(name=name, token=token)

    # Assert
    assert result1
    assert result2


async def test_release_not_reantrant(backend: LockBackend) -> None:
    """Test release is not reantrant."""
    # Arrange
    name = "test_release_not_reantrant" + uuid4().hex
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    result1 = await backend.acquire(name=name, token=token, duration=duration)
    result2 = await backend.release(name=name, token=token)
    result3 = await backend.release(name=name, token=token)

    # Assert
    assert result1
    assert result2
    assert not result3


async def test_release_acquired_expired(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """Test release when acquired but expired."""
    # Arrange
    name = "test_release_acquired_expired" + uuid4().hex
    token = uuid4().hex

    # Act
    result1 = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )
    await sleep(expire_wait)
    result2 = await backend.release(name=name, token=token)

    # Assert
    assert result1
    assert not result2


async def test_release_not_acquired_expired(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """Test release when not acquired but expired."""
    # Arrange
    name = "test_release_not_acquired_expired" + uuid4().hex
    token = uuid4().hex

    # Act
    result1 = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )
    await sleep(expire_wait)
    result2 = await backend.release(name=name, token=token)

    # Assert
    assert result1
    assert not result2


async def test_locked(backend: LockBackend) -> None:
    """Test locked."""
    # Arrange
    name = "test_locked" + uuid4().hex
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    locked_before = await backend.locked(name=name)
    await backend.acquire(name=name, token=token, duration=duration)
    locked_after = await backend.locked(name=name)

    # Assert
    assert locked_before is False
    assert locked_after is True


async def test_owned(backend: LockBackend) -> None:
    """Test owned."""
    # Arrange
    name = "test_owned" + uuid4().hex
    token = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    owned_before = await backend.owned(name=name, token=token)
    await backend.acquire(name=name, token=token, duration=duration)
    owned_after = await backend.owned(name=name, token=token)

    # Assert
    assert owned_before is False
    assert owned_after is True


async def test_acquire_returns_fencing_token(backend: LockBackend) -> None:
    """A fresh acquire returns a positive fencing token."""
    # Arrange
    name = "test_fence_fresh" + uuid4().hex
    token = uuid4().hex

    # Act
    fence = await backend.acquire(name=name, token=token, duration=LONG)

    # Assert
    assert fence is not None
    assert fence >= 1


async def test_not_acquired_returns_none(backend: LockBackend) -> None:
    """A blocked acquire returns None, not a fencing token."""
    # Arrange
    name = "test_fence_blocked" + uuid4().hex
    token1 = uuid4().hex
    token2 = uuid4().hex

    # Act
    fence1 = await backend.acquire(name=name, token=token1, duration=LONG)
    fence2 = await backend.acquire(name=name, token=token2, duration=LONG)

    # Assert
    assert fence1 is not None
    assert fence2 is None


async def test_extend_keeps_same_fencing_token(backend: LockBackend) -> None:
    """The same holder extending the lease keeps its fencing token."""
    # Arrange
    name = "test_fence_extend" + uuid4().hex
    token = uuid4().hex

    # Act
    fence1 = await backend.acquire(name=name, token=token, duration=LONG)
    fence2 = await backend.acquire(name=name, token=token, duration=LONG)

    # Assert
    assert fence1 is not None
    assert fence2 == fence1


async def test_takeover_after_expiry_bumps_fencing_token(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """A takeover after expiry returns a strictly greater fencing token."""
    # Arrange
    name = "test_fence_takeover" + uuid4().hex
    token1 = uuid4().hex
    token2 = uuid4().hex

    # Act
    fence1 = await backend.acquire(
        name=name, token=token1, duration=expire_duration
    )
    await sleep(expire_wait)
    fence2 = await backend.acquire(
        name=name, token=token2, duration=expire_duration
    )

    # Assert
    assert fence1 is not None
    assert fence2 is not None
    assert fence2 > fence1


async def test_same_holder_after_expiry_gets_a_new_fencing_token(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """The same holder taking its expired lease again gets a greater fencing token.

    A lock compares that token with the one it holds, so an extend after
    the lease expired reports the loss even when no peer took the lease.
    """
    # Arrange
    name = "test_fence_same_holder_expiry" + uuid4().hex
    token = uuid4().hex

    # Act
    fence1 = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )
    await sleep(expire_wait)
    fence2 = await backend.acquire(
        name=name, token=token, duration=expire_duration
    )
    await backend.release(name=name, token=token)

    # Assert
    assert fence1 is not None
    assert fence2 is not None
    assert fence2 > fence1


async def test_reacquire_after_release_keeps_climbing(
    backend: LockBackend,
) -> None:
    """Release then re-acquire returns a strictly greater fencing token.

    The per-name high-water counter survives release on every backend, so
    fencing tokens never repeat across release and re-acquire cycles.
    """
    # Arrange
    name = "test_fence_reacquire" + uuid4().hex
    token = uuid4().hex

    # Act
    fence1 = await backend.acquire(name=name, token=token, duration=LONG)
    await backend.release(name=name, token=token)
    fence2 = await backend.acquire(name=name, token=token, duration=LONG)

    # Assert
    assert fence1 is not None
    assert fence2 is not None
    assert fence2 > fence1


async def test_owned_another(backend: LockBackend) -> None:
    """Test owned another."""
    # Arrange
    name = "test_owned_another" + uuid4().hex
    token1 = uuid4().hex
    token2 = uuid4().hex
    duration = timedelta(seconds=1)

    # Act
    owned_before = await backend.owned(name=name, token=token1)
    await backend.acquire(name=name, token=token1, duration=duration)
    owned_after = await backend.owned(name=name, token=token2)

    # Assert
    assert owned_before is False
    assert owned_after is False


async def test_release_another(backend: LockBackend) -> None:
    """Test a token that does not hold the lock cannot release it."""
    # Arrange
    name = "test_release_another" + uuid4().hex
    holder = uuid4().hex
    other = uuid4().hex

    # Act
    await backend.acquire(name=name, token=holder, duration=LONG)
    released = await backend.release(name=name, token=other)

    # Assert
    assert released is False
    assert await backend.owned(name=name, token=holder) is True


async def test_a_lease_is_rounded_up_never_down(
    backend: LockBackend, backend_name: str
) -> None:
    """A lease of 1001 ms is held, and gone before a whole extra second.

    Kubernetes rounds it up to two whole seconds, so it is still held past
    one second. Every other backend holds it to the millisecond. Each check
    keeps a wide margin from the expiry, timed from the earliest the lease
    can have started for the held check and the latest for the gone one.
    """
    # Arrange
    name = "test_lease_rounding" + uuid4().hex
    token = uuid4().hex
    other = uuid4().hex
    lease = timedelta(milliseconds=1001)
    held_at, gone_at = (
        (1.3, 2.7) if backend_name == "kubernetes" else (0.5, 1.6)
    )
    # Warm the connection and the scripts this key's calls use, so the
    # timed window below holds warm round trips, not a cold start.
    await backend.acquire(name=name, token=other, duration=LONG_LEASE)
    await backend.release(name=name, token=other)
    await backend.owned(name=name, token=token)
    before = time_module.monotonic()

    # Act
    await backend.acquire(name=name, token=token, duration=lease)
    after = time_module.monotonic()
    await sleep_until(before + held_at)
    held = await backend.owned(name=name, token=token)
    await sleep_until(after + gone_at)
    taken = await backend.acquire(name=name, token=other, duration=lease)

    # Assert
    assert held is True
    assert taken is not None


async def test_auto_extend_holds_past_several_leases(
    backend: LockBackend, expire_duration: timedelta, expire_wait: float
) -> None:
    """A hold with `auto_extend=True` keeps the lock long after its lease."""
    # Arrange
    name = "test_auto_extend" + uuid4().hex
    mine, theirs = (
        Lock(
            name, backend=backend, worker=worker, lease_duration=expire_duration
        )
        for worker in ("worker_0", "worker_1")
    )

    # Act
    async with mine.hold(timeout=None, auto_extend=True) as held:
        await sleep(expire_wait * 2)
        with pytest.raises(WouldBlockError):
            await theirs.acquire_nowait()
        owned = await mine.owned()

    # Assert
    assert held.fencing_token >= 1
    assert owned
    assert not await mine.locked()


class _FakeContainer:
    """Minimal stand-in for the parts of `DockerContainer` the k3s wait uses."""

    def __init__(self, results: list[int | Exception]) -> None:
        """Queue one result per probe, an exception instance or an exit code."""
        self.results = results
        self.calls = 0

    def exec(self, command: str) -> tuple[int, bytes]:  # noqa: ARG002
        """Return the next queued exit code, or raise the next queued error."""
        result = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        if isinstance(result, Exception):
            raise result
        return (result, b"")

    def get_wrapped_container(self) -> object:
        """Report no state, matching a container that has gone away."""
        msg = "no such container"
        raise APIError(msg)


def test_wait_for_k3s_retries_while_container_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the k3s wait treats a not-running container as not ready yet."""
    # Arrange
    expected_probes = 2
    monkeypatch.setattr(time_module, "sleep", lambda _: None)
    container = _FakeContainer([APIError("is not running"), 0])

    # Act
    wait_for_k3s(container, timeout=10)  # ty: ignore[invalid-argument-type]

    # Assert
    assert container.calls == expected_probes


def test_wait_for_k3s_reports_container_state_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test the timeout message carries the container state."""
    # Arrange
    monkeypatch.setattr(time_module, "sleep", lambda _: None)
    container = _FakeContainer([APIError("is not running")])

    # Act
    with pytest.raises(
        TimeoutError, match="container state unavailable"
    ) as error:
        wait_for_k3s(container, timeout=0.01)  # ty: ignore[invalid-argument-type]

    # Assert
    assert "did not become ready" in str(error.value)


async def test_a_token_with_a_nul_holds_the_lock(backend: LockBackend) -> None:
    """A token that holds a NUL acquires, owns and releases, as any other."""
    name = "test_nul_token" + uuid4().hex
    token = f"worker\x00{uuid4().hex}"
    duration = timedelta(seconds=10)

    assert await backend.acquire(name=name, token=token, duration=duration)
    assert await backend.owned(name=name, token=token)
    assert not await backend.owned(name=name, token="worker")
    assert await backend.release(name=name, token=token)
    assert not await backend.locked(name=name)
