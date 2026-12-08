"""Rate Limiter, Circuit Breaker, and Retry Protocols.

This module defines `typing.Protocol` types. Methods end with `...`
because the protocols describe structural contracts, not
implementations. Concrete strategies and backends (e.g.
`_MemoryTokenBucket`, `RedisRateLimiterAdapter`,
`_ExponentialStrategy`) provide the bodies.
"""

from __future__ import annotations

from abc import abstractmethod
from enum import IntEnum
from typing import (
    TYPE_CHECKING,
    Annotated,
    ClassVar,
    NamedTuple,
    Never,
    Protocol,
    Self,
    runtime_checkable,
)

from typing_extensions import Doc

if TYPE_CHECKING:
    import asyncio
    from datetime import timedelta
    from types import TracebackType

    from grelmicro.resilience.circuitbreaker import (
        CircuitBreakerConfig,
        CircuitBreakerState,
    )
    from grelmicro.resilience.ratelimiter import RateLimiterConfig


def unsupported_algorithm(config: Never) -> NotImplementedError:
    """Return the error for an algorithm config kind a backend rejects.

    Raise the result: `raise unsupported_algorithm(config)`.

    The parameter is typed `Never`, so a type checker reports every
    backend that stops being exhaustive once a new arm joins the config
    union. That is the guarantee `assert_never` gives. Unlike
    `assert_never`, which produces an `AssertionError`, this yields the
    `NotImplementedError` the backend protocols document.
    """
    kind = getattr(config, "kind", type(config).__name__)
    msg = f"Unsupported algorithm: {kind!r}"
    return NotImplementedError(msg)


class RetryStrategy(Protocol):
    """A retry strategy for a specific backoff algorithm.

    Built once per retry loop from a backoff config. The strategy
    holds any state the algorithm needs (for example the previous
    delay for decorrelated jitter) and computes one delay per
    upcoming attempt.
    """

    def delay(
        self,
        attempt: Annotated[
            int,
            Doc(
                "Upcoming retry number. `attempt=1` is the delay before"
                " the first retry, after the initial call failed."
            ),
        ],
    ) -> float:
        """Return the delay in seconds before retry `attempt`.

        The strategy may apply jitter and clamp to its configured
        maximum.
        """
        ...


class RateLimitResult(NamedTuple):
    """Result of a rate limit check.

    Fields map to HTTP rate limit headers:
    - `allowed` -> 200 vs 429 status
    - `limit` -> `X-RateLimit-Limit` / `RateLimit-Policy: ;q=`
    - `remaining` -> `X-RateLimit-Remaining` / `RateLimit: ;r=`
    - `retry_after` -> `Retry-After` header
    - `reset_after` -> `X-RateLimit-Reset` / `RateLimit: ;t=`

    Fields may be appended with defaults as new algorithms land. Read
    them by name, not by unpacking the tuple.
    """

    allowed: bool
    """Whether the request is permitted."""

    limit: int
    """Total quota (`capacity` for TokenBucketConfig, `limit` for SlidingWindowConfig)."""

    remaining: int
    """Remaining tokens or requests.

    For `SlidingWindowConfig` an allowed result counts the whole slots
    still open, the number of one-request acquires that would succeed at
    this instant. A slot only partly open does not count. A refused
    result reports `0`, even when a smaller cost would still fit.
    Another caller can spend the open slots before the next `acquire`.
    """

    retry_after: float
    """Seconds until the next request is allowed (0.0 if allowed)."""

    reset_after: float
    """Seconds until the full quota resets."""

    def __bool__(self) -> bool:
        """Return whether the request was allowed.

        Lets a result read like a decision: `if await limiter.acquire(...):`
        is allowed, while the metadata (`retry_after`, `remaining`) stays
        available on the same object.
        """
        return self.allowed


