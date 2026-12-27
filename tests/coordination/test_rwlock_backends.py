"""Test Read-Write Lock Backends.

One conformance suite every backend must pass. The invariants are the same
everywhere: a writer is never concurrent with a reader, the generation only
grows, a waiting writer keeps new readers out, and an expired holder never
blocks anyone.
"""

import time
from asyncio import gather, sleep
from collections.abc import AsyncGenerator, Generator
from datetime import timedelta
from uuid import uuid4

import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer
from testcontainers.core.container import DockerContainer

from grelmicro.coordination._protocol import ReadWriteLockBackend
from grelmicro.coordination.kubernetes import KubernetesReadWriteLockAdapter
from grelmicro.coordination.memory import MemoryReadWriteLockAdapter
from grelmicro.coordination.postgres import PostgresReadWriteLockAdapter
from grelmicro.coordination.redis import RedisReadWriteLockAdapter
from grelmicro.coordination.sqlite import SQLiteReadWriteLockAdapter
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
from tests.coordination.utils import LONG_LEASE, sleep_until

pytestmark = [pytest.mark.timeout(30, func_only=True)]

LEASE = timedelta(seconds=10)

_READERS = 3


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


@pytest.fixture(scope="module")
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
    elif backend_name in ("memory", "sqlite", *CLUSTERS):
        yield None


@pytest.fixture(scope="module")
def expire_duration(backend_name: str) -> timedelta:
    """Lease duration for expiration tests, scaled per backend.

    Kubernetes rounds the duration up to whole seconds, and the networked
    backends need enough margin to survive container-side clock drift.
    The in-process Memory and SQLite backends can use a sub-second value.
    """
    if backend_name in ("memory", "sqlite"):
        return timedelta(milliseconds=200)
    return timedelta(seconds=1)


@pytest.fixture(scope="module")
def expire_wait(backend_name: str, expire_duration: timedelta) -> float:
    """Sleep duration to wait past lease expiration."""
    if backend_name == "kubernetes":
        return expire_duration.total_seconds() + 1.0
    return expire_duration.total_seconds() + 0.3


@pytest.fixture(scope="module")
async def backend(
    backend_name: str,
    container: DockerContainer | None,
    request: pytest.FixtureRequest,
) -> AsyncGenerator[ReadWriteLockBackend]:
    """Read-write lock backend under test."""
    if backend_name in CLUSTERS:
        provider = cluster_provider(request, backend_name)
        async with (
            provider,
            RedisReadWriteLockAdapter(
                provider=provider, prefix=hash_tag_prefix()
            ) as backend,
        ):
            yield backend
    elif backend_name == "redis" and container:
        port = container.get_exposed_port(6379)
        provider = RedisProvider(f"redis://localhost:{port}/0")
        async with RedisReadWriteLockAdapter(provider=provider) as backend:
            yield backend
    elif backend_name == "valkey" and container:
        port = container.get_exposed_port(6379)
        provider = ValkeyProvider(f"redis://localhost:{port}/0")
        async with RedisReadWriteLockAdapter(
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
            PostgresReadWriteLockAdapter(provider=provider) as backend,
        ):
            yield backend
    elif backend_name == "memory":
        async with MemoryReadWriteLockAdapter() as backend:
            yield backend
    elif backend_name == "sqlite":
        provider = SQLiteProvider(":memory:")
        async with (
            provider,
            SQLiteReadWriteLockAdapter(
                provider=provider, table_name="rwlocks"
            ) as backend,
        ):
            yield backend
    elif backend_name == "kubernetes":
        # `container` points the adapter at the shared k3s server through
        # the environment, so it is a dependency even though it yields None.
        async with KubernetesReadWriteLockAdapter(
            namespace="default"
        ) as backend:
            yield backend


async def test_readers_share(backend: ReadWriteLockBackend) -> None:
    """Several readers hold the lock at the same time."""
    name = "test_readers_share"
    tokens = [uuid4().hex for _ in range(_READERS)]

    granted = [
        await backend.acquire_read(name=name, token=token, duration=LEASE)
        for token in tokens
    ]

    assert all(generation is not None for generation in granted)
    state = await backend.state(name=name)
    assert state.readers == _READERS
    assert not state.writing


