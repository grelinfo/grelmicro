"""Test RateLimiter implementation."""

import asyncio
import contextvars
from collections.abc import AsyncGenerator
from datetime import timedelta
from time import monotonic
from types import TracebackType
from typing import Any, Self
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from grelmicro import Grelmicro
from grelmicro.clock import VirtualClock
from grelmicro.errors import OutOfContextError
from grelmicro.resilience import RateLimiterComponent
from grelmicro.resilience._protocol import (
    RateLimiterStrategy,
    RateLimitResult,
)
from grelmicro.resilience.errors import RateLimitExceededError
from grelmicro.resilience.ratelimiter import (
    RateLimiter,
    RateLimiterConfig,
    SlidingWindowConfig,
    TokenBucketConfig,
)
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter


async def checkpoint() -> None:
    """Yield control briefly so other tasks can run."""
    await asyncio.sleep(0)


pytestmark = [pytest.mark.timeout(5)]

LIMIT = 5
WINDOW = 60
CAPACITY = 5
REFILL_RATE = 1.0


@pytest.fixture
async def _backend() -> AsyncGenerator[MemoryRateLimiterAdapter]:
    """Open the in-memory backend inside an active `Grelmicro` app."""
    backend = MemoryRateLimiterAdapter()
    async with Grelmicro(uses=[RateLimiterComponent(backend)]):
        yield backend


@pytest.fixture
def sliding_window_limiter() -> RateLimiter:
    """RateLimiter with sliding window."""
    return RateLimiter.from_config(
        "test-sw", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )


@pytest.fixture
def token_bucket_limiter() -> RateLimiter:
    """RateLimiter with TokenBucket."""
    return RateLimiter.from_config(
        "test-tb",
        TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE),
    )


@pytest.fixture(params=["sliding_window", "token_bucket"])
def limiter(
    request: pytest.FixtureRequest,
    sliding_window_limiter: RateLimiter,
    token_bucket_limiter: RateLimiter,
) -> RateLimiter:
    """Parametrize tests across both algorithms."""
    return (
        sliding_window_limiter
        if request.param == "sliding_window"
        else token_bucket_limiter
    )


# --- Properties ---


def test_sliding_window_properties() -> None:
    """Test RateLimiter with SlidingWindowConfig properties."""
    # Arrange
    rl = RateLimiter.from_config(
        "auth", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )

    # Assert
    assert rl.name == "auth"
    assert isinstance(rl.config, SlidingWindowConfig)
    assert rl.config.limit == LIMIT
    assert rl.config.window == timedelta(seconds=WINDOW)


def test_token_bucket_properties() -> None:
    """Test RateLimiter with TokenBucket properties."""
    # Arrange
    rl = RateLimiter.from_config(
        "api",
        TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE),
    )

    # Assert
    assert rl.name == "api"
    assert isinstance(rl.config, TokenBucketConfig)
    assert rl.config.capacity == CAPACITY
    assert rl.config.refill_rate == REFILL_RATE


# --- bind() called exactly once at __init__ ---


async def test_bind_called_once_on_first_use() -> None:
    """bind() is deferred to first method call, then cached."""
    # Arrange
    config = TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE)
    strategy: Any = AsyncMock(spec=RateLimiterStrategy)
    backend: Any = MagicMock()
    backend.bind = MagicMock(return_value=strategy)

    # Act: construction performs no bind
    rl = RateLimiter.from_config("test", config, backend=backend)
    backend.bind.assert_not_called()

    # First call triggers bind exactly once
    await rl.acquire(key="k")
    await rl.acquire(key="k")
    backend.bind.assert_called_once_with(config)


# --- acquire ---


@pytest.mark.usefixtures("_backend")
async def test_acquire_defaults_to_single_bucket(
    limiter: RateLimiter,
) -> None:
    """`acquire`, `allow`, `peek`, and `reset` default `key` to the single bucket."""
    # Act: the single-bucket path needs no explicit key.
    result = await limiter.acquire()
    peeked = await limiter.peek()
    allowed = await limiter.allow()
    await limiter.reset()

    # Assert: the default bucket is namespaced by the limiter name.
    assert result.allowed is True
    assert peeked.allowed is True
    assert allowed is True
    full_key = limiter._full_key("default")
    assert full_key == f"{limiter.name}:default"