class RateLimiterStrategy(Protocol):
    """A rate-limiter strategy for a specific algorithm and backend.

    Returned by
    [`RateLimiterBackend.bind`][grelmicro.resilience.RateLimiterBackend.bind].
    The algorithm settings are already stored in the strategy,
    so the methods only need `key` and `cost`. No extra
    algorithm lookup happens at call time.
    """

    async def acquire(
        self,
        *,
        key: Annotated[
            str,
            Doc("Rate-limit key (e.g. IP, user ID, session)."),
        ],
        cost: Annotated[
            int,
            Doc("Number of tokens to consume on this request."),
        ],
    ) -> RateLimitResult:
        """Try to acquire rate-limit tokens for `key`.

        Returns a `RateLimitResult` with `allowed`, `limit`,
        `remaining`, `retry_after`, and `reset_after`.
        """
        ...

    async def peek(
        self,
        *,
        key: Annotated[
            str,
            Doc("Rate-limit key to inspect."),
        ],
    ) -> RateLimitResult:
        """Return the current state for `key` without consuming tokens."""
        ...

    async def reset(
        self,
        *,
        key: Annotated[
            str,
            Doc("Rate-limit key to reset to full quota."),
        ],
    ) -> None:
        """Delete rate-limit state for `key`, restoring full quota."""
        ...


