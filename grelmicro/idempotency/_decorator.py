"""Idempotent Decorator."""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Annotated, Any, ParamSpec, TypeVar, cast

from typing_extensions import Doc

from grelmicro._key_checks import KeyRenderer, KeyTemplate, check_key_choice
from grelmicro._wrapping import method_descriptor, named, refuse_registered

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from grelmicro.idempotency._idempotency import Idempotency

# Decorator factories cannot use PEP 695 cleanly: the inner `decorator`
# would inherit `idempotent`'s type parameters instead of being
# fresh-generic per decoration site. Module-level `ParamSpec`/`TypeVar`
# is the working pattern, hence the `UP047` suppression below.
P = ParamSpec("P")
R = TypeVar("R")


def _calling(
    key: Callable[..., str],
) -> Callable[[Callable[..., Any]], KeyRenderer]:
    """Return a resolver whose key calls `key` with the call's arguments."""

    def render(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
        return key(*args, **kwargs)

    return lambda _func: render


def idempotent(
    idempotency: Annotated[
        Idempotency[Any],
        Doc(
            """
            The `Idempotency` instance that stores and replays responses.

            Deliberately `Idempotency[Any]`: binding it to `R` would make
            the common `Idempotency("charge")` form, which is what the docs
            show, solve `R` as `Any` and erase the decorated return type.
            The wrapper casts the stored value back to `R` instead, so the
            function's own annotation is what survives.
            """
        ),
    ],
    *,
    key: Annotated[
        Callable[..., str] | None,
        Doc(
            """
            Derive the idempotency key from the call arguments. Receives
            the same positional and keyword arguments as the decorated
            function and returns the key string. Use it for the fully
            dynamic case. For a key rendered from the arguments, pass
            `key_template=` instead. A string raises `TypeError`, and so
            does passing both `key` and `key_template`, or neither.
            Left untyped on purpose: binding it to the decorated signature
            would reject the `lambda **kw: kw["idempotency_key"]` form,
            because the lambda would fix the signature the function has
            to match.
            """,
        ),
    ] = None,
    key_template: Annotated[
        str | None,
        Doc(
            """
            Idempotency key template rendered from the call's arguments,
            so ``key_template="charge:{idempotency_key}"`` keys the call
            under ``charge:k1`` for a call with ``idempotency_key="k1"``.
            A literal template with no placeholders keys every call under
            the same string. Passing both `key` and `key_template` raises
            `TypeError`.
            """,
        ),
    ] = None,
    fingerprint: Annotated[
        Callable[..., str] | None,
        Doc(
            """
            Optional payload fingerprint derived from the call arguments.
            Receives the same arguments as the decorated function. A
            replay with a different fingerprint raises
            `IdempotencyConflictError`. When None, the instance default
            applies.
            """,
        ),
    ] = None,
) -> Callable[
    [Callable[P, Coroutine[Any, Any, R]]],
    Callable[P, Coroutine[Any, Any, R]],
]:
    """Make an async function idempotent on a per-call key.

    On a first call for a key, the function runs and its return value is
    stored. A later call with the same key within the configured `ttl`
    replays the stored value without running the function again. A
    failing call stores nothing, so a later retry executes fresh.

    The decorated function must be a coroutine function. In a class body,
    put `@classmethod`, `@staticmethod` or `@property` above it.

    Returns:
        A decorator that makes the function idempotent.

    Raises:
        TypeError: If `key` is a string or not a function, if both or
            neither of `key` and `key_template` are given, or when the
            decorator gets a `classmethod`, `staticmethod` or `property`
            object instead of a function.
        ValueError: If `key_template` cannot be read, reads a positional
            field, or names a parameter the decorated function does not
            take.
        IdempotencyStateError: If `idempotency` has a `backend=`. Use
            `run_within` inside your transaction instead.
    """
    check_key_choice(key, key_template)
    resolve: Callable[[Callable[..., Any]], KeyRenderer]
    if key is not None:
        resolve = _calling(key)
    elif key_template is not None:
        resolve = KeyTemplate(key_template, "@idempotent key template").renderer
    else:
        msg = (
            "@idempotent needs key= or key_template= to name the "
            "idempotency key, for example "
            "key_template='charge:{idempotency_key}'."
        )
        raise TypeError(msg)
    idempotency._refuse_backend("@idempotent")  # noqa: SLF001

    def decorator(
        func: Callable[P, Coroutine[Any, Any, R]],
    ) -> Callable[P, Coroutine[Any, Any, R]]:
        refuse_registered(func, "@idempotent")
        descriptor = method_descriptor(func)
        if descriptor is not None:
            kind, inner = descriptor
            msg = (
                f"@idempotent does not wrap the {kind} object of "
                f"{named(inner)}, which it could not call. Put `@{kind}` "
                "above `@idempotent`."
            )
            raise TypeError(msg)
        key_of = resolve(func)

        @functools.wraps(func)
        async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            call_key = key_of(args, kwargs)
            call_fingerprint = (
                fingerprint(*args, **kwargs)
                if fingerprint is not None
                else None
            )
            return cast(
                "R",
                await idempotency.run(
                    call_key,
                    lambda: func(*args, **kwargs),
                    fingerprint=call_fingerprint,
                ),
            )

        return wrapper

    return decorator
