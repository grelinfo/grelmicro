"""Warn once per key, and mark the key only once the warning is out."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Hashable, MutableSet


def warn_once[K: Hashable, **P](
    seen: MutableSet[K],
    key: K,
    emit: Callable[P, object],
    /,
    *args: P.args,
    **kwargs: P.kwargs,
) -> None:
    """Call `emit(*args, **kwargs)` unless `key` is in `seen`, then mark `key`.

    The key is marked only after `emit` returns. A warning that a filter
    turns into an error raises out of `emit` and leaves the key unmarked,
    so the next use raises again rather than passing silently. Two threads
    may both warn before either marks the key: a duplicate warning, never a
    lost one.

    `emit` is called from this frame, so a `stacklevel` passed to
    `warnings.warn` counts one more frame than at a direct call.
    """
    if key in seen:
        return
    emit(*args, **kwargs)
    seen.add(key)
