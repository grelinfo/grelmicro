"""Tests for the Redis Leader Election Backend."""

import time
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from anyio import sleep
from testcontainers.community.redis import RedisContainer

from grelmicro.coordination.redis import RedisLeaderElectionAdapter, _as_str
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.valkey import ValkeyProvider
from tests._redis_cluster import CLUSTERS, cluster_provider
from tests.coordination.utils import LONG_LEASE, sleep_until

pytestmark = [pytest.mark.timeout(30, func_only=True)]
"""Thirty seconds of test body, with container startup left to its own wait."""

URL = "redis://:test_password@test_host:1234/0"

DURATION = timedelta(seconds=1)
WAIT = DURATION.total_seconds() + 0.3
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def test_backend_with_implicit_env_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the backend builds its own from env vars."""
    monkeypatch.setenv("REDIS_URL", URL)

    backend = RedisLeaderElectionAdapter()

    assert backend.provider.url == URL
    assert backend._owns_provider is True


def test_backend_borrows_external_provider() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = RedisProvider(URL)
    backend = RedisLeaderElectionAdapter(provider=provider)

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_backend_env_prefix_passed_to_implicit_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`env_prefix=` reaches the implicit provider."""
    monkeypatch.setenv("CACHE_REDIS_URL", URL)

    backend = RedisLeaderElectionAdapter(env_prefix="CACHE_REDIS_")

    assert backend.provider.url == URL
    assert backend.provider.env_prefix == "CACHE_REDIS_"


def test_provider_factory_returns_redis_backend() -> None:
    """`RedisProvider.leaderelection_backend()` returns a bound backend."""
    provider = RedisProvider(URL)

    backend = provider.leaderelection_backend()

    assert isinstance(backend, RedisLeaderElectionAdapter)
    assert backend.provider is provider


