"""Test Resilience Errors."""

from datetime import UTC, datetime

import pytest

import grelmicro.resilience as resilience_mod
import grelmicro.resilience.circuitbreaker as cb_mod
import grelmicro.resilience.ratelimiter as rl_mod
from grelmicro import AdmissionError, GrelmicroError
from grelmicro.errors import WouldBlockError
from grelmicro.resilience.errors import (
    BulkheadFullError,
    CircuitBreakerError,
    DeadlineExceededError,
    RateLimitExceededError,
)

RETRY_AFTER = 12.5
DEADLINE = 2.0


@pytest.mark.parametrize(
    "error_type",
    [
        RateLimitExceededError,
        BulkheadFullError,
        CircuitBreakerError,
        WouldBlockError,
    ],
)
def test_rejection_errors_share_admission_base(
    error_type: type[Exception],
) -> None:
    """Every gatekeeping rejection is catchable as `AdmissionError`."""
    assert issubclass(error_type, AdmissionError)
    assert issubclass(error_type, GrelmicroError)


def test_circuit_breaker_error() -> None:
    """Test CircuitBreakerError."""
    # Arrange
    time = datetime.now(tz=UTC)
    exc = Exception("This is a test error")

    # Act
    error = CircuitBreakerError(
        name="test",
        last_error_time=time,
        last_error=exc,
    )

    # Assert
    assert str(error) == "Circuit breaker 'test' call not permitted"
    assert error.last_error == exc
    assert error.last_error_time == time
    assert error.retry_after == 0.0


def test_circuit_breaker_error_carries_retry_after() -> None:
    """An open breaker reports how long until it next admits a probe."""
    # Act
    error = CircuitBreakerError(name="test", retry_after=RETRY_AFTER)

    # Assert
    assert error.retry_after == RETRY_AFTER


def test_deadline_exceeded_error_is_a_builtin_timeout() -> None:
    """`except TimeoutError` still catches an elapsed grelmicro deadline."""
    # Act
    error = DeadlineExceededError(name="db", timeout=DEADLINE)

    # Assert
    assert isinstance(error, TimeoutError)
    assert issubclass(DeadlineExceededError, GrelmicroError)
    assert error.name == "db"
    assert error.timeout == DEADLINE
    assert str(error) == "Timeout 'db' exceeded its 2.0s deadline"


def test_resilience_module_exports() -> None:
    """Test resilience module __all__ contains expected symbols."""
    expected = {
        "ApiShieldConfig",
        "Bulkhead",
        "BulkheadConfig",
        "BulkheadFullError",
        "CircuitBreakerComponent",
        "CircuitBreaker",
        "CircuitBreakerBackend",
        "CircuitBreakerConfig",
        "CircuitBreakerError",
        "CircuitBreakerMetrics",
        "CircuitBreakerSnapshot",
        "CircuitBreakerState",
        "CircuitBreakerStrategy",
        "ConsecutiveCountConfig",
        "ConstantBackoff",
        "DeadlineExceededError",
        "ErrorDetails",
        "ExponentialBackoff",
        "Fallback",
        "FallbackConfig",
        "FailureRateConfig",
        "FallbackResult",
        "FibonacciBackoff",
        "InternalShieldConfig",
        "LinearBackoff",
        "Match",
        "Matcher",
        "MemoryCircuitBreakerAdapter",
        "MemoryRateLimiterAdapter",
        "MemoryTokenBucket",
        "Outcome",
        "Pattern",
        "PostgresCircuitBreakerAdapter",
        "PostgresRateLimiterAdapter",
        "RandomBackoff",
        "RateLimiterComponent",
        "RateLimitExceededError",
        "RateLimitResult",
        "RateLimiter",
        "RateLimiterBackend",
        "RateLimiterBinding",
        "RateLimiterConfig",
        "RateLimiterStrategy",
        "RedisCircuitBreakerAdapter",
        "RedisRateLimiterAdapter",
        "ResilienceError",
        "Retry",
        "RetryAttempt",
        "RetryBackoffConfig",
        "RetryConfig",
        "RetryStrategy",
        "SQLiteCircuitBreakerAdapter",
        "SQLiteRateLimiterAdapter",
        "Shield",
        "ShieldConfig",
        "SlidingWindowConfig",
        "SlowShieldConfig",
        "Stack",
        "Timeout",
        "TimeoutConfig",
        "TokenBucketConfig",
        "fallback",
        "falling_back",
        "retry",
        "retrying",
        "shield",
    }
    assert set(resilience_mod.__all__) == expected


def test_resilience_lazy_loader_unknown_attribute_raises() -> None:
    """The top-level lazy loader raises `AttributeError` for unknown names."""
    with pytest.raises(AttributeError, match=r"grelmicro\.resilience"):
        _ = resilience_mod.NotAThing  # ty: ignore[missing-attribute]


def test_circuitbreaker_lazy_loader_unknown_attribute_raises() -> None:
    """The circuit-breaker subpackage loader rejects unknown names."""
    with pytest.raises(AttributeError, match="circuitbreaker"):
        _ = cb_mod.NotAThing  # ty: ignore[missing-attribute]


def test_ratelimiter_lazy_loader_unknown_attribute_raises() -> None:
    """The rate-limiter subpackage loader rejects unknown names."""
    with pytest.raises(AttributeError, match="ratelimiter"):
        _ = rl_mod.NotAThing  # ty: ignore[missing-attribute]


def test_resilience_lazy_table_matches_all_and_is_loadable() -> None:
    """Every `_LAZY` key resolves to a real attribute and is listed in `__all__`.

    Guards against a stale lazy table: if a Pattern or algorithm config is
    renamed or removed without updating `_LAZY` or `__all__`, this test
    fails before the broken state ships.
    """
    lazy_keys = set(resilience_mod._LAZY)
    all_set = set(resilience_mod.__all__)
    # Every lazy entry must be advertised on `__all__`.
    assert lazy_keys <= all_set, lazy_keys - all_set
    # Every lazy entry must actually resolve at runtime.
    for name in lazy_keys:
        assert getattr(resilience_mod, name) is not None
