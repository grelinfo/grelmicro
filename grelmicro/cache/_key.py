"""Cache Key Generation."""

import functools
import hashlib
from collections.abc import Callable
from typing import Annotated, Any

from pydantic import Secret, SecretBytes, SecretStr
from typing_extensions import Doc

from grelmicro.metrics._naming import callable_name

_SECRET_TYPES = (SecretStr, SecretBytes, Secret)
"""Pydantic secret types, whose `repr()` masks the value."""


class _SecretDigest:
    """Stand-in for a secret in a key, with a digest of its value as `repr`."""

    __slots__ = ("_text",)

    def __init__(self, secret: SecretStr | SecretBytes | Secret[Any]) -> None:
        value = secret.get_secret_value()
        if isinstance(value, str):
            value = value.encode()
        elif not isinstance(value, bytes):
            value = repr(value).encode()
        digest = hashlib.sha256(value).hexdigest()
        self._text = f"{type(secret).__name__}(sha256:{digest})"

    def __repr__(self) -> str:
        return self._text


def _key_view(value: Any) -> Any:  # noqa: ANN401
    """Return `value` with each pydantic secret in it replaced by its digest.

    Looks into tuples, lists and dict values. A value with no
    secret in it is returned as it is, so its `repr()` does not change.
    """
    if isinstance(value, _SECRET_TYPES):
        return _SecretDigest(value)
    kind = type(value)
    if kind is tuple or kind is list:
        items = [_key_view(item) for item in value]
        if all(a is b for a, b in zip(items, value, strict=False)):
            return value
        return kind(items)
    if kind is dict:
        pairs = {k: _key_view(v) for k, v in value.items()}
        if all(pairs[k] is v for k, v in value.items()):
            return value
        return pairs
    return value


def make_cache_key(
    func: Annotated[
        Callable[..., Any],
        Doc(
            """
            The function to generate a cache key for.
            """,
        ),
    ],
    args: Annotated[
        tuple[Any, ...],
        Doc(
            """
            Positional arguments passed to the function.
            """,
        ),
    ],
    kwargs: Annotated[
        dict[str, Any],
        Doc(
            """
            Keyword arguments passed to the function.
            """,
        ),
    ],
    *,
    typed: Annotated[
        bool,
        Doc(
            """
            If True, include argument types in the key.
            """,
        ),
    ] = False,
) -> str:
    """Generate cache key from function identity and arguments.

    The key format is:
        ``{module}.{qualname}:{sha256_hex_digest}``

    where the digest is computed from ``repr((args, sorted_kwargs))``.
    A pydantic `SecretStr`, `SecretBytes` or `Secret` argument is keyed on
    a SHA-256 digest of its value, since its own `repr()` masks it.
    A `functools.partial` is keyed on the function it wraps, with the
    arguments it binds folded into *args* and *kwargs*, so it keys like
    the direct call it makes.
    When *typed* is ``True``, argument types are included so that
    e.g. ``3`` and ``3.0`` produce different keys.

    Note:
        Keys never use ``repr()`` for the function they identify. A
        ``repr`` carries the memory address of a callable that has no
        name of its own, which would make every entry unreachable after
        a restart and from every other replica.

    Returns:
        A deterministic cache key string.
    """
    target = func
    while isinstance(target, functools.partial):
        args = (*target.args, *args)
        kwargs = {**target.keywords, **kwargs}
        target = target.func
    module = getattr(target, "__module__", "")
    prefix = f"{module}.{callable_name(target)}"
    raw = repr((_key_view(args), sorted(_key_view(kwargs).items())))
    if typed:
        arg_types = tuple(type(a) for a in args)
        kwarg_types = tuple(type(v) for _, v in sorted(kwargs.items()))
        raw += repr((arg_types, kwarg_types))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return f"{prefix}:{digest}"
