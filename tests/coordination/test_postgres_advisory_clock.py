"""Postgres coordination calls that queue for their advisory lock.

Another session holds the lock of the name for longer than the lease the
call asks for. The lease must count from when the call gets the lock, so
it is still live when the call returns.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable
from datetime import timedelta
from uuid import uuid4

import pytest

from grelmicro.coordination.postgres import (
    _LEADER_ELECTION_ADVISORY_NAMESPACE,
    _READ_WRITE_ADVISORY_NAMESPACE,
    PostgresLeaderElectionAdapter,
    PostgresReadWriteLockAdapter,
)
from grelmicro.providers.postgres import PostgresProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(60)]

_LEASE = timedelta(seconds=1)
_HELD = 1.5
"""Seconds the other session holds the lock, longer than `_LEASE`."""


@pytest.fixture(scope="module")
async def provider() -> AsyncGenerator[PostgresProvider]:
    """Provide a Postgres provider in a container."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        async with PostgresProvider(
            f"postgresql://test:test@localhost:{port}/test"
        ) as provider:
            yield provider


async def _queued[T](
    provider: PostgresProvider, name: str, namespace: int, call: Awaitable[T]
) -> T:
    """Run `call` while another session holds the advisory lock of `name`."""
    async with provider.client.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, $2))",
            name,
            namespace,
        )
        queued = asyncio.ensure_future(call)
        await asyncio.sleep(_HELD)
        assert not queued.done()
        await transaction.rollback()
    return await queued


async def test_a_queued_read_acquire_leases_from_when_it_runs(
    provider: PostgresProvider,
) -> None:
    """A read lease taken after a wait for the lock is live when it returns."""
    async with PostgresReadWriteLockAdapter(provider=provider) as backend:
        name, token = "queued-read-" + uuid4().hex, uuid4().hex

        generation = await _queued(
            provider,
            name,
            _READ_WRITE_ADVISORY_NAMESPACE,
            backend.acquire_read(name=name, token=token, duration=_LEASE),
        )

        assert generation is not None
        assert await backend.owned_read(name=name, token=token)


async def test_a_queued_write_acquire_leases_from_when_it_runs(
    provider: PostgresProvider,
) -> None:
    """A write lease taken after a wait for the lock is live when it returns."""
    async with PostgresReadWriteLockAdapter(provider=provider) as backend:
        name, token = "queued-write-" + uuid4().hex, uuid4().hex

        grant = await _queued(
            provider,
            name,
            _READ_WRITE_ADVISORY_NAMESPACE,
            backend.acquire_write(name=name, token=token, duration=_LEASE),
        )

        assert grant is not None
        assert await backend.owned_write(name=name, token=token)


async def test_a_queued_downgrade_leases_from_when_it_runs(
    provider: PostgresProvider,
) -> None:
    """A read lease a downgrade takes after a wait for the lock is live."""
    async with PostgresReadWriteLockAdapter(provider=provider) as backend:
        name, token = "queued-downgrade-" + uuid4().hex, uuid4().hex
        assert await backend.acquire_write(
            name=name, token=token, duration=timedelta(seconds=30)
        )

        generation = await _queued(
            provider,
            name,
            _READ_WRITE_ADVISORY_NAMESPACE,
            backend.downgrade(name=name, token=token, duration=_LEASE),
        )

        assert generation is not None
        assert await backend.owned_read(name=name, token=token)


async def test_a_queued_leader_acquire_leases_from_when_it_runs(
    provider: PostgresProvider,
) -> None:
    """A leader lease taken after a wait for the lock is live when it returns."""
    async with PostgresLeaderElectionAdapter(provider=provider) as backend:
        name, token = "queued-leader-" + uuid4().hex, uuid4().hex

        record = await _queued(
            provider,
            name,
            _LEADER_ELECTION_ADVISORY_NAMESPACE,
            backend.acquire_or_renew(name=name, token=token, duration=_LEASE),
        )

        assert record.holder == token
        current = await backend.get(name=name)
        assert current is not None
        assert current.holder == token


@pytest.mark.parametrize(
    ("adapter", "table"),
    [
        (PostgresReadWriteLockAdapter, "rw_rollout"),
        (PostgresLeaderElectionAdapter, "le_rollout"),
    ],
)
async def test_a_new_replica_leaves_the_functions_of_an_old_one(
    provider: PostgresProvider,
    adapter: type[PostgresReadWriteLockAdapter | PostgresLeaderElectionAdapter],
    table: str,
) -> None:
    """The fixed timing lives under new function names.

    The adapter never replaces a function an older version calls, so a
    replica of that version restarting during a rollout replaces only its
    own, and never brings the old timing back to the new replicas.
    """
    async with adapter(provider=provider, table_name=table):
        created = await provider.client.fetch(
            "SELECT proname FROM pg_proc WHERE proname LIKE $1",
            f"{table}%",
        )

    names = sorted(row["proname"] for row in created)
    assert names
    assert [name for name in names if name.endswith("_v2")] == []
