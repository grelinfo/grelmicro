"""What a route declares about its idempotency key, read back by every integration.

FastAPI's `Idempotent()` dependency, Starlette's `@Idempotent()` decorator
and Litestar's `Idempotent()` handler option all end up as the route's
`idempotent` and `idempotency_key_required`, which the idempotency
middleware reads at the route and the OpenAPI schema describes.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

__all__ = [
    "IDEMPOTENT_OPT",
    "RouteIdempotency",
    "declare_idempotent",
    "declared_idempotency",
    "idempotency_in",
    "idempotent_dependency",
]

_MARKER: Final = "__grelmicro_idempotent_route__"
"""Set on what a route declares its idempotency key with."""

IDEMPOTENT_OPT: Final = "grelmicro.idempotent"
"""The key of a Litestar handler's `opt` that declares its idempotency key."""


class RouteIdempotency(NamedTuple):
    """What one route declares about its idempotency key."""

    required: bool
    """A request that sends no key is answered `400`."""


def declare_idempotent[T](target: T, *, required: bool) -> T:
    """Mark `target` as declaring that its route takes an idempotency key."""
    setattr(target, _MARKER, RouteIdempotency(required=required))
    return target


def declared_idempotency(target: object) -> RouteIdempotency | None:
    """Return what `target` declares of its route's idempotency key, if anything."""
    found = getattr(target, _MARKER, None)
    return found if isinstance(found, RouteIdempotency) else None


def idempotency_in(opt: Mapping[str, Any]) -> RouteIdempotency | None:
    """Return what a Litestar handler's `opt` declares of its idempotency key."""
    found = opt.get(IDEMPOTENT_OPT)
    return found if isinstance(found, RouteIdempotency) else None


def idempotent_dependency(*, required: bool) -> Callable[[], Awaitable[None]]:
    """Return the callable a FastAPI route declares its idempotency key with.

    It computes nothing. The idempotency middleware does the work, at the
    route, so the dependency is no check of the route's own.
    """

    async def idempotent_route() -> None:
        """Declare that this route takes an idempotency key.

        Async so the framework resolves it on the event loop, with nothing
        to run in a worker thread.
        """

    return declare_idempotent(idempotent_route, required=required)
