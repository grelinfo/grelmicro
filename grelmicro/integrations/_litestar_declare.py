"""The per-route declarations of the Litestar integration.

`grelmicro.integrations.litestar` loads this module when `CachedResponse`,
`ConditionalRequired`, `Idempotent` or `RateLimited` is first read.

`CachedResponse()` and `Idempotent()` are `opt` mappings, read the way
`Anonymous()` is, by the component that acts on them. `RateLimited(...)`
is handler middleware and `ConditionalRequired()` a guard, so each runs
whether or not a component is registered, as its FastAPI twin does.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated, Any, Final, NamedTuple, cast

from litestar.middleware import DefineMiddleware
from typing_extensions import Doc

from grelmicro._duration import check_duration
from grelmicro.http._conditional import declare_precondition_required
from grelmicro.http._ratelimit import RATE_LIMITED
from grelmicro.http._route_limit import RouteMeter, metered_app
from grelmicro.http._route_marks import IDEMPOTENT_OPT, RouteIdempotency
from grelmicro.http.errors import PreconditionRequiredError

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Mapping,
        MutableMapping,
    )
    from datetime import timedelta

    from litestar.connection import ASGIConnection
    from litestar.handlers.base import BaseRouteHandler

    from grelmicro.resilience.ratelimiter import RateLimiter
    from grelmicro.security.clientip import TrustedProxies

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "CACHE_OPT",
    "CachedResponse",
    "ConditionalRequired",
    "Idempotent",
    "RateLimited",
    "RouteCache",
    "RouteRateLimitMiddleware",
    "cache_in",
    "declares_rate_limit",
]

_logger = logging.getLogger("grelmicro.integrations.litestar")

CACHE_OPT: Final = "grelmicro.cache"
"""The key of a handler's `opt` that declares its response cached."""


class RouteCache(NamedTuple):
    """What one handler declares of its response cache."""

    ttl: timedelta | None
    """How long the response is kept, `None` for the component's TTL."""

    shared: bool
    """Every caller the handler admits is served the same response."""


def cache_in(opt: Mapping[str, Any]) -> RouteCache | None:
    """Return what a handler's `opt` declares of its response cache, if anything."""
    found = opt.get(CACHE_OPT)
    return found if isinstance(found, RouteCache) else None


def CachedResponse(  # noqa: N802
    *,
    ttl: Annotated[
        int | timedelta | None,
        Doc(
            "How long this handler's response is served from the cache, in "
            "whole seconds or as a `timedelta`. A float is refused. "
            "Defaults to the `ttl` the registered `CachedResponses` "
            "carries."
        ),
    ] = None,
    shared: Annotated[
        bool,
        Doc(
            "On a handler that requires a caller, serve one stored response "
            "to every caller it admits, a credential included. Pass it only "
            "when the response is the same for each of them. Without it, a "
            "request carrying a credential is answered by the handler."
        ),
    ] = False,
) -> dict[str, Any]:
    """Declare that this handler's response is cached.

    Pass it as the handler's `opt`:

    ```python
    from litestar import get

    from grelmicro.integrations.litestar import CachedResponse


    @get("/products", opt=CachedResponse(ttl=60))
    async def list_products() -> list[Product]: ...
    ```

    It is a mapping, so it merges with `Anonymous()` and options of your
    own: `opt={**Anonymous(), **CachedResponse(ttl=60)}`. It needs a
    registered `CachedResponses()`, which holds the store and the rules
    every route shares. Without one, nothing reads the declaration and the
    handler answers every time. A hit is answered before the handler runs.

    Only a `GET` handler takes it. `micro.install(app)` refuses it on one
    that answers anything else, runs a guard, a dependency or middleware of
    its own, or declares `RateLimited`, naming the path. Declared on a
    router or a controller, it caches each read under it that runs no
    check of its own. `shared=True` is refused there: only a handler may
    say its own response is the same for every caller.

    It is not Litestar's own `cache=` argument, which caches the handler's
    response whoever the caller is.

    Read more in the [Response Cache](../http/cache.md) docs.

    Raises:
        ValueError: If `ttl` is not whole seconds or a `timedelta`, is not
            greater than zero, or is over 100 years.
    """
    duration = check_duration(ttl, "ttl") if ttl is not None else None
    return {CACHE_OPT: RouteCache(duration, shared)}


def Idempotent(  # noqa: N802
    *,
    required: Annotated[
        bool,
        Doc(
            "Answer `400` to a request that sends no `Idempotency-Key`, "
            "even when `IdempotentRequests` does not require one. A handler "
            "never relaxes `IdempotentRequests(require_key=True)`."
        ),
    ] = False,
) -> dict[str, Any]:
    """Declare that this handler takes an `Idempotency-Key`.

    Pass it as the handler's `opt`:

    ```python
    from litestar import post

    from grelmicro.integrations.litestar import Idempotent


    @post("/payments", opt=Idempotent(required=True))
    async def pay(data: Payment) -> Receipt: ...
    ```

    It needs a registered `IdempotentRequests()`, which holds the store and
    the window a key replays for. The handler is covered whatever methods
    and paths the component names. Without the component, nothing reads
    the declaration and the handler runs every time. Declared on a router
    or a controller, it covers each write under it. The OpenAPI schema
    lists the header on the handler, marked required with `required=True`.

    Read more in the [Idempotency](../http/idempotency.md#declare-it-on-a-route)
    docs.
    """
    return {IDEMPOTENT_OPT: RouteIdempotency(required=required)}


