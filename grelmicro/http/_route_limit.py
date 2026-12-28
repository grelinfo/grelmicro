"""The rate limit one route declares, spent the same way on every framework.

FastAPI's `RateLimited` dependency, Starlette's `@RateLimited` decorator
and Litestar's `RateLimited` handler middleware each build one `RouteMeter`
and call it once per request, after the route's gate admitted the request.
So the bucket, the refusal and the fields a caller reads are the same
whichever framework serves the route.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from grelmicro._paths import ROUTE_READER_KEY, route_template
from grelmicro.http._openapi import declaration_of, declared_operations
from grelmicro.http._ratelimit import (
    METERED_BY,
    RATE_LIMITED,
    bucket_of,
    check_route_limiters,
    describe_rate_limit,
    is_caller_key,
    key_name,
    spend,
    state_on,
    unmetered_by_key,
)
from grelmicro.http._requirement import AUTHENTICATION_KEY
from grelmicro.resilience.errors import RateLimitExceededError

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterable,
        MutableMapping,
        Sequence,
    )
    from logging import Logger

    from grelmicro.http._component import ErrorResponses
    from grelmicro.http._routes import RouteDeclaration
    from grelmicro.resilience.ratelimiter import RateLimiter
    from grelmicro.security.clientip import TrustedProxies

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "RATE_LIMITED",
    "ROUTE_RATE_LIMITS",
    "RouteMeter",
    "RouteRateLimits",
    "declares_rate_limit",
    "metered_app",
]


def declares_rate_limit(target: object) -> bool:
    """Return whether `target` spends a rate limit of the route it is declared on."""
    return bool(getattr(target, RATE_LIMITED, False))


class RouteMeter:
    """Spends one route's rate limit for each request it serves.

    Built once where the route declares it, so a request only resolves its
    bucket and spends.
    """

    __slots__ = (
        "_cost",
        "_key",
        "_legacy_headers",
        "_limiters",
        "_logger",
        "_max_wait",
        "_outside",
        "_reported",
        "_trusted",
    )

    def __init__(
        self,
        limiters: Sequence[RateLimiter],
        *,
        cost: int,
        max_wait: float,
        key: Callable[[Any], str | None] | None,
        trusted: TrustedProxies | None,
        legacy_headers: bool,
        logger: Logger,
        warn_unresolved: bool = False,
    ) -> None:
        """Check what the route declares, where it declares it.

        A route with no `trusted` to resolve its caller, and no `key` of
        its own, is refused, as `RateLimitedRequestsMiddleware` is. With
        `warn_unresolved`, the form FastAPI shipped with, it warns until
        0.47.0 instead.

        Raises:
            TypeError: If no limiter is given, if neither `trusted` nor
                `key` is given, or if `key` is `by_caller` or one
                `by_claim` returned and `trusted` is not given.
            ValueError: If a limiter is named something a `RateLimit`
                header cannot carry, or `cost` is more than one of them
                can serve.
        """
        if not limiters:
            msg = (
                "RateLimited() takes at least one limiter. Declaring it with "
                "none would meter nothing while reporting that it does."
            )
            raise TypeError(msg)
        if trusted is None and (key is None or is_caller_key(key)):
            _refuse_unresolved(key, warn=warn_unresolved)
        check_route_limiters(limiters, cost=cost)
        self._limiters = tuple(limiters)
        self._cost = cost
        self._max_wait = max_wait
        self._key = key
        self._trusted = trusted
        self._legacy_headers = legacy_headers
        self._logger = logger
        self._reported = False
        self._outside = not is_caller_key(key)

    def mark(self, target: Any) -> None:  # noqa: ANN401
        """Mark `target` as spending this rate limit, keyed as it is."""
        setattr(target, METERED_BY, self._key)
        setattr(target, RATE_LIMITED, True)

    async def __call__(self, scope: Scope) -> dict[str, str]:
        """Spend this request's tokens, and return the fields to state.

        The fields are every meter's on this request so far, left on the
        scope too, so a registered `RateLimitedRequests` states them
        whatever the route answered. Empty when the request has no bucket.

        Raises:
            RateLimitExceededError: If a limiter refuses, carrying the
                fields to state on the refusal.
        """
        key = self._key
        if not self._outside and AUTHENTICATION_KEY not in scope:
            self._outside = True
            self._logger.error(
                "RateLimited() on %s meters with key=%s outside "
                "AuthenticatedRequests, so it meters every call by its "
                "address. Register AuthenticatedRequests.",
                route_of(scope),
                key_name(key),
            )
        bucket = bucket_of(scope, key=key, trusted=self._trusted)
        if bucket.key is None:
            if self._reported:
                return {}
            if key is None or is_caller_key(key):
                self._reported = True
                self._logger.warning(
                    "RateLimited() found no caller to meter on %s, so this "
                    "route is metered not at all: %s",
                    route_of(scope),
                    _unmetered_because(
                        degraded=bucket.degraded,
                        trusted=self._trusted is not None,
                    ),
                )
            elif self._trusted is None:
                self._reported = True
                self._logger.warning(
                    "RateLimited() on %s lets a request through unmetered: %s",
                    route_of(scope),
                    unmetered_by_key(key),
                )
            return {}
        try:
            stated = await spend(
                self._limiters,
                bucket.key,
                cost=self._cost,
                max_wait=self._max_wait,
                legacy_headers=self._legacy_headers,
            )
        except RateLimitExceededError as refusal:
            state_on(scope, getattr(refusal, "headers", {}))
            raise
        return state_on(scope, stated)


def _refuse_unresolved(
    key: Callable[[Any], str | None] | None, *, warn: bool
) -> None:
    """Refuse a route limit with no caller to resolve, or warn when asked.

    Raises:
        TypeError: Unless `warn`, naming what to pass.
    """
    if warn:
        from grelmicro._deprecation import (  # noqa: PLC0415
            route_rate_limit_unresolved,
        )

        route_rate_limit_unresolved(
            None if key is None else key_name(key)
        ).warn(outside=True)
        return
    if key is None:
        msg = (
            "RateLimited() needs trusted= to resolve the caller it meters, "
            "or key= to build the bucket key itself. Without either, the "
            "only key left is the socket peer, which is the ingress rather "
            "than the caller behind it."
        )
    else:
        msg = (
            f"RateLimited(key={key_name(key)}) needs trusted= too. A request "
            "without a verified caller is metered by its client address, and "
            "trusted= says which proxies to believe when resolving it."
        )
    raise TypeError(msg)


def _unmetered_because(*, degraded: bool, trusted: bool) -> str:
    """Return why a route found no caller to meter, for its log."""
    if degraded:
        return (
            "trusted= names a proxy that forwarded no caller, so every caller "
            "behind it would share one budget"
        )
    if trusted:
        return (
            "no proxy vouched for one and the transport peer is absent or "
            "unreadable"
        )
    return (
        "no trusted= is given and no middleware resolved the caller before it"
    )


def route_of(scope: Scope) -> str:
    """Return the route a log names a call by, never the path the client wrote.

    The template of the route reached, such as `/jobs/{job}`, on an
    installed app, and the method alone when no template is known.
    """
    template = route_template(scope) if ROUTE_READER_KEY in scope else None
    if template is not None:
        return template
    return f"a {scope.get('method', 'HTTP')} route"


def metered_app(app: ASGIApp, meter: RouteMeter) -> ASGIApp:
    """Return `app`, spending `meter` before each HTTP request reaches it.

    A refusal is raised for the framework to answer, as a route raising it
    would. An admitted request gets the fields stated on its response
    start, replacing any of the same name the route wrote.
    """

    async def metered(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        stated = await meter(scope)
        if not stated:
            await app(scope, receive, send)
            return
        fields = [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in stated.items()
        ]
        names = {name for name, _ in fields}

        async def stating(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [
                    *(
                        (name, value)
                        for name, value in message.get("headers", [])
                        if bytes(name).lower() not in names
                    ),
                    *fields,
                ]
            await send(message)

        await app(scope, receive, stating)

    return metered


class RouteRateLimits:
    """Describes the `429` of each route spending a rate limit of its own.

    `RateLimitedRequests` describes every operation, since it meters every
    one. A route's own `RateLimited(...)` meters that route alone, so only
    its operations gain the `429` and the `RateLimit` fields. Handed the
    schema after every registered component that describes itself.
    """

    __slots__ = ()

    def _document_openapi(
        self,
        schema: dict[str, Any],
        *,
        routes: Iterable[RouteDeclaration] = (),
        errors: ErrorResponses | None = None,
    ) -> dict[str, Any]:
        """Add the `429` and the `RateLimit` fields to each rate limited route."""
        declared = declared_operations(
            route for route in routes if route.rate_limited
        )
        if declared:
            describe_rate_limit(
                schema,
                errors,
                only=lambda path, method: (
                    declaration_of(declared, path, method) is not None
                ),
            )
        return schema


ROUTE_RATE_LIMITS: Final = RouteRateLimits()
"""The one describer of route rate limits.

One object, so an integration that keys its schema edits by the
describers it was handed adds one edit, however often it is called.
"""
