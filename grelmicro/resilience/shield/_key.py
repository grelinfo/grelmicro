"""Cache key helpers."""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Secret, SecretBytes, SecretStr

from grelmicro.metrics._naming import callable_name, unwrap_callable

__all__ = ["default_cache_key", "stable_hash"]

_SECRET_TYPES = (Secret, SecretStr, SecretBytes)
"""Types whose `repr` masks the value they hold."""


class _Revealed:
    """A secret argument as it enters the hashed payload."""

    __slots__ = ("_value",)

    def __init__(self, value: Any) -> None:  # noqa: ANN401
        self._value = value

    def __repr__(self) -> str:
        secret = self._value.get_secret_value()
        return f"{type(self._value).__qualname__}({secret!r})"


def _reveal(value: Any, active: set[int] | None = None) -> Any:  # noqa: ANN401
    """Return `value` with every secret it holds made visible to `repr`.

    Walks tuples, lists, dicts and Pydantic models, their extra fields
    included. A value that holds no secret is returned unchanged, so its
    `repr` is the same as before. A container met again inside itself is
    left as it is, as `repr` shows it.
    """
    if isinstance(value, _SECRET_TYPES):
        return _Revealed(value)
    kind = type(value)
    if kind not in (tuple, list, dict) and not isinstance(value, BaseModel):
        return value
    if active is None:
        active = set()
    if id(value) in active:
        return value
    active.add(id(value))
    try:
        revealed = value
        if kind in (tuple, list):
            items = [_reveal(item, active) for item in value]
            if any(
                new is not old for new, old in zip(items, value, strict=True)
            ):
                revealed = kind(items)
        elif kind is dict:
            pairs = [
                (_reveal(k, active), _reveal(v, active))
                for k, v in value.items()
            ]
            if any(
                nk is not k or nv is not v
                for (nk, nv), (k, v) in zip(pairs, value.items(), strict=True)
            ):
                revealed = dict(pairs)
        else:
            fields = {
                name: getattr(value, name) for name in type(value).model_fields
            }
            fields.update(value.model_extra or {})
            shown = _reveal(fields, active)
            if shown is not fields:
                revealed = (type(value).__qualname__, shown)
        return revealed
    finally:
        active.discard(id(value))


def stable_hash(args: tuple[Any, ...], kwargs: dict[str, Any]) -> str:
    """Return a 16-character stable hex digest for `(args, kwargs)`.

    Hashes `repr(args) + repr(sorted(kwargs.items()))` with SHA-256
    and returns the first 16 hex characters. Non-hashable arguments
    are accepted because the digest is computed over their `repr`.
    A Pydantic `Secret`, `SecretStr` or `SecretBytes`, also inside a
    tuple, list, dict or Pydantic model, is hashed by its secret value,
    so two calls that differ only by a secret get different digests.
    """
    payload = repr(_reveal(args)) + repr(_reveal(sorted(kwargs.items())))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return digest[:16]


def default_cache_key(
    name: str,
    fn: Callable[..., Any],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> str:
    """Return the default cache key for a `Shield` call.

    Format: `f"{name}:{module}.{qualname}:{stable_hash(args, kwargs)}"`,
    where `module` and `qualname` name the function the Shield runs. A
    `functools.partial` is keyed on the function it wraps, with the
    arguments it binds folded into `args` and `kwargs`.
    """
    while isinstance(fn, functools.partial):
        args = (*fn.args, *args)
        kwargs = {**fn.keywords, **kwargs}
        fn = fn.func
    target = unwrap_callable(fn)
    module = getattr(target, "__module__", "")
    return (
        f"{name}:{module}.{callable_name(target)}:{stable_hash(args, kwargs)}"
    )
