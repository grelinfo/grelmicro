"""Exponential backoff strategy tests."""

import random

import pytest
from pydantic import ValidationError

from grelmicro.resilience.backoffs.exponential import (
    ExponentialBackoff,
    _ExponentialStrategy,
)

_DEFAULT_BASE = 0.1
_DEFAULT_MAX = 30.0
_NO_JITTER_DELAYS = [0.1, 0.2, 0.4, 0.8, 1.6]
_CAPPED_BASE = 1.0
_CAPPED_MAX = 4.0


def test_default_config() -> None:
    """Default config: kind=exponential, base=0.1, max=30, jitter=full."""
    config = ExponentialBackoff()
    assert config.kind == "exponential"
    assert config.base_delay == _DEFAULT_BASE
    assert config.max_delay == _DEFAULT_MAX
    assert config.jitter == "full"


def test_no_jitter_doubles_per_attempt() -> None:
    """Without jitter, delay doubles each attempt."""
    config = ExponentialBackoff(
        base_delay=_DEFAULT_BASE, max_delay=10.0, jitter="none"
    )
    strategy = _ExponentialStrategy(config)
    delays = [strategy.delay(n) for n in range(1, 6)]
    assert delays == _NO_JITTER_DELAYS


def test_no_jitter_capped_at_max_delay() -> None:
    """Delay caps at `max_delay`."""
    config = ExponentialBackoff(
        base_delay=_CAPPED_BASE, max_delay=_CAPPED_MAX, jitter="none"
    )
    strategy = _ExponentialStrategy(config)
    assert strategy.delay(1) == _CAPPED_BASE
    assert strategy.delay(2) == _CAPPED_BASE * 2
    assert strategy.delay(3) == _CAPPED_MAX
    assert strategy.delay(10) == _CAPPED_MAX


@pytest.mark.parametrize("attempt", [1024, 1025, 2000])
def test_no_jitter_past_the_float_range_stays_at_max_delay(
    attempt: int,
) -> None:
    """An attempt whose raw delay is too large for a float waits `max_delay`."""
    config = ExponentialBackoff(jitter="none")
    assert _ExponentialStrategy(config).delay(attempt) == config.max_delay


def test_full_jitter_returns_value_within_bounds() -> None:
    """Full jitter samples from `[0, raw_delay]`."""
    config = ExponentialBackoff(
        base_delay=_DEFAULT_BASE, max_delay=10.0, jitter="full"
    )
    strategy = _ExponentialStrategy(config)
    random.seed(42)
    for n in range(1, 6):
        d = strategy.delay(n)
        upper = min(_DEFAULT_BASE * (2 ** (n - 1)), 10.0)
        assert 0.0 <= d <= upper


def test_equal_jitter_within_bounds() -> None:
    """Equal jitter samples in `[raw/2, raw]`."""
    config = ExponentialBackoff(
        base_delay=_DEFAULT_BASE, max_delay=10.0, jitter="equal"
    )
    strategy = _ExponentialStrategy(config)
    for n in range(1, 6):
        raw = min(_DEFAULT_BASE * (2 ** (n - 1)), 10.0)
        d = strategy.delay(n)
        assert raw / 2 <= d <= raw


_DECORR_MAX = 5.0


def test_decorrelated_jitter_within_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decorrelated jitter stays within `[base_delay, max_delay]`."""
    config = ExponentialBackoff(
        base_delay=_DEFAULT_BASE, max_delay=_DECORR_MAX, jitter="decorrelated"
    )
    strategy = _ExponentialStrategy(config)
    monkeypatch.setattr("random.uniform", lambda lo, hi: (lo + hi) / 2)
    delays = [strategy.delay(n) for n in range(1, 6)]
    for d in delays:
        assert _DEFAULT_BASE <= d <= _DECORR_MAX


_DECORR_LARGE_MAX = 1000.0
_DECORR_FACTOR = 3


def test_decorrelated_jitter_upper_bound_is_previous_times_three(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decorrelated jitter samples up to `previous * 3`, chained per attempt."""
    config = ExponentialBackoff(
        base_delay=_DEFAULT_BASE,
        max_delay=_DECORR_LARGE_MAX,
        jitter="decorrelated",
    )
    strategy = _ExponentialStrategy(config)
    bounds: list[tuple[float, float]] = []

    def record(lo: float, hi: float) -> float:
        bounds.append((lo, hi))
        return hi  # becomes the next attempt's `previous`

    monkeypatch.setattr("random.uniform", record)

    for n in range(1, 4):
        strategy.delay(n)

    # `previous` starts at base_delay and chains to each returned value.
    previous = _DEFAULT_BASE
    for lo, hi in bounds:
        assert lo == _DEFAULT_BASE
        assert hi == previous * _DECORR_FACTOR
        previous = hi


def test_frozen_config() -> None:
    """`ExponentialBackoff` is frozen."""
    config = ExponentialBackoff()
    with pytest.raises(ValidationError):
        config.base_delay = 0.5  # ty: ignore[invalid-assignment]
