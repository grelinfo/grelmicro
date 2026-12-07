"""Auto-instrumentation tests for the resilience components."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from grelmicro.resilience import (
    Bulkhead,
    CircuitBreaker,
    RateLimiter,
    Retry,
    Timeout,
)
from grelmicro.resilience.circuitbreaker import CircuitBreakerState
from grelmicro.resilience.circuitbreaker.memory import (
    MemoryCircuitBreakerAdapter,
)
from grelmicro.resilience.errors import (
    BulkheadFullError,
    CircuitBreakerError,
)
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter

if TYPE_CHECKING:
    from tests.metrics.conftest import MetricsHarness


async def test_retry_emits_success(metrics_reader: MetricsHarness) -> None:
    """A run that succeeds counts its attempts and records a duration."""
    policy = Retry("flaky", when=ValueError, attempts=3)

    @policy
    async def ok() -> str:
        return "ok"

    assert await ok() == "ok"
    attempts = metrics_reader.points("grelmicro.retry.attempts")
    assert attempts[0][1] == {
        "grelmicro.retry.name": "flaky",
        "grelmicro.outcome": "success",
    }
    assert metrics_reader.points("grelmicro.retry.duration")[0][1] == {
        "grelmicro.retry.name": "flaky",
        "grelmicro.outcome": "success",
    }


async def test_retry_emits_error_on_exhaustion(
    metrics_reader: MetricsHarness,
) -> None:
    """Exhausting retries emits attempts(outcome=error)."""
    from grelmicro.resilience import ConstantBackoff  # noqa: PLC0415

    policy = Retry(
        "always",
        when=ValueError,
        attempts=2,
        backoff=ConstantBackoff(delay=0.001),
    )

    @policy
    async def boom() -> None:
        raise ValueError

    with pytest.raises(ValueError):  # noqa: PT011
        await boom()
    attempts = metrics_reader.points("grelmicro.retry.attempts")
    assert attempts[0][1]["grelmicro.outcome"] == "error"


async def test_retry_emits_error_on_a_non_retryable_exception(
    metrics_reader: MetricsHarness,
) -> None:
    """A run ended by an error it does not retry still counts as one run."""
    policy = Retry("strict", when=OSError, attempts=3)
    calls = 0

    @policy
    async def boom() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError
        raise ValueError

    with pytest.raises(ValueError):  # noqa: PT011
        await boom()
    expected = {
        "grelmicro.retry.name": "strict",
        "grelmicro.outcome": "error",
        "error.type": "ValueError",
    }
    attempts = metrics_reader.points("grelmicro.retry.attempts")
    assert [(point[0], point[1]) for point in attempts] == [(2, expected)]
    durations = metrics_reader.points("grelmicro.retry.duration")
    assert [point[1] for point in durations] == [expected]


def test_retry_sync_emits_error_on_a_non_retryable_exception(
    metrics_reader: MetricsHarness,
) -> None:
    """The sync run path counts a run ended by an error it does not retry."""
    policy = Retry("strict-sync", when=OSError, attempts=3)

    @policy
    def boom() -> None:
        raise ValueError

    with pytest.raises(ValueError):  # noqa: PT011
        boom()
    attempts = metrics_reader.points("grelmicro.retry.attempts")
    assert [(point[0], point[1]) for point in attempts] == [
        (
            1,
            {
                "grelmicro.retry.name": "strict-sync",
                "grelmicro.outcome": "error",
                "error.type": "ValueError",
            },
        )
    ]


def test_retry_sync_emits(metrics_reader: MetricsHarness) -> None:
    """The sync run path emits the same metrics."""
    policy = Retry("sync", when=ValueError, attempts=2)

    @policy
    def ok() -> int:
        return 1

    assert ok() == 1
    assert (
        metrics_reader.points("grelmicro.retry.attempts")[0][1][
            "grelmicro.outcome"
        ]
        == "success"
    )


async def test_retry_block_form_emits_the_run_like_the_decorator(
    metrics_reader: MetricsHarness,
) -> None:
    """An `async for` run counts its attempts and records a duration."""
    from grelmicro.resilience import ConstantBackoff  # noqa: PLC0415

    policy = Retry(
        "block",
        when=ValueError,
        attempts=3,
        backoff=ConstantBackoff(delay=0.001),
    )
    calls = 0

    async for attempt in policy:
        async with attempt:
            calls += 1
            if calls < 2:  # noqa: PLR2004
                raise ValueError

    [(amount, attributes)] = metrics_reader.points("grelmicro.retry.attempts")
    assert amount == 2  # noqa: PLR2004
    assert attributes == {
        "grelmicro.retry.name": "block",
        "grelmicro.outcome": "success",
    }
    assert metrics_reader.points("grelmicro.retry.duration")[0][1] == {
        "grelmicro.retry.name": "block",
        "grelmicro.outcome": "success",
    }


def test_retry_sync_block_form_emits_an_exhausted_run(
    metrics_reader: MetricsHarness,
) -> None:
    """A `for` run that runs out of attempts counts as an error."""
    from grelmicro.resilience import ConstantBackoff  # noqa: PLC0415

    policy = Retry(
        "sync-block",
        when=ValueError,
        attempts=2,
        backoff=ConstantBackoff(delay=0.001),
    )

    def run() -> None:
        for attempt in policy:
            with attempt:
                raise ValueError

    with pytest.raises(ValueError):  # noqa: PT011
        run()

    [(amount, attributes)] = metrics_reader.points("grelmicro.retry.attempts")
    assert amount == 2  # noqa: PLR2004
    assert attributes == {
        "grelmicro.retry.name": "sync-block",
        "grelmicro.outcome": "error",
        "error.type": "ValueError",
    }


async def test_circuit_breaker_emits_calls_and_state(
    metrics_reader: MetricsHarness,
) -> None:
    """A success call emits calls(outcome=success) and a state gauge."""
    cb = CircuitBreaker.consecutive_count(
        "payments", error_threshold=2, backend=MemoryCircuitBreakerAdapter()
    )
    async with cb:
        pass
    calls = metrics_reader.points("grelmicro.circuit_breaker.calls")
    assert calls[0][1] == {
        "grelmicro.circuit_breaker.name": "payments",
        "grelmicro.outcome": "success",
    }
    state = metrics_reader.points("grelmicro.circuit_breaker.state")
    assert state[0][1] == {"grelmicro.circuit_breaker.name": "payments"}


async def test_circuit_breaker_emits_transition_and_rejected(
    metrics_reader: MetricsHarness,
) -> None:
    """Tripping the breaker emits a transition and a rejected call."""
    cb = CircuitBreaker.consecutive_count(
        "api", error_threshold=1, backend=MemoryCircuitBreakerAdapter()
    )
    with pytest.raises(RuntimeError):
        async with cb:
            raise RuntimeError
    transitions = metrics_reader.points("grelmicro.circuit_breaker.transitions")
    assert transitions[0][1]["grelmicro.circuit_breaker.previous_state"] == str(
        CircuitBreakerState.CLOSED
    )
    assert transitions[0][1]["grelmicro.circuit_breaker.state"] == str(
        CircuitBreakerState.OPEN
    )

    with pytest.raises(CircuitBreakerError):
        async with cb:
            pass
    calls = metrics_reader.points("grelmicro.circuit_breaker.calls")
    assert any(attrs["grelmicro.outcome"] == "rejected" for _, attrs in calls)


async def test_circuit_breaker_from_thread_emits_calls(
    metrics_reader: MetricsHarness,
) -> None:
    """A call from a worker thread counts like an async one."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "threaded", error_threshold=1, backend=backend
        )

        def ok() -> None:
            with cb.from_thread:
                pass

        def fail() -> None:
            with cb.from_thread:
                raise RuntimeError

        await asyncio.to_thread(ok)
        with pytest.raises(RuntimeError):
            await asyncio.to_thread(fail)
        with pytest.raises(CircuitBreakerError):
            await asyncio.to_thread(ok)

    calls = metrics_reader.points("grelmicro.circuit_breaker.calls")
    assert [attrs["grelmicro.outcome"] for _, attrs in calls] == [
        "success",
        "error",
        "rejected",
    ]


