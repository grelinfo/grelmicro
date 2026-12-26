"""Where a Starlette or FastAPI app meters by the caller, and whether a caller is verified there.

`by_caller` and `by_claim(...)` read the caller `AuthenticatedRequests`
verified. A rate limit that runs before it, or on an app that never
authenticates, would meter every request by its address. `micro.install(app)`
and the app's startup read where each rate limit runs and refuse those,
naming the fix. Loaded only once a rate limit was built.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Any

from starlette.applications import Starlette
from starlette.routing import Host, Mount, Router

from grelmicro._component import authenticates
from grelmicro.http._ratelimit import (
    METERED_BY,
    RateLimitedRequestsMiddleware,
    is_rate_limit,
    refuse_unverified,
    registered_keys,
)
from grelmicro.integrations import _fastapi_internals as fastapi

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

__all__ = ["refuse_unverified_callers"]

_MAX_LAYERS = 64
"""How many wrapping layers a mount is looked through."""

_AUTHENTICATION_MODULE = "grelmicro.http._authentication"
"""The module of `AuthenticatedRequestsMiddleware`, loaded once one is built."""


def refuse_unverified_callers(
    app: Starlette, components: Sequence[Any]
) -> None:
    """Refuse each rate limit keyed by the caller that runs before authentication.

    The app's own middleware runs in the order it was added, outside the
    middleware of the registered components, so one of them counts only
    behind an `AuthenticatedRequestsMiddleware` the app added before it. A
    registered `RateLimitedRequests` runs behind the registered
    authentication and the app's own middleware. A route's `RateLimited`
    runs behind them all. A mounted app is read the same way, under what
    authenticated above it.

    Raises:
        RuntimeError: Naming the rate limit and the fix.
    """
    registered = any(authenticates(component) for component in components)
    layout = _Layout()
    verified = layout.middleware(
        app.user_middleware,
        verified=False,
        where="The app's own RateLimitedRequestsMiddleware",
    )
    verified = verified or registered
    for where, key in registered_keys(
        component
        for component in components
        if hasattr(component, "asgi_middleware")
    ):
        if not verified:
            refuse_unverified(where, key)
    layout.router(app.router, "", verified=verified, ancestry=frozenset())


class _Layout:
    """Reads the middleware and the routes of an app, outermost first."""

    def __init__(self) -> None:
        """Find the authentication middleware class, if one was ever built."""
        self.authenticating: type[Any] | None = getattr(
            sys.modules.get(_AUTHENTICATION_MODULE),
            "AuthenticatedRequestsMiddleware",
            None,
        )

    def middleware(
        self, entries: Iterable[Any], *, verified: bool, where: str
    ) -> bool:
        """Refuse a rate limit by caller in `entries` before any authentication.

        Returns whether a caller is verified once all of them ran.
        """
        for entry in entries:
            middleware = getattr(entry, "cls", None)
            if not isinstance(middleware, type):
                continue
            if self.authenticating is not None and issubclass(
                middleware, self.authenticating
            ):
                verified = True
            elif is_rate_limit(middleware) and not verified:
                refuse_unverified(where, entry.kwargs.get("key"))
        return verified

    def router(
        self,
        router: Router,
        prefix: str,
        *,
        verified: bool,
        ancestry: frozenset[int],
    ) -> None:
        """Read every route of `router`, its frontend routes included."""
        if id(router) in ancestry:
            return
        ancestry |= {id(router)}
        last: list[Any] = []
        if isinstance(router, fastapi.ROUTERS):
            fastapi.require(router)
            last = list(fastapi.low_priority_routes(router))
        for route in [*router.routes, *last]:
            self.route(route, prefix, verified=verified, ancestry=ancestry)

    def route(
        self,
        route: Any,  # noqa: ANN401
        prefix: str,
        *,
        verified: bool,
        ancestry: frozenset[int],
    ) -> None:
        """Read one route, the routes an include holds, or the app a mount serves."""
        if isinstance(route, Mount | Host):
            under = (
                f"{prefix}{route.path}" if isinstance(route, Mount) else prefix
            )
            where = f"The RateLimitedRequestsMiddleware of the app mounted at {under or '/'}"
            inner, verified = self.wrapped(
                route, verified=verified, where=where
            )
            if isinstance(inner, Starlette):
                verified = self.middleware(
                    inner.user_middleware, verified=verified, where=where
                )
                inner = inner.router
            if isinstance(inner, Router):
                self.router(inner, under, verified=verified, ancestry=ancestry)
            return
        if fastapi.is_included(route):
            self.included(route, prefix, verified=verified, top=True)
            return
        path = f"{prefix}{getattr(route, 'path', '')}"
        self.dependencies_of(route, path, verified=verified)
        self.endpoint_of(route, path, verified=verified)

    @staticmethod
    def endpoint_of(route: Any, path: str, *, verified: bool) -> None:  # noqa: ANN401
        """Refuse a Starlette `@RateLimited` by caller on the endpoint of `route`.

        A function endpoint, and each method of an `HTTPEndpoint`.
        """
        if verified:
            return
        endpoint = getattr(route, "endpoint", None)
        targets = [endpoint]
        if isinstance(endpoint, type):
            targets = [
                getattr(endpoint, name, None)
                for name in ("get", "head", "post", "put", "patch", "delete")
            ]
        for target in targets:
            if hasattr(target, METERED_BY):
                refuse_unverified(
                    f"@RateLimited() on {path or '/'}",
                    getattr(target, METERED_BY),
                )

    def wrapped(
        self,
        mount: Mount | Host,
        *,
        verified: bool,
        where: str,
    ) -> tuple[Any, bool]:
        """Read the middleware a mount wraps its app in, and return the app.

        Each layer that keeps the app it wraps as `app` is looked through,
        the mount's own `middleware=` and a wrapper such as
        `GZipMiddleware(app)` alike. Returns the app reached, and whether a
        caller is verified once the layers ran.
        """
        node: Any = mount.app
        for _ in range(_MAX_LAYERS):
            if isinstance(node, Starlette | Router):
                break
            if self.authenticating is not None and isinstance(
                node, self.authenticating
            ):
                verified = True
            elif (
                isinstance(node, RateLimitedRequestsMiddleware) and not verified
            ):
                refuse_unverified(where, node._key)  # noqa: SLF001
            inner = getattr(node, "app", None)
            if inner is None:
                break
            node = inner
        return node, verified

    def included(
        self,
        included: Any,  # noqa: ANN401
        prefix: str,
        *,
        verified: bool,
        top: bool,
    ) -> None:
        """Read each route FastAPI dispatches to through an include."""
        for candidate in fastapi.candidates(included, top=top):
            if fastapi.is_included(candidate):
                self.included(candidate, prefix, verified=verified, top=False)
            elif (copy := fastapi.copy_of(candidate)) is not None:
                self.route(
                    copy, prefix, verified=verified, ancestry=frozenset()
                )
            else:
                self.dependencies_of(
                    candidate,
                    f"{prefix}{fastapi.path_of(candidate)}",
                    verified=verified,
                )

    @staticmethod
    def dependencies_of(owner: Any, path: str, *, verified: bool) -> None:  # noqa: ANN401
        """Refuse a route rate limit by caller among the dependencies `owner` runs."""
        if verified:
            return
        tree = getattr(owner, "dependant", None)  # codespell:ignore
        pending = list(getattr(tree, "dependencies", ()))
        while pending:
            dependency = pending.pop()
            call = dependency.call
            if hasattr(call, METERED_BY):
                refuse_unverified(
                    f"RateLimited() on {path or '/'}", getattr(call, METERED_BY)
                )
            pending.extend(dependency.dependencies)