@pytest.mark.usefixtures("_backend")
async def test_acquire_or_raise_defaults_to_single_bucket(
    limiter: RateLimiter,
) -> None:
    """`acquire_or_raise` defaults `key` to the single bucket."""
    # Act & Assert: no key needed, and the deny branch carries the default key.
    result = await limiter.acquire_or_raise()
    assert result.allowed is True

    for _ in range(LIMIT - 1):
        await limiter.acquire()
    with pytest.raises(RateLimitExceededError) as exc:
        await limiter.acquire_or_raise()
    assert exc.value.key == "default"


@pytest.mark.usefixtures("_backend")
async def test_acquire_allowed(limiter: RateLimiter) -> None:
    """Test acquire returns allowed result within limit."""
    # Act
    result = await limiter.acquire(key="user:1")

    # Assert
    assert result.allowed is True
    assert result.limit == LIMIT
    assert result.remaining == LIMIT - 1
    assert result.retry_after == 0.0
    assert result.reset_after > 0.0


@pytest.mark.usefixtures("_backend")
async def test_acquire_remaining_decreases(limiter: RateLimiter) -> None:
    """Test remaining count decreases with each acquire."""
    # Act
    results = [await limiter.acquire(key="user:1") for _ in range(LIMIT)]

    # Assert
    assert [r.remaining for r in results] == [4, 3, 2, 1, 0]
    assert all(r.allowed for r in results)


@pytest.mark.usefixtures("_backend")
async def test_acquire_rejected_when_limit_exceeded(
    limiter: RateLimiter,
) -> None:
    """Test acquire returns rejected result when limit exceeded."""
    # Arrange
    for _ in range(LIMIT):
        await limiter.acquire(key="user:1")

    # Act
    result = await limiter.acquire(key="user:1")

    # Assert
    assert result.allowed is False
    assert result.remaining == 0
    assert result.retry_after > 0.0
    assert result.reset_after > 0.0


@pytest.mark.usefixtures("_backend")
async def test_result_is_truthy_by_allowed(limiter: RateLimiter) -> None:
    """A result reads as truthy when allowed and falsy when denied."""
    # Act / Assert: first call is allowed
    assert bool(await limiter.acquire(key="user:1")) is True

    # Arrange: exhaust a second key
    for _ in range(LIMIT):
        await limiter.acquire(key="user:2")

    # Act / Assert: the next is denied, and metadata stays available
    denied = await limiter.acquire(key="user:2")
    assert bool(denied) is False
    assert denied.retry_after > 0.0


@pytest.mark.usefixtures("_backend")
async def test_allow_returns_bool(limiter: RateLimiter) -> None:
    """`allow` returns True within the limit and False once exceeded."""
    # Act / Assert
    assert await limiter.allow(key="user:1") is True

    for _ in range(LIMIT):
        await limiter.allow(key="user:2")

    assert await limiter.allow(key="user:2") is False


@pytest.mark.usefixtures("_backend")
async def test_acquire_independent_keys(limiter: RateLimiter) -> None:
    """Test different keys are rate limited independently."""
    # Arrange
    for _ in range(LIMIT):
        await limiter.acquire(key="user:1")

    # Act
    result = await limiter.acquire(key="user:2")

    # Assert
    assert result.allowed is True
    assert result.remaining == LIMIT - 1


@pytest.mark.usefixtures("_backend")
async def test_acquire_cost(limiter: RateLimiter) -> None:
    """Test cost parameter consumes multiple tokens."""
    # Act
    result = await limiter.acquire(key="user:1", cost=3)

    # Assert
    assert result.allowed is True
    assert result.remaining == LIMIT - 3


@pytest.mark.usefixtures("_backend")
async def test_acquire_cost_exceeds_remaining(limiter: RateLimiter) -> None:
    """Test cost rejects when not enough tokens remain."""
    # Arrange
    await limiter.acquire(key="user:1", cost=3)

    # Act
    result = await limiter.acquire(key="user:1", cost=3)

    # Assert
    assert result.allowed is False