async def test_concurrent_reader_releases_all_succeed(
    backend: ReadWriteLockBackend,
) -> None:
    """Many readers that release at once each drop their lease.

    On Kubernetes each release is a write that races the others for the one
    Lease, so most of them lose the first write and retry.
    """
    name = "test_concurrent_reader_releases_all_succeed"
    tokens = [uuid4().hex for _ in range(16)]
    for token in tokens:
        assert (
            await backend.acquire_read(name=name, token=token, duration=LEASE)
            is not None
        )

    released = await gather(
        *(backend.release_read(name=name, token=token) for token in tokens)
    )

    assert released == [True] * len(tokens)
    assert (await backend.state(name=name)).readers == 0


async def test_writer_excludes_readers(backend: ReadWriteLockBackend) -> None:
    """A live writer keeps readers out."""
    name = "test_writer_excludes_readers"
    writer, reader = uuid4().hex, uuid4().hex

    grant = await backend.acquire_write(name=name, token=writer, duration=LEASE)
    refused = await backend.acquire_read(
        name=name, token=reader, duration=LEASE
    )

    assert grant is not None
    assert refused is None


async def test_readers_exclude_writer(backend: ReadWriteLockBackend) -> None:
    """A reader keeps a writer out, and the writer records an intent."""
    name = "test_readers_exclude_writer"
    reader, writer = uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    refused = await backend.acquire_write(
        name=name, token=writer, duration=LEASE
    )

    assert refused is None
    assert (await backend.state(name=name)).waiting_writers == 1


async def test_waiting_writer_blocks_new_readers(
    backend: ReadWriteLockBackend,
) -> None:
    """A recorded intent keeps new readers out while old readers finish."""
    name = "test_waiting_writer_blocks_new_readers"
    reader, writer, latecomer = uuid4().hex, uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    await backend.acquire_write(name=name, token=writer, duration=LEASE)

    assert (
        await backend.acquire_read(name=name, token=latecomer, duration=LEASE)
        is None
    )
    assert (
        await backend.acquire_read(name=name, token=reader, duration=LEASE)
        is not None
    )


async def test_writer_enters_after_last_reader_leaves(
    backend: ReadWriteLockBackend,
) -> None:
    """The waiting writer is granted once the last reader releases."""
    name = "test_writer_enters_after_last_reader_leaves"
    reader, writer = uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert await backend.release_read(name=name, token=reader)

    grant = await backend.acquire_write(name=name, token=writer, duration=LEASE)

    assert grant is not None
    assert not grant.poisoned
    assert (await backend.state(name=name)).waiting_writers == 0


async def test_nowait_writer_records_no_intent(
    backend: ReadWriteLockBackend,
) -> None:
    """A try that does not wait leaves readers free to arrive."""
    name = "test_nowait_writer_records_no_intent"
    reader, writer, latecomer = uuid4().hex, uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    refused = await backend.acquire_write(
        name=name, token=writer, duration=LEASE, intent=False
    )

    assert refused is None
    assert (await backend.state(name=name)).waiting_writers == 0
    assert (
        await backend.acquire_read(name=name, token=latecomer, duration=LEASE)
        is not None
    )


async def test_cancel_intent_lets_readers_in(
    backend: ReadWriteLockBackend,
) -> None:
    """A writer that stops waiting stops holding readers out."""
    name = "test_cancel_intent_lets_readers_in"
    reader, writer, latecomer = uuid4().hex, uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert await backend.cancel_intent(name=name, token=writer)
    assert not await backend.cancel_intent(name=name, token=writer)

    assert (
        await backend.acquire_read(name=name, token=latecomer, duration=LEASE)
        is not None
    )


async def test_generation_grows_per_write(
    backend: ReadWriteLockBackend,
) -> None:
    """Each write acquisition mints a strictly greater fencing token."""
    name = "test_generation_grows_per_write"
    first, second = uuid4().hex, uuid4().hex

    grant_first = await backend.acquire_write(
        name=name, token=first, duration=LEASE
    )
    assert grant_first is not None
    await backend.release_write(name=name, token=first)
    grant_second = await backend.acquire_write(
        name=name, token=second, duration=LEASE
    )

    assert grant_second is not None
    assert grant_second.fencing_token > grant_first.fencing_token


