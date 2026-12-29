"""Failure-rate circuit breaker algorithm configuration."""

from datetime import timedelta
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, PositiveInt, model_validator
from typing_extensions import Doc

from grelmicro._config import any_case
from grelmicro._duration import SECOND, Duration
from grelmicro.resilience._match import Match
from grelmicro.resilience._when import OutcomeFilter
from grelmicro.types import LogLevel

MAX_WINDOW_SECONDS = 86_400
"""Longest window, one day, the idle lifetime of a stored circuit."""


class FailureRateConfig(BaseModel, frozen=True, extra="forbid"):
    """Failure-rate circuit breaker algorithm.

    Opens when the share of failed calls over the last `window` reaches
    `failure_rate`, once the window holds at least `minimum_calls` calls.
    Successes between failures do not reset anything, so a dependency
    that fails 80% of its calls opens the circuit even when no two
    failures come in a row.

    After `reset_timeout`, the circuit lets `half_open_capacity` probes
    through. `success_threshold` successful probes in a row close it, and
    one failed probe opens it again. A circuit that closes starts with an
    empty window.

    Use it for steady traffic where errors mix with successes. For
    failures that come in bursts, or for traffic too low to fill a
    window, use
    [`ConsecutiveCountConfig`][grelmicro.resilience.ConsecutiveCountConfig].

    Example:
    ```python
    from grelmicro.resilience import CircuitBreaker, FailureRateConfig

    cb = CircuitBreaker.from_config(
        "payments",
        FailureRateConfig(failure_rate=0.5, window=60, minimum_calls=20),
    )
    ```

    Read more in the [Circuit Breaker](../resilience/circuit-breaker.md) docs.
    """

    kind: Annotated[
        Literal["failure_rate"],
        Doc("Discriminator for the algorithm Pydantic union."),
    ] = "failure_rate"

    when: Annotated[
        OutcomeFilter,
        Doc(
            """
            Outcome filter naming the errors that count as failures.

            Takes the same values as `ConsecutiveCountConfig.when`. A
            raised exception it does not match counts as a successful
            call in the window. Default: every `Exception` counts as a
            failure.
            """
        ),
    ] = Match.exception(Exception)

    failure_rate: Annotated[
        float,
        Field(gt=0, le=1, allow_inf_nan=False),
        Doc(
            """
            Share of failed calls in the window that opens the circuit,
            above `0` and at most `1`.

            `0.5` opens it when half the calls in the window failed.
            The circuit opens when the share reaches this value.
            """
        ),
    ] = 0.5

    window: Annotated[
        Duration,
        Doc(
            """
            How far back the failure rate looks, in whole seconds or as
            a `timedelta`, from one second up to one day.

            The window is counted in buckets of one second, or in 60
            equal buckets for a window longer than a minute, so the
            oldest calls leave it one bucket at a time. From text, such
            as an environment variable, it reads whole seconds (`"60"`)
            or an ISO 8601 duration (`"PT1M"`).
            """
        ),
    ] = timedelta(seconds=60)

    minimum_calls: Annotated[
        PositiveInt,
        Doc(
            """
            Calls the window must hold before the failure rate can open
            the circuit.

            Keeps a few failures at low traffic from opening it, such as
            one failed call out of one.
            """
        ),
    ] = 20

    success_threshold: Annotated[
        PositiveInt,
        Doc(
            "Consecutive successes in `HALF_OPEN` state before the breaker closes."
        ),
    ] = 2

    reset_timeout: Annotated[
        Duration,
        Doc(
            """
            How long the breaker stays `OPEN` before transitioning to
            `HALF_OPEN`, in whole seconds or as a `timedelta`.

            A float is refused. From text, such as an environment
            variable, it reads whole seconds (`"30"`) or an ISO 8601
            duration (`"PT0.5S"`).
            """
        ),
    ] = timedelta(seconds=30)

    half_open_capacity: Annotated[
        PositiveInt,
        Doc("Maximum concurrent calls allowed in the `HALF_OPEN` state."),
    ] = 1

    log_level: Annotated[
        LogLevel,
        any_case(LogLevel),
        Doc("Logging level for state-change messages."),
    ] = "WARNING"

    @model_validator(mode="after")
    def _check_window(self) -> Self:
        """Refuse a window under a second or over a day."""
        if not SECOND <= self.window <= MAX_WINDOW_SECONDS * SECOND:
            msg = (
                "window must be between 1 second and 1 day, "
                f"got {self.window.total_seconds():g} seconds"
            )
            raise ValueError(msg)
        return self