@runtime_checkable
class RateLimiterBackend(Protocol):
    """Protocol for rate-limiter storage backends.

    A backend holds the storage for every rate limiter that uses
    it. It turns an algorithm into a strategy through
    [`bind`][grelmicro.resilience.RateLimiterBackend.bind]. The
    returned
    [`RateLimiterStrategy`][grelmicro.resilience.RateLimiterStrategy]
    is what a [`RateLimiter`][grelmicro.resilience.RateLimiter]
    calls on each `acquire`, `peek`, or `reset`. No extra
    algorithm lookup happens at call time.
    """

    async def __aenter__(self) -> Self:
        """Open the backend connection."""
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the backend connection."""
        ...

    def bind(
        self,
        config: Annotated[
            RateLimiterConfig,
            Doc(
                "Algorithm configuration."
                " `TokenBucketConfig` or `SlidingWindowConfig`."
            ),
        ],
    ) -> RateLimiterStrategy:
        """Build a strategy for the given algorithm config.

        Called exactly once per
        [`RateLimiter`][grelmicro.resilience.RateLimiter] when it is
        created. The returned strategy shares storage with the
        backend. Later requests call the strategy methods directly,
        with no extra algorithm lookup.

        A backend that does not support the given config kind raises
        `NotImplementedError` naming the kind. New algorithm configs
        join the union over time, so the match must end with that
        raise, never a silent default.
        """
        ...


class CircuitBreakerSnapshot(NamedTuple):
    """Snapshot of circuit breaker state returned by a strategy.

    Returned by every
    [`CircuitBreakerStrategy`][grelmicro.resilience.CircuitBreakerStrategy]
    method that mutates or reads state. The breaker uses it to refresh
    its local cache so reads of `cb.state` and `cb.metrics()` reflect
    the latest truth from the strategy.

    Algorithm-specific counters (`consecutive_error_count`,
    `consecutive_success_count`) are populated by the consecutive-count
    algorithm. Future algorithms may populate additional fields.

    Fields may be appended with defaults as those algorithms land. Read
    them by name, not by unpacking the tuple.
    """

    state: CircuitBreakerState
    """Authoritative state for the breaker."""

    opened_at: float
    """Strategy-clock seconds when the breaker entered OPEN. 0.0 when not OPEN.

    Each strategy picks its own clock. Treat this as a relative value:
    only compare with timestamps emitted by the same strategy.
    """

    consecutive_error_count: int = 0
    """Consecutive errors recorded by the strategy. Consecutive-count algorithm only."""

    consecutive_success_count: int = 0
    """Consecutive successes recorded by the strategy. Consecutive-count algorithm only."""

    retry_after: float = 0.0
    """Seconds until an `OPEN` circuit next admits a probe, 0.0 otherwise.

    Computed by the strategy, which is the only party that can: `opened_at`
    is on the strategy's own clock, so the remaining cool-down cannot be
    worked out from the snapshot alone. A `FORCED_OPEN` circuit reports 0.0
    because nothing but an explicit reset releases it.

    `CircuitBreakerError.retry_after` carries this to the caller, and the
    HTTP `Retry-After` header carries it to a client.
    """


class CircuitBreakerStrategy(Protocol):
    """A circuit-breaker strategy for a specific algorithm and backend.

    Returned by
    [`CircuitBreakerBackend.bind`][grelmicro.resilience.CircuitBreakerBackend.bind].
    The breaker name and algorithm settings are already stored in the
    strategy, so the methods take no extra arguments beyond the call's
    own data (outcome, manual transition target).
    """

    async def try_acquire(self) -> bool:
        """Attempt to admit a call.

        Returns True when the call is admitted. Returns False when the
        breaker is OPEN or FORCED_OPEN, or when HALF_OPEN has no
        remaining capacity.
        """
        ...

    async def abandon(self) -> None:
        """Give back an admission that produced no outcome.

        The counterpart of `try_acquire`. A call admitted while
        HALF_OPEN holds one of the probe slots, and `record_outcome`
        is what returns it. When the call never happened, and so has
        no outcome to record, this returns the slot instead. Outside
        HALF_OPEN there is nothing to give back and this does nothing.
        """
        ...

    async def record_outcome(
        self,
        *,
        success: Annotated[
            bool,
            Doc(
                "Whether the call completed without an error that counts"
                " against the breaker."
            ),
        ],
        duration: Annotated[
            float,
            Doc(
                "Wall-clock seconds the call took. Consumed by algorithms"
                " that classify slow calls. Ignored by the"
                " consecutive-count algorithm."
            ),
        ] = 0.0,
    ) -> CircuitBreakerSnapshot:
        """Record a call outcome and return the resulting snapshot."""
        ...

    async def transition(
        self,
        *,
        desired: Annotated[
            CircuitBreakerState,
            Doc("Target state to force the breaker into."),
        ],
        cool_down: Annotated[
            timedelta | None,
            Doc(
                "How long the breaker stays OPEN before moving to"
                " HALF_OPEN, never shorter at the backend's resolution."
                " `None` uses the configured `reset_timeout`. Ignored"
                " when `desired` is not OPEN."
            ),
        ] = None,
    ) -> None:
        """Force the breaker into `desired`."""
        ...

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        """Return the current snapshot without mutating state."""
        ...


@runtime_checkable
class CircuitBreakerBackend(Protocol):
    """Protocol for circuit-breaker storage backends.

    A backend owns the lifespan boundary and the storage for every
    circuit breaker bound to it. It turns a name and a config into a
    strategy through
    [`bind`][grelmicro.resilience.CircuitBreakerBackend.bind]. The
    returned
    [`CircuitBreakerStrategy`][grelmicro.resilience.CircuitBreakerStrategy]
    is what a
    [`CircuitBreaker`][grelmicro.resilience.CircuitBreaker] calls on
    each `try_acquire`, `record_outcome`, `transition`, or
    `get_snapshot`. No extra algorithm lookup happens at call time.

    Implementations capture the running event loop on ``__aenter__``
    in a ``_loop`` attribute so the sync ``from_thread`` adapter can
    dispatch coroutines back into it.
    """

    _loop: asyncio.AbstractEventLoop | None

    is_shared: ClassVar[bool]
    """Whether the backend stores state outside the local process.

    `True` for distributed backends (e.g. Redis), `False` for
    process-local backends (e.g. memory). User code can read this
    to decide whether `last_error` is per-replica or fleet-wide.
    """

    async def __aenter__(self) -> Self:
        """Open the backend."""
        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the backend, releasing per-breaker state."""
        ...

    def bind(
        self,
        *,
        name: Annotated[
            str,
            Doc("Breaker name, used as the storage key in shared backends."),
        ],
        config: Annotated[
            CircuitBreakerConfig,
            Doc("Algorithm configuration for the breaker."),
        ],
    ) -> CircuitBreakerStrategy:
        """Build a strategy for the named breaker and algorithm config.

        Called once per
        [`CircuitBreaker`][grelmicro.resilience.CircuitBreaker] when
        it is created, and again whenever the breaker's config changes
        through live reconfiguration.

        A backend that does not support the given config kind raises
        `NotImplementedError` naming the kind. New algorithm configs
        join the union over time, so the match must end with that
        raise, never a silent default.
        """
        ...


