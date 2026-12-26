"""Test Semaphore Backends.

One conformance suite every backend must pass. The invariants are the same
everywhere: never more than `limit` live permits, a permit that expired comes
back, a holder whose permit expired learns it, a release only ever drops its
own permit, and the expiry is read from the store clock.
"""

import time
from asyncio import sleep
from collections.abc import AsyncGenerator, Generator
from datetime import timedelta
from uuid import uuid4

import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer

from grelmicro.coordination._protocol import SemaphoreBackend
from grelmicro.coordination.memory import MemorySemaphoreAdapter
from grelmicro.coordination.postgres import PostgresSemaphoreAdapter
from grelmicro.coordination.redis import RedisSemaphoreAdapter
from grelmicro.coordination.sqlite import SQLiteSemaphoreAdapter
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.providers.valkey import ValkeyProvider
from tests._redis_cluster import CLUSTERS, cluster_provider, unique_prefix

pytestmark = [pytest.mark.timeout(30, func_only=True)]

LEASE = timedelta(seconds=10)

LIMIT = 3
"""The limit most tests fill."""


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
        *(
            pytest.param(name, marks=[pytest.mark.integration])
            for name in CLUSTERS
        ),
        pytest.param("postgres", marks=[pytest.mark.integration]),
    ],
    scope="module",
)
def backend_name(request: pytest.FixtureRequest) -> str:
    """Backend Name."""
    return request.param


