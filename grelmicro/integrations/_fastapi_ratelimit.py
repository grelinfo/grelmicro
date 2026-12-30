"""FastAPI route rate limit: `RateLimited`.

`grelmicro.integrations.fastapi` loads this on first access to one of its
names.
"""

import logging
from collections.abc import Callable
from typing import Annotated, Any

try:
    # FastAPI reads the dependency's annotations at runtime, from this
    # module, so they are imported here.
    from fastapi import Depends as _Depends
    from fastapi import Request as _Request
    from fastapi import Response as _Response

    HAS_FASTAPI = True
except ImportError:  # pragma: no cover - the reimport test walks this
    HAS_FASTAPI = False

from typing_extensions import Doc

from grelmicro.http._route_limit import RouteMeter
from grelmicro.resilience.ratelimiter import RateLimiter
from grelmicro.security.clientip import TrustedProxies

__all__ = ["RateLimited"]

_logger = logging.getLogger("grelmicro.integrations.fastapi")


def RateLimited(  # noqa: N802
    *limiters: Annotated[
        RateLimiter,
        Doc("The limiters this route spends, in the order given."),
    ],
    cost: Annotated[
        int,
        Doc("Tokens one call of this route spends of each."),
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
            "Without it, and without a `key` of your own, this warns "
            "until 0.47.0, and raises `TypeError` from then."
        ),
    ] = None,
    legacy_headers: Annotated[
        bool,
        Doc("Also send the superseded `X-RateLimit-*` fields."),
    ] = False,
) -> Any:  # noqa: ANN401
    """Meter one route, on top of whatever the app meters.

    `RateLimitedRequests(...)` meters the whole app. Declare this on the
    route that costs more than the rest, or that has a quota of its own:

    ```python
    from grelmicro.integrations.fastapi import RateLimited


    @app.post("/search", dependencies=[RateLimited(searches, cost=5, trusted=proxies)])
    async def search(query: str) -> list[Hit]: ...
    ```

    Allowed or refused, the response states what the caller has left in
    the `RateLimit` and `RateLimit-Policy` fields, and a refusal answers
    `429` through the same path every other rejection takes.

    A route that returns a `Response` of its own needs a registered
    `RateLimitedRequests(...)` for those fields to reach the wire: a
    framework merges what a dependency states into the response it
    builds itself, and not into one a handler already built. The tokens
    are spent either way.

    The caller is the address `trusted` resolves here, or one a
    middleware already resolved. Without `trusted`, and without a `key`
    of your own, this warns with `Grelmicro047Warning` and leaves a call
    no middleware resolved unmetered. From 0.47.0 it raises `TypeError`.

    `micro.install(app)` refuses `key=by_caller` or `key=by_claim(...)` on
    an app that registers no `AuthenticatedRequests`.

    Read more in the [Rate Limit](../http/rate-limit.md) docs.
    """
    if not HAS_FASTAPI:  # pragma: no cover - the reimport test walks this
        from grelmicro.errors import (  # noqa: PLC0415
            DependencyNotFoundError,
        )

        raise DependencyNotFoundError(module="fastapi")
    meter = RouteMeter(
        limiters,
        cost=cost,
        max_wait=max_wait,
        key=key,
        trusted=trusted,
        legacy_headers=legacy_headers,
        logger=_logger,
        warn_unresolved=True,
    )

    async def metered(request: _Request, response: _Response) -> None:
        """Spend this call's tokens, and state what is left."""
        # The framework merges these into a response it builds itself,
        # and not into one the handler returned, so the middleware is
        # handed them too and states them whatever the route answered.
        for name, value in (await meter(request.scope)).items():
            response.headers[name] = value

    meter.mark(metered)
    return _Depends(metered)


RateLimited.__module__ = "grelmicro.integrations.fastapi"
