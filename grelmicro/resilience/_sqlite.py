"""Write transactions shared by the SQLite resilience adapters."""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncio
    from collections.abc import AsyncGenerator

    from aiosqlite import Connection


@asynccontextmanager
async def write_transaction(
    conn: Connection, lock: asyncio.Lock
) -> AsyncGenerator[None]:
    """Run a body inside `BEGIN IMMEDIATE` on `conn`, holding `lock`.

    The transaction commits when the body returns and rolls back when it
    raises or is cancelled, even while `BEGIN IMMEDIATE` still waits for the
    write lock. The connection is out of any transaction when `lock` is
    released.
    """
    async with lock:
        try:
            await conn.execute("BEGIN IMMEDIATE;")
            yield
            await conn.execute("COMMIT;")
        except BaseException:
            await _roll_back(conn)
            raise


async def _roll_back(conn: Connection) -> None:
    """Roll back the transaction open on `conn`, if any.

    The connection's worker runs statements in order, so the `ROLLBACK`
    runs after any statement still in flight, including one whose caller
    was cancelled.
    """
    try:
        await conn.execute("ROLLBACK;")
    except sqlite3.OperationalError:
        if conn.in_transaction:
            raise
