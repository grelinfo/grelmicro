"""What every grelmicro decorator checks before it wraps a function.

A registering decorator records the function it is handed and returns
the same one, so a decorator applied below it wraps a name nothing will
call. Refusing that order is the same check in every decorator, and a
check pasted once per decorator is one the next decorator forgets.

The order the guard names is the one the composition docs give.

A generator function runs its body while it is iterated, so a decorator
that wraps the call wraps building the generator and nothing else. The
resilience patterns refuse one with the same check and the same message.
"""

from __future__ import annotations

from functools import partial
from inspect import (
    CO_ASYNC_GENERATOR,
    CO_GENERATOR,
    isasyncgenfunction,
    isgeneratorfunction,
)
from types import FunctionType
from typing import TYPE_CHECKING

from grelmicro._async import is_async_callable
from grelmicro._markers import registration_of

if TYPE_CHECKING:
    from grelmicro._deprecation import GeneratorPattern

__all__ = [
    "is_generator",
    "method_descriptor",
    "named",
    "refuse_generator",
    "refuse_registered",
    "warn_generator",
]

_GENERATOR_FLAGS = CO_ASYNC_GENERATOR | CO_GENERATOR
"""Code flags of a function whose body runs while it is iterated."""


_METHOD_DESCRIPTORS = (classmethod, staticmethod, property)
"""The class-body wrappers a decorator can be handed in place of a function."""


def method_descriptor(value: object) -> tuple[str, object] | None:
    """Return the kind and the function of a method descriptor, or None.

    A `classmethod`, `staticmethod` or `property` object is a decorator
    applied below another one in a class body. The kind is its type name,
    such as `classmethod`, and the function is the one it wraps.
    """
    if not isinstance(value, _METHOD_DESCRIPTORS):
        return None
    function = value.fget if isinstance(value, property) else value.__func__
    return type(value).__name__, function


def named(function: object) -> str:
    """Return the name of a decorated function, for a message.

    A partial is named after the function it wraps, and an object without a
    `__qualname__` after its type, so no bound value reaches the message.
    """
    try:
        while isinstance(function, partial):
            function = function.func
        return (
            getattr(function, "__qualname__", None)
            or type(function).__qualname__
        )
    except KeyboardInterrupt, SystemExit:
        raise
    except BaseException:  # noqa: BLE001
        return "<unnameable>"


def is_generator(function: object, *, sync: bool = True) -> bool:
    """Return whether calling `function` builds a generator instead of running.

    A plain function answers from its own code flags, which is the check
    `Stack.run` pays on every call. A method, a partial and a callable
    object whose `__call__` is a generator answer too. With `sync=False`,
    only an async generator answers.
    """
    while isinstance(function, partial):
        function = function.func
    if type(function) is FunctionType:
        flags = _GENERATOR_FLAGS if sync else CO_ASYNC_GENERATOR
        return bool(function.__code__.co_flags & flags)
    if isasyncgenfunction(function) or (sync and isgeneratorfunction(function)):
        return True
    call = getattr(type(function), "__call__", None)  # noqa: B004
    return call is not None and (
        isasyncgenfunction(call) or (sync and isgeneratorfunction(call))
    )


def generator_message(function: object, by: str) -> str:
    """Return the message that refuses a generator `function`."""
    return (
        f"{by} does not wrap {named(function)}, because a generator runs "
        "its body while it is iterated and not when it is called, so "
        f"{by} would only wrap building the generator. Wrap the function "
        "that consumes it, or the call inside the body."
    )


def refuse_generator(function: object, by: str, *, sync: bool = True) -> None:
    """Refuse a generator function, whose body no wrapper around the call reaches.

    Args:
        function: The function about to be wrapped.
        by: What is wrapping it, as it reads in the message, for
            example `"Retry 'db'"` or `"@shield.api"`.
        sync: Whether a sync generator function is refused too.

    Raises:
        TypeError: If `function` is a generator or async generator
            function, or a callable object whose `__call__` is one.
            With `sync=False`, only an async generator is refused.
    """
    if is_generator(function, sync=sync):
        raise TypeError(generator_message(function, by))


def warn_generator(
    function: object,
    by: str,
    pattern: GeneratorPattern,
    *,
    sync_only: bool = False,
) -> None:
    """Warn that a generator `function` is refused from 0.47.0.

    For a decorator that still wraps a generator function until then. The
    warning is a `Grelmicro047Warning` at the first line outside grelmicro,
    which is the line that applied the decorator. A generator marked as a
    coroutine function is async, so it warns nothing.

    Args:
        function: The function about to be wrapped.
        by: What is wrapping it, as it reads in the message, for
            example `"Retry 'db'"` or `"@fallback"`.
        pattern: What the message says `by` misses in the body today.
        sync_only: Whether only a sync generator function warns, for a
            decorator that already refuses an async one.
    """
    if not is_generator(function) or is_async_callable(function):
        return
    if sync_only and is_generator(function, sync=False):
        return
    from grelmicro._deprecation import generator_function  # noqa: PLC0415

    generator_function(function, by, pattern).warn(outside=True)


def refuse_registered(function: object, by: str) -> None:
    """Refuse a function a registrar already holds.

    Args:
        function: The function about to be wrapped.
        by: What is wrapping it, as it reads in the message, for
            example `"Retry 'db'"` or `"@cached"`.

    Raises:
        TypeError: If a registrar already holds `function`, so the
            wrapper would apply to direct calls alone.
    """
    registration = registration_of(function)
    if registration is None:
        return
    noun = registration.kind.value
    if registration.holds(function):
        name = named(function)
        msg = (
            f"{name} is already registered as {noun}, so the "
            f"registration holds what it recorded and {by} would only "
            f"wrap direct calls. Put the decorator that registers it on "
            f"top, above {by}. To wrap direct calls alone, apply {by} to "
            f"a function that calls {name}."
        )
        raise TypeError(msg)
    holder = registration.holder
    registered = named(holder() if holder is not None else None)
    msg = (
        f"{by} was applied to a wrapper around {registered}, which is "
        f"already registered as {noun}. `functools.wraps` copies the "
        f"name, so the wrapper reads as {registered} and the "
        f"registration still holds what it recorded, which leaves {by} "
        f"wrapping direct calls alone. Put the decorator that registers "
        f"it on top, above {by}. To wrap direct calls alone, apply {by} "
        f"to a function that calls {registered} without copying its "
        f"name, so `functools.wraps` does not carry the registration "
        f"across."
    )
    raise TypeError(msg)