@pytest.mark.usefixtures("_backend")
async def test_acquire_result_is_named_tuple(limiter: RateLimiter) -> None:
    """Test RateLimitResult is an immutable NamedTuple."""
    # Act
    result = await limiter.acquire(key="user:1")

    # Assert
    assert isinstance(result, RateLimitResult)
    assert isinstance(result, tuple)
    with pytest.raises(AttributeError):
        result.allowed = False  # ty: ignore[invalid-assignment]


# --- acquire_or_raise ---


@pytest.mark.usefixtures("_backend")
async def test_acquire_or_raise_allowed(limiter: RateLimiter) -> None:
    """Test acquire_or_raise returns result when within limit."""
    # Act
    result = await limiter.acquire_or_raise(key="user:1")

    # Assert
    assert result.allowed is True
    assert result.remaining == LIMIT - 1


@pytest.mark.usefixtures("_backend")
async def test_acquire_or_raise_exceeded(limiter: RateLimiter) -> None:
    """Test acquire_or_raise raises RateLimitExceededError."""
    # Arrange
    for _ in range(LIMIT):
        await limiter.acquire(key="user:1")

    # Act & Assert
    with pytest.raises(RateLimitExceededError) as exc_info:
        await limiter.acquire_or_raise(key="user:1")

    assert exc_info.value.key == "user:1"
    assert exc_info.value.retry_after > 0.0
    assert "user:1" in str(exc_info.value)


@pytest.mark.usefixtures("_backend")
async def test_acquire_or_raise_with_cost(limiter: RateLimiter) -> None:
    """Test acquire_or_raise respects cost parameter."""
    # Arrange
    await limiter.acquire_or_raise(key="user:1", cost=LIMIT)

    # Act & Assert
    with pytest.raises(RateLimitExceededError):
        await limiter.acquire_or_raise(key="user:1", cost=1)


# --- Backend resolution raises without a Component or explicit backend ---


async def test_acquire_raises_out_of_context_without_component() -> None:
    """RateLimiter refuses an ambient miss instead of degrading silently."""
    rl = RateLimiter.from_config(
        "test", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )

    async with Grelmicro():
        with pytest.raises(OutOfContextError, match="resolved no backend"):
            await rl.acquire(key="k")


async def test_acquire_with_explicit_memory_backend_needs_no_app() -> None:
    """An explicit memory backend keeps the zero-config standalone path."""
    rl = RateLimiter.from_config(
        "test",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW),
        backend=MemoryRateLimiterAdapter(),
    )

    result = await rl.acquire(key="k")
    assert result.allowed is True


async def test_acquire_raises_out_of_context_when_component_active() -> None:
    """An ambient miss raises when a RateLimiterComponent component is active in the process.

    A limiter resolved from a context that does not see the active app
    must refuse rather than silently degrade to a per-process limiter
    where a fleet-wide one is configured.
    """
    rl = RateLimiter.from_config(
        "test", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )

    async with Grelmicro(
        uses=[RateLimiterComponent(MemoryRateLimiterAdapter())]
    ):

        def resolve() -> None:
            # Fresh context: `current()` is unset, the active app is not
            # visible here, mimicking a FastAPI handler.
            _ = rl.backend

        with pytest.raises(OutOfContextError, match=r"micro\.install"):
            contextvars.Context().run(resolve)


# --- Validation ---


@pytest.mark.parametrize(
    ("limit", "window"),
    [
        (0, WINDOW),
        (-1, WINDOW),
        (LIMIT, 0),
        (LIMIT, -1),
    ],
)
def test_invalid_sliding_window_config(limit: int, window: float) -> None:
    """Test non-positive limit or window raises ValidationError."""
    # Act & Assert
    with pytest.raises(ValidationError):
        SlidingWindowConfig(limit=limit, window=window)


