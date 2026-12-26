"""Stage a message on SQLite and let the relay deliver it."""

import asyncio
import tempfile
from pathlib import Path

import aiosqlite

from grelmicro import Grelmicro
from grelmicro.outbox import Message, Outbox
from grelmicro.providers.sqlite import SQLiteProvider


async def main(path: Path) -> None:
    sqlite = SQLiteProvider(path)
    outbox = Outbox(sqlite, requires="host", poll_interval=0.2)
    delivered = asyncio.Event()

    @outbox.handler("order.placed")
    async def send_receipt(message: Message[object]) -> None:
        print("delivered", message.payload, "attempt", message.attempts)
        delivered.set()

    async with Grelmicro(uses=[outbox]):
        async with aiosqlite.connect(path) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER)")
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("INSERT INTO orders VALUES (42)")
            await outbox.publish(db, "order.placed", {"order": 42})
            await db.commit()
        await asyncio.wait_for(delivered.wait(), timeout=5)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(main(Path(folder) / "app.db"))
