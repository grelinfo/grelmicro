"""Memory circuit-breaker adapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Self

from grelmicro.clock import monotonic
from grelmicro.resilience._protocol import (
    CircuitBreakerBackend,
    CircuitBreakerSnapshot,
    CircuitBreakerStrategy,
    _Admission,
    _outside_its_round,
    _RoundAwareStrategy,
)
from grelmicro.resilience.circuitbreaker import (
    _STATE_TTL,
    CircuitBreakerState,
    _next_round,
    _resolve_state_ttl,
    _window,
)

if TYPE_CHECKING:
    from datetime import timedelta
    from types import TracebackType

    from grelmicro.resilience.circuitbreaker.consecutive_count import (
        ConsecutiveCountConfig,
    )
    from grelmicro.resilience.circuitbreaker.failure_rate import (
        FailureRateConfig,
    )
    from grelmicro.types import BackendScope


_CULL_LIMIT = 32
"""Expired entries reclaimed per write, bounding the sweep's cost."""

_FORCED_STATES = (
    CircuitBreakerState.FORCED_OPEN,
    CircuitBreakerState.FORCED_CLOSED,
)
"""States held by an operator, which no lifetime may release."""

_NEVER = float("inf")
"""Deadline of an entry no lifetime may reclaim."""

_IDLE_TTL_SECONDS = _STATE_TTL.total_seconds()
"""Seconds an entry lives without activity, on the monotonic clock."""


@dataclass(slots=True)
class _BreakerState:
    """Per-breaker mutable state held by `MemoryCircuitBreakerAdapter`."""

    state: CircuitBreakerState = CircuitBreakerState.CLOSED
    opened_at: float = 0.0
    cool_down: float = 0.0
    consecutive_error_count: int = 0
    consecutive_success_count: int = 0
    half_open_admit: int = 0
    ho_round: int = 0
    """Number of the current half-open round, larger for each new round."""
    window: list[int] | None = None
    """Recent outcomes of a failure-rate circuit, see `_window`."""
    expires_at: float = 0.0
    """Monotonic deadline past which the entry reads as absent.

    Every write stamps it from the entry's own cool-down, so reading it
    is one float comparison and a sweep never judges another breaker's
    entry by its own configuration.
    """


class MemoryCircuitBreakerAdapter(CircuitBreakerBackend):
    """In-memory circuit breaker adapter.

    State for every breaker bound to this adapter is held in process,
    keyed by breaker name. Closing the adapter clears every breaker's
    state so the next start begins on a clean slate.

    Use it for tests and single-process deployments. Use
    `RedisCircuitBreakerAdapter` for fleet-wide shared state.
    """

    scope: ClassVar[BackendScope] = "process"
    """State lives in this process and is not shared beyond it."""

    is_shared: ClassVar[bool] = False

    def __init__(self) -> None:
        """Initialize the circuit breaker adapter."""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._states: dict[str, _BreakerState] = {}
        self._rounds = _Rounds()

    async def __aenter__(self) -> Self:
        """Open the adapter and capture the running loop."""
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the adapter and clear every breaker's state."""
        self._states.clear()
        self._loop = None

    def bind(
        self,
        *,
        name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
    ) -> CircuitBreakerStrategy:
        """Build a strategy bound to this adapter's per-name state.

        Two breakers constructed with the same ``name`` against the same
        adapter share the same `_BreakerState` entry, mirroring the
        Redis adapter's per-name keying.

        Dispatches on the `config.kind` discriminator before reading any
        field, so an algorithm this adapter does not implement is refused
        rather than silently run as consecutive-count.
        """
        if config.kind == "consecutive_count":
            return _MemoryConsecutiveCountStrategy(
                states=self._states,
                rounds=self._rounds,
                name=name,
                config=config,
            )
        if config.kind == "failure_rate":
            return _MemoryFailureRateStrategy(
                states=self._states,
                rounds=self._rounds,
                name=name,
                config=config,
            )
        msg = f"Unsupported circuit breaker algorithm: {config.kind!r}"
        raise NotImplementedError(msg)


