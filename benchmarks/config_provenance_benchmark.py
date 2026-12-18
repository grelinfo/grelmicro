"""Benchmark the construction cost of recording where each config value came from.

Issue #664: `micro.describe_config()` reports the source of every field. The
source is recorded when a pattern resolves its config, which is construction
time, never a request. This measures construction on the four paths a field
can take there: a keyword argument, an instance variable, a kind variable
outranked by an instance variable, and the gate off. It also times one
acquire and release of a memory lock, the request path, which reads
`self._config` and nothing the capture added.

Run it on the change and on `main`, and compare the medians:

    python benchmarks/config_provenance_benchmark.py

`describe_config()` itself is timed last. It runs only when called.
"""

from __future__ import annotations

import asyncio
import os
import statistics
import time
from typing import TYPE_CHECKING

from grelmicro import Grelmicro
from grelmicro.coordination import Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.resilience import RateLimiter

if TYPE_CHECKING:
    from collections.abc import Callable

_ROUNDS = 7
_CALLS = 2_000


def _median_us(run: Callable[[], object]) -> float:
    """Return the median per-call time of `run` in microseconds."""
    samples = []
    for _ in range(_ROUNDS):
        start = time.perf_counter()
        for _ in range(_CALLS):
            run()
        samples.append((time.perf_counter() - start) / _CALLS * 1e6)
    return statistics.median(samples)


def _with_env(variables: dict[str, str], run: Callable[[], object]) -> float:
    """Time `run` with `variables` set, then restore the environment."""
    saved = {name: os.environ.get(name) for name in variables}
    os.environ.update(variables)
    try:
        return _median_us(run)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _acquire_release_us() -> float:
    """Return the median time of one memory lock acquire and release."""
    lock = Lock("bench", backend=MemoryLockAdapter())

    async def cycle() -> float:
        samples = []
        for _ in range(_ROUNDS):
            start = time.perf_counter()
            for _ in range(_CALLS):
                async with lock:
                    pass
            samples.append((time.perf_counter() - start) / _CALLS * 1e6)
        return statistics.median(samples)

    return asyncio.run(cycle())


def main() -> None:
    """Print the median cost of each construction path, in microseconds."""
    rows = {
        "Lock, keyword": _median_us(lambda: Lock("cart", lease_duration=30)),
        "Lock, instance variable": _with_env(
            {"GREL_LOCK_CART_LEASE_DURATION": "120"},
            lambda: Lock("cart"),
        ),
        "Lock, kind variable outranked": _with_env(
            {
                "GREL_LOCK_CART_LEASE_DURATION": "120",
                "GREL_LOCK_LEASE_DURATION": "90",
            },
            lambda: Lock("cart"),
        ),
        "Lock, gate off": _with_env(
            {"GREL_ENV_LOAD": "0"}, lambda: Lock("cart")
        ),
        "RateLimiter.sliding_window": _median_us(
            lambda: RateLimiter.sliding_window("api", limit=100, window=60)
        ),
        "Lock acquire and release (request path)": _acquire_release_us(),
    }
    micro = Grelmicro()
    keep = [Lock(f"report-{index}") for index in range(50)]
    describe_config = getattr(micro, "describe_config", None)
    if describe_config is not None:
        rows["describe_config(), 50 locks"] = _median_us(describe_config)
    del keep
    width = max(len(label) for label in rows)
    for label, value in rows.items():
        print(f"{label:<{width}}  {value:8.2f} us")  # noqa: T201


if __name__ == "__main__":
    main()