async def test_same_writer_extend_keeps_generation(
    backend: ReadWriteLockBackend,
) -> None:
    """A renewal by the holder keeps its fencing token."""
    name = "test_same_writer_extend_keeps_generation"
    writer = uuid4().hex

    first = await backend.acquire_write(name=name, token=writer, duration=LEASE)
    second = await backend.acquire_write(
        name=name, token=writer, duration=LEASE
    )

    assert first is not None
    assert second is not None
    assert first.fencing_token == second.fencing_token


async def test_reader_sees_write_generation(
    backend: ReadWriteLockBackend,
) -> None:
    """A read taken after a write observes that write's generation."""
    name = "test_reader_sees_write_generation"
    writer, reader = uuid4().hex, uuid4().hex

    grant = await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert grant is not None
    await backend.release_write(name=name, token=writer)
    generation = await backend.acquire_read(
        name=name, token=reader, duration=LEASE
    )

    assert generation == grant.fencing_token


async def test_expired_reader_does_not_block_writer(
    backend: ReadWriteLockBackend,
    expire_duration: timedelta,
    expire_wait: float,
) -> None:
    """A reader that died is reaped by the writer's own acquire."""
    name = "test_expired_reader_does_not_block_writer"
    reader, writer = uuid4().hex, uuid4().hex

    await backend.acquire_read(
        name=name, token=reader, duration=expire_duration
    )
    await sleep(expire_wait)
    grant = await backend.acquire_write(name=name, token=writer, duration=LEASE)

    assert grant is not None


async def test_expired_writer_poisons_the_next(
    backend: ReadWriteLockBackend,
    expire_duration: timedelta,
    expire_wait: float,
) -> None:
    """A writer that died without releasing is reported to its successor."""
    name = "test_expired_writer_poisons_the_next"
    dead, next_writer = uuid4().hex, uuid4().hex

    await backend.acquire_write(name=name, token=dead, duration=expire_duration)
    await sleep(expire_wait)
    grant = await backend.acquire_write(
        name=name, token=next_writer, duration=LEASE
    )

    assert grant is not None
    assert grant.poisoned


async def test_clean_release_does_not_poison(
    backend: ReadWriteLockBackend,
) -> None:
    """A writer that released cleanly leaves no poison behind."""
    name = "test_clean_release_does_not_poison"
    first, second = uuid4().hex, uuid4().hex

    await backend.acquire_write(name=name, token=first, duration=LEASE)
    assert await backend.release_write(name=name, token=first)
    grant = await backend.acquire_write(name=name, token=second, duration=LEASE)

    assert grant is not None
    assert not grant.poisoned


async def test_downgrade_hands_no_gap_to_another_writer(
    backend: ReadWriteLockBackend,
) -> None:
    """A downgrade leaves the caller reading and keeps writers out."""
    name = "test_downgrade_hands_no_gap"
    writer, other = uuid4().hex, uuid4().hex

    grant = await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert grant is not None
    generation = await backend.downgrade(
        name=name, token=writer, duration=LEASE
    )

    assert generation == grant.fencing_token
    assert await backend.owned_read(name=name, token=writer)
    assert not await backend.owned_write(name=name, token=writer)
    assert (
        await backend.acquire_write(
            name=name, token=other, duration=LEASE, intent=False
        )
        is None
    )


async def test_downgrade_without_the_lock(
    backend: ReadWriteLockBackend,
) -> None:
    """A caller that does not hold the write lock cannot downgrade."""
    name = "test_downgrade_without_the_lock"

    assert (
        await backend.downgrade(name=name, token=uuid4().hex, duration=LEASE)
        is None
    )


async def test_release_reports_what_it_did(
    backend: ReadWriteLockBackend,
) -> None:
    """Releasing a lease that is not held reports `False`."""
    name = "test_release_reports_what_it_did"
    token = uuid4().hex

    assert not await backend.release_read(name=name, token=token)
    assert not await backend.release_write(name=name, token=token)
    await backend.acquire_read(name=name, token=token, duration=LEASE)
    assert await backend.release_read(name=name, token=token)


