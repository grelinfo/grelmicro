"""The failure-rate algorithm, run the same way against every backend.

Each scenario takes the backend under test and a way to move its clock
forward. Memory and SQLite move a fake clock. Redis and Postgres count on
the server clock, so the caller sleeps for real, and the scenarios keep
every wait to a few seconds.
"""

from collections.abc import Awaitable, Callable
from datetime import timedelta
from itertools import count

from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerError,
    CircuitBreakerState,
)
from grelmicro.resilience._protocol import CircuitBreakerBackend

type Advance = Callable[[float], Awaitable[None]]
"""Move the backend's clock forward by this many seconds."""

type Scenario = Callable[[CircuitBreakerBackend, Advance], Awaitable[None]]
"""A failure-rate sequence run against one backend."""

RESET_TIMEOUT = timedelta(milliseconds=200)
"""Cool-down of every breaker here, short enough to wait out for real."""

PAST_RESET = 0.4
"""Seconds that take a just opened circuit past its cool-down."""

_names = count()


class _BoomError(Exception):
    """The error a failing call raises."""


def breaker(
    backend: CircuitBreakerBackend,
    *,
    name: str | None = None,
    failure_rate: float = 0.5,
    window: int | timedelta = 10,
    minimum_calls: int = 4,
    success_threshold: int = 1,
) -> CircuitBreaker:
    """Return a failure-rate breaker on `backend`, under a fresh name."""
    return CircuitBreaker.failure_rate(
        name or f"failure-rate-{next(_names)}",
        failure_rate=failure_rate,
        window=window,
        minimum_calls=minimum_calls,
        success_threshold=success_threshold,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
        env_load=False,
    )


async def call(cb: CircuitBreaker, *, fail: bool = False) -> bool:
    """Make one call through `cb` and return whether it was admitted."""
    try:
        async with cb:
            if fail:
                raise _BoomError  # noqa: TRY301
    except _BoomError:
        return True
    except CircuitBreakerError:
        return False
    return True


async def calls(cb: CircuitBreaker, pattern: str) -> None:
    """Make one call per letter, `F` failing and `S` succeeding."""
    for letter in pattern:
        await call(cb, fail=letter == "F")


async def opens_once_the_window_reaches_the_rate(
    backend: CircuitBreakerBackend,
    advance: Advance,  # noqa: ARG001
) -> None:
    """Open the circuit on the call that brings the rate to the threshold."""
    cb = breaker(backend)

    await calls(cb, "FSF")
    assert cb.state is CircuitBreakerState.CLOSED, "3 calls, under the minimum"

    await calls(cb, "S")
    assert cb.state is CircuitBreakerState.OPEN, "2 failures in 4 calls"
    assert not await call(cb)


async def opens_on_mixed_traffic(
    backend: CircuitBreakerBackend,
    advance: Advance,  # noqa: ARG001
) -> None:
    """Open the circuit on failures that never come in a row."""
    cb = breaker(backend, failure_rate=0.8, minimum_calls=10)

    await calls(cb, "FFFFSFFFF")
    assert cb.state is CircuitBreakerState.CLOSED

    await calls(cb, "S")
    assert cb.state is CircuitBreakerState.OPEN, "8 failures in 10 calls"


async def stays_closed_under_the_rate(
    backend: CircuitBreakerBackend,
    advance: Advance,  # noqa: ARG001
) -> None:
    """Keep the circuit closed while the rate stays under the threshold."""
    cb = breaker(backend)

    await calls(cb, "FSSS" * 10)

    assert cb.state is CircuitBreakerState.CLOSED
    assert await call(cb)


async def old_calls_leave_the_window(
    backend: CircuitBreakerBackend, advance: Advance
) -> None:
    """Stop counting calls older than the window."""
    cb = breaker(backend, window=2)
    await calls(cb, "FFF")

    await advance(2.2)
    await calls(cb, "FSSS")

    assert cb.state is CircuitBreakerState.CLOSED, "1 failure in the window"


async def a_probe_success_closes_with_an_empty_window(
    backend: CircuitBreakerBackend, advance: Advance
) -> None:
    """Count a closed circuit from zero, not from the calls that opened it."""
    cb = breaker(backend)
    await calls(cb, "FFFF")
    assert cb.state is CircuitBreakerState.OPEN

    await advance(PAST_RESET)
    await calls(cb, "S")
    assert cb.state is CircuitBreakerState.CLOSED

    await calls(cb, "FFF")
    assert cb.state is CircuitBreakerState.CLOSED, "3 calls, under the minimum"


async def a_probe_failure_opens_again(
    backend: CircuitBreakerBackend, advance: Advance
) -> None:
    """Open the circuit again on one failed probe."""
    cb = breaker(backend, success_threshold=2)
    await calls(cb, "FFFF")

    await advance(PAST_RESET)
    await calls(cb, "S")
    assert cb.state is CircuitBreakerState.HALF_OPEN
    await calls(cb, "F")

    assert cb.state is CircuitBreakerState.OPEN
    assert not await call(cb)


async def replicas_count_in_one_window(
    backend: CircuitBreakerBackend,
    advance: Advance,  # noqa: ARG001
) -> None:
    """Share one window and one state between two breakers with one name."""
    name = f"failure-rate-shared-{next(_names)}"
    first = breaker(backend, name=name)
    second = breaker(backend, name=name)

    await calls(first, "FS")
    await calls(second, "FS")

    assert second.state is CircuitBreakerState.OPEN, "2 failures in 4 calls"
    assert not await call(first)


async def reset_starts_an_empty_window(
    backend: CircuitBreakerBackend,
    advance: Advance,  # noqa: ARG001
) -> None:
    """Drop the calls counted so far on `reset`."""
    cb = breaker(backend)
    await calls(cb, "FFF")

    await cb.reset()
    await calls(cb, "SSSF")

    assert cb.state is CircuitBreakerState.CLOSED, "1 failure in 4 calls"


SCENARIOS: list[Scenario] = [
    opens_once_the_window_reaches_the_rate,
    opens_on_mixed_traffic,
    stays_closed_under_the_rate,
    old_calls_leave_the_window,
    a_probe_success_closes_with_an_empty_window,
    a_probe_failure_opens_again,
    replicas_count_in_one_window,
    reset_starts_an_empty_window,
]
"""Every scenario, for `pytest.mark.parametrize`."""
