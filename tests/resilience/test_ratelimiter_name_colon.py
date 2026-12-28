"""Tests for the warning on rate limiter names that share another limiter's buckets."""

import re
import warnings

import pytest

from grelmicro._deprecation import (
    RATE_LIMITER_NAME_COLON,
    rate_limiter_name_colon,
)
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.resilience import RateLimiter
from grelmicro.resilience.ratelimiter.memory import MemoryRateLimiterAdapter
from tests._future import assert_future_warning
from tests._warnings import without_resource_warnings


def _no_future_warning(build: object) -> None:
    """Assert calling `build` emits no `GrelmicroFutureWarning`."""
    assert callable(build)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        build()
    assert not [
        warning
        for warning in without_resource_warnings(caught)
        if issubclass(warning.category, GrelmicroFutureWarning)
    ]


async def test_a_name_with_a_colon_shares_the_buckets_of_its_head() -> None:
    """`api` with the key `login:victim` spends what `api:login` grants `victim`."""
    backend = MemoryRateLimiterAdapter()
    async with backend:
        api = RateLimiter.sliding_window(
            "api", limit=1, window=60, backend=backend
        )
        with pytest.warns(Grelmicro047Warning):
            login = RateLimiter.sliding_window(
                "api:login", limit=1, window=60, backend=backend
            )

        assert (await api.acquire(key="login:victim")).allowed
        assert not (await login.acquire(key="victim")).allowed
        assert (await login.acquire(key="someone")).allowed


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda name: RateLimiter.sliding_window(name, limit=1, window=60),
            id="sliding-window",
        ),
        pytest.param(
            lambda name: RateLimiter.token_bucket(
                name, capacity=1, refill_rate=1
            ),
            id="token-bucket",
        ),
    ],
)
def test_a_name_with_a_colon_warns_at_the_line_that_built_it(build) -> None:  # noqa: ANN001
    """The warning names the limiter, the head it shares and 0.47.0, at the caller."""
    expected = rate_limiter_name_colon("api:login").message

    with pytest.warns(Grelmicro047Warning, match=re.escape(expected)) as caught:
        build("api:login")

    assert [
        warning.filename for warning in without_resource_warnings(caught)
    ] == [__file__]


@pytest.mark.parametrize("name", ["api", "api-login", "api.login", "api/login"])
def test_a_name_without_a_colon_builds_without_a_warning(name: str) -> None:
    """Only `:` joins a name to its keys, so any other name warns nothing."""
    _no_future_warning(
        lambda: RateLimiter.sliding_window(name, limit=1, window=60)
    )


def test_the_warning_matches_its_entry() -> None:
    """A name with `:` warns with the entry's message, one without with nothing."""
    assert_future_warning(
        rate_limiter_name_colon("api:login"),
        default=lambda: RateLimiter.sliding_window(
            "api:login", limit=1, window=60
        ),
        explicit=lambda: RateLimiter.sliding_window(
            "api-login", limit=1, window=60
        ),
    )


def test_the_message_names_the_shared_buckets_and_a_rename() -> None:
    """The message shows the key that reaches this limiter's buckets."""
    assert rate_limiter_name_colon("api:login").message == (
        "The `RateLimiter` name 'api:login' holds `:`, and raises "
        "`SettingsValidationError` from 0.47.0. Until then its buckets are "
        "shared with a limiter named 'api': the key 'login:x' there meters "
        "what the key 'x' meters here. Rename it, such as 'api-login'."
    )
    assert RATE_LIMITER_NAME_COLON.switch_in == "0.47.0"