@pytest.mark.parametrize(
    ("capacity", "refill_rate"),
    [
        (0, REFILL_RATE),
        (-1, REFILL_RATE),
        (CAPACITY, 0),
        (CAPACITY, -1),
    ],
)
def test_invalid_token_bucket_config(capacity: int, refill_rate: float) -> None:
    """Test non-positive capacity or refill_rate raises ValidationError."""
    # Act & Assert
    with pytest.raises(ValidationError):
        TokenBucketConfig(capacity=capacity, refill_rate=refill_rate)


@pytest.mark.parametrize("cost", [0, -1, LIMIT + 1])
@pytest.mark.usefixtures("_backend")
async def test_invalid_cost(limiter: RateLimiter, cost: int) -> None:
    """Test cost outside 1..limit raises ValueError."""
    # Act & Assert
    with pytest.raises(ValueError, match="cost must be between"):
        await limiter.acquire(key="user:1", cost=cost)


# --- Explicit backend override ---


async def test_explicit_backend_bypasses_app() -> None:
    """Test backend= arg wins over the active `Grelmicro` app's component."""
    registered = MemoryRateLimiterAdapter()
    my = MemoryRateLimiterAdapter()

    async with Grelmicro(uses=[RateLimiterComponent(registered)]):
        rl = RateLimiter.from_config(
            "explicit",
            SlidingWindowConfig(limit=LIMIT, window=WINDOW),
            backend=my,
        )
        assert rl.backend is my
        assert rl.backend is not registered


# --- Error class ---


def test_rate_limit_exceeded_error() -> None:
    """Test RateLimitExceededError attributes and message."""
    # Arrange
    retry_after = 12.5

    # Act
    error = RateLimitExceededError(key="192.168.1.1", retry_after=retry_after)

    # Assert
    assert error.key == "192.168.1.1"
    assert error.retry_after == retry_after
    assert "192.168.1.1" in str(error)
    assert "12.5" in str(error)


# --- peek ---


@pytest.mark.usefixtures("_backend")
async def test_peek_allowed(limiter: RateLimiter) -> None:
    """Test peek returns allowed result for fresh key."""
    # Act
    result = await limiter.peek(key="user:peek1")

    # Assert
    assert result.allowed is True
    assert result.limit == LIMIT
    assert result.remaining == LIMIT
    assert result.retry_after == 0.0


@pytest.mark.usefixtures("_backend")
async def test_peek_does_not_consume(limiter: RateLimiter) -> None:
    """Test peek does not consume tokens."""
    # Act
    await limiter.peek(key="user:peek2")
    await limiter.peek(key="user:peek2")
    result = await limiter.acquire(key="user:peek2")

    # Assert
    assert result.remaining == LIMIT - 1


@pytest.mark.usefixtures("_backend")
async def test_peek_after_exhaustion(limiter: RateLimiter) -> None:
    """Test peek returns not allowed when limit exhausted."""
    # Arrange
    for _ in range(LIMIT):
        await limiter.acquire(key="user:peek3")

    # Act
    result = await limiter.peek(key="user:peek3")

    # Assert
    assert result.allowed is False
    assert result.remaining == 0
    assert result.retry_after > 0.0


# --- reset ---


@pytest.mark.usefixtures("_backend")
async def test_reset_restores_quota(limiter: RateLimiter) -> None:
    """Test reset restores full quota for a key."""
    # Arrange
    for _ in range(LIMIT):
        await limiter.acquire(key="user:reset1")

    # Act
    await limiter.reset(key="user:reset1")
    result = await limiter.acquire(key="user:reset1")

    # Assert
    assert result.allowed is True
    assert result.remaining == LIMIT - 1


@pytest.mark.usefixtures("_backend")
async def test_reset_nonexistent_key(limiter: RateLimiter) -> None:
    """Test reset on a nonexistent key is a no-op."""
    # Act (should not raise)
    await limiter.reset(key="user:nonexistent")


# --- fail_open ---


class _FailingStrategy:
    """RateLimiterStrategy whose every method raises RuntimeError."""

    _error = RuntimeError("connection lost")

    async def acquire(
        self,
        *,
        key: str,  # noqa: ARG002
        cost: int,  # noqa: ARG002
    ) -> RateLimitResult:
        raise self._error

    async def peek(self, *, key: str) -> RateLimitResult:  # noqa: ARG002
        raise self._error

    async def reset(self, *, key: str) -> None:  # noqa: ARG002
        raise self._error