@pytest.fixture(scope="module")
def container(
    backend_name: str, monkeypatch: pytest.MonkeyPatch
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
    else:
        yield None


@pytest.fixture(scope="module")
async def backend(
    backend_name: str,
    container: DockerContainer | None,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[SemaphoreBackend]:
    """Semaphore backend under test."""
    if backend_name in CLUSTERS:
        # No hash tag: each call touches one key, so a cross-slot call
        # would fail here.
        provider = cluster_provider(request, backend_name)
        async with (
            provider,
            RedisSemaphoreAdapter(
                provider=provider, prefix=unique_prefix()
            ) as backend,
        ):
            yield backend
    elif backend_name in ("redis", "valkey") and container:
        port = container.get_exposed_port(6379)
        kind = RedisProvider if backend_name == "redis" else ValkeyProvider
        provider = kind(f"redis://localhost:{port}/0")
        async with RedisSemaphoreAdapter(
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
            PostgresSemaphoreAdapter(provider=provider) as backend,
        ):
            yield backend
    elif backend_name == "memory":
        async with MemorySemaphoreAdapter() as backend:
            yield backend
    else:
        provider = SQLiteProvider(":memory:")
        async with (
            provider,
            SQLiteSemaphoreAdapter(provider=provider) as backend,
        ):
            yield backend


@pytest.fixture
def short_lease(backend_name: str) -> timedelta:
    """Return a lease short enough to watch expire, with margin for the store."""
    if backend_name in ("memory", "sqlite"):
        return timedelta(milliseconds=200)
    return timedelta(seconds=1)


def _name() -> str:
    """Return a semaphore name no other test uses."""
    return f"semaphore:{uuid4().hex}"


async def _take(
    backend: SemaphoreBackend,
    name: str,
    limit: int,
    duration: timedelta = LEASE,
) -> str | None:
    """Ask for a permit under a fresh token, returning the token when granted."""
    token = uuid4().hex
    granted = await backend.acquire_permit(
        name=name, token=token, limit=limit, duration=duration
    )
    return token if granted else None


async def test_grants_up_to_the_limit(backend: SemaphoreBackend) -> None:
    """`limit` tokens get a permit, the next one is refused."""
    # Arrange
    name = _name()

    # Act
    granted = [await _take(backend, name, LIMIT) for _ in range(LIMIT + 1)]

    # Assert
    assert all(granted[:LIMIT])
    assert granted[LIMIT] is None
    assert await backend.permits_held(name=name) == LIMIT


async def test_a_token_renews_its_own_permit(backend: SemaphoreBackend) -> None:
    """Asking again under a held token renews it, it takes no second permit."""
    # Arrange
    name = _name()
    token = await _take(backend, name, 2)
    assert token is not None

    # Act
    again = await backend.acquire_permit(
        name=name, token=token, limit=2, duration=LEASE
    )

    # Assert
    assert again
    assert await backend.permits_held(name=name) == 1


async def test_a_held_token_is_renewed_at_the_limit(
    backend: SemaphoreBackend,
) -> None:
    """A retry of a granted call is granted even when every permit is held."""
    # Arrange
    name = _name()
    token = await _take(backend, name, 1)
    assert token is not None

    # Act
    again = await backend.acquire_permit(
        name=name, token=token, limit=1, duration=LEASE
    )

    # Assert
    assert again
    assert await backend.permits_held(name=name) == 1


async def test_a_release_frees_a_permit(backend: SemaphoreBackend) -> None:
    """A released permit is taken by the next token."""
    # Arrange
    name = _name()
    first = await _take(backend, name, 1)
    assert first is not None
    assert await _take(backend, name, 1) is None

    # Act
    released = await backend.release_permit(name=name, token=first)

    # Assert
    assert released
    assert await _take(backend, name, 1) is not None


async def test_a_release_drops_only_its_own_permit(
    backend: SemaphoreBackend,
) -> None:
    """A token that holds nothing frees nothing."""
    # Arrange
    name = _name()
    holder = await _take(backend, name, 2)
    assert holder is not None

    # Act
    released = await backend.release_permit(name=name, token=uuid4().hex)

    # Assert
    assert not released
    assert await backend.owns_permit(name=name, token=holder)
    assert await backend.permits_held(name=name) == 1


async def test_an_expired_permit_comes_back(
    backend: SemaphoreBackend, short_lease: timedelta
) -> None:
    """A holder that never releases frees its permit when its lease ends."""
    # Arrange
    name = _name()
    assert await _take(backend, name, 1, short_lease) is not None
    assert await _take(backend, name, 1) is None

    # Act
    await sleep(short_lease.total_seconds() + 0.3)

    # Assert
    assert await backend.permits_held(name=name) == 0
    assert await _take(backend, name, 1) is not None


async def test_a_late_release_never_frees_another_permit(
    backend: SemaphoreBackend, short_lease: timedelta
) -> None:
    """A release after the lease ended is refused, the new holder keeps its permit."""
    # Arrange
    name = _name()
    late = await _take(backend, name, 1, short_lease)
    assert late is not None
    await sleep(short_lease.total_seconds() + 0.3)
    newcomer = await _take(backend, name, 1)
    assert newcomer is not None

    # Act
    released = await backend.release_permit(name=name, token=late)

    # Assert
    assert not released
    assert await backend.owns_permit(name=name, token=newcomer)
    assert await backend.permits_held(name=name) == 1


async def test_a_lost_permit_is_never_renewed(
    backend: SemaphoreBackend, short_lease: timedelta
) -> None:
    """A renewal after the lease ended is refused, even with permits free."""
    # Arrange
    name = _name()
    token = await _take(backend, name, LIMIT, short_lease)
    assert token is not None
    await sleep(short_lease.total_seconds() + 0.3)

    # Act
    renewed = await backend.renew_permit(name=name, token=token, duration=LEASE)

    # Assert
    assert not renewed
    assert not await backend.owns_permit(name=name, token=token)
    assert await backend.permits_held(name=name) == 0


async def test_a_renewal_extends_the_lease(
    backend: SemaphoreBackend, short_lease: timedelta
) -> None:
    """A renewed permit outlives its first lease."""
    # Arrange
    name = _name()
    token = await _take(backend, name, 1, short_lease)
    assert token is not None

    # Act
    renewed = await backend.renew_permit(name=name, token=token, duration=LEASE)
    await sleep(short_lease.total_seconds() + 0.3)

    # Assert
    assert renewed
    assert await backend.owns_permit(name=name, token=token)


async def test_renewing_a_token_that_never_held_is_refused(
    backend: SemaphoreBackend,
) -> None:
    """A renewal never grants a permit."""
    # Arrange
    name = _name()

    # Act
    renewed = await backend.renew_permit(
        name=name, token=uuid4().hex, duration=LEASE
    )

    # Assert
    assert not renewed
    assert await backend.permits_held(name=name) == 0


async def test_each_call_counts_against_its_own_limit(
    backend: SemaphoreBackend,
) -> None:
    """Replicas with different limits are held to the limit each one passes."""
    # Arrange
    name = _name()
    assert await _take(backend, name, 2) is not None
    assert await _take(backend, name, 2) is not None

    # Act
    smaller = await _take(backend, name, 2)
    larger = await _take(backend, name, LIMIT)
    lowered = await _take(backend, name, 1)

    # Assert
    assert smaller is None
    assert larger is not None
    assert lowered is None
    assert await backend.permits_held(name=name) == LIMIT


async def test_names_do_not_share_permits(backend: SemaphoreBackend) -> None:
    """Names that extend another name hold permits of their own."""
    # Arrange
    base = _name()
    names = [base, f"{base}:r", f"{base}:i", f"fence:{base}", f"le_us:{base}"]

    # Act
    granted = [await _take(backend, name, 1) for name in names]

    # Assert
    assert all(granted)
    assert [await backend.permits_held(name=name) for name in names] == [1] * 5


async def test_a_permit_is_rounded_up_never_down(
    backend: SemaphoreBackend,
) -> None:
    """A lease of 1001 ms is held at 0.5 s, and gone before 1.6 s."""
    # Arrange
    name = _name()
    before = time.monotonic()
    token = await _take(backend, name, 1, timedelta(milliseconds=1001))
    after = time.monotonic()
    assert token is not None

    # Act
    await sleep(0.5 - (time.monotonic() - before))
    held = await backend.owns_permit(name=name, token=token)
    await sleep(1.6 - (time.monotonic() - after))
    gone = await backend.owns_permit(name=name, token=token)

    # Assert
    assert held
    assert not gone


async def test_the_expiry_comes_from_the_store_clock(
    backend: SemaphoreBackend,
    backend_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller whose clock runs an hour behind still gets the full lease.

    Only the duration reaches the store, so a replica with a wrong clock
    neither shortens nor stretches a permit.
    """
    if backend_name == "memory":
        pytest.skip("the memory store's clock is the process clock")
    # Arrange
    name = _name()
    token = uuid4().hex
    real_time, real_monotonic = time.time, time.monotonic
    hour = 3600.0

    # Act
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: real_time() - hour)
        patch.setattr(time, "monotonic", lambda: real_monotonic() - hour)
        granted = await backend.acquire_permit(
            name=name, token=token, limit=1, duration=LEASE
        )

    # Assert
    assert granted
    assert await backend.owns_permit(name=name, token=token)
    assert await backend.permits_held(name=name) == 1