async def test_circuit_breaker_sync_decorator_emits_calls(
    metrics_reader: MetricsHarness,
) -> None:
    """A call through the decorator on a sync function counts like an async one."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "sync-decorated", error_threshold=1, backend=backend
        )

        @cb
        def ok() -> None:
            pass

        @cb
        def fail() -> None:
            raise RuntimeError

        await asyncio.to_thread(ok)
        with pytest.raises(RuntimeError):
            await asyncio.to_thread(fail)
        with pytest.raises(CircuitBreakerError):
            await asyncio.to_thread(ok)

    calls = metrics_reader.points("grelmicro.circuit_breaker.calls")
    assert [attrs["grelmicro.outcome"] for _, attrs in calls] == [
        "success",
        "error",
        "rejected",
    ]


async def test_rate_limiter_emits_calls(
    metrics_reader: MetricsHarness,
) -> None:
    """Each acquire emits one call, admitted or rejected."""
    rl = RateLimiter.sliding_window(
        "api", limit=1, window=60, backend=MemoryRateLimiterAdapter()
    )
    await rl.acquire(key="user-1")
    await rl.acquire(key="user-1")
    calls = metrics_reader.points("grelmicro.rate_limiter.calls")
    seen = {attrs["grelmicro.outcome"] for _, attrs in calls}
    assert seen == {"admitted", "rejected"}
    assert all(
        attrs["grelmicro.rate_limiter.name"] == "api" for _, attrs in calls
    )


async def test_bulkhead_emits_active_and_calls(
    metrics_reader: MetricsHarness,
) -> None:
    """Admission moves the active gauge and a full bulkhead counts a refusal."""
    bulkhead = Bulkhead("db", max_concurrent=1, max_wait=0)
    async with bulkhead:
        # A nested acquire on the only permit is rejected immediately.
        with pytest.raises(BulkheadFullError):
            async with bulkhead:
                pass
    active = metrics_reader.points("grelmicro.bulkhead.active")
    assert active[0][0] == 0  # net zero after exit
    calls = metrics_reader.points("grelmicro.bulkhead.calls")
    seen = {attrs["grelmicro.outcome"] for _, attrs in calls}
    assert seen == {"admitted", "rejected"}
    assert all(attrs["grelmicro.bulkhead.name"] == "db" for _, attrs in calls)


async def test_timeout_emits_exceeded(
    metrics_reader: MetricsHarness,
) -> None:
    """A blown deadline emits the exceeded counter."""
    import asyncio  # noqa: PLC0415

    timeout = Timeout("slow", seconds=0.01)
    with pytest.raises(TimeoutError):
        async with timeout:
            await asyncio.sleep(0.2)
    exceeded = metrics_reader.points("grelmicro.timeout.exceeded")
    assert exceeded[0][1] == {"grelmicro.timeout.name": "slow"}


async def test_timeout_no_emit_when_within_deadline(
    metrics_reader: MetricsHarness,
) -> None:
    """A call within the deadline does not emit the exceeded counter."""
    timeout = Timeout("fast", seconds=5)
    async with timeout:
        pass
    assert metrics_reader.points("grelmicro.timeout.exceeded") == []


async def test_shield_cache_write_emits_both_outcomes(
    metrics_reader: MetricsHarness,
) -> None:
    """A shield cache write records success and failure on one counter."""
    import asyncio  # noqa: PLC0415
    from typing import Any  # noqa: PLC0415

    from grelmicro.resilience import Shield  # noqa: PLC0415

    class _Cache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            return None

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            return None

    class _BadCache(_Cache):
        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            msg = "nope"
            raise RuntimeError(msg)

    async def fn() -> str:
        return "ok"

    assert await Shield("ok", when=TimeoutError, cache=_Cache()).run(fn) == "ok"
    assert (
        await Shield("bad", when=TimeoutError, cache=_BadCache()).run(fn)
        == "ok"
    )
    for _ in range(20):  # let the fire-and-forget writes settle
        await asyncio.sleep(0)

    points = metrics_reader.points("grelmicro.shield.cache_writes")
    outcomes = {attrs["grelmicro.outcome"] for _, attrs in points}
    assert outcomes == {"success", "error"}
    errors = [
        attrs for _, attrs in points if attrs["grelmicro.outcome"] == "error"
    ]
    assert errors[0]["error.type"] == "RuntimeError"


async def test_shield_cache_read_on_give_up_emits_both_outcomes(
    metrics_reader: MetricsHarness,
) -> None:
    """A shield cache read on give-up records success and failure."""
    from typing import Any  # noqa: PLC0415

    from grelmicro.resilience import Shield  # noqa: PLC0415

    class _Cache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            return "cached"

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            return None

    class _BadCache(_Cache):
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            msg = "nope"
            raise RuntimeError(msg)

    async def fn() -> str:
        raise ValueError

    good = Shield("ok", when=TimeoutError, cache=_Cache())
    assert await good.run(fn) == "cached"
    with pytest.raises(ValueError):  # noqa: PT011
        await Shield("bad", when=TimeoutError, cache=_BadCache()).run(fn)

    points = metrics_reader.points("grelmicro.shield.cache_reads")
    assert sorted(
        (
            attrs["grelmicro.shield.name"],
            attrs["grelmicro.outcome"],
            attrs.get("error.type"),
        )
        for _, attrs in points
    ) == [("bad", "error", "RuntimeError"), ("ok", "success", None)]


async def test_retry_block_form_emits_a_run_ended_by_an_unretried_exception(
    metrics_reader: MetricsHarness,
) -> None:
    """A block run ended by an exception the filter skips still records."""
    policy = Retry("block-skip", when=OSError, attempts=3)

    async def run() -> None:
        async for attempt in policy:
            async with attempt:
                raise ValueError

    with pytest.raises(ValueError):  # noqa: PT011
        await run()

    [(amount, attributes)] = metrics_reader.points("grelmicro.retry.attempts")
    assert amount == 1
    assert attributes["grelmicro.outcome"] == "error"
    assert metrics_reader.points("grelmicro.retry.duration")
