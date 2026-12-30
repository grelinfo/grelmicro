"""Processes sharing one SQLite file share its outbox.

Each worker opens its own `SQLiteProvider` and runs its own relay on the
same file, as the workers of a server on one host do. A message staged in
one process is delivered by another, racing relays never deliver a message
twice while its lease holds, and a relay killed in the middle of a delivery
leaves the message to another relay once the lease lapses.
"""

from __future__ import annotations

import asyncio
import multiprocessing
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid7

import aiosqlite
import pytest

from grelmicro.outbox import Message, Outbox
from grelmicro.outbox._message import OutboxRecord
from grelmicro.outbox.sqlite import SQLiteOutboxAdapter
from grelmicro.providers.sqlite import SQLiteProvider

from .harness import run_workers

if TYPE_CHECKING:
    from multiprocessing.synchronize import Barrier, Event
    from pathlib import Path

    from .harness import Results

pytestmark = [pytest.mark.timeout(120)]

WORKERS = 2
MESSAGES = 40
BARRIER_TIMEOUT = 20.0
"""Seconds a worker waits for the others, so a crashed one fails the run."""

DELIVERY_TIMEOUT = 30.0
"""Seconds a relay waits for every message to be delivered."""

CRASH_LEASE = timedelta(seconds=1)
"""The lease of the relay that is killed, short so the test stays quick."""


async def _stage(path: str, count: int) -> None:
    """Stage `count` messages on the file, numbered from 0."""
    async with (
        SQLiteProvider(path) as provider,
        SQLiteOutboxAdapter(provider=provider) as backend,
        aiosqlite.connect(path) as db,
    ):
        await db.execute("BEGIN IMMEDIATE")
        for n in range(count):
            record = OutboxRecord(id=uuid7(), topic="job", payload={"n": n})
            await backend.enqueue(db, record)
        await db.commit()


def deliver(barrier: Barrier, results: Results, path: str) -> None:
    """Run a relay on the shared file until every message is delivered."""
    asyncio.run(_deliver(barrier, results, path))


async def _deliver(barrier: Barrier, results: Results, path: str) -> None:
    sqlite = SQLiteProvider(path)
    outbox = Outbox(
        sqlite,
        requires="host",
        poll_interval=0.02,
        batch_size=2,
        lease_duration=timedelta(seconds=60),
    )

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        await asyncio.sleep(0.01)
        results.append(message.payload["n"])

    barrier.wait(BARRIER_TIMEOUT)
    async with sqlite, outbox, asyncio.timeout(DELIVERY_TIMEOUT):
        while len(results) < MESSAGES:  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def test_relays_sharing_one_file_deliver_each_message_once(
    tmp_path: Path,
) -> None:
    """Messages staged in one process are delivered once by the others."""
    # Arrange
    path = str(tmp_path / "shared.db")
    asyncio.run(_stage(path, MESSAGES))

    # Act
    delivered = run_workers(deliver, WORKERS, path, timeout=60)

    # Assert
    assert sorted(delivered) == list(range(MESSAGES))


def hang_in_handler(path: str, started: Event) -> None:
    """Run a relay whose handler signals, then never returns."""
    asyncio.run(_hang_in_handler(path, started))


async def _hang_in_handler(path: str, started: Event) -> None:
    sqlite = SQLiteProvider(path)
    outbox = Outbox(
        sqlite,
        requires="host",
        poll_interval=0.02,
        lease_duration=CRASH_LEASE,
    )

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:  # noqa: ARG001
        started.set()
        await asyncio.Event().wait()

    async with sqlite, outbox:
        await asyncio.Event().wait()


async def _deliver_after_crash(path: str) -> list[int]:
    """Run a relay on the file and return the attempts it was handed."""
    sqlite = SQLiteProvider(path)
    outbox = Outbox(sqlite, requires="host", poll_interval=0.05)
    attempts: list[int] = []

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        attempts.append(message.attempts)

    async with sqlite, outbox, asyncio.timeout(DELIVERY_TIMEOUT):
        while not attempts:  # noqa: ASYNC110
            await asyncio.sleep(0.02)
        # Long enough for a duplicate to show up, were there one.
        await asyncio.sleep(0.3)
    return attempts


def test_a_relay_killed_mid_delivery_leaves_the_message_to_another(
    tmp_path: Path,
) -> None:
    """A message whose relay died is delivered again once its lease lapses."""
    # Arrange
    path = str(tmp_path / "shared.db")
    asyncio.run(_stage(path, 1))
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    crashed = context.Process(target=hang_in_handler, args=(path, started))
    crashed.start()
    try:
        assert started.wait(BARRIER_TIMEOUT), "the relay never ran the handler"

        # Act
        crashed.kill()
        crashed.join(BARRIER_TIMEOUT)
        attempts = asyncio.run(_deliver_after_crash(path))
    finally:
        if crashed.is_alive():  # pragma: no cover
            crashed.kill()
            crashed.join(BARRIER_TIMEOUT)

    # Assert
    assert attempts == [2]
    assert asyncio.run(_count_rows(path)) == 0


async def _count_rows(path: str) -> int:
    """Return how many outbox rows the file still holds."""
    async with (
        aiosqlite.connect(path) as db,
        db.execute("SELECT count(*) FROM grelmicro_outbox") as cursor,
    ):
        [[count]] = await cursor.fetchall()
    return int(count)
