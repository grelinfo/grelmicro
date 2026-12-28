"""Shield profile configuration base class.

Defines the public fields shared by every profile config and exposes
the profile-specific algorithm parameters as class variables. The
algorithm parameters are frozen by profile choice and never appear
as Pydantic fields.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Any, ClassVar, Self

from pydantic import BaseModel, PositiveFloat, field_validator, model_validator
from typing_extensions import Doc

from grelmicro._key_checks import KeyTemplate, check_key_choice
from grelmicro._redact import PUBLIC
from grelmicro.resilience._when import OutcomeFilter

KEY_TEMPLATE = "Shield key template"
"""What a key template refusal calls the template."""

__all__ = ["_BaseShieldConfig"]


class _BaseShieldConfig(BaseModel, frozen=True, extra="forbid"):
    """Base Shield configuration shared by every profile.

    Subclasses freeze the profile-specific algorithm parameters as
    `ClassVar` attributes and declare the `kind` literal for the
    discriminated union.
    """

    _RETIRED_FIELDS: ClassVar[Mapping[str, str]] = {
        "profile": (
            "is no longer read, choose the preset in code with "
            "Shield.api, Shield.internal or Shield.slow"
        ),
        "timeout_errors": (
            "is no longer read, set {prefix}WHEN to the errors that count "
            "as transient, each by its full path"
        ),
    }
    """Fields no longer read, each with its fix."""

    # --- Profile-frozen algorithm parameters (ClassVars) -----------------
    #
    # Subclasses set these. They are NOT Pydantic fields, so they never
    # appear in `model_dump()` and cannot be overridden per instance.

    max_consecutive_failures: ClassVar[int]
    initial_max_rate: ClassVar[float]
    adaptive_burst_capacity: ClassVar[float]
    min_rate_floor: ClassVar[float]
    initial_timeout: ClassVar[float]
    timeout_clamp_min: ClassVar[float]
    timeout_clamp_max: ClassVar[float]
    backoff_scale: ClassVar[float]
    backoff_cap: ClassVar[float]
    max_rate_cap_default: ClassVar[float | None] = None
    profile_name: ClassVar[str]

    # --- Public fields ---------------------------------------------------

    when: Annotated[
        OutcomeFilter,
        Doc(
            "Outcome filter naming the errors that count as transient. "
            "Pass a [`Match`][grelmicro.resilience.Match] or a shorthand: "
            "an exception class, a tuple of classes, or a predicate on "
            "the exception. A matching error is retried, shrinks the "
            "adaptive bucket, and consumes one retry-budget token. "
            "Anything else goes straight to recovery. `TimeoutError` "
            "always counts, whatever this filter says, because Shield's "
            "own per-attempt timeout raises it. Required."
        ),
    ]

    max_rate: Annotated[
        PositiveFloat | None,
        Doc(
            "Optional hard ceiling on the adaptive bucket's rate in "
            "tokens per second, per worker process. Four workers each "
            "hold this ceiling, so the dependency sees four times it. "
            "It cannot be lower than the profile's lowest rate: 1.0 for "
            "`internal`, 0.25 for `api` and 0.05 for `slow`. "
            "`None` disables the cap."
        ),
    ] = None

    cache: Annotated[
        Any,
        Doc(
            "Optional cache instance used as a fallback on give-up. "
            "Must expose `async def get(key) -> value | None` and "
            "`async def set(key, value)`. Values returned by the "
            "wrapped function are written fire-and-forget on success."
        ),
    ] = None

    cache_key: Annotated[
        Callable[..., str] | None,
        Doc(
            "Optional callable that returns the cache key for a call. "
            "Receives the same `(*args, **kwargs)` as the wrapped "
            "function. Defaults to "
            '`f"{name}:{module}.{qualname}:{stable_hash(args, kwargs)}"`, '
            "where `module` and `qualname` name the function. Use it for "
            "the fully dynamic case. For a key rendered from the "
            "arguments, pass `key_template` instead. Passing both raises "
            "`TypeError`."
        ),
    ] = None

    key_template: Annotated[
        str | None,
        PUBLIC,
        Doc(
            "Optional cache key template rendered from the call's "
            'arguments, so `key_template="user:{user_id}"` keys the copy '
            "under `user:42` for a call with `user_id=42`. A literal "
            "template with no placeholders keys every call under the "
            "same string. Set in code only, never from the environment "
            "or a live reload, because a new template moves every stored "
            "copy. Passing both `cache_key` and `key_template` raises "
            "`TypeError`."
        ),
    ] = None

    fallback: Annotated[
        Callable[[BaseException], Any]
        | Callable[[BaseException], Awaitable[Any]]
        | None,
        Doc(
            "Optional callable invoked on give-up when the cache path "
            "does not return a value. Receives the underlying "
            "exception. May be sync or async."
        ),
    ] = None

    @field_validator("key_template")
    @classmethod
    def _check_key_template(cls, value: Any) -> Any:  # noqa: ANN401
        """Refuse a key template that no call can render."""
        if value is not None:
            KeyTemplate(value, KEY_TEMPLATE)
        return value

    @model_validator(mode="after")
    def _check_key_choice(self) -> Self:
        """Refuse both `cache_key` and `key_template`."""
        check_key_choice(self.cache_key, self.key_template, "cache_key")
        return self

    @model_validator(mode="after")
    def _check_max_rate(self) -> Self:
        """Refuse a `max_rate` below the profile's lowest rate."""
        if self.max_rate is not None and self.max_rate < self.min_rate_floor:
            msg = (
                f"max_rate {self.max_rate} is below the lowest rate of the "
                f"{self.profile_name} profile, {self.min_rate_floor}"
            )
            raise ValueError(msg)
        return self