class _Admission(IntEnum):
    """How a strategy answered one admission.

    Only `REFUSED` is false, so the answer reads as the `try_acquire`
    boolean.
    """

    REFUSED = 0
    """The call was refused."""

    CLOSED = 1
    """The call was admitted outside a probe round."""

    PROBE = 2
    """The call was admitted as a half-open probe and holds a slot."""

    UNKNOWN = 3
    """The call was admitted by a strategy that tells no rounds apart."""


def _outside_its_round(admission: _Admission, *, half_open: bool) -> bool:
    """Tell whether the circuit has left the round that admitted a call.

    A probe belongs to a half-open circuit and any other call to a
    circuit that is not. An `UNKNOWN` admission counts wherever it ends.
    """
    if admission is _Admission.PROBE:
        return not half_open
    if admission is _Admission.CLOSED:
        return half_open
    return False


class _Rounds(Protocol):
    """The admission steps `CircuitBreaker` drives for each call."""

    async def _admit(self) -> _Admission:
        """Admit a call and tell in which round."""
        ...

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record an outcome, ignored once its round has ended."""
        ...

    async def _give_back(self, admission: _Admission) -> None:
        """Return the probe slot of a call that produced no outcome."""
        ...


class _RoundAwareStrategy(CircuitBreakerStrategy):
    """A strategy that records an outcome only in the round that admitted it.

    `CircuitBreaker` keeps the `_Admission` of each call and hands it
    back with the outcome. The protocol methods know no admission, so
    they count an outcome wherever it ends.
    """

    @abstractmethod
    async def _admit(self) -> _Admission:
        """Admit a call and tell in which round."""

    @abstractmethod
    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record an outcome, ignored once its round has ended."""

    @abstractmethod
    async def _give_back(self, admission: _Admission) -> None:
        """Return the probe slot of a call that produced no outcome."""

    async def try_acquire(self) -> bool:
        """Attempt to admit a call."""
        return bool(await self._admit())

    async def abandon(self) -> None:
        """Give back an admission that produced no outcome."""
        await self._give_back(_Admission.UNKNOWN)

    async def record_outcome(
        self,
        *,
        success: bool,
        duration: float = 0.0,  # noqa: ARG002
    ) -> CircuitBreakerSnapshot:
        """Record a call outcome and return the resulting snapshot."""
        return await self._record(success=success, admission=_Admission.UNKNOWN)


class _PublicRounds:
    """Drive a strategy that tells no rounds apart through its protocol."""

    def __init__(self, strategy: CircuitBreakerStrategy) -> None:
        self._strategy = strategy

    async def _admit(self) -> _Admission:
        if await self._strategy.try_acquire():
            return _Admission.UNKNOWN
        return _Admission.REFUSED

    async def _record(
        self,
        *,
        success: bool,
        admission: _Admission,  # noqa: ARG002
    ) -> CircuitBreakerSnapshot:
        return await self._strategy.record_outcome(success=success)

    async def _give_back(self, admission: _Admission) -> None:  # noqa: ARG002
        await self._strategy.abandon()


def _round_aware(strategy: CircuitBreakerStrategy) -> _Rounds:
    """Return `strategy` able to tell rounds apart, wrapping it if needed."""
    if isinstance(strategy, _RoundAwareStrategy):
        return strategy
    return _PublicRounds(strategy)