class _MemoryConsecutiveCountStrategy(_RoundAwareStrategy):
    """In-memory consecutive-count strategy.

    Mirrors the Redis Lua semantics with `monotonic` time. Each method
    runs synchronously on the loop thread so no lock is needed.
    """

    def __init__(
        self,
        *,
        states: dict[str, _BreakerState],
        rounds: _Rounds,
        name: str,
        config: ConsecutiveCountConfig,
    ) -> None:
        """Bind the strategy to the breaker's per-name state and config.

        Reads the cool-down and its lifetime once, in seconds on the
        monotonic clock.
        """
        self._states = states
        self._rounds = rounds
        self._name = name
        self._error_threshold = config.error_threshold
        self._success_threshold = config.success_threshold
        self._reset_timeout_seconds = config.reset_timeout.total_seconds()
        self._half_open_capacity = config.half_open_capacity
        self._open_ttl_seconds = _resolve_state_ttl(
            config.reset_timeout
        ).total_seconds()

    def _live(self, now: float) -> _BreakerState:
        """Return the live entry for this breaker, creating it if needed.

        Expiry is lazy: an entry past its deadline reads as absent and
        is replaced, so a returning key starts from a clean `CLOSED`
        instead of inheriting counters nobody has touched for a day.

        A manually forced state carries no deadline. An operator holds
        it until an explicit `reset`, so a quiet period must not release
        the hold.
        """
        state = self._states.get(self._name)
        if state is None or now >= state.expires_at:
            state = _BreakerState(expires_at=now + _IDLE_TTL_SECONDS)
            self._states[self._name] = state
            self._cull(now)
        return state

    def _cull(self, now: float) -> None:
        """Reclaim a bounded number of expired entries.

        Runs only when a new entry is added, and stops after
        `_CULL_LIMIT`, so no single call pays for the whole keyspace.
        """
        reclaimed = 0
        for name, state in list(self._states.items()):
            if reclaimed >= _CULL_LIMIT:
                return
            if name != self._name and now >= state.expires_at:
                del self._states[name]
                reclaimed += 1

    def _close(self) -> CircuitBreakerSnapshot:
        """Drop the entry and report the default snapshot.

        Every adapter reads a missing entry as `CLOSED`, so a circuit
        that closes with its counters cleared stores nothing at all.
        """
        self._states.pop(self._name, None)
        return _DEFAULT_SNAPSHOT

    async def _admit(self) -> _Admission:
        """Atomic admission in the loop thread.

        A missing entry reads as `CLOSED`, and a closed circuit admits
        whatever its counters say, so the steady-state path answers from
        one dictionary lookup without reading the clock.
        """
        state = self._states.get(self._name)
        if state is None:
            return _Admission.CLOSED

        circuit = state.state
        if circuit in (
            CircuitBreakerState.CLOSED,
            CircuitBreakerState.FORCED_CLOSED,
        ):
            return _Admission.CLOSED
        if circuit == CircuitBreakerState.FORCED_OPEN:
            return _Admission.REFUSED

        return self._admit_recovering(state)

    def _admit_recovering(self, state: _BreakerState) -> _Admission:
        """Admit against a circuit that is neither closed nor forced.

        `try_acquire` has already answered every other state, so the
        entry here is `OPEN` or `HALF_OPEN`, and both need the clock.
        """
        now = monotonic()
        if now >= state.expires_at:
            self._live(now)
            return _Admission.CLOSED

        if state.state == CircuitBreakerState.OPEN:
            if now < state.opened_at + state.cool_down:
                return _Admission.REFUSED
            state.state = CircuitBreakerState.HALF_OPEN
            state.consecutive_error_count = 0
            state.consecutive_success_count = 0
            state.half_open_admit = 0
            state.ho_round = self._rounds.next(_microseconds(now))
            state.opened_at = 0.0
            state.cool_down = 0.0
            state.expires_at = now + _IDLE_TTL_SECONDS

        if state.half_open_admit < self._half_open_capacity:
            state.half_open_admit += 1
            state.expires_at = now + _IDLE_TTL_SECONDS
            return _Admission.PROBE

        return _Admission.REFUSED

    async def _give_back(self, admission: _Admission) -> None:
        """Give back a probe slot the call never used."""
        if admission is _Admission.CLOSED:
            return
        state = self._live(monotonic())
        if (
            state.state == CircuitBreakerState.HALF_OPEN
            and state.half_open_admit > 0
        ):
            state.half_open_admit -= 1

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record a call outcome and apply any state transition."""
        now = monotonic()
        state = self._live(now)

        if state.state in (
            CircuitBreakerState.FORCED_OPEN,
            CircuitBreakerState.FORCED_CLOSED,
            CircuitBreakerState.OPEN,
        ) or _outside_its_round(
            admission, half_open=state.state == CircuitBreakerState.HALF_OPEN
        ):
            return _snapshot_of(state)

        state.expires_at = now + _IDLE_TTL_SECONDS

        if success:
            state.consecutive_success_count += 1
            state.consecutive_error_count = 0
            if state.state == CircuitBreakerState.HALF_OPEN:
                if state.half_open_admit > 0:  # pragma: no branch
                    state.half_open_admit -= 1
                if state.consecutive_success_count >= self._success_threshold:
                    return self._close()
        else:
            state.consecutive_error_count += 1
            state.consecutive_success_count = 0
            if (
                state.state == CircuitBreakerState.HALF_OPEN
                and state.half_open_admit > 0
            ):
                state.half_open_admit -= 1
            if state.consecutive_error_count >= self._error_threshold:
                state.state = CircuitBreakerState.OPEN
                state.opened_at = now
                state.cool_down = self._reset_timeout_seconds
                state.expires_at = now + self._open_ttl_seconds
                state.consecutive_error_count = 0
                state.consecutive_success_count = 0
                state.half_open_admit = 0

        return _snapshot_of(state)

    async def transition(
        self,
        *,
        desired: CircuitBreakerState,
        cool_down: timedelta | None = None,
    ) -> None:
        """Manual transition. Last-write-wins.

        A transition to plain `CLOSED` clears every counter, which is
        exactly what a missing entry already means, so the entry is
        dropped instead of stored.
        """
        if desired == CircuitBreakerState.CLOSED:
            self._close()
            return
        now = monotonic()
        state = self._live(now)
        if desired == CircuitBreakerState.OPEN:
            state.state = CircuitBreakerState.OPEN
            state.opened_at = now
            if cool_down is None:
                state.cool_down = self._reset_timeout_seconds
                state.expires_at = now + self._open_ttl_seconds
            else:
                state.cool_down = cool_down.total_seconds()
                state.expires_at = (
                    now + _resolve_state_ttl(cool_down).total_seconds()
                )
        else:
            if desired == CircuitBreakerState.HALF_OPEN:
                state.ho_round = self._rounds.next(_microseconds(now))
            state.state = desired
            state.opened_at = 0.0
            state.cool_down = 0.0
            state.expires_at = (
                _NEVER if desired in _FORCED_STATES else now + _IDLE_TTL_SECONDS
            )
        state.consecutive_error_count = 0
        state.consecutive_success_count = 0
        state.half_open_admit = 0

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        """Read the current snapshot without mutating state."""
        state = self._states.get(self._name)
        if state is None or monotonic() >= state.expires_at:
            return _DEFAULT_SNAPSHOT
        return _snapshot_of(state)


class _MemoryFailureRateStrategy(_MemoryConsecutiveCountStrategy):
    """In-memory failure-rate strategy.

    Admits, gives back and transitions as the consecutive-count strategy
    does. Only the outcome differs: a closed circuit adds it to the
    entry's window and opens once the window's failure rate is reached.
    """

    def __init__(
        self,
        *,
        states: dict[str, _BreakerState],
        rounds: _Rounds,
        name: str,
        config: FailureRateConfig,
    ) -> None:
        """Bind the strategy and plan the window's buckets once."""
        self._states = states
        self._rounds = rounds
        self._name = name
        self._success_threshold = config.success_threshold
        self._reset_timeout_seconds = config.reset_timeout.total_seconds()
        self._half_open_capacity = config.half_open_capacity
        self._open_ttl_seconds = _resolve_state_ttl(
            config.reset_timeout
        ).total_seconds()
        self._failure_rate = config.failure_rate
        self._minimum_calls = config.minimum_calls
        self._buckets, self._width_us = _window.plan(config.window)

    def _open(self, state: _BreakerState, now: float) -> CircuitBreakerSnapshot:
        """Open the circuit, which starts its next window empty."""
        state.state = CircuitBreakerState.OPEN
        state.opened_at = now
        state.cool_down = self._reset_timeout_seconds
        state.expires_at = now + self._open_ttl_seconds
        state.consecutive_error_count = 0
        state.consecutive_success_count = 0
        state.half_open_admit = 0
        state.window = None
        return _snapshot_of(state)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record a call outcome and apply any state transition.

        A probe success counts toward `success_threshold`, and a probe
        failure opens the circuit again.
        """
        now = monotonic()
        state = self._live(now)

        if state.state in (
            CircuitBreakerState.FORCED_OPEN,
            CircuitBreakerState.FORCED_CLOSED,
            CircuitBreakerState.OPEN,
        ) or _outside_its_round(
            admission, half_open=state.state == CircuitBreakerState.HALF_OPEN
        ):
            return _snapshot_of(state)

        state.expires_at = now + _IDLE_TTL_SECONDS

        if state.state == CircuitBreakerState.HALF_OPEN:
            if state.half_open_admit > 0:  # pragma: no branch
                state.half_open_admit -= 1
            if not success:
                return self._open(state, now)
            state.consecutive_success_count += 1
            if state.consecutive_success_count >= self._success_threshold:
                return self._close()
            return _snapshot_of(state)

        window, calls, failures = _window.record(
            state.window,
            now_us=_microseconds(now),
            width_us=self._width_us,
            buckets=self._buckets,
            failed=not success,
        )
        if _window.trips(
            calls,
            failures,
            failure_rate=self._failure_rate,
            minimum_calls=self._minimum_calls,
        ):
            return self._open(state, now)
        state.window = window
        return _snapshot_of(state)


class _Rounds:
    """The last half-open round number an adapter gave out, for every name.

    A closed circuit drops its entry, so the number lives on the adapter,
    and the next round is past it even when the clock stands still or
    steps back.
    """

    __slots__ = ("last",)

    def __init__(self) -> None:
        self.last = 0

    def next(self, now_us: int) -> int:
        """Return the number of a round that starts at `now_us`."""
        self.last = _next_round(self.last, now_us)
        return self.last


def _microseconds(seconds: float) -> int:
    """Return monotonic `seconds` in whole microseconds."""
    return int(seconds * 1_000_000)


def _snapshot_of(state: _BreakerState) -> CircuitBreakerSnapshot:
    return CircuitBreakerSnapshot(
        state=state.state,
        opened_at=state.opened_at,
        consecutive_error_count=state.consecutive_error_count,
        consecutive_success_count=state.consecutive_success_count,
        retry_after=_retry_after(state),
    )


def _retry_after(state: _BreakerState) -> float:
    """Return the seconds an `OPEN` circuit still has to wait out."""
    if state.state != CircuitBreakerState.OPEN:
        return 0.0
    return max(0.0, state.opened_at + state.cool_down - monotonic())


_DEFAULT_SNAPSHOT = CircuitBreakerSnapshot(
    state=CircuitBreakerState.CLOSED,
    opened_at=0.0,
    consecutive_error_count=0,
    consecutive_success_count=0,
)