class _FailingBackend:
    """Backend whose bind() returns a strategy that always raises."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    def bind(self, config: RateLimiterConfig) -> RateLimiterStrategy:  # noqa: ARG002
        return _FailingStrategy()


@pytest.fixture
def failing_limiter() -> RateLimiter:
    """RateLimiter whose strategy raises on every call, fail_open=True."""
    return RateLimiter.from_config(
        "failing",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW, fail_open=True),
        backend=_FailingBackend(),
    )


@pytest.fixture
def failing_limiter_strict() -> RateLimiter:
    """RateLimiter whose strategy raises; fail_open=False."""
    return RateLimiter.from_config(
        "failing-strict",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW, fail_open=False),
        backend=_FailingBackend(),
    )


async def test_fail_open_acquire(
    failing_limiter: RateLimiter,
) -> None:
    """Test fail_open returns allowed result on backend error."""
    # Act
    result = await failing_limiter.acquire(key="user:1")

    # Assert
    assert result.allowed is True
    assert result.limit == LIMIT
    assert result.remaining == LIMIT


async def test_fail_open_warning_names_no_key(
    failing_limiter: RateLimiter, caplog: pytest.LogCaptureFixture
) -> None:
    """The fail-open warning names the limiter, never the key."""
    caplog.set_level("WARNING")

    await failing_limiter.acquire(key="session-secret")
    await failing_limiter.peek(key="session-secret")
    await failing_limiter.reset(key="session-secret")

    assert "failing open" in caplog.text
    assert "session-secret" not in caplog.text


async def test_fail_open_false_acquire_propagates_error(
    failing_limiter_strict: RateLimiter,
) -> None:
    """Test fail_open=False propagates backend error on acquire."""
    # Act & Assert
    with pytest.raises(RuntimeError, match="connection lost"):
        await failing_limiter_strict.acquire(key="user:1")


async def test_fail_open_peek(
    failing_limiter: RateLimiter,
) -> None:
    """Test fail_open returns allowed result on backend peek error."""
    # Act
    result = await failing_limiter.peek(key="user:1")

    # Assert
    assert result.allowed is True
    assert result.remaining == LIMIT


async def test_fail_open_false_peek_propagates_error(
    failing_limiter_strict: RateLimiter,
) -> None:
    """Test fail_open=False propagates backend error on peek."""
    # Act & Assert
    with pytest.raises(RuntimeError, match="connection lost"):
        await failing_limiter_strict.peek(key="user:1")


async def test_fail_open_reset(
    failing_limiter: RateLimiter,
) -> None:
    """Test fail_open silently ignores backend reset error."""
    # Act (should not raise)
    await failing_limiter.reset(key="user:1")


async def test_fail_open_false_reset_propagates_error(
    failing_limiter_strict: RateLimiter,
) -> None:
    """Test fail_open=False propagates backend error on reset."""
    # Act & Assert
    with pytest.raises(RuntimeError, match="connection lost"):
        await failing_limiter_strict.reset(key="user:1")


async def test_fail_open_acquire_or_raise(
    failing_limiter: RateLimiter,
) -> None:
    """Test fail_open on acquire_or_raise returns allowed on backend error."""
    # Act
    result = await failing_limiter.acquire_or_raise(key="user:1")

    # Assert
    assert result.allowed is True


async def test_sliding_window_strategy_evicts_expired_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _MemoryGCRA eviction drops keys whose TAT has passed."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro.resilience.ratelimiter.memory._EVICTION_THRESHOLD", 1
    )
    backend = MemoryRateLimiterAdapter()
    limiter = RateLimiter.from_config(
        "evict",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW),
        backend=backend,
    )
    # Seed two fully-expired GCRA entries (TAT in the distant past).
    backend._gcra_state["evict:stale_a"] = 0
    backend._gcra_state["evict:stale_b"] = 0

    # Act: next acquire pushes past the threshold and evicts.
    await limiter.acquire(key="active")

    # Assert: stale entries are gone.
    assert "evict:stale_a" not in backend._gcra_state
    assert "evict:stale_b" not in backend._gcra_state


async def test_token_bucket_strategy_evicts_full_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test _MemoryTokenBucket eviction drops keys at full capacity."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro.resilience.ratelimiter.memory._EVICTION_THRESHOLD", 2
    )
    backend = MemoryRateLimiterAdapter()
    limiter = RateLimiter.from_config(
        "evict",
        TokenBucketConfig(capacity=CAPACITY, refill_rate=1),
        backend=backend,
    )
    # Seed two entries that are fully refilled (so eviction can drop them).
    past = monotonic() - 10000.0
    backend._token_bucket_state["evict:idle_a"] = (CAPACITY, past, past)
    backend._token_bucket_state["evict:idle_b"] = (CAPACITY, past, past)

    # Act
    await limiter.acquire(key="active")

    # Assert
    assert "evict:idle_a" not in backend._token_bucket_state
    assert "evict:idle_b" not in backend._token_bucket_state


async def test_token_bucket_eviction_keeps_a_slow_limiter_drained(
    monkeypatch: pytest.MonkeyPatch, clock: VirtualClock
) -> None:
    """Eviction judges each bucket by its own limiter, not the one evicting."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro.resilience.ratelimiter.memory._EVICTION_THRESHOLD", 2
    )
    backend = MemoryRateLimiterAdapter()
    slow = RateLimiter.from_config(
        "slow",
        TokenBucketConfig(capacity=100, refill_rate=0.01),
        backend=backend,
    )
    fast = RateLimiter.from_config(
        "fast", TokenBucketConfig(capacity=1, refill_rate=1), backend=backend
    )
    assert (await slow.acquire(key="k", cost=100)).allowed

    # Act
    await clock.advance(1)
    for index in range(3):
        await fast.acquire(key=f"k{index}")

    # Assert
    assert (await slow.acquire(key="k")).allowed is False