async def test_owned_and_state_on_a_fresh_name(
    backend: ReadWriteLockBackend,
) -> None:
    """A name nobody touched reads as free."""
    name = f"test_fresh_{uuid4().hex}"

    state = await backend.state(name=name)

    assert state == type(state)(
        generation=0, writing=False, readers=0, waiting_writers=0
    )
    assert not await backend.owned_read(name=name, token="nobody")
    assert not await backend.owned_write(name=name, token="nobody")


async def test_owned_tracks_the_holder(backend: ReadWriteLockBackend) -> None:
    """`owned_read` and `owned_write` follow the live holder."""
    name = "test_owned_tracks_the_holder"
    reader, writer = uuid4().hex, uuid4().hex

    await backend.acquire_read(name=name, token=reader, duration=LEASE)
    assert await backend.owned_read(name=name, token=reader)
    assert not await backend.owned_write(name=name, token=reader)
    await backend.release_read(name=name, token=reader)

    await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert await backend.owned_write(name=name, token=writer)
    assert not await backend.owned_read(name=name, token=writer)


@pytest.mark.parametrize("kind", ["read", "write", "intent", "downgrade"])
async def test_a_lease_is_rounded_up_never_down(
    backend: ReadWriteLockBackend, backend_name: str, kind: str
) -> None:
    """A lease of 1001 ms is held, and gone before a whole extra second.

    A Kubernetes writer lease is rounded up to two whole seconds, so it is
    still held past one second. Every other lease is held to the
    millisecond. Each check keeps a wide margin from the expiry.
    """
    name = "rounding" + uuid4().hex
    token = uuid4().hex
    lease = timedelta(milliseconds=1001)
    whole_seconds = backend_name == "kubernetes" and kind == "write"
    held_at, gone_at = (1.3, 2.7) if whole_seconds else (0.5, 1.6)
    # Warm the connection and the scripts this key's calls use, so the
    # timed window below holds warm round trips, not a cold start.
    warm = uuid4().hex
    await backend.acquire_write(name=name, token=warm, duration=LONG_LEASE)
    await backend.release_write(name=name, token=warm)
    await backend.acquire_read(name=name, token=warm, duration=LONG_LEASE)
    await backend.release_read(name=name, token=warm)
    await backend.state(name=name)
    before = time.monotonic()
    if kind == "read":
        await backend.acquire_read(name=name, token=token, duration=lease)
    elif kind == "write":
        await backend.acquire_write(name=name, token=token, duration=lease)
    elif kind == "intent":
        await backend.acquire_read(name=name, token=uuid4().hex, duration=LEASE)
        await backend.acquire_write(name=name, token=token, duration=lease)
        before = time.monotonic()
        await backend.acquire_write(name=name, token=token, duration=lease)
    else:
        await backend.acquire_write(name=name, token=token, duration=LEASE)
        before = time.monotonic()
        await backend.downgrade(name=name, token=token, duration=lease)
    after = time.monotonic()

    await sleep_until(before + held_at)
    held = await backend.state(name=name)
    await sleep_until(after + gone_at)
    gone = await backend.state(name=name)

    count = {
        "read": lambda state: state.readers,
        "write": lambda state: int(state.writing),
        "intent": lambda state: state.waiting_writers,
        "downgrade": lambda state: state.readers,
    }[kind]
    reader_left = 1 if kind == "intent" else 0
    assert count(held) == 1
    assert count(gone) == 0
    assert gone.readers == reader_left


async def test_a_token_with_a_nul_holds_the_lock(
    backend: ReadWriteLockBackend,
) -> None:
    """A token that holds a NUL reads, writes and releases, as any other."""
    name = "test_nul_token"
    reader, writer = f"r\x00{uuid4().hex}", f"w\x00{uuid4().hex}"

    assert (
        await backend.acquire_read(name=name, token=reader, duration=LEASE)
        is not None
    )
    assert await backend.owned_read(name=name, token=reader)
    assert await backend.release_read(name=name, token=reader)
    assert await backend.acquire_write(name=name, token=writer, duration=LEASE)
    assert await backend.owned_write(name=name, token=writer)
    assert await backend.release_write(name=name, token=writer)
    assert (await backend.state(name=name)).readers == 0