def ConditionalRequired() -> Callable[  # noqa: N802
    [ASGIConnection, BaseRouteHandler], Awaitable[None]
]:
    """Answer `428` to a request carrying neither `If-Match` nor `If-None-Match`.

    A Litestar guard:

    ```python
    from litestar import put

    from grelmicro.http import check_precondition, etag_of
    from grelmicro.integrations.litestar import ConditionalRequired


    @put("/carts/{cart_id:int}", guards=[ConditionalRequired()])
    async def replace(cart_id: int, data: Cart) -> Cart:
        cart = await load(cart_id)
        check_precondition(etag_of(cart.version))
        return await save(cart, data)
    ```

    The check runs before the handler, so a write without a precondition
    never reaches it. `If-None-Match: *` still creates. The route declares
    `precondition_required`, so the OpenAPI schema marks `If-Match`
    required on its methods, `POST` included. The refusal is answered
    `428` once `ConditionalRequests()` or `ErrorResponses()` is registered.

    Read more in the [Conditional Requests](../http/conditional.md#declare-it-on-a-route)
    docs.
    """

    async def precondition_required(
        connection: ASGIConnection,
        handler: BaseRouteHandler,  # noqa: ARG001
    ) -> None:
        """Refuse a request that carries no precondition at all.

        Raises:
            PreconditionRequiredError: If neither precondition header
                arrived. Answers `428`.
        """
        headers = connection.headers
        if "if-match" not in headers and "if-none-match" not in headers:
            raise PreconditionRequiredError

    return declare_precondition_required(precondition_required)


class RouteRateLimitMiddleware:
    """Spends one handler's rate limit before the handler runs.

    What `RateLimited(...)` puts in a handler's `middleware`. Not meant to
    be built by hand.
    """

    __slots__ = ("app",)

    def __init__(
        self,
        app: ASGIApp,
        *,
        meter: RouteMeter,
        key: Callable[[Any], str | None] | None,  # noqa: ARG002
    ) -> None:
        """Spend `meter` before each request reaches `app`.

        `key` is the one `meter` meters by, kept where the startup checks
        read a rate limit's key.
        """
        self.app = metered_app(app, meter)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Spend, then hand the request on."""
        await self.app(scope, receive, send)


def RateLimited(  # noqa: N802
    *limiters: Annotated[
        RateLimiter,
        Doc("The limiters this handler spends, in the order given."),
    ],
    cost: Annotated[
        int,
        Doc("Tokens one call of this handler spends of each."),
    ] = 1,
    max_wait: Annotated[
        float,
        Doc(
            "Seconds a throttled call waits before it is refused. `0.0` "
            "refuses as soon as the budget is spent."
        ),
    ] = 0.0,
    key: Annotated[
        Callable[[Any], str | None] | None,
        Doc(
            "Builds the bucket key from the ASGI scope, replacing the "
            "resolved caller, the same as the middleware takes. Return "
            "`None` to leave a call unmetered. `by_caller` and "
            "`by_claim(...)` meter the caller `AuthenticatedRequests` "
            "verified, and a call without one by its address."
        ),
    ] = None,
    trusted: Annotated[
        TrustedProxies | None,
        Doc(
            "The proxies whose forwarded entries may be believed. "
            "Required unless `key` builds the bucket itself."
        ),
    ] = None,
    legacy_headers: Annotated[
        bool,
        Doc("Also send the superseded `X-RateLimit-*` fields."),
    ] = False,
) -> DefineMiddleware:
    """Meter one handler, on top of whatever the app meters.

    Pass it in the handler's `middleware`:

    ```python
    from litestar import post

    from grelmicro.integrations.litestar import RateLimited


    @post("/search", middleware=[RateLimited(searches, cost=5, trusted=proxies)])
    async def search(data: Query) -> list[Hit]: ...
    ```

    It runs after the route's gate and Litestar's routing, so a caller is
    checked before a token is spent. Allowed or refused, the response
    states what the caller has left in the `RateLimit` and
    `RateLimit-Policy` fields, and a refusal raises
    `RateLimitExceededError`, which a registered `ErrorResponses()`
    answers `429`. It is handler middleware rather than an `opt` entry, so
    it meters whether or not a component is registered.

    The caller is the address `trusted` resolves here, or one a
    middleware already resolved. Without `trusted`, and without a `key`
    of your own, it is refused, as `RateLimitedRequests` is.

    `micro.install(app)` refuses `key=by_caller` or `key=by_claim(...)` on
    an app that registers no `AuthenticatedRequests`.

    Read more in the [Rate Limit](../http/rate-limit.md#declare-it-on-a-route)
    docs.

    Raises:
        TypeError: If no limiter is given, if neither `trusted` nor `key`
            is given, or if `key` meters by caller without `trusted`.
        ValueError: If a limiter is named something a `RateLimit` header
            cannot carry, or `cost` is more than one of them can serve.
    """
    meter = RouteMeter(
        limiters,
        cost=cost,
        max_wait=max_wait,
        key=key,
        trusted=trusted,
        legacy_headers=legacy_headers,
        logger=_logger,
    )
    return DefineMiddleware(
        cast("Any", RouteRateLimitMiddleware), meter=meter, key=key
    )


setattr(RouteRateLimitMiddleware, RATE_LIMITED, True)


def declares_rate_limit(middleware: object) -> bool:
    """Return whether a handler's middleware entry is `RateLimited(...)`."""
    return getattr(middleware, "middleware", None) is RouteRateLimitMiddleware


CachedResponse.__module__ = "grelmicro.integrations.litestar"
ConditionalRequired.__module__ = "grelmicro.integrations.litestar"
Idempotent.__module__ = "grelmicro.integrations.litestar"
RateLimited.__module__ = "grelmicro.integrations.litestar"