@pytest.mark.usefixtures("_backend")
async def test_fail_open_still_rejects_when_limit_exceeded() -> None:
    """Test fail_open does not bypass legitimate rate limit rejections."""
    # Arrange
    limiter = RateLimiter.from_config(
        "fo_reject",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW, fail_open=True),
    )
    for _ in range(LIMIT):
        await limiter.acquire(key="user:1")

    # Act
    result = await limiter.acquire(key="user:1")

    # Assert
    assert result.allowed is False


@pytest.mark.usefixtures("_backend")
async def test_fail_open_acquire_or_raise_still_raises_on_exceeded() -> None:
    """Test fail_open acquire_or_raise still raises on legitimate exceeded."""
    # Arrange
    limiter = RateLimiter.from_config(
        "fo_raise",
        SlidingWindowConfig(limit=LIMIT, window=WINDOW, fail_open=True),
    )
    for _ in range(LIMIT):
        await limiter.acquire(key="user:1")

    # Act & Assert
    with pytest.raises(RateLimitExceededError):
        await limiter.acquire_or_raise(key="user:1")


# --- reconfigure ---


@pytest.mark.usefixtures("_backend")
async def test_reconfigure_swaps_config() -> None:
    """Reconfigure publishes the new config."""
    # Arrange
    rl = RateLimiter.from_config(
        "rc", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )
    new_config = SlidingWindowConfig(limit=LIMIT * 2, window=WINDOW)

    # Act
    await rl.reconfigure(new_config)

    # Assert
    assert rl.config == new_config


