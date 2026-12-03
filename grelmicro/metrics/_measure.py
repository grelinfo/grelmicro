"""Measure decorator: wraps a function to emit duration, call, and in-flight metrics."""

from __future__ import annotations

import functools
import time
from typing import TYPE_CHECKING, Annotated, Any, ParamSpec, TypeVar, overload

from typing_extensions import Doc

from grelmicro._async import is_async_callable
from grelmicro._wrapping import refuse_registered
from grelmicro.metrics import _emit
from grelmicro.metrics._naming import (
    _NAME_LIMIT,
    callable_name,
    metric_name,
    unwrap_callable,
)

if TYPE_CHECKING:
    from collections.abc import Callable

P = ParamSpec("P")
R = TypeVar("R")

_SUCCESS: dict[str, Any] = {"grelmicro.outcome": "success"}
"""Attributes for a call that returned, bound once for the hot path."""


def _default_name(fn: Callable[..., Any]) -> str:
    """Derive a metric base name from a function's module and qualname.

    Lowercased and dotted, e.g. `myapp.service.charge`. Inner-function
    markers (`<locals>`) are dropped so nested helpers stay readable. A
    `functools.partial` is unwrapped, because it reports `functools` as
    its module and its `repr` carries a memory address, which would open
    a new metric on every restart.
    """
    target = unwrap_callable(fn)
    module = getattr(target, "__module__", "") or ""
    parts = [p for p in (module, callable_name(target)) if p]
    return ".".join(parts).lower()


_LONGEST_SUFFIX = ".duration"
"""Longest suffix added to the base name of a measured function."""


class _Instruments:
    """The three metric names bound once at decoration time."""

    __slots__ = ("active", "calls", "duration", "in_flight")

    def __init__(self, base: str, *, in_flight: bool) -> None:
        """Bind the per-function metric names.

        The base passes through `metric_name`, so a name the
        specification refuses never reaches the SDK and `@measure`
        never raises into the call it was added to watch. A name that
        is already valid is untouched unless it is too long to carry the
        `.duration` suffix, in which case it is cut to fit.
        """
        base = metric_name(base)[: _NAME_LIMIT - len(_LONGEST_SUFFIX)]
        self.duration = f"{base}.duration"
        self.calls = f"{base}.calls"
        self.active = f"{base}.active"
        self.in_flight = in_flight

    def enter(self) -> float:
        """Mark a call start, raise the in-flight gauge, return the clock."""
        if self.in_flight:
            _emit.add_up_down(self.active, 1, unit="{call}")
        return time.perf_counter()

    def success(self) -> dict[str, Any]:
        """Record a call that returned, and return its attributes."""
        _emit.incr(self.calls, _SUCCESS, unit="{call}")
        return _SUCCESS

    def error(self, exc: BaseException) -> dict[str, Any]:
        """Record a call that raised, and return its attributes."""
        attributes = {
            "grelmicro.outcome": "error",
            "error.type": type(exc).__name__,
        }
        _emit.incr(self.calls, attributes, unit="{call}")
        return attributes

    def exit(self, start: float, attributes: dict[str, Any]) -> None:
        """Record the duration and lower the in-flight gauge.

        The duration carries the same attributes as the call it timed, so
        one histogram answers both throughput and error latency.
        """
        _emit.record_duration(
            self.duration, time.perf_counter() - start, attributes
        )
        if self.in_flight:
            _emit.add_up_down(self.active, -1, unit="{call}")


@overload
def measure[**P, R](func: Callable[P, R]) -> Callable[P, R]: ...


@overload
def measure(
    *,
    name: str | None = None,
    record_in_flight: bool = False,
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def measure[**P, R](
    func: Annotated[
        Callable[P, R] | None,
        Doc(
            """
            The function to measure. Bound automatically when `@measure`
            is used bare. `None` when called with arguments (`@measure(...)`)
            so the inner decorator can wrap the target.
            """,
        ),
    ] = None,
    *,
    name: Annotated[
        str | None,
        Doc(
            """
            Override the metric base name. Defaults to the wrapped
            function's module and qualified name, lowercased and dotted.
            """,
        ),
    ] = None,
    record_in_flight: Annotated[
        bool,
        Doc(
            """
            Also emit a `<name>.active` up_down_counter that rises while
            the function runs and falls when it returns or raises.
            """,
        ),
    ] = False,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Measure a function's duration, call count, and optional in-flight gauge.

    Emits three metrics, all no-ops when no `Metrics` component is active:

    - `<name>.duration`: a histogram of wall-clock seconds.
    - `<name>.calls`: a counter with a `grelmicro.outcome` attribute
      (`success` or `error`). On failure an `error.type` attribute
      carries the exception class name.
    - `<name>.active`: an up_down_counter present only when
      `record_in_flight=True`. Rises on entry, falls on exit.

    The base name defaults to the function's module and qualified name,
    lowercased and dotted. Works on sync and async functions.

    Args:
        func: The function to measure (set automatically for bare decorator).
        name: Custom base name. Defaults to the function's dotted qualname.
        record_in_flight: Emit a `<name>.active` in-flight gauge.
    """

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        refuse_registered(fn, "@measure")
        base = name or _default_name(fn)
        m = _Instruments(base, in_flight=record_in_flight)

        if is_async_callable(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                start = m.enter()
                attributes = _SUCCESS
                try:
                    result = await fn(*args, **kwargs)
                except BaseException as exc:
                    attributes = m.error(exc)
                    raise
                else:
                    attributes = m.success()
                    return result
                finally:
                    m.exit(start, attributes)

            return async_wrapper  # type: ignore[return-value]  # ty: ignore[invalid-explicit-return]

        @functools.wraps(fn)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            start = m.enter()
            attributes = _SUCCESS
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:
                attributes = m.error(exc)
                raise
            else:
                attributes = m.success()
                return result
            finally:
                m.exit(start, attributes)

        return sync_wrapper

    if func is not None:
        return decorator(func)

    return decorator
