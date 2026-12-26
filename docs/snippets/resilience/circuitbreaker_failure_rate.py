import asyncio
from contextlib import suppress

from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerError,
    MemoryCircuitBreakerAdapter,
)

backend = MemoryCircuitBreakerAdapter()
payments = CircuitBreaker.failure_rate(
    "payments",
    failure_rate=0.5,  # open when half the calls in the window failed
    window=60,  # look at the calls of the last 60 seconds
    minimum_calls=4,  # decide nothing before the window holds 4 calls
    backend=backend,
)


async def charge(*, fail: bool) -> None:
    async with payments:
        if fail:
            raise ConnectionError


async def main() -> None:
    async with backend:
        # Failure, success, failure, success: no two failures in a row.
        for number, fail in enumerate([True, False, True, False], start=1):
            with suppress(ConnectionError):
                await charge(fail=fail)
            print(
                f"call {number}: {'failed' if fail else 'ok'}, {payments.state}"
            )
        try:
            await charge(fail=False)
        except CircuitBreakerError as error:
            print(f"call 5: refused, retry in {error.retry_after:.0f} s")


if __name__ == "__main__":
    asyncio.run(main())