@pytest.mark.usefixtures("_backend")
async def test_reconfigure_rebuilds_fallback_and_strategy() -> None:
    """Reconfigure rebinds the strategy and rebuilds the fail-open fallback."""
    # Arrange
    config = TokenBucketConfig(
        capacity=CAPACITY, refill_rate=REFILL_RATE, fail_open=True
    )
    strategy_old: Any = AsyncMock(spec=RateLimiterStrategy)
    strategy_old.acquire = AsyncMock(side_effect=RuntimeError("old"))
    strategy_new: Any = AsyncMock(spec=RateLimiterStrategy)
    strategy_new.acquire = AsyncMock(side_effect=RuntimeError("new"))
    backend: Any = MagicMock()
    backend.bind = MagicMock(side_effect=[strategy_old, strategy_new])
    rl = RateLimiter.from_config("rc", config, backend=backend)
    await rl.acquire(key="k")  # trigger first bind

    # Act
    new_config = TokenBucketConfig(
        capacity=CAPACITY * 3, refill_rate=REFILL_RATE, fail_open=True
    )
    await rl.reconfigure(new_config)

    # Assert: the swap is lazy, the next call rebinds with the new config.
    assert backend.bind.call_count == 1
    result = await rl.acquire(key="k")
    assert backend.bind.call_count == 2  # noqa: PLR2004
    backend.bind.assert_called_with(new_config)

    # Fallback reflects the new capacity (fail-open path returns it).
    assert result.allowed is True
    assert result.limit == CAPACITY * 3


async def test_reconfigure_same_config_is_noop() -> None:
    """Equal configs short-circuit before any bind."""
    # Arrange
    config = SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    backend: Any = MagicMock()
    backend.bind = MagicMock(return_value=AsyncMock(spec=RateLimiterStrategy))
    rl = RateLimiter.from_config("rc", config, backend=backend)

    # Act
    await rl.reconfigure(SlidingWindowConfig(limit=LIMIT, window=WINDOW))

    # Assert: bind never ran (no acquire was called either)
    backend.bind.assert_not_called()


async def test_reconfigure_rejects_different_config_type() -> None:
    """Swapping algorithm types raises TypeError."""
    # Arrange
    rl = RateLimiter.from_config(
        "rc", SlidingWindowConfig(limit=LIMIT, window=WINDOW)
    )

    # Act & Assert
    with pytest.raises(TypeError, match="SlidingWindowConfig"):
        await rl.reconfigure(
            TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE)
        )


async def test_reconfigure_bind_failure_surfaces_on_next_call() -> None:
    """A failing rebind raises on the next call, not during reconfigure."""
    # Arrange
    config = TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE)
    strategy_old: Any = AsyncMock(spec=RateLimiterStrategy)
    backend: Any = MagicMock()
    backend.bind = MagicMock(side_effect=[strategy_old, RuntimeError("nope")])
    rl = RateLimiter.from_config("rc", config, backend=backend)
    await rl.acquire(key="k")  # bind once

    new_config = TokenBucketConfig(
        capacity=CAPACITY * 2, refill_rate=REFILL_RATE
    )

    # Act: the swap itself is config-only and always succeeds.
    await rl.reconfigure(new_config)

    # Assert: the new config is published, the bind error hits the caller.
    assert rl.config == new_config
    with pytest.raises(RuntimeError, match="nope"):
        await rl.acquire(key="k")


@pytest.mark.usefixtures("_backend")
async def test_reconfigure_concurrent_with_acquire() -> None:
    """Concurrent acquire/reconfigure produce no exceptions."""
    rl = RateLimiter.from_config(
        "rc",
        TokenBucketConfig(capacity=100, refill_rate=100),
    )

    async def hammer() -> None:
        for _ in range(50):
            await rl.acquire(key="u")

    async def churn() -> None:
        for capacity in (50, 75, 100, 60, 80):
            await rl.reconfigure(
                TokenBucketConfig(capacity=capacity, refill_rate=100)
            )
            await checkpoint()

    async with asyncio.TaskGroup() as tg:
        tg.create_task(hammer())
        tg.create_task(hammer())
        tg.create_task(churn())

    assert rl.config == TokenBucketConfig(capacity=80, refill_rate=100)


async def test_reconfigure_inner_double_check_skips_rebuild() -> None:
    """Two concurrent reconfigure calls with the same target bind once."""
    config = TokenBucketConfig(capacity=CAPACITY, refill_rate=REFILL_RATE)
    backend: Any = MagicMock()
    backend.bind = MagicMock(return_value=AsyncMock(spec=RateLimiterStrategy))
    rl = RateLimiter.from_config("rc", config, backend=backend)

    new_config = TokenBucketConfig(
        capacity=CAPACITY * 2, refill_rate=REFILL_RATE
    )

    async with asyncio.TaskGroup() as tg:
        tg.create_task(rl.reconfigure(new_config))
        tg.create_task(rl.reconfigure(new_config))

    # The swap is lazy: no bind yet, one bind on the next call.
    assert backend.bind.call_count == 0
    await rl.acquire(key="k")
    assert backend.bind.call_count == 1
    assert rl.config == new_config


