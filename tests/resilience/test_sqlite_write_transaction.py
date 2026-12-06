"""Tests for the write transaction shared by the SQLite resilience adapters."""

import asyncio
import sqlite3

import pytest

from grelmicro.resilience._sqlite import write_transaction


class _StuckConnection:
    """A connection whose `ROLLBACK` fails while its transaction stays open."""

    in_transaction = True

    async def execute(self, sql: str) -> None:
        """Fail every `ROLLBACK`, run every other statement."""
        if sql == "ROLLBACK;":
            msg = "rollback failed"
            raise sqlite3.OperationalError(msg)


async def _fail_in(conn: _StuckConnection) -> None:
    """Raise inside a write transaction on `conn`."""
    async with write_transaction(conn, asyncio.Lock()):  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
        msg = "body failed"
        raise RuntimeError(msg)


async def test_a_failed_rollback_of_an_open_transaction_raises() -> None:
    """A `ROLLBACK` that fails while the transaction is still open raises."""
    with pytest.raises(sqlite3.OperationalError, match="rollback failed"):
        await _fail_in(_StuckConnection())
