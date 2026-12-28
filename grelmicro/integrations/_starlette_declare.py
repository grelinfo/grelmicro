"""The per-route declarations of the Starlette integration.

`grelmicro.integrations.starlette` loads this module when `Anonymous`,
`CachedResponse`, `ConditionalRequired`, `Idempotent` or `RateLimited` is
first read. Each is a decorator for an endpoint, the same shape as
`@Authenticated`, and `micro.install(app)` reads what it declares off the
endpoint.
"""

from __future__ import annotations

import functools
import logging
from typing import TYPE_CHECKING, Annotated, Any

from starlette.concurrency import run_in_threadpool
from typing_extensions import Doc

from grelmicro._wrapping import refuse_registered
from grelmicro.http._authentication import mark_anonymous
from grelmicro.http._conditional import declare_precondition_required
from grelmicro.http._requirement import Requirement, declared_scopes
from grelmicro.http._response_cache import mark_cached
from grelmicro.http._route_limit import RouteMeter
from grelmicro.http._route_marks import declare_idempotent
from grelmicro.http.errors import PreconditionRequiredError
from grelmicro.integrations._starlette_auth import (
    _connection_argument,
    _is_async,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from datetime import timedelta

    from grelmicro.resilience.ratelimiter import RateLimiter
    from grelmicro.security.clientip import TrustedProxies

    Endpoint = Callable[..., Any]

__all__ = [
    "Anonymous",
    "CachedResponse",
    "ConditionalRequired",
    "Idempotent",
    "RateLimited",
]

_logger = logging.getLogger("grelmicro.integrations.starlette")


def Anonymous() -> Callable[[Endpoint], Endpoint]:  # noqa: N802
    """Serve this endpoint without a credential.

    Every route is authenticated once `AuthenticatedRequests` is registered.
    Decorate the endpoint that is public:

    ```python
    from grelmicro.integrations.starlette import Anonymous


    @Anonymous()
    async def catalog(request: Request) -> JSONResponse: ...
    ```

    `micro.install(app)` reads it off the endpoint, per method, so a public
    `get` of an `HTTPEndpoint` keeps its `post` authenticated. A token sent
    to it is verified: a valid one is the caller in `request.user`, and one
    that does not verify is answered `401`.

    It only marks the endpoint, and refuses nothing itself. On an endpoint
    that also declares `@Authenticated`, `micro.install(app)` raises a
    `TypeError` naming the route.

    Read more in the [Authentication](../http/authentication.md) docs.
    """

    def decorate(endpoint: Endpoint) -> Endpoint:
        refuse_registered(endpoint, "@Anonymous")
        return mark_anonymous(_copied(endpoint))

    return decorate


def CachedResponse(  # noqa: N802
    *,
    ttl: Annotated[
        int | timedelta | None,
        Doc(
            "How long this endpoint's response is served from the cache, in "
            "whole seconds or as a `timedelta`. A float is refused. "
            "Defaults to the `ttl` the registered `CachedResponses` "
            "carries."
        ),
    ] = None,
    shared: Annotated[
        bool,
        Doc(
            "On an endpoint that requires a caller, serve one stored "
            "response to every caller it admits, a credential included. "
            "Pass it only when the response is the same for each of them. "
            "Without it, a request carrying a credential is answered by "
            "the endpoint."
        ),
    ] = False,
) -> Callable[[Endpoint], Endpoint]:
    """Declare that this endpoint's response is cached.

    ```python
    from grelmicro.integrations.starlette import CachedResponse


    @CachedResponse(ttl=60)
    async def list_products(request: Request) -> JSONResponse: ...
    ```

    It needs a registered `CachedResponses()`, which holds the store and
    the rules every route shares. Without one, nothing reads the
    declaration and the endpoint answers every time. A hit is answered
    before the endpoint runs.

    Only a `GET` endpoint takes it. `micro.install(app)` refuses it on a
    route that answers anything else, one with middleware of its own, and
    one that declares `@RateLimited`, naming the path. With `shared=True`
    the endpoint must not read `request.user`: every caller is handed the
    first caller's response.

    Read more in the [Response Cache](../http/cache.md) docs.

    Raises:
        ValueError: If `ttl` is not whole seconds or a `timedelta`, is not
            greater than zero, or is over 100 years.
    """
    mark_cached(_Marks(), ttl, shared=shared)

    def decorate(endpoint: Endpoint) -> Endpoint:
        refuse_registered(endpoint, "@CachedResponse")
        return mark_cached(_copied(endpoint), ttl, shared=shared)

    return decorate


def Idempotent(  # noqa: N802
    *,
    required: Annotated[
        bool,
        Doc(
            "Answer `400` to a request that sends no `Idempotency-Key`, "
            "even when `IdempotentRequests` does not require one. An "
            "endpoint never relaxes `IdempotentRequests(require_key=True)`."
        ),
    ] = False,
) -> Callable[[Endpoint], Endpoint]:
    """Declare that this endpoint takes an `Idempotency-Key`.

    ```python
    from grelmicro.integrations.starlette import Idempotent


    @Idempotent(required=True)
    async def pay(request: Request) -> JSONResponse: ...
    ```

    It needs a registered `IdempotentRequests()`, which holds the store and
    the window a key replays for. The route is covered on each of its
    methods other than `GET`, `HEAD` and `OPTIONS`, whatever methods and
    paths the component names. Without the component, nothing reads the
    declaration and the endpoint runs every time.

    Read more in the [Idempotency](../http/idempotency.md#declare-it-on-a-route)
    docs.
    """

    def decorate(endpoint: Endpoint) -> Endpoint:
        refuse_registered(endpoint, "@Idempotent")
        return declare_idempotent(_copied(endpoint), required=required)

    return decorate


def ConditionalRequired() -> Callable[[Endpoint], Endpoint]:  # noqa: N802
    """Answer `428` to a request carrying neither `If-Match` nor `If-None-Match`.

    ```python
    from grelmicro.http import check_precondition, etag_of
    from grelmicro.integrations.starlette import ConditionalRequired


    @ConditionalRequired()
    async def replace(request: Request) -> JSONResponse:
        cart = await load(request.path_params["cart_id"])
        check_precondition(etag_of(cart.version))
        return JSONResponse(await save(cart))
    ```

    The check runs before the endpoint, so a write without a precondition
    never reaches it. `If-None-Match: *` still creates. The refusal is
    answered `428` once `ConditionalRequests()` or `ErrorResponses()` is
    registered.

    Read more in the [Conditional Requests](../http/conditional.md#declare-it-on-a-route)
    docs.

    Raises:
        TypeError: If the endpoint takes no `request` argument.
    """

    def decorate(endpoint: Endpoint) -> Endpoint:
        refuse_registered(endpoint, "@ConditionalRequired")

        async def check(connection: Any) -> None:  # noqa: ANN401
            headers = connection.headers
            if "if-match" not in headers and "if-none-match" not in headers:
                raise PreconditionRequiredError

        return declare_precondition_required(_checked(endpoint, check))

    return decorate


def RateLimited(  # noqa: N802
    *limiters: Annotated[
        RateLimiter,
        Doc("The limiters this endpoint spends, in the order given."),
    ],
    cost: Annotated[
        int,
        Doc("Tokens one call of this endpoint spends of each."),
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
) -> Callable[[Endpoint], Endpoint]:
    """Meter one endpoint, on top of whatever the app meters.

    ```python
    from grelmicro.integrations.starlette import RateLimited


    @RateLimited(searches, cost=5, trusted=proxies)
    async def search(request: Request) -> JSONResponse: ...
    ```

    The tokens are spent before the endpoint runs, after the caller is
    checked: a route's gate and an `@Authenticated` under it refuse first.
    Allowed or refused, the response states what the caller has left in
    the `RateLimit` and `RateLimit-Policy` fields, and a refusal raises
    `RateLimitExceededError`, which a registered `ErrorResponses()` answers
    `429`.

    The caller is the address `trusted` resolves here, or one a
    middleware already resolved. Without `trusted`, and without a `key`
    of your own, it is refused, as `RateLimitedRequests` is.

    `micro.install(app)` refuses `key=by_caller` or `key=by_claim(...)` on
    an app that registers no `AuthenticatedRequests`.

    Read more in the [Rate Limit](../http/rate-limit.md#declare-it-on-a-route)
    docs.

    Raises:
        TypeError: If no limiter is given, if neither `trusted` nor `key`
            is given, if `key` meters by caller without `trusted`, or if
            the endpoint takes no `request` argument.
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

    def decorate(endpoint: Endpoint) -> Endpoint:
        refuse_registered(endpoint, "@RateLimited")
        scopes = declared_scopes(endpoint)
        requirement = None if scopes is None else Requirement(scopes)

        async def spend(connection: Any) -> dict[str, str]:  # noqa: ANN401
            if requirement is not None:
                requirement.caller(connection.scope)
            return await meter(connection.scope)

        wrapper = _checked(endpoint, spend)
        meter.mark(wrapper)
        return wrapper

    return decorate


class _Marks:
    """Stands in for an endpoint, so a declaration is refused where it is written."""


def _copied(endpoint: Endpoint) -> Endpoint:
    """Return a new endpoint that calls `endpoint`, for a mark of its own.

    Marking the function itself would mark every route that serves it, so
    `Route("/public", Anonymous()(f))` would open a `Route("/orders", f)`
    too. The copy keeps the marks already on `endpoint`, as
    `functools.wraps` copies them, and is async exactly when it is.
    """
    if _is_async(endpoint):

        @functools.wraps(endpoint)
        async def copy(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            return await endpoint(*args, **kwargs)

        return copy

    @functools.wraps(endpoint)
    def copy_sync(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return endpoint(*args, **kwargs)

    return copy_sync


def _checked(
    endpoint: Endpoint,
    check: Callable[[Any], Awaitable[dict[str, str] | None]],
) -> Endpoint:
    """Return `endpoint`, run once `check` let its request through.

    The wrapper is async whatever the endpoint is, and runs a sync one in
    a worker thread as Starlette would. Fields `check` returns are set on
    the response the endpoint returns.

    Raises:
        TypeError: If the endpoint takes no `request` argument.
    """
    name, position = _connection_argument(endpoint)
    is_async = _is_async(endpoint)

    @functools.wraps(endpoint)
    async def checked(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        connection = kwargs[name] if name in kwargs else args[position]
        stated = await check(connection)
        if is_async:
            response = await endpoint(*args, **kwargs)
        else:
            response = await run_in_threadpool(endpoint, *args, **kwargs)
        headers = getattr(response, "headers", None)
        if stated and headers is not None:
            for field, value in stated.items():
                headers[field] = value
        return response

    return checked


Anonymous.__module__ = "grelmicro.integrations.starlette"
CachedResponse.__module__ = "grelmicro.integrations.starlette"
ConditionalRequired.__module__ = "grelmicro.integrations.starlette"
Idempotent.__module__ = "grelmicro.integrations.starlette"
RateLimited.__module__ = "grelmicro.integrations.starlette"
