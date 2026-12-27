"""Test CircuitBreaker implementation."""

import asyncio
import contextvars
import logging
import sys
import threading
from abc import ABCMeta
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Any, ClassVar, Literal, Self

import anyio
import pydantic
import pytest
from freezegun import freeze_time

import grelmicro.resilience.circuitbreaker as cb_module
from grelmicro import Grelmicro
from grelmicro.clock import VirtualClock
from grelmicro.errors import EventLoopDeadlockError, OutOfContextError
from grelmicro.resilience import CircuitBreakerComponent, Match
from grelmicro.resilience._protocol import (
    CircuitBreakerSnapshot,
    CircuitBreakerStrategy,
)
from grelmicro.resilience.circuitbreaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerError,
    CircuitBreakerMetrics,
    CircuitBreakerState,
    ErrorDetails,
    _to_the_end,
    _TransitionCause,
)
from grelmicro.resilience.circuitbreaker import memory as cb_memory_module
from grelmicro.resilience.circuitbreaker.memory import (
    MemoryCircuitBreakerAdapter,
)
from tests.resilience._rounds import (
    ROUND_SCENARIOS,
    Scenario,
    each_half_open_round_stores_a_larger_number,
    rounds_never_repeat_across_a_close,
    start_call,
    transitions_keep_the_round,
)


class SentinelError(Exception):
    """A sentinel error for testing purposes."""


sentinel_error = SentinelError("Sentinel error for testing")

ALL_STATES = [
    CircuitBreakerState.CLOSED,
    CircuitBreakerState.HALF_OPEN,
    CircuitBreakerState.OPEN,
    CircuitBreakerState.FORCED_CLOSED,
    CircuitBreakerState.FORCED_OPEN,
]


@pytest.fixture(autouse=True)
async def _cb_app(
    _cb_backend: MemoryCircuitBreakerAdapter,
) -> AsyncGenerator[Grelmicro]:
    """Open a `Grelmicro` app holding the in-memory CB backend for every test."""
    async with Grelmicro(uses=[CircuitBreakerComponent(_cb_backend)]) as micro:
        yield micro


@pytest.fixture
def _cb_backend() -> MemoryCircuitBreakerAdapter:
    """Construct the in-memory CB backend fixture (one per test)."""
    return MemoryCircuitBreakerAdapter()


async def transition(cb: CircuitBreaker, state: CircuitBreakerState) -> None:
    """Drive the circuit breaker into the specified state for white-box tests."""
    await cb._transition(state, _TransitionCause.MANUAL)


async def create_circuit(
    state: CircuitBreakerState,
    *,
    when: Match | None = None,
    error_threshold: int | None = None,
    success_threshold: int | None = None,
    reset_timeout: int | timedelta | None = None,
    half_open_capacity: int | None = None,
) -> CircuitBreaker:
    """Create a circuit breaker in the specified state."""
    kwargs: dict[str, Any] = {
        k: v
        for k, v in {
            "when": when,
            "error_threshold": error_threshold,
            "success_threshold": success_threshold,
            "reset_timeout": reset_timeout,
            "half_open_capacity": half_open_capacity,
        }.items()
        if v is not None
    }
    cb = CircuitBreaker.consecutive_count("test", **kwargs)
    await transition(cb, state)
    return cb


async def generate_success(cb: CircuitBreaker) -> None:
    """Generate a successful call in the circuit breaker."""
    async with cb:
        pass


async def generate_error(cb: CircuitBreaker) -> None:
    """Generate an error call in the circuit breaker."""
    with suppress(SentinelError):
        async with cb:
            raise sentinel_error