def test_rebind_provider_borrows_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_rebind_provider` swaps the provider and marks it as not owned."""
    monkeypatch.setenv("REDIS_URL", URL)
    backend = RedisLeaderElectionAdapter()
    assert backend._owns_provider is True
    other = RedisProvider(URL)

    backend._rebind_provider(other)

    assert backend.provider is other
    assert backend._owns_provider is False


class _StubProvider:
    """Minimal `RedisProvider`-shaped stub tracking enter/exit calls."""

    def __init__(self) -> None:
        self.client = MagicMock()
        self.prefix = ""
        self.enter_count = 0
        self.exit_count = 0

    async def __aenter__(self) -> Self:
        self.enter_count += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.exit_count += 1


async def test_aenter_aexit_owned_provider_opens_and_closes_it() -> None:
    """When owned, the backend opens and closes its provider."""
    stub = _StubProvider()
    backend = RedisLeaderElectionAdapter(provider=stub)  # ty: ignore[invalid-argument-type]
    backend._owns_provider = True

    async with backend:
        pass

    assert stub.enter_count == 1
    assert stub.exit_count == 1


async def test_aenter_aexit_borrowed_provider_left_alone() -> None:
    """An external provider is not entered or exited by the backend."""
    stub = _StubProvider()
    backend = RedisLeaderElectionAdapter(provider=stub)  # ty: ignore[invalid-argument-type]

    async with backend:
        pass

    assert stub.enter_count == 0
    assert stub.exit_count == 0


def test_as_str_raises_on_missing_field() -> None:
    """`_as_str` raises when a stored field is missing."""
    with pytest.raises(
        ValueError, match="unexpected missing field in stored leader record"
    ):
        _as_str(None)


def test_as_str_passes_through_str() -> None:
    """`_as_str` returns a plain `str` unchanged."""
    assert _as_str("already-text") == "already-text"


@pytest.fixture(scope="module")
def monkeypatch() -> Generator[pytest.MonkeyPatch]:
    """Monkeypatch Module Scope."""
    monkeypatch = pytest.MonkeyPatch()
    yield monkeypatch
    monkeypatch.undo()


@pytest.fixture(scope="module")
def container() -> Generator[RedisContainer]:
    """Redis Test Container."""
    with RedisContainer() as container:
        yield container


@pytest.fixture(scope="module")
def valkey_container() -> Generator[RedisContainer]:
    """Valkey Test Container."""
    with RedisContainer(image="valkey/valkey:8.1") as container:
        yield container


@pytest.fixture(params=["redis", "valkey", *CLUSTERS])
async def backend(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[RedisLeaderElectionAdapter]:
    """Redis Leader Election Backend on each real server and each cluster."""
    if request.param in CLUSTERS:
        provider = cluster_provider(request, request.param)
    elif request.param == "valkey":
        valkey: RedisContainer = request.getfixturevalue("valkey_container")
        port = valkey.get_exposed_port(6379)
        provider = ValkeyProvider(f"redis://localhost:{port}/0")
    else:
        container: RedisContainer = request.getfixturevalue("container")
        port = container.get_exposed_port(6379)
        provider = RedisProvider(f"redis://localhost:{port}/0")
    async with (
        provider,
        RedisLeaderElectionAdapter(provider=provider) as backend,
    ):
        yield backend


@pytest.mark.integration
async def test_acquire_fresh(backend: RedisLeaderElectionAdapter) -> None:
    """A fresh election is acquired with zero transitions."""
    name = "acquire_fresh" + uuid4().hex
    token = uuid4().hex

    record = await backend.acquire_or_renew(
        name=name, token=token, duration=DURATION
    )

    assert record.holder == token
    assert record.transitions == 0
    assert record.acquired_at == record.renewed_at
    assert record.lease_duration == DURATION


@pytest.mark.integration
async def test_renew_same_holder_keeps_transitions(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """Renewing the same holder moves renewed_at but not acquired_at."""
    name = "renew_same" + uuid4().hex
    token = uuid4().hex

    first = await backend.acquire_or_renew(
        name=name, token=token, duration=DURATION
    )
    second = await backend.acquire_or_renew(
        name=name, token=token, duration=DURATION
    )

    assert second.holder == token
    assert second.transitions == first.transitions == 0
    assert second.acquired_at == first.acquired_at
    assert second.renewed_at >= first.renewed_at


@pytest.mark.integration
async def test_live_lease_blocks_other_holder(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """A different token cannot take a live lease and sees the holder."""
    name = "live_blocks" + uuid4().hex
    holder = uuid4().hex
    challenger = uuid4().hex

    await backend.acquire_or_renew(name=name, token=holder, duration=DURATION)
    record = await backend.acquire_or_renew(
        name=name, token=challenger, duration=DURATION
    )

    assert record.holder == holder
    assert record.transitions == 0


@pytest.mark.integration
async def test_takeover_after_expiry_increments_transitions(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """A new holder takes an expired lease and increments transitions."""
    name = "takeover" + uuid4().hex
    holder = uuid4().hex
    successor = uuid4().hex

    await backend.acquire_or_renew(name=name, token=holder, duration=DURATION)
    await sleep(WAIT)
    record = await backend.acquire_or_renew(
        name=name, token=successor, duration=DURATION
    )

    assert record.holder == successor
    assert record.transitions == 1
    assert record.acquired_at == record.renewed_at


@pytest.mark.integration
async def test_reacquire_after_expiry_keeps_transitions(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """Same holder reacquiring an expired lease keeps transitions."""
    name = "reacquire" + uuid4().hex
    token = uuid4().hex

    await backend.acquire_or_renew(name=name, token=token, duration=DURATION)
    await sleep(WAIT)
    record = await backend.acquire_or_renew(
        name=name, token=token, duration=DURATION
    )

    assert record.holder == token
    assert record.transitions == 0


@pytest.mark.integration
async def test_a_handover_after_release_counts_as_a_transition(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """The holder after a release starts one transition later, not at zero."""
    name = "handover" + uuid4().hex
    holder = uuid4().hex
    successor = uuid4().hex

    await backend.acquire_or_renew(name=name, token=holder, duration=DURATION)
    assert await backend.release(name=name, token=holder) is True
    assert await backend.get(name=name) is None
    record = await backend.acquire_or_renew(
        name=name, token=successor, duration=DURATION
    )

    assert record.holder == successor
    assert record.transitions == 1


@pytest.mark.integration
async def test_release_held_lease(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """The holder can release its live lease."""
    name = "release" + uuid4().hex
    token = uuid4().hex

    await backend.acquire_or_renew(name=name, token=token, duration=DURATION)
    released = await backend.release(name=name, token=token)
    again = await backend.release(name=name, token=token)

    assert released is True
    assert again is False
    assert await backend.get(name=name) is None


@pytest.mark.integration
async def test_release_other_holder_denied(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """A non-holder cannot release the lease."""
    name = "release_denied" + uuid4().hex
    holder = uuid4().hex
    other = uuid4().hex

    await backend.acquire_or_renew(name=name, token=holder, duration=DURATION)
    released = await backend.release(name=name, token=other)

    assert released is False


@pytest.mark.integration
async def test_get_returns_none_after_expiry(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """`get` returns the live record then `None` once it expires."""
    name = "get_expiry" + uuid4().hex
    token = uuid4().hex

    await backend.acquire_or_renew(name=name, token=token, duration=DURATION)
    live = await backend.get(name=name)
    await sleep(WAIT)
    expired = await backend.get(name=name)

    assert live is not None
    assert live.holder == token
    assert expired is None


@pytest.mark.integration
async def test_metadata_round_trips(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """Metadata stored on acquire is returned on get."""
    name = "metadata" + uuid4().hex
    token = uuid4().hex
    metadata = {"pod": "worker-1", "region": "eu-west"}

    await backend.acquire_or_renew(
        name=name, token=token, duration=DURATION, metadata=metadata
    )
    record = await backend.get(name=name)

    assert record is not None
    assert record.metadata == metadata


@pytest.mark.integration
async def test_a_lease_is_rounded_up_never_down(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """A lease of 1001 ms reads back exact, is held, and is gone well before 2 s."""
    name = "rounding" + uuid4().hex
    token = uuid4().hex
    # Warm the connection and the scripts this key's calls use, so the
    # timed window below holds warm round trips, not a cold start.
    warm = uuid4().hex
    await backend.acquire_or_renew(name=name, token=warm, duration=LONG_LEASE)
    await backend.release(name=name, token=warm)
    await backend.get(name=name)
    before = time.monotonic()

    record = await backend.acquire_or_renew(
        name=name, token=token, duration=timedelta(milliseconds=1001)
    )
    after = time.monotonic()
    await sleep_until(before + 0.5)
    held = await backend.get(name=name)
    await sleep_until(after + 1.6)
    gone = await backend.get(name=name)

    assert record.lease_duration == timedelta(milliseconds=1001)
    assert held is not None
    assert held.holder == token
    assert gone is None


@pytest.mark.integration
async def test_redis_leader_record_reads_back_to_the_microsecond(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """The lease and its times read back exact to the microsecond."""
    # Arrange
    name = "exact" + uuid4().hex
    token = uuid4().hex
    lease = timedelta(microseconds=1_000_001)

    # Act
    record = await backend.acquire_or_renew(
        name=name, token=token, duration=lease
    )
    stored = await backend.get(name=name)
    renewed_us = await backend.provider.client.hget(
        f"le_us:{name}", "renewed_at_us"
    )

    # Assert
    assert record.lease_duration == lease
    assert stored == record
    assert renewed_us is not None
    assert int(renewed_us) == (record.renewed_at - _EPOCH) // _MICROSECOND


@pytest.mark.integration
async def test_redis_leader_ignores_a_record_in_the_previous_format(
    backend: RedisLeaderElectionAdapter,
) -> None:
    """A record stored in seconds under the old key never blocks a leader."""
    # Arrange
    name = "previous" + uuid4().hex
    await backend.provider.client.hset(
        name,
        mapping={
            "holder": "old-worker",
            "lease_duration": "60",
            "acquired_at": str(time.time()),
            "renewed_at": str(time.time()),
            "transitions": "0",
            "metadata": "{}",
        },
    )

    # Act
    record = await backend.acquire_or_renew(
        name=name, token="new-worker", duration=DURATION
    )

    # Assert
    assert record.holder == "new-worker"