async def test_reconfigure_fail_open_response_is_self_consistent() -> None:
    """Fail-open response uses fail_open and fallback from one config snapshot.

    Regression for the pre-fix multi-attribute read window where a
    reader could combine the new fail_open policy with a stale
    fallback limit (or vice versa) during a racing reconfigure.
    """
    old_config = TokenBucketConfig(
        capacity=CAPACITY, refill_rate=REFILL_RATE, fail_open=False
    )
    new_config = TokenBucketConfig(
        capacity=CAPACITY * 4, refill_rate=REFILL_RATE, fail_open=True
    )

    boom: Any = AsyncMock(spec=RateLimiterStrategy)
    boom.acquire = AsyncMock(side_effect=RuntimeError("backend down"))
    backend: Any = MagicMock()
    backend.bind = MagicMock(return_value=boom)
    rl = RateLimiter.from_config("rc", old_config, backend=backend)

    await rl.reconfigure(new_config)
    result = await rl.acquire(key="k")

    # New fail_open=True applies AND the fallback uses the new limit.
    # Pre-fix could have returned the old fallback (limit=CAPACITY) under
    # the new fail_open policy, mixing two configs in one response.
    assert result.allowed is True
    assert result.limit == CAPACITY * 4


async def test_a_limiter_used_before_an_override_serves_the_override_backend() -> (
    None
):
    """A limiter follows the backend an override block puts in place."""
    limiter = RateLimiter.token_bucket(
        "follows-the-override", capacity=1, refill_rate=0.001
    )
    micro = Grelmicro(uses=[RateLimiterComponent(MemoryRateLimiterAdapter())])
    async with micro:
        assert (await limiter.acquire()).allowed
        async with micro.override(
            RateLimiterComponent(MemoryRateLimiterAdapter())
        ):
            result = await limiter.acquire()

    assert result.allowed


async def test_sliding_window_admits_a_burst_then_one_per_slot(
    clock: VirtualClock,
) -> None:
    """A full window admits the burst of `limit`, then one request per slot."""
    # Arrange
    limiter = RateLimiter.from_config(
        "documented",
        SlidingWindowConfig(limit=5, window=60),
        backend=MemoryRateLimiterAdapter(),
    )
    admitted = 0

    # Act
    for _ in range(60):
        while (await limiter.acquire(key="k")).allowed:
            admitted += 1
        await clock.advance(1)

    # Assert
    assert admitted == 2 * 5 - 1


async def test_a_limiter_bound_in_an_app_keeps_working_after_it() -> None:
    """Outside any app, a limiter uses the backend it was last bound to."""
    limiter = RateLimiter.token_bucket(
        "after-the-app", capacity=5, refill_rate=1
    )
    async with Grelmicro(
        uses=[RateLimiterComponent(MemoryRateLimiterAdapter())]
    ):
        await limiter.acquire(key="k")

    result = await limiter.acquire(key="k")

    assert result.allowed


async def test_a_limiter_never_bound_still_needs_an_app() -> None:
    """Outside any app, a limiter never bound raises `OutOfContextError`."""
    limiter = RateLimiter.token_bucket("never-bound", capacity=5, refill_rate=1)

    with pytest.raises(OutOfContextError):
        await limiter.acquire(key="k")


async def test_a_limiter_bound_before_refuses_an_app_without_a_backend() -> (
    None
):
    """An open app that registers no limiter raises, never reusing another's."""
    limiter = RateLimiter.token_bucket("other-app", capacity=5, refill_rate=1)
    async with Grelmicro(
        uses=[RateLimiterComponent(MemoryRateLimiterAdapter())]
    ):
        await limiter.acquire(key="k")

    async with Grelmicro():
        with pytest.raises(OutOfContextError):
            await limiter.acquire(key="k")