@pytest.fixture(
    params=[
        CircuitBreakerState.OPEN,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_OPEN,
    ]
)
async def circuit_call_not_permitted(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[CircuitBreaker]:
    """Fixture for circuit breakers that do not permit calls."""
    # `half_open_capacity=1` is the minimum. For HALF_OPEN, we saturate
    # the slot by entering the breaker once and releasing only on teardown,
    # so any further call from the test is rejected.
    cb = await create_circuit(request.param, half_open_capacity=1)
    if request.param == CircuitBreakerState.HALF_OPEN:
        await cb.__aenter__()
        try:
            yield cb
        finally:
            await cb.__aexit__(None, None, None)
    else:
        yield cb


@pytest.fixture(
    params=[
        CircuitBreakerState.CLOSED,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ]
)
async def circuit_call_permitted(
    request: pytest.FixtureRequest,
) -> CircuitBreaker:
    """Fixture for circuit breakers that permit calls."""
    return await create_circuit(
        request.param,
        error_threshold=sys.maxsize,
        success_threshold=sys.maxsize,
    )


async def test_circuit_init() -> None:
    """Test circuit breaker initialization."""
    # Act
    cb = CircuitBreaker("test")

    # Assert
    assert cb.name == "test"


async def test_circuit_from_thread_init() -> None:
    """Test from_thread initialization."""
    # Arrange
    cb = CircuitBreaker("test")

    # Act & Assert
    assert cb


async def test_circuit_from_thread_unopened_backend_raises() -> None:
    """Worker-thread entry on a closed backend raises a clear error."""
    closed_backend = MemoryCircuitBreakerAdapter()
    cb = CircuitBreaker("test", backend=closed_backend)

    def enter() -> None:
        cb.from_thread.__enter__()

    # Act + Assert: the helpful message guides the user to open the app.
    with pytest.raises(RuntimeError, match="async with micro:"):
        await asyncio.to_thread(enter)


async def test_memory_strategy_get_snapshot_returns_default_when_unused() -> (
    None
):
    """`get_snapshot` returns the default CLOSED snapshot before any operation."""
    backend = MemoryCircuitBreakerAdapter()
    cfg = CircuitBreaker("fresh").config
    strategy = backend.bind(name="fresh", config=cfg)
    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.opened_at == 0.0
    assert snapshot.consecutive_error_count == 0
    assert snapshot.consecutive_success_count == 0


def test_circuit_raises_out_of_context_on_ambient_miss_with_active_component() -> (
    None
):
    """An ambient miss raises when a CircuitBreakerComponent component is active in the process.

    The autouse `_cb_app` fixture keeps a `CircuitBreakerComponent` component
    active process-wide. A breaker resolved from a context that does not
    see that app must refuse rather than silently degrade to the implicit
    per-process memory adapter.
    """
    import contextvars  # noqa: PLC0415

    from grelmicro.errors import OutOfContextError  # noqa: PLC0415

    cb = CircuitBreaker("ad-hoc")

    def resolve() -> None:
        # A fresh context has no `current()` binding, mimicking a request
        # handler running outside `async with micro:`.
        _ = cb.backend

    # `Context.run` executes `resolve` in a context where `_current_micro`
    # is unset, so `Grelmicro.current()` raises and the ambient-miss guard
    # fires even though the autouse app is active in the process.
    with pytest.raises(OutOfContextError, match=r"micro\.install"):
        contextvars.Context().run(resolve)


async def test_circuit_initial_state() -> None:
    """Test circuit breaker initial state."""
    # Arrange
    cb = CircuitBreaker("test")

    # Assert
    assert cb.state is CircuitBreakerState.CLOSED


async def test_circuit_protect_success() -> None:
    """Test from_thread protect."""
    # Arrange
    cb = CircuitBreaker("test")

    # Act & Assert
    await generate_success(cb)


async def test_circuit_from_thread_protect_success() -> None:
    """Test from_thread.protect allows successful sync call."""
    cb = CircuitBreaker("test")

    def sync() -> None:
        with cb.from_thread:
            pass

    # Act
    await asyncio.to_thread(sync)


async def test_circuit_from_thread_reenters_same_thread() -> None:
    """A second from_thread entry on the same thread reuses its stack."""
    cb = CircuitBreaker("test")

    def sync() -> None:
        with cb.from_thread:
            pass
        with cb.from_thread:
            pass

    # Act
    await asyncio.to_thread(sync)


async def test_circuit_decorator_with_call_permitted(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """Test circuit breaker decorator with success."""

    # Arrange
    @circuit_call_permitted
    async def protected_function() -> None:
        pass

    @circuit_call_permitted()
    async def another_protected_function(
        pos: str, kwarg: str = "default"
    ) -> bool:
        return bool(pos == "positional" and kwarg == "keyword")

    # Act & Assert
    await protected_function()
    assert await another_protected_function("positional", kwarg="keyword")


async def test_circuit_from_thread_decorator_with_call_permitted(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """Test from_thread decorator with success."""

    # Arrange
    @circuit_call_permitted
    def protected_function() -> None:
        pass

    @circuit_call_permitted()
    def another_protected_function(pos: str) -> bool:
        return bool(pos == "positional")

    # Act & Assert
    await asyncio.to_thread(protected_function)
    await asyncio.to_thread(another_protected_function, "positional")


async def test_circuit_error_raises(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """Test from_thread protect."""
    # Act & Assert
    with pytest.raises(SentinelError):
        async with circuit_call_permitted:
            raise sentinel_error


async def test_circuitbreaker_from_thread_error_raises(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """from_thread.protect raises on error."""

    # Arrange
    def sync() -> None:
        with circuit_call_permitted.from_thread:
            raise sentinel_error

    # Act & Assert
    with pytest.raises(SentinelError):
        await asyncio.to_thread(sync)


async def test_circuit_decorator_error_raises(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """Test circuit breaker decorator with error."""

    # Arrange
    @circuit_call_permitted
    async def protected_function() -> None:
        raise sentinel_error

    @circuit_call_permitted()
    async def another_protected_function() -> None:
        raise sentinel_error

    # Act & Assert
    with pytest.raises(SentinelError):
        await protected_function()
    with pytest.raises(SentinelError):
        await another_protected_function()


async def test_circuit_from_thread_decorator_error_raises(
    circuit_call_permitted: CircuitBreaker,
) -> None:
    """Test from_thread decorator with error."""

    @circuit_call_permitted
    def protected_function() -> None:
        raise sentinel_error

    @circuit_call_permitted()
    def another_protected_function() -> None:
        raise sentinel_error

    # Act & Assert
    with pytest.raises(SentinelError):
        await asyncio.to_thread(protected_function)
    with pytest.raises(SentinelError):
        await asyncio.to_thread(another_protected_function)


async def test_circuit_with_call_not_permitted(
    circuit_call_not_permitted: CircuitBreaker,
) -> None:
    """Test circuit breaker raises CircuitBreakerError when open."""
    # Act & Assert
    with pytest.raises(CircuitBreakerError):
        async with circuit_call_not_permitted:
            pytest.fail("Expected not reached")


async def test_circuit_from_thread_with_call_not_permitted(
    circuit_call_not_permitted: CircuitBreaker,
) -> None:
    """Test from_thread protect raises CircuitBreakerError when not permitted."""

    # Arrange
    def sync() -> None:
        with circuit_call_not_permitted.from_thread:
            pytest.fail("Expected not reached")

    # Act & Assert
    with pytest.raises(CircuitBreakerError):
        await asyncio.to_thread(sync)


async def test_circuit_decorator_with_call_not_permitted(
    circuit_call_not_permitted: CircuitBreaker,
) -> None:
    """Test circuit breaker decorator raises CircuitBreakerError when open."""

    # Arrange
    @circuit_call_not_permitted
    async def protected_function() -> None:
        pytest.fail("Expected not reached")

    @circuit_call_not_permitted()
    async def another_protected_function() -> None:
        pytest.fail("Expected not reached")

    # Act & Assert
    with pytest.raises(CircuitBreakerError):
        await protected_function()
    with pytest.raises(CircuitBreakerError):
        await another_protected_function()


async def test_circuit_from_thread_decorator_with_call_not_permitted(
    circuit_call_not_permitted: CircuitBreaker,
) -> None:
    """Test from_thread decorator raises CircuitBreakerError when not permitted."""

    # Arrange
    @circuit_call_not_permitted
    def protected_function() -> None:
        pytest.fail("Expected not reached")

    @circuit_call_not_permitted()
    def another_protected_function() -> None:
        pytest.fail("Expected not reached")

    # Act & Assert
    with pytest.raises(CircuitBreakerError):
        await asyncio.to_thread(protected_function)
    with pytest.raises(CircuitBreakerError):
        await asyncio.to_thread(another_protected_function)


@pytest.mark.parametrize("error_count", [1, 3, 5])
async def test_circuit_transition_to_open(error_count: int) -> None:
    """Test circuit breaker opens after threshold errors."""
    # Arrange
    cb = CircuitBreaker.consecutive_count("test", error_threshold=error_count)

    # Act
    for _ in range(error_count):
        await generate_error(cb)

    # Assert
    assert cb.state == CircuitBreakerState.OPEN


async def test_circuit_transition_to_half_open_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test circuit breaker transitions to half-open after reset timeout."""
    # Arrange
    cb = await create_circuit(
        CircuitBreakerState.OPEN, success_threshold=2
    )  # Ensure it doesn't close immediately
    # Push monotonic past the cool_down, but well inside the stored-state
    # lifetime: a jump longer than that forgets the circuit by design.
    resume = cb_memory_module.monotonic() + 60
    monkeypatch.setattr(cb_memory_module, "monotonic", lambda: resume)

    # Act
    await generate_success(cb)

    # Assert
    assert cb.state is CircuitBreakerState.HALF_OPEN


@pytest.mark.parametrize("reset_timeout", [timedelta(milliseconds=500), 1, 30])
async def test_circuit_not_transition_to_half_open_before_timeout(
    reset_timeout: int | timedelta,
) -> None:
    """Test circuit breaker does not transition to half-open before reset timeout."""
    # Arrange
    cb = await create_circuit(
        CircuitBreakerState.OPEN, reset_timeout=reset_timeout
    )

    # Act & Assert
    # Without monkeypatching `monotonic`, real time advances by
    # microseconds during await — well within the `reset_timeout`s
    # tested here.
    with pytest.raises(CircuitBreakerError):
        await generate_success(cb)
    assert cb.state == CircuitBreakerState.OPEN


@pytest.mark.parametrize("success_count", [1, 3, 5])
async def test_circuit_transition_to_closed(success_count: int) -> None:
    """Test circuit breaker closes after success threshold in half-open."""
    # Arrange
    cb = await create_circuit(
        CircuitBreakerState.HALF_OPEN,
        success_threshold=success_count,
        half_open_capacity=success_count,
    )

    # Act & Assert
    for _ in range(success_count):
        assert cb.state == CircuitBreakerState.HALF_OPEN
        await generate_success(cb)
    assert cb.state == CircuitBreakerState.CLOSED


@pytest.mark.parametrize("error_count", [1, 3, 5])
async def test_circuit_transition_from_half_open_to_open(
    error_count: int,
) -> None:
    """Test circuit breaker transitions to open after errors in half-open."""
    # Arrange
    cb = await create_circuit(
        CircuitBreakerState.HALF_OPEN,
        error_threshold=error_count,
        half_open_capacity=error_count,
    )

    # Act & Assert
    for _ in range(error_count):
        assert cb.state == CircuitBreakerState.HALF_OPEN
        await generate_error(cb)
    assert cb.state == CircuitBreakerState.OPEN


@pytest.mark.parametrize(
    "state",
    [
        CircuitBreakerState.CLOSED,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ],
)
@pytest.mark.parametrize(
    ("when", "error"),
    [
        (Match.not_exception(SentinelError), SentinelError),
        (Match.not_exception(SentinelError, RuntimeError), SentinelError),
        (Match.exception(ValueError), RuntimeError),
    ],
)
async def test_circuit_breaker_unmatched_error_keeps_state(
    when: Match,
    error: type[Exception],
    state: CircuitBreakerState,
) -> None:
    """An error `when=` does not match leaves the circuit where it was."""
    # Arrange
    cb = await create_circuit(state, when=when, success_threshold=2)

    # Act
    with pytest.raises(error):
        async with cb:
            raise error()

    # Assert
    assert cb.state == state
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


@pytest.mark.parametrize(
    "state",
    [
        CircuitBreakerState.CLOSED,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ],
)
@pytest.mark.parametrize(
    ("when", "error"),
    [
        (Match.not_exception(SentinelError), SentinelError),
        (Match.not_exception(SentinelError, RuntimeError), SentinelError),
        (Match.exception(ValueError), RuntimeError),
    ],
)
async def test_circuit_breaker_from_thread_unmatched_error_keeps_state(
    when: Match,
    error: type[Exception],
    state: CircuitBreakerState,
) -> None:
    """From a thread, an error `when=` does not match leaves the circuit as is."""
    # Arrange
    cb = await create_circuit(state, when=when, success_threshold=2)

    def sync() -> None:
        with cb.from_thread:
            raise error()

    # Act
    with pytest.raises(error):
        await asyncio.to_thread(sync)

    # Assert
    assert cb.state == state
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


async def test_circuit_breaker_matched_error_counts_as_failure() -> None:
    """An error `when=` matches is recorded as a failure."""
    # Arrange
    cb = CircuitBreaker.consecutive_count("test", when=SentinelError)

    # Act
    with suppress(SentinelError):
        async with cb:
            raise sentinel_error

    # Assert
    assert cb.metrics().total_error_count == 1
    assert cb.metrics().total_success_count == 0


async def test_circuit_breaker_raising_predicate_counts_as_success() -> None:
    """A `when=` predicate that raises reads as no match, so a success."""

    # Arrange
    def broken(_error: Exception) -> bool:
        msg = "predicate exploded"
        raise RuntimeError(msg)

    cb = CircuitBreaker.consecutive_count("test", when=broken)

    # Act
    with suppress(SentinelError):
        async with cb:
            raise sentinel_error

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


@pytest.mark.parametrize(
    ("when", "successes"),
    [(None, 0), (Match.exception(KeyError), 1)],
    ids=["matched-records-nothing", "unmatched-counts-as-success"],
)
async def test_circuit_breaker_exit_with_type_only_is_classified_by_type(
    when: Match | None, successes: int
) -> None:
    """An exit given an exception type without an instance reads the type."""
    # Arrange
    cb = (
        CircuitBreaker.consecutive_count("test")
        if when is None
        else CircuitBreaker.consecutive_count("test", when=when)
    )
    await cb.__aenter__()

    # Act
    await cb.__aexit__(ValueError, None, None)

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == successes


@pytest.mark.parametrize(
    ("when", "successes"),
    [(None, 0), (Match.exception(KeyError), 1)],
    ids=["matched-records-nothing", "unmatched-counts-as-success"],
)
async def test_circuit_breaker_from_thread_exit_with_type_only_is_classified_by_type(
    when: Match | None, successes: int
) -> None:
    """From a thread, an exit given a type without an instance reads the type."""
    # Arrange
    cb = (
        CircuitBreaker.consecutive_count("test")
        if when is None
        else CircuitBreaker.consecutive_count("test", when=when)
    )

    def sync() -> None:
        cb.from_thread.__enter__()
        cb.from_thread.__exit__(ValueError, None, None)

    # Act
    await asyncio.to_thread(sync)

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == successes


async def test_circuit_breaker_exit_with_type_only_and_predicate_records_nothing() -> (
    None
):
    """A predicate cannot read a type alone, so the exit records no outcome."""
    # Arrange
    cb = CircuitBreaker.consecutive_count(
        "test", when=lambda error: isinstance(error, KeyError)
    )
    await cb.__aenter__()

    # Act
    await cb.__aexit__(ValueError, None, None)

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 0


class _TransientError(Exception, metaclass=ABCMeta):
    """An abstract exception class that `ValueError` is registered under."""


_TransientError.register(ValueError)


class _BrokenSubclassCheckMeta(type):
    """A metaclass whose subclass check raises."""

    def __subclasscheck__(cls, subclass: type) -> bool:
        msg = "subclass check exploded"
        raise RuntimeError(msg)


class _BrokenSubclassCheckError(Exception, metaclass=_BrokenSubclassCheckMeta):
    """An exception class whose subclass check raises."""


async def test_circuit_breaker_exit_with_type_only_reads_an_abstract_class() -> (
    None
):
    """An exit given a type alone honors a class registered on an ABC."""
    # Arrange
    cb = CircuitBreaker.consecutive_count(
        "test", when=Match.not_exception(_TransientError)
    )
    await cb.__aenter__()

    # Act
    await cb.__aexit__(ValueError, None, None)

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


async def test_circuit_breaker_exit_with_type_only_and_broken_check_records_nothing() -> (
    None
):
    """A type check that raises records no outcome."""
    # Arrange
    cb = CircuitBreaker.consecutive_count(
        "test", when=_BrokenSubclassCheckError
    )
    await cb.__aenter__()

    # Act
    await cb.__aexit__(ValueError, None, None)

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 0


async def test_circuit_breaker_returned_value_counts_as_success() -> None:
    """A returned value counts as a success even when `when=` names it."""
    # Arrange
    cb = CircuitBreaker.consecutive_count("test", when=Match.result(None))

    @cb
    async def call() -> None:
        return None

    # Act
    await call()

    # Assert
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


@freeze_time()
async def test_circuit_breaker_last_error() -> None:
    """Test error info is properly recorded."""
    # Arrange
    cb = CircuitBreaker("test")

    # Act
    with suppress(SentinelError):
        async with cb:
            raise sentinel_error

    # Assert
    assert cb.last_error == sentinel_error
    assert cb.last_error_time == datetime.now(UTC)


async def test_circuit_metrics_initial() -> None:
    """Test metrics reflect circuit breaker state."""
    # Arrange
    cb = CircuitBreaker("test")

    # Act
    stats = cb.metrics()

    # Assert
    assert stats == CircuitBreakerMetrics(
        name="test",
        state=CircuitBreakerState.CLOSED,
        active_calls=0,
        total_error_count=0,
        total_success_count=0,
        consecutive_error_count=0,
        consecutive_success_count=0,
        last_error=None,
    )


@pytest.mark.parametrize("success_count", [0, 1, 3, 5])
async def test_circuit_metrics_counters_with_successes(
    circuit_call_permitted: CircuitBreaker, success_count: int
) -> None:
    """Test metrics in half-open state."""
    # Arrange
    for _ in range(success_count):
        async with circuit_call_permitted:
            pass

    # Act
    stats = circuit_call_permitted.metrics()

    # Assert
    # Forced states pause strategy-side counters (matches Redis and
    # resilience4j). Per-replica totals still tick.
    expected_consecutive = (
        0
        if circuit_call_permitted.state == CircuitBreakerState.FORCED_CLOSED
        else success_count
    )
    assert stats == CircuitBreakerMetrics(
        name=circuit_call_permitted.name,
        state=circuit_call_permitted.state,
        active_calls=0,
        total_error_count=0,
        total_success_count=success_count,
        consecutive_error_count=0,
        consecutive_success_count=expected_consecutive,
        last_error=None,
    )


@pytest.mark.parametrize("error_count", [1, 3, 5])
@freeze_time()
async def test_circuit_metrics_with_errors(
    circuit_call_permitted: CircuitBreaker,
    error_count: int,
) -> None:
    """Test metrics with errors in various states."""
    # Arrange
    for _ in range(error_count):
        await generate_error(circuit_call_permitted)

    # Act
    stats = circuit_call_permitted.metrics()

    # Assert
    # Forced states pause strategy-side counters (matches Redis and
    # resilience4j). Per-replica totals still tick.
    expected_consecutive_errors = (
        0
        if circuit_call_permitted.state == CircuitBreakerState.FORCED_CLOSED
        else error_count
    )
    assert stats == CircuitBreakerMetrics(
        name=circuit_call_permitted.name,
        state=circuit_call_permitted.state,
        active_calls=0,
        total_error_count=error_count,
        total_success_count=0,
        consecutive_error_count=expected_consecutive_errors,
        consecutive_success_count=0,
        last_error=ErrorDetails(
            type=SentinelError.__name__,
            msg=str(sentinel_error),
            time=datetime.now(UTC),
        ),
    )


@pytest.mark.parametrize(
    "state",
    [
        CircuitBreakerState.CLOSED,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ],
)
@pytest.mark.parametrize("success_count", [0, 1, 3, 5])
async def test_circuit_breaker_unmatched_error_counts_as_success(
    state: CircuitBreakerState, success_count: int
) -> None:
    """An error `when=` does not match is recorded as a success."""
    # Arrange
    cb = await create_circuit(
        state,
        when=Match.not_exception(SentinelError),
        success_threshold=success_count + 1,
    )  # success_threshold=count+1 avoids immediate closure
    for _ in range(success_count):
        with suppress(SentinelError):
            async with cb:
                raise sentinel_error

    # Act
    stats = cb.metrics()

    # Assert
    # Forced states pause strategy-side counters; CLOSED and HALF_OPEN
    # accumulate consecutive successes.
    expected_consecutive = (
        0 if state == CircuitBreakerState.FORCED_CLOSED else success_count
    )
    assert stats == CircuitBreakerMetrics(
        name=cb.name,
        state=state,
        active_calls=0,
        total_error_count=0,
        total_success_count=success_count,
        consecutive_error_count=0,
        consecutive_success_count=expected_consecutive,
        last_error=None,
    )


@pytest.mark.parametrize(
    "call_count",
    [0, 1, 3, 5],
)
@pytest.mark.parametrize(
    "state",
    [
        CircuitBreakerState.CLOSED,
        CircuitBreakerState.HALF_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ],
)
async def test_circuit_metrics_active_calls(
    state: CircuitBreakerState, call_count: int
) -> None:
    """Active call count is correct for each state."""
    # Arrange
    cb = await create_circuit(
        state,
        error_threshold=sys.maxsize,
        success_threshold=sys.maxsize,
        half_open_capacity=call_count + 1,
    )

    # Act
    async with AsyncExitStack() as stack:
        for _ in range(call_count):
            await stack.enter_async_context(cb)
        metrics = cb.metrics()

    # Assert
    assert metrics.active_calls == call_count


async def test_circuit_metrics_with_call_not_permitted(
    circuit_call_not_permitted: CircuitBreaker,
) -> None:
    """Test metrics in OPEN and FORCED_OPEN states."""
    # Arrange
    with suppress(CircuitBreakerError):
        await generate_success(circuit_call_not_permitted)

    # Act
    metrics = circuit_call_not_permitted.metrics()

    # Assert
    # HALF_OPEN's slot is saturated by the fixture to make the call
    # not permitted, so active_calls reflects the saturating call.
    expected_active = (
        1
        if circuit_call_not_permitted.state == CircuitBreakerState.HALF_OPEN
        else 0
    )
    assert metrics == CircuitBreakerMetrics(
        name=circuit_call_not_permitted.name,
        state=circuit_call_not_permitted.state,
        active_calls=expected_active,
        total_error_count=0,
        total_success_count=0,
        consecutive_error_count=0,
        consecutive_success_count=0,
        last_error=None,
    )


async def test_circuit_reset() -> None:
    """Test circuit breaker resets to CLOSED after recorded calls."""
    # Arrange
    cb = CircuitBreaker("test")
    await generate_error(cb)
    await generate_success(cb)

    # Act
    await cb.reset()

    # Assert
    assert cb.metrics() == CircuitBreakerMetrics(
        name="test",
        state=CircuitBreakerState.CLOSED,
        active_calls=0,
        total_error_count=0,
        total_success_count=0,
        consecutive_error_count=0,
        consecutive_success_count=0,
        last_error=None,
    )


async def test_circuit_reset_after_isolate() -> None:
    """Test reset returns to CLOSED and clears counts after isolate."""
    # Arrange
    cb = CircuitBreaker("test")
    await generate_error(cb)
    await generate_success(cb)
    await cb.isolate()
    assert cb.state == CircuitBreakerState.FORCED_OPEN

    # Act
    await cb.reset()

    # Assert
    assert cb.state == CircuitBreakerState.CLOSED

    # Assert
    assert cb.metrics() == CircuitBreakerMetrics(
        name="test",
        state=CircuitBreakerState.CLOSED,
        active_calls=0,
        total_error_count=0,
        total_success_count=0,
        consecutive_error_count=0,
        consecutive_success_count=0,
        last_error=None,
    )


async def test_circuit_isolate_blocks_calls() -> None:
    """Test isolate forces the breaker open and blocks every call."""
    # Arrange
    cb = CircuitBreaker("test")

    # Act
    await cb.isolate()

    # Assert
    assert cb.state == CircuitBreakerState.FORCED_OPEN
    with pytest.raises(CircuitBreakerError):
        async with cb:
            pytest.fail("Expected not reached")


@pytest.mark.parametrize("from_state", ALL_STATES)
@pytest.mark.parametrize("to_state", ALL_STATES)
async def test_circuit_state_transition(
    from_state: CircuitBreakerState,
    to_state: CircuitBreakerState,
) -> None:
    """Test explicit state transition methods."""
    # Arrange
    cb = await create_circuit(from_state)

    # Act
    await transition(cb, to_state)

    # Assert
    assert cb.state == to_state


@pytest.mark.parametrize(
    "level", ["WARNING", "DEBUG", "INFO", "ERROR", "CRITICAL"]
)
async def test_circuitbreaker_log_level(
    level: Literal["WARNING", "DEBUG", "INFO", "ERROR", "CRITICAL"],
) -> None:
    """`log_level` is read from the frozen config."""
    # Act
    cb = CircuitBreaker.consecutive_count("test", log_level=level)

    # Assert
    assert cb.config.log_level == level


# --- reconfigure ---


async def test_reconfigure_swaps_config() -> None:
    """Reconfigure publishes the new config."""
    cb = CircuitBreaker.consecutive_count("rc", error_threshold=5)
    new_config = cb.config.model_copy(update={"error_threshold": 10})

    await cb.reconfigure(new_config)

    assert cb.config == new_config


async def test_reconfigure_same_config_is_noop() -> None:
    """Equal configs short-circuit."""
    cb = CircuitBreaker.consecutive_count("rc", error_threshold=5)
    same = cb.config.model_copy()

    await cb.reconfigure(same)

    assert cb.config == same


async def test_reconfigure_preserves_runtime_state() -> None:
    """A swap does not reset state, counters, or last_error."""
    cb = CircuitBreaker.consecutive_count("rc", error_threshold=2)
    boom = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        async with cb:
            raise boom

    error_count_before = cb.metrics().total_error_count
    last_error_before = cb.last_error

    new_config = cb.config.model_copy(update={"error_threshold": 10})
    await cb.reconfigure(new_config)

    assert cb.metrics().total_error_count == error_count_before
    assert cb.last_error is last_error_before


async def test_reconfigure_updates_logger_level() -> None:
    """`log_level` change propagates to the instance logger."""
    cb = CircuitBreaker.consecutive_count("rc", log_level="WARNING")
    assert cb._logger.level == logging.WARNING

    await cb.reconfigure(cb.config.model_copy(update={"log_level": "DEBUG"}))

    assert cb._logger.level == logging.DEBUG


async def test_reconfigure_changes_error_threshold_for_next_call() -> None:
    """Error threshold change applies to the next call without resetting counters."""
    cb = CircuitBreaker.consecutive_count("rc", error_threshold=5)
    new_config = cb.config.model_copy(update={"error_threshold": 1})

    await cb.reconfigure(new_config)

    boom = RuntimeError("boom")
    with pytest.raises(RuntimeError):
        async with cb:
            raise boom

    assert cb.state == CircuitBreakerState.OPEN


async def test_reconfigure_during_inflight_call_uses_admission_config() -> None:
    """An in-flight call classifies its result against the admission config.

    The call enters with `when=Match.not_exception(RuntimeError)`, then
    a concurrent reconfigure swaps to the default `when`. The exit must
    still count the `RuntimeError` as a success: this is the documented
    "in-flight operations complete on the previous config" guarantee.
    """
    cb = CircuitBreaker.consecutive_count(
        "rc", when=Match.not_exception(RuntimeError), error_threshold=1
    )
    boom = RuntimeError("boom")
    enter_event = asyncio.Event()
    can_exit = asyncio.Event()

    async def call() -> None:
        async def body() -> None:
            async with cb:
                enter_event.set()
                await can_exit.wait()
                raise boom

        with pytest.raises(RuntimeError):
            await body()

    async with asyncio.TaskGroup() as tg:
        tg.create_task(call())
        await enter_event.wait()
        await cb.reconfigure(
            cb.config.model_copy(update={"when": Match.exception(Exception)})
        )
        can_exit.set()

    # The call entered under `when=Match.not_exception(RuntimeError)`, so
    # the exit counts the RuntimeError as a success: no error count,
    # breaker stays CLOSED.
    assert cb.state == CircuitBreakerState.CLOSED
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


async def test_reconfigure_during_inflight_thread_call_uses_admission_config() -> (
    None
):
    """The thread adapter preserves the admission snapshot across `__exit__`."""
    cb = CircuitBreaker.consecutive_count(
        "rc", when=Match.not_exception(RuntimeError), error_threshold=1
    )
    boom = RuntimeError("boom")
    entered = threading.Event()
    can_exit = threading.Event()

    def sync() -> None:
        def body() -> None:
            with cb.from_thread:
                entered.set()
                can_exit.wait()
                raise boom

        with pytest.raises(RuntimeError):
            body()

    async with asyncio.TaskGroup() as tg:
        tg.create_task(asyncio.to_thread(sync))
        # Wait for the thread to enter the context manager.
        await asyncio.to_thread(entered.wait)
        await cb.reconfigure(
            cb.config.model_copy(update={"when": Match.exception(Exception)})
        )
        can_exit.set()

    assert cb.state == CircuitBreakerState.CLOSED
    assert cb.metrics().total_error_count == 0
    assert cb.metrics().total_success_count == 1


async def test_reconfigure_rejects_different_config_type() -> None:
    """The mixin rejects config types different from the current one."""

    class Other(pydantic.BaseModel):
        pass

    cb = CircuitBreaker("rc")
    with pytest.raises(TypeError, match="ConsecutiveCountConfig"):
        await cb.reconfigure(Other())  # ty: ignore[invalid-argument-type]


# --- shared-backend integration ---


class _FakeSharedBackend:
    """In-test fake backend with shared semantics."""

    is_shared: ClassVar[bool] = True

    def __init__(self) -> None:
        """Initialize the fake backend."""
        self._loop: asyncio.AbstractEventLoop | None = None
        self.bind_calls: list[dict[str, Any]] = []
        self.try_acquire_calls: list[str] = []
        self.record_outcome_calls: list[dict[str, Any]] = []
        self.abandon_calls: list[str] = []
        self.transition_calls: list[dict[str, Any]] = []
        self.admit_result = True
        self.next_state = CircuitBreakerSnapshot(
            state=CircuitBreakerState.CLOSED,
            opened_at=0.0,
            consecutive_error_count=0,
            consecutive_success_count=0,
        )

    async def __aenter__(self) -> Self:
        """Capture the running loop on open."""
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the loop reference on close."""
        self._loop = None

    def register(self, breaker: CircuitBreaker) -> None:
        """Accept the breaker registration."""

    def bind(
        self, *, name: str, config: CircuitBreakerConfig
    ) -> CircuitBreakerStrategy:
        """Record the bind call and return a strategy that delegates to this backend."""
        self.bind_calls.append({"name": name, "config": config})
        return _FakeSharedStrategy(self, name=name, config=config)


class _FakeSharedStrategy(CircuitBreakerStrategy):
    """Strategy returned by `_FakeSharedBackend.bind`."""

    def __init__(
        self,
        backend: _FakeSharedBackend,
        *,
        name: str,
        config: CircuitBreakerConfig,
    ) -> None:
        self._backend = backend
        self._name = name
        self._config = config

    async def try_acquire(self) -> bool:
        self._backend.try_acquire_calls.append(self._name)
        return self._backend.admit_result

    async def abandon(self) -> None:
        self._backend.abandon_calls.append(self._name)

    async def record_outcome(
        self, *, success: bool, duration: float = 0.0
    ) -> CircuitBreakerSnapshot:
        self._backend.record_outcome_calls.append(
            {"name": self._name, "success": success, "duration": duration}
        )
        return self._backend.next_state

    async def transition(
        self,
        *,
        desired: CircuitBreakerState,
        cool_down: timedelta | None = None,
    ) -> None:
        self._backend.transition_calls.append(
            {"name": self._name, "desired": desired, "cool_down": cool_down}
        )

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        return self._backend.next_state


class TestSharedBackendIntegration:
    """Verify CircuitBreaker routes through a shared backend."""

    async def test_aenter_binds_and_calls_try_acquire(self) -> None:
        """`__aenter__` binds the strategy on first entry and admits."""
        backend = _FakeSharedBackend()
        cap = 3
        timeout = timedelta(seconds=42)
        async with backend:
            cb = CircuitBreaker.consecutive_count(
                "shared",
                backend=backend,
                half_open_capacity=cap,
                reset_timeout=timeout,
            )
            async with cb:
                pass
        assert len(backend.bind_calls) == 1
        assert backend.bind_calls[0]["name"] == "shared"
        assert backend.bind_calls[0]["config"].half_open_capacity == cap
        assert backend.bind_calls[0]["config"].reset_timeout == timeout
        assert backend.try_acquire_calls == ["shared"]

    async def test_aexit_without_outcome_abandons_the_admission(self) -> None:
        """A call that ends with no outcome gives its admission back."""
        backend = _FakeSharedBackend()
        async with backend:
            cb = CircuitBreaker("shared", backend=backend)
            with pytest.raises(_NoOutcome):
                async with cb:
                    raise _NoOutcome
        assert backend.abandon_calls == ["shared"]
        assert backend.record_outcome_calls == []

    async def test_aenter_raises_when_backend_denies(self) -> None:
        """`__aenter__` raises CircuitBreakerError when admission is refused."""
        backend = _FakeSharedBackend()
        backend.admit_result = False
        async with backend:
            cb = CircuitBreaker("shared", backend=backend)
            with pytest.raises(CircuitBreakerError):
                async with cb:
                    pytest.fail("Expected not reached")

    async def test_aexit_success_records_and_refreshes_state(self) -> None:
        """`__aexit__` records success and refreshes local cache."""
        backend = _FakeSharedBackend()
        backend.next_state = CircuitBreakerSnapshot(
            state=CircuitBreakerState.HALF_OPEN,
            opened_at=0.0,
            consecutive_error_count=0,
            consecutive_success_count=1,
        )
        async with backend:
            cb = CircuitBreaker.consecutive_count(
                "shared", backend=backend, success_threshold=4
            )
            async with cb:
                pass
        assert backend.record_outcome_calls == [
            {"name": "shared", "success": True, "duration": 0.0}
        ]
        assert cb.state == CircuitBreakerState.HALF_OPEN
        assert cb.metrics().consecutive_success_count == 1

    async def test_aexit_error_records_and_updates_last_error(self) -> None:
        """`__aexit__` records the error and updates local `last_error`."""
        backend = _FakeSharedBackend()
        async with backend:
            cb = CircuitBreaker.consecutive_count(
                "shared",
                backend=backend,
                error_threshold=7,
                reset_timeout=timedelta(seconds=12, milliseconds=500),
            )
            with pytest.raises(SentinelError):
                async with cb:
                    raise sentinel_error
        assert backend.record_outcome_calls == [
            {"name": "shared", "success": False, "duration": 0.0}
        ]
        assert cb.last_error is sentinel_error

    async def test_isolate_calls_backend(self) -> None:
        """`isolate` forwards FORCED_OPEN to the backend."""
        backend = _FakeSharedBackend()
        async with backend:
            cb = CircuitBreaker.consecutive_count(
                "shared", backend=backend, reset_timeout=timedelta(seconds=9)
            )
            await cb.isolate()
        assert backend.transition_calls == [
            {
                "name": "shared",
                "desired": CircuitBreakerState.FORCED_OPEN,
                "cool_down": None,
            }
        ]

    async def test_isolate_then_reset_call_backend(self) -> None:
        """`isolate` then `reset` forward FORCED_OPEN then CLOSED."""
        backend = _FakeSharedBackend()
        async with backend:
            cb = CircuitBreaker("shared", backend=backend)
            await cb.isolate()
            await cb.reset()
        desired_states = [c["desired"] for c in backend.transition_calls]
        assert desired_states == [
            CircuitBreakerState.FORCED_OPEN,
            CircuitBreakerState.CLOSED,
        ]

    async def test_from_thread_shared_path(self) -> None:
        """The thread adapter routes admission and exit through the backend."""
        backend = _FakeSharedBackend()
        async with backend:
            cb = CircuitBreaker.consecutive_count(
                "shared", backend=backend, half_open_capacity=2
            )

            def ok() -> None:
                with cb.from_thread:
                    pass

            def err() -> None:
                with cb.from_thread:
                    raise sentinel_error

            await asyncio.to_thread(ok)
            with pytest.raises(SentinelError):
                await asyncio.to_thread(err)

            backend.admit_result = False

            def denied() -> None:
                with cb.from_thread:
                    pytest.fail("Expected not reached")

            with pytest.raises(CircuitBreakerError):
                await asyncio.to_thread(denied)
        assert backend.try_acquire_calls
        successes = [c for c in backend.record_outcome_calls if c["success"]]
        failures = [c for c in backend.record_outcome_calls if not c["success"]]
        assert successes
        assert failures
        assert (
            len(backend.try_acquire_calls)
            == len(backend.record_outcome_calls) + 1
        )


class _NoOutcome(BaseException):
    """An exit that is not a call outcome, the way a cancellation is."""


async def test_a_probe_that_records_no_outcome_gives_its_slot_back() -> None:
    """A half-open probe that never happened must not wedge the circuit."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "probe",
            error_threshold=1,
            backend=backend,
            reset_timeout=timedelta(milliseconds=10),
        )

        with pytest.raises(RuntimeError):
            async with cb:
                raise RuntimeError
        assert cb.state is CircuitBreakerState.OPEN

        await asyncio.sleep(0.02)
        with pytest.raises(_NoOutcome):
            async with cb:
                raise _NoOutcome

        async with cb:
            pass
        assert cb.state is not CircuitBreakerState.OPEN


def _with_a_round_trip(method: Any) -> Any:  # noqa: ANN401
    """Wrap a strategy method so it waits once before and once after it runs."""

    async def wrapper(self: object, *args: object, **kwargs: object) -> object:
        await asyncio.sleep(0)
        result = await method(self, *args, **kwargs)
        await asyncio.sleep(0)
        return result

    return wrapper


@pytest.mark.parametrize("method", ["_give_back", "_admit"])
async def test_a_probe_cancelled_by_a_cancel_scope_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """A probe cancelled by a scope that cancels every await gives its slot back."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "probe-scope",
            error_threshold=1,
            backend=backend,
            reset_timeout=timedelta(milliseconds=10),
        )
        with pytest.raises(RuntimeError):
            async with cb:
                raise RuntimeError
        await asyncio.sleep(0.02)
        strategy = cb_memory_module._MemoryConsecutiveCountStrategy
        for name in ("_give_back", "_admit"):
            monkeypatch.setattr(
                strategy, name, _with_a_round_trip(getattr(strategy, name))
            )

        with anyio.CancelScope() as scope:
            if method == "_give_back":
                async with cb:
                    scope.cancel()
                    await asyncio.sleep(0)
            else:
                admit = strategy._admit

                async def admit_then_cancel(self: object) -> object:
                    admitted = await admit(self)  # ty: ignore[invalid-argument-type]
                    scope.cancel()
                    await asyncio.sleep(0)
                    return admitted

                monkeypatch.setattr(strategy, "_admit", admit_then_cancel)
                async with cb:
                    pytest.fail("Expected not reached")

        for _ in range(10):
            await asyncio.sleep(0)
        async with cb:
            pass
        assert cb.state is not CircuitBreakerState.OPEN


async def test_abandon_outside_half_open_changes_nothing() -> None:
    """There is no slot to give back while the circuit is closed."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker("closed", backend=backend)
        strategy = backend.bind(name="closed", config=cb.config)

        await strategy.abandon()

        snapshot = await strategy.get_snapshot()
        assert snapshot.state is CircuitBreakerState.CLOSED


async def test_a_probe_cancelled_from_a_thread_gives_its_slot_back() -> None:
    """The worker-thread path returns the slot the same way."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "probe-thread",
            error_threshold=1,
            backend=backend,
            reset_timeout=timedelta(milliseconds=10),
        )

        def fail() -> None:
            with cb.from_thread:
                raise RuntimeError

        def abandon() -> None:
            with cb.from_thread:
                raise _NoOutcome

        def probe() -> None:
            with cb.from_thread:
                pass

        with pytest.raises(RuntimeError):
            await asyncio.to_thread(fail)
        await asyncio.sleep(0.02)
        with pytest.raises(_NoOutcome):
            await asyncio.to_thread(abandon)

        await asyncio.to_thread(probe)
        assert cb.state is not CircuitBreakerState.OPEN


async def test_from_thread_on_the_event_loop_thread_is_refused() -> None:
    """Entering from the loop thread would wait on the loop itself."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker("loop-thread", backend=backend)

        with pytest.raises(EventLoopDeadlockError):
            cb.from_thread.__enter__()


async def test_from_thread_on_another_loop_is_served() -> None:
    """Only the backend's own loop would wait on itself."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker("other-loop", backend=backend)

        def enter_on_a_second_loop() -> str:
            async def inner() -> str:
                with cb.from_thread:
                    return "admitted"

            return asyncio.run(inner())

        assert await asyncio.to_thread(enter_on_a_second_loop) == "admitted"


class _NotAnOutcome(BaseException):
    """Something that is not a dependency outcome."""


async def test_from_thread_records_nothing_for_a_non_exception() -> None:
    """A `BaseException` is control flow, not a call that failed."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker("no-outcome", backend=backend)

        def enter_and_raise() -> None:
            with cb.from_thread:
                raise _NotAnOutcome

        with pytest.raises(_NotAnOutcome):
            await asyncio.to_thread(enter_and_raise)

        metrics = cb.metrics()
        assert metrics.total_error_count == 0
        assert metrics.total_success_count == 0


async def test_a_breaker_used_by_one_app_serves_the_next_app_from_its_backend() -> (
    None
):
    """A breaker follows the backend of the app that runs the call."""
    first, second = MemoryCircuitBreakerAdapter(), MemoryCircuitBreakerAdapter()
    cb = CircuitBreaker("follows-the-app")
    async with Grelmicro(uses=[CircuitBreakerComponent(first)]), cb:
        pass

    async with Grelmicro(uses=[CircuitBreakerComponent(second)]):
        await cb.isolate()
        snapshot = await second.bind(
            name="follows-the-app", config=cb.config
        ).get_snapshot()

    assert snapshot.state is CircuitBreakerState.FORCED_OPEN


async def test_a_breaker_used_before_an_override_serves_the_override_backend() -> (
    None
):
    """A breaker follows the backend an override block puts in place."""
    first, second = MemoryCircuitBreakerAdapter(), MemoryCircuitBreakerAdapter()
    cb = CircuitBreaker("follows-the-override")
    micro = Grelmicro(uses=[CircuitBreakerComponent(first)])
    async with micro:
        async with cb:
            pass
        async with micro.override(CircuitBreakerComponent(second)):
            await cb.isolate()
            overridden = await second.bind(
                name="follows-the-override", config=cb.config
            ).get_snapshot()
        untouched = await first.bind(
            name="follows-the-override", config=cb.config
        ).get_snapshot()

    assert overridden.state is CircuitBreakerState.FORCED_OPEN
    assert untouched.state is CircuitBreakerState.CLOSED


async def test_a_timeout_ends_the_call_while_the_backend_hangs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled caller returns at once, and the probe slot is given back later."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count(
            "hanging-backend",
            error_threshold=1,
            backend=backend,
            reset_timeout=timedelta(milliseconds=10),
        )
        with pytest.raises(RuntimeError):
            async with cb:
                raise RuntimeError
        await asyncio.sleep(0.02)
        strategy = cb_memory_module._MemoryConsecutiveCountStrategy
        admit = strategy._admit
        released = asyncio.Event()

        async def slow_admit(self: Any) -> object:  # noqa: ANN401
            await released.wait()
            return await admit(self)

        monkeypatch.setattr(strategy, "_admit", slow_admit)
        loop = asyncio.get_running_loop()
        started = loop.time()

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05), cb:
                pytest.fail("Expected not reached")

        assert loop.time() - started < 1
        monkeypatch.setattr(strategy, "_admit", admit)
        released.set()
        for _ in range(10):
            await asyncio.sleep(0)
        async with cb:
            pass
        assert cb.state is not CircuitBreakerState.OPEN


async def _settle_background() -> None:
    """Let the work and undo tasks a cancelled caller left behind finish."""
    for _ in range(10):
        await asyncio.sleep(0)


async def test_a_caller_cancelled_as_its_work_ends_still_undoes_it() -> None:
    """Work that already returned true when its caller was cancelled is undone."""
    # Arrange
    caller: list[asyncio.Task[bool]] = []
    undone: list[bool] = []

    async def work() -> bool:
        await asyncio.sleep(0)
        caller[0].cancel()
        return True

    async def undo(result: object) -> None:
        undone.append(result is True)

    # Act
    caller.append(asyncio.create_task(_to_the_end(work(), undo)))
    with pytest.raises(asyncio.CancelledError):
        await caller[0]
    await _settle_background()

    # Assert
    assert undone == [True]


async def test_work_that_ends_false_after_its_caller_left_is_not_undone() -> (
    None
):
    """Work that returns false once its caller was cancelled needs no undo."""
    # Arrange
    caller: list[asyncio.Task[bool]] = []
    release = asyncio.Event()
    undone: list[bool] = []

    async def work() -> bool:
        caller[0].cancel()
        await release.wait()
        return False

    async def undo(result: object) -> None:
        undone.append(result is True)

    # Act
    caller.append(asyncio.create_task(_to_the_end(work(), undo)))
    await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await caller[0]
    release.set()
    await _settle_background()

    # Assert
    assert undone == []


async def test_work_that_fails_after_its_caller_left_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Work that raises once its caller was cancelled logs the error type."""
    # Arrange
    caller: list[asyncio.Task[None]] = []
    release = asyncio.Event()

    async def work() -> None:
        caller[0].cancel()
        await release.wait()
        raise SentinelError

    # Act
    with caplog.at_level(logging.DEBUG, logger="grelmicro"):
        caller.append(asyncio.create_task(_to_the_end(work())))
        await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await caller[0]
        release.set()
        await _settle_background()

    # Assert
    assert any(
        "finished after its caller was cancelled, with SentinelError"
        in record.getMessage()
        for record in caplog.records
    )


async def test_a_breaker_never_bound_refuses_outside_any_app() -> None:
    """A breaker with no strategy yet raises when no app serves the call."""
    # Arrange
    cb = CircuitBreaker("never-bound")

    # Act / Assert
    with pytest.raises(OutOfContextError):
        contextvars.Context().run(cb._bound_strategy)


async def test_a_bound_breaker_keeps_its_strategy_outside_any_app() -> None:
    """A breaker already bound uses that strategy when no app serves the call."""
    # Arrange
    cb = CircuitBreaker("bound-once")
    async with cb:
        pass
    bound = cb._bound_strategy()

    # Act
    outside = contextvars.Context().run(cb._bound_strategy)

    # Assert
    assert outside is bound


async def test_a_breaker_bound_before_refuses_an_app_without_a_backend() -> (
    None
):
    """An open app that registers no breaker raises, never reusing another's."""
    cb = CircuitBreaker("other-app")
    async with (
        Grelmicro(
            uses=[CircuitBreakerComponent(MemoryCircuitBreakerAdapter())]
        ),
        cb,
    ):
        pass

    async with Grelmicro():
        with pytest.raises(OutOfContextError):
            await cb.isolate()


@pytest.mark.parametrize("scenario", ROUND_SCENARIOS)
async def test_an_outcome_counts_only_in_the_round_that_admitted_it(
    clock: VirtualClock,
    scenario: Scenario,
) -> None:
    """A call that ends after its circuit moved on changes no other round."""
    reset_timeout = timedelta(seconds=30)

    async def wait_out() -> None:
        await clock.advance(reset_timeout.total_seconds())

    async with MemoryCircuitBreakerAdapter() as backend:
        await scenario(backend, reset_timeout, wait_out)


async def test_each_half_open_round_stores_a_larger_number(
    clock: VirtualClock,
) -> None:
    """Every half-open round of a memory circuit stores a larger number."""
    reset_timeout = timedelta(seconds=30)

    async def wait_out() -> None:
        await clock.advance(reset_timeout.total_seconds())

    async with MemoryCircuitBreakerAdapter() as backend:

        async def read_round(name: str) -> int:
            return backend._states[name].ho_round

        await each_half_open_round_stores_a_larger_number(
            backend, reset_timeout, wait_out, read_round
        )


@pytest.mark.parametrize("step", [0.0, -3600.0], ids=["frozen", "back"])
async def test_memory_rounds_never_repeat_across_a_close(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    step: float,
) -> None:
    """A memory circuit never repeats a round, with a frozen or a backward clock."""
    now = clock.monotonic()
    monkeypatch.setattr(
        "grelmicro.resilience.circuitbreaker.memory.monotonic", lambda: now
    )

    async def step_clock() -> None:
        nonlocal now
        now += step

    async with MemoryCircuitBreakerAdapter() as backend:

        async def read_round(name: str) -> int:
            return backend._states[name].ho_round

        await rounds_never_repeat_across_a_close(
            backend, read_round, step_clock
        )


async def test_memory_transitions_keep_the_round() -> None:
    """A memory circuit keeps its round through every other transition."""
    async with MemoryCircuitBreakerAdapter() as backend:

        async def read_round(name: str) -> int:
            return backend._states[name].ho_round

        await transitions_keep_the_round(backend, read_round)


async def test_a_thread_call_counts_only_in_the_round_that_admitted_it(
    clock: VirtualClock,
) -> None:
    """A worker thread's call admitted while closed does not close the circuit."""
    entered = threading.Event()
    release = threading.Event()
    async with MemoryCircuitBreakerAdapter() as backend:
        # Arrange
        cb = CircuitBreaker.consecutive_count(
            "thread-rounds",
            error_threshold=1,
            success_threshold=1,
            reset_timeout=30,
            backend=backend,
        )

        def closed_call() -> None:
            with cb.from_thread:
                entered.set()
                release.wait()

        worker = asyncio.create_task(asyncio.to_thread(closed_call))
        await asyncio.to_thread(entered.wait)
        await generate_error(cb)
        await clock.advance(30)
        probe = await start_call(cb)

        # Act
        release.set()
        await worker

        # Assert
        assert cb.state is CircuitBreakerState.HALF_OPEN
        await probe.finish()
        assert cb.state is CircuitBreakerState.CLOSED


async def test_the_round_aware_strategy_is_bound_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calls reuse the strategy bound at the first call, until a reconfigure."""
    wrapped: list[object] = []
    round_aware = cb_module._round_aware

    def counting(strategy: CircuitBreakerStrategy) -> object:
        wrapped.append(strategy)
        return round_aware(strategy)

    monkeypatch.setattr(cb_module, "_round_aware", counting)
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.consecutive_count("bound-once", backend=backend)
        for _ in range(3):
            async with cb:
                pass
        assert len(wrapped) == 1

        await cb.reconfigure(
            cb.config.model_copy(update={"error_threshold": 9})
        )
        async with cb:
            pass
        assert len(wrapped) == 2  # noqa: PLR2004
