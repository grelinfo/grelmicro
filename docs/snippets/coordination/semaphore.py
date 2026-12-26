import asyncio

from grelmicro import Grelmicro
from grelmicro.coordination import Coordination, Semaphore
from grelmicro.providers.memory import MemoryProvider

# Memory keeps this example in one process. On Redis, Valkey, Postgres or
# SQLite, the same limit holds across every replica.
micro = Grelmicro(uses=[Coordination(MemoryProvider(), requires="process")])

exports = Semaphore("exports", limit=2)
running = {"now": 0, "most": 0}


async def run_export() -> None:
    async with exports:  # waits for one of 2 permits shared by every replica
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
        await asyncio.sleep(0.05)
        running["now"] -= 1


async def main() -> None:
    async with micro:
        await asyncio.gather(*(run_export() for _ in range(5)))
    print(f"5 exports ran, at most {running['most']} at once")


if __name__ == "__main__":
    asyncio.run(main())
