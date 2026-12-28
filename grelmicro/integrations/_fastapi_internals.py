"""FastAPI's router as the route gates read it, and its telemetry settings.

FastAPI dispatches a route of an included router through a context it
builds for each include: an `APIRoute` or a frontend group runs as itself
with the context in the scope, and any other route runs as a copy the
context holds. Frontend routes are matched after every other route. Every
private part of FastAPI grelmicro relies on is read here alone.
`require(router)` and `telemetry_of(app)` fail install when a FastAPI
release moved one. Without FastAPI installed, nothing here is FastAPI's.
"""

from __future__ import annotations

import functools
from itertools import chain, repeat
from operator import attrgetter, is_
from typing import TYPE_CHECKING, Any, Final, cast

try:
    from fastapi import routing
except ImportError:  # pragma: no cover - the reimport test walks this
    routing = None  # type: ignore[assignment]

try:
    from fastapi import _body_limit
except ImportError:  # pragma: no cover - FastAPI before 0.164 has none
    _body_limit = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from collections.abc import Callable, MutableMapping

    Scope = MutableMapping[str, Any]

__all__ = [
    "BODY_LIMITS",
    "FRESH_KEY",
    "ROUTERS",
    "TELEMETRY_KEY",
    "candidates",
    "context_of",
    "copy_of",
    "dispatch_late",
    "dispatched",
    "gate_low_priority",
    "is_dispatched_as_itself",
    "is_included",
    "is_route",
    "is_websocket_route",
    "low_priority_routes",
    "mask_spans_of",
    "methods_of",
    "original_of",
    "path_of",
    "require",
    "router_of",
    "selected_route",
    "telemetry_of",
    "template_of",
    "track",
    "watch",
]

ROUTERS: Final[tuple[type[Any], ...]] = (
    () if routing is None else (routing.APIRouter,)
)
"""FastAPI's router class, when FastAPI is installed."""

_BODY_LIMIT: Final[Any] = getattr(
    _body_limit, "_BodyLimitExceptionMiddleware", None
)
BODY_LIMITS: Final[tuple[type[Any], ...]] = (
    () if _BODY_LIMIT is None else (_BODY_LIMIT,)
)
"""The middleware FastAPI's `max_body_size` adds around a router, when it has one."""

_ROUTE: Final[Any] = getattr(routing, "APIRoute", None)
_WEBSOCKET_ROUTE: Final[Any] = getattr(routing, "APIWebSocketRoute", None)
_INCLUDED: Final[Any] = getattr(routing, "_IncludedRouter", None)
_CONTEXT: Final[Any] = getattr(routing, "_EffectiveRouteContext", None)
_FRONTEND: Final[Any] = getattr(routing, "_FrontendRouteGroup", None)
_JOIN_FRONTEND: Final[Any] = getattr(routing, "_join_frontend_paths", None)
_ROUTE_PATH: Final[Any] = getattr(routing, "get_route_path", None)
_SCOPE_KEY: Final[Any] = getattr(routing, "_FASTAPI_SCOPE_KEY", None)
_CONTEXT_KEY: Final[Any] = getattr(
    routing, "_FASTAPI_EFFECTIVE_ROUTE_CONTEXT_KEY", None
)
FRESH_KEY: Final = "grelmicro.fresh"
"""Where a request holds what was brought up to date for it.

The checks of the includes the router matched it against, or `True` once
a mount's door brought everything under it up to date.
"""

TELEMETRY_KEY: Final = "fastapi.telemetry"
"""Where FastAPI marks a request its telemetry records.

A FastAPI app that finds the key in the scope records nothing of its own.
"""

_CANDIDATES: Final = "effective_candidates"
_LOW_PRIORITY: Final = "effective_low_priority_routes"


def telemetry_of(app: object) -> dict[str, Any]:
    """Return the telemetry settings FastAPI reads for `app`.

    FastAPI reads them at startup and on every request, so a change made
    after the app is built applies.

    Raises:
        RuntimeError: When FastAPI keeps no such settings.
    """
    settings = getattr(app, "_telemetry", None)
    native = getattr(app, "_native_telemetry", None)
    if getattr(native, "config", None) is not settings:
        raise RuntimeError(_TELEMETRY_MOVED)
    if not isinstance(settings, dict):
        raise RuntimeError(_TELEMETRY_MOVED)  # noqa: TRY004
    return settings


_TELEMETRY_MOVED: Final = (
    "FastAPI no longer reads its telemetry settings from `_telemetry`, which "
    "micro.install(app) sets. Install FastAPI 0.142.3 or a later release "
    "grelmicro supports."
)
"""Why install fails on a FastAPI release that moved its telemetry settings."""


def mask_spans_of(app: object, mask: Callable[[Any], Any]) -> None:
    """Hand each tracer FastAPI records the request spans of `app` with through `mask`.

    It holds whichever tracer provider FastAPI uses: one passed to it, the
    global one grelmicro's `Trace` installs, or one the app set up itself.

    Raises:
        RuntimeError: When FastAPI no longer picks its tracer in one place.
    """
    native = getattr(app, "_native_telemetry", None)
    get_tracer = getattr(native, "_get_tracer", None)
    if not callable(get_tracer):
        raise RuntimeError(_TRACER_MOVED)  # noqa: TRY004
    if getattr(get_tracer, _MASKED, False):
        return

    def masked(*, provider: Any) -> Any:  # noqa: ANN401
        return mask(get_tracer(provider=provider))

    setattr(masked, _MASKED, True)
    cast("Any", native)._get_tracer = masked  # noqa: SLF001


_MASKED: Final = "_grelmicro_masked"
"""Marks the tracer lookup `mask_spans_of` set, so it is set once."""

_TRACER_MOVED: Final = (
    "FastAPI no longer picks the tracer of its request spans in "
    "`_get_tracer`, which micro.install(app) reads to mask the request URL. "
    "Install FastAPI 0.142.3 or a later release grelmicro supports."
)
"""Why install fails on a FastAPI release that moved the tracer lookup of its request spans."""


def require(router: object) -> None:
    """Fail when FastAPI no longer has a part the route gates or the route reader read of `router`.

    Raises:
        RuntimeError: Naming each missing part.
    """
    frontend = _FRONTEND is not None
    missing = [
        name
        for needed, name, found in (
            (True, "_IncludedRouter", _INCLUDED),
            (True, "_EffectiveRouteContext", _CONTEXT),
            (True, "_FASTAPI_SCOPE_KEY", _SCOPE_KEY),
            (True, "_FASTAPI_EFFECTIVE_ROUTE_CONTEXT_KEY", _CONTEXT_KEY),
            (frontend, "_join_frontend_paths", _JOIN_FRONTEND),
            (True, "get_route_path", _ROUTE_PATH),
        )
        if needed and found is None
    ]
    attributes = (
        (_INCLUDED, "_IncludedRouter", _CANDIDATES),
        (_INCLUDED, "_IncludedRouter", "_match"),
        (_INCLUDED if frontend else None, "_IncludedRouter", _LOW_PRIORITY),
        (router, "APIRouter", "_mark_routes_changed"),
        (router if frontend else None, "APIRouter", "_low_priority_routes"),
        (router if frontend else None, "APIRouter", "_match_low_priority"),
        (_FRONTEND, "_FrontendRouteGroup", "_match"),
    )
    fields = (
        (_INCLUDED, "_IncludedRouter", "original_router"),
        (_CONTEXT, "_EffectiveRouteContext", "original_route"),
        (_CONTEXT, "_EffectiveRouteContext", "starlette_route"),
        (_CONTEXT, "_EffectiveRouteContext", "path"),
        (_CONTEXT, "_EffectiveRouteContext", "path_format"),
        (_CONTEXT, "_EffectiveRouteContext", "dependant"),  # codespell:ignore
        (_CONTEXT, "_EffectiveRouteContext", "methods"),
        (
            _CONTEXT if frontend else None,
            "_EffectiveRouteContext",
            "frontend_prefix",
        ),
    )
    missing.extend(
        f"{name}.{part}"
        for kind, name, part in attributes
        if kind is not None and not hasattr(kind, part)
    )
    missing.extend(
        f"{name}.{part}"
        for kind, name, part in fields
        if kind is not None
        and part not in getattr(kind, "__dataclass_fields__", {})
    )
    if missing:
        msg = (
            f"FastAPI's router has no {', '.join(missing)}, which "
            "micro.install(app) gates and names each route through. "
            "Install a FastAPI release grelmicro supports."
        )
        raise RuntimeError(msg)


def is_dispatched_as_itself(route: object) -> bool:
    """Return whether an include dispatches `route` as itself, with its context in the scope.

    An `APIRoute`, and the group of an app's frontend routes.
    """
    return any(
        kind is not None and isinstance(route, kind)
        for kind in (_ROUTE, _FRONTEND)
    )


def is_websocket_route(route: object) -> bool:
    """Return whether `route` is a FastAPI websocket route, declaring through its dependencies."""
    return _WEBSOCKET_ROUTE is not None and isinstance(route, _WEBSOCKET_ROUTE)


def is_included(route: object) -> bool:
    """Return whether `route` is a router FastAPI included."""
    return _INCLUDED is not None and isinstance(route, _INCLUDED)


def low_priority_routes(router: Any) -> list[Any]:  # noqa: ANN401
    """Return the routes a router matches after every other, its frontend group.

    Empty on a FastAPI release without frontend routes.
    """
    return router._low_priority_routes if _FRONTEND is not None else []  # noqa: SLF001


def gate_low_priority(router: Any, routes: list[Any]) -> None:  # noqa: ANN401
    """Make `routes` the ones a router matches after every other."""
    router._low_priority_routes = routes  # noqa: SLF001


def candidates(included: Any, *, top: bool) -> list[Any]:  # noqa: ANN401
    """Return the contexts FastAPI dispatches through for an include.

    A `top` include, one a router holds itself, is matched through its
    frontend routes too.
    """
    found = list(getattr(included, _CANDIDATES)())
    if top and _FRONTEND is not None:
        found.extend(getattr(included, _LOW_PRIORITY)())
    return found


def methods_of(owner: object) -> frozenset[str] | None:
    """Return the methods a route or an include's context answers, `None` for every request.

    A websocket route and a frontend group answer every request.
    """
    if isinstance(owner, _CONTEXT | _ROUTE):
        return frozenset(owner.methods) or None
    return None


def router_of(included: Any) -> Any:  # noqa: ANN401
    """Return the router an include holds the routes of."""
    return included.original_router


def watch(
    included: Any,  # noqa: ANN401
    *,
    top: bool,
    changed: Callable[[list[Any]], None],
) -> None:
    """Call `changed` with each list of contexts FastAPI builds anew for an include.

    FastAPI builds them anew when told the routes of the included router
    changed, and dispatches through the list it returns, so `changed` sees
    each list before any request meets it.
    """
    names = (
        (_CANDIDATES, _LOW_PRIORITY)
        if top and _FRONTEND is not None
        else (_CANDIDATES,)
    )
    for name in names:
        build = getattr(included, name)
        setattr(included, name, _watched(build, build(), changed))


def _watched(
    build: Callable[[], list[Any]],
    last: list[Any],
    changed: Callable[[list[Any]], None],
) -> Callable[[], list[Any]]:
    """Return `build`, calling `changed` with each list it returns other than `last`."""

    def watched() -> list[Any]:
        nonlocal last
        found = build()
        if found is not last:
            previous, last = last, found
            try:
                changed(found)
            except BaseException:
                last = previous
                raise
        return found

    return watched


def track(included: Any) -> Callable[[], None]:  # noqa: ANN401
    """Tell FastAPI when a route under a router's own include changed.

    A route added, removed or edited in place without telling FastAPI.

    Checked once per request, as the router first matches the include,
    unless a mount's door brought everything under it up to date.
    Returns the check, which builds the include's contexts anew at once
    when a route changed.
    """
    shape = _Shape(included.original_router)
    matches = included.matches

    def checked(scope: Scope) -> Any:  # noqa: ANN401
        fresh = scope.get(FRESH_KEY)
        if fresh is None:
            fresh = scope[FRESH_KEY] = set()
        if fresh is not True and shape not in fresh:
            fresh.add(shape)
            shape.check()
        return matches(scope)

    def refresh() -> None:
        if shape.check():
            candidates(included, top=True)

    included.matches = checked
    return refresh


class _Shape:
    """What the routers under an include hold: each route, its regex and its methods."""

    __slots__ = (
        "items",
        "lists",
        "others",
        "regexes",
        "router",
        "routers",
        "served",
        "shapes",
    )

    def __init__(self, router: Any) -> None:  # noqa: ANN401
        """Hold what `router`, and each router its includes hold, hold now."""
        self.router = router
        self.routers: tuple[Any, ...] = ()
        self.lists: tuple[list[Any], ...] = ()
        self.items: tuple[Any, ...] = ()
        self.served: tuple[Any, ...] = ()
        self.shapes: tuple[tuple[Any, frozenset[str]], ...] = ()
        self.others: tuple[Any, ...] = ()
        self.regexes: tuple[Any, ...] = ()
        self._take()

    def _take(self) -> None:
        """Hold what the routers hold now."""
        routers: list[Any] = []
        pending = [self.router]
        while pending:
            router = pending.pop()
            if any(router is known for known in routers):
                continue
            routers.append(router)
            pending.extend(
                route.original_router
                for route in router.routes
                if isinstance(route, _INCLUDED)
            )
        self.routers = tuple(routers)
        self.lists = tuple(map(_ROUTES, routers))
        self.items = tuple(chain.from_iterable(self.lists))
        self.served = tuple(
            route
            for route in self.items
            if getattr(route, "methods", None) is not None
            and hasattr(route, "path_regex")
        )
        self.shapes = tuple(
            (regex, frozenset(methods))
            for regex, methods in map(_SHAPE, self.served)
        )
        served = set(map(id, self.served))
        self.others = tuple(
            route for route in self.items if id(route) not in served
        )
        self.regexes = tuple(
            map(getattr, self.others, repeat("path_regex"), repeat(None))
        )

    def check(self) -> bool:
        """Tell FastAPI the routes changed, when any changed since last held.

        Returns whether any did.
        """
        lists = tuple(map(_ROUTES, self.routers))
        if (
            all(map(is_, lists, self.lists, strict=True))
            and sum(map(len, lists)) == len(self.items)
            # The lengths matched above, so a shorter side means a list
            # changed in between, which the next check catches.
            and all(
                map(is_, chain.from_iterable(lists), self.items, strict=False)
            )
            and tuple(map(_SHAPE, self.served)) == self.shapes
            and tuple(
                map(getattr, self.others, repeat("path_regex"), repeat(None))
            )
            == self.regexes
        ):
            return False
        for router in self.routers:
            router._mark_routes_changed()  # noqa: SLF001
        self._take()
        return True


_ROUTES: Final = attrgetter("routes")
"""Reads a router's route list."""

_SHAPE: Final = attrgetter("path_regex", "methods")
"""Reads what an HTTP route matches a request with: its regex and its methods."""


def context_of(scope: Scope, route: object) -> Any | None:  # noqa: ANN401
    """Return the context FastAPI dispatches `route` through, if an include's."""
    fastapi = scope.get(_SCOPE_KEY)
    context = None if fastapi is None else fastapi.get(_CONTEXT_KEY)
    if context is None or context.original_route is not route:
        return None
    return context


def copy_of(context: Any) -> Any | None:  # noqa: ANN401
    """Return the copy of a route an include dispatches to, when it runs one."""
    return context.starlette_route


def original_of(context: Any) -> Any:  # noqa: ANN401
    """Return the route an include's context runs as itself."""
    return context.original_route


def dispatch_late(context: Any, route: Any) -> None:  # noqa: ANN401
    """Make an include's context call the `handle` its route holds at each request.

    FastAPI runs a context of a frontend group through the `handle` the
    group held when the context was built, inside the include's body limit
    when it sets one.
    """
    owner, app = context, getattr(context, "app", None)
    while app is not None:
        if getattr(app, "__self__", None) is route:
            owner.app = functools.partial(_handle, route)
            return
        owner, app = app, getattr(app, "app", None)


def _handle(route: Any, scope: Scope, receive: Any, send: Any) -> Any:  # noqa: ANN401
    """Call the `handle` `route` holds now."""
    return route.handle(scope, receive, send)


def path_of(context: Any) -> str:  # noqa: ANN401
    """Return the path of an include's context, under the include's prefix."""
    if _FRONTEND is not None and isinstance(context.original_route, _FRONTEND):
        return context.frontend_prefix
    return context.path


def dispatched(included: Any, scope: Scope) -> tuple[Any | None, Scope]:  # noqa: ANN401
    """Return what an include dispatches a request to, and the scope it adds.

    Matched as FastAPI's router matches it, through every include it
    holds. The route a context runs as a copy is the copy, which names
    the path under every prefix, and an `APIRoute` is its context. `None`
    when nothing under the include matches, or when the installed FastAPI
    no longer matches an include this way.
    """
    found: Any = included
    added: Scope = {}
    while is_included(found):
        match = getattr(found, "_match", None)
        if match is None:
            return None, added
        _, child, route, context = match({**scope, **added})
        added = {**added, **child}
        found = route if context is None else context.starlette_route or context
    return found, added


def is_route(route: object) -> bool:
    """Return whether `route` is a FastAPI route, HTTP or websocket."""
    return any(
        kind is not None and isinstance(route, kind)
        for kind in (_ROUTE, _WEBSOCKET_ROUTE)
    )


def template_of(scope: Scope, route: Any) -> str:  # noqa: ANN401
    """Return the template FastAPI names `route` by, under every include's prefix."""
    context = context_of(scope, route)
    return route.path_format if context is None else context.path_format


def selected_route(router: Any, scope: Scope, prefix: str) -> str | None:  # noqa: ANN401
    """Return the route FastAPI's request telemetry names for a request to `router`.

    Matched as FastAPI's router matches it: the first full match, else the
    first partial one, through every include, then the route a slash
    redirect sends the request to, then the frontend routes. A mount adds
    its template to `prefix` and names the request `{path}` under it, and
    the router of a FastAPI app or router mounted there goes on from it. A
    `Host` names no route. `None` when the request reaches no route.
    """
    from starlette.routing import Host, Match, Mount  # noqa: PLC0415

    scope = {**scope, _SCOPE_KEY: {}}
    route: str | None = None
    current: Any = router
    while current is not None:
        found = _first_match(current.routes, scope, Match)
        if found is None:
            return _unmatched(current, scope, prefix, route, Match)
        candidate, child = found
        scope = {**scope, **child}
        if is_included(candidate):
            candidate, added = dispatched(candidate, scope)
            scope = {**scope, **added}
        path = getattr(candidate, "path_format", None)
        if path is not None and isinstance(candidate, Mount):
            prefix += path.removesuffix("/{path}")
            route = prefix + "/{path}"
        elif path is not None:
            route = prefix + path
        current = (
            _router_inside(candidate.app)
            if isinstance(candidate, Mount | Host)
            else None
        )
    return route


def _first_match(routes: list[Any], scope: Scope, kind: Any) -> Any:  # noqa: ANN401
    """Return the first route fully matching `scope` and its scope, else the first partial one."""
    partial = None
    for route in routes:
        match, child = route.matches(scope)
        if match is kind.FULL:
            return route, child
        if match is kind.PARTIAL and partial is None:
            partial = route, child
    return partial


def _router_inside(app: Any) -> Any | None:  # noqa: ANN401
    """Return FastAPI's router behind a mounted app, `None` when another router serves it."""
    while app is not None:
        if isinstance(app, ROUTERS):
            return app
        router = getattr(app, "router", None)
        if isinstance(router, ROUTERS):
            return router
        app = getattr(app, "app", None)
    return None


def _unmatched(
    router: Any,  # noqa: ANN401
    scope: Scope,
    prefix: str,
    route: str | None,
    kind: Any,  # noqa: ANN401
) -> str | None:
    """Return the route FastAPI names for a request no route of `router` matched.

    The route a slash redirect sends it to, else its frontend route, read
    as `{path}` under the frontend's path, else `route`, the one named
    before.
    """
    path: str = scope["path"]
    if (
        scope["type"] == "http"
        and router.redirect_slashes
        and _ROUTE_PATH(scope) != "/"
    ):
        toggled = {
            **scope,
            "path": path.rstrip("/") if path.endswith("/") else path + "/",
        }
        for candidate in router.routes:
            match, _ = candidate.matches(toggled)
            if match is kind.NONE:
                continue
            target, _ = dispatched(candidate, toggled)
            template = getattr(target, "path_format", None)
            return route if template is None else prefix + template
    _, child, found, context = (
        router._match_low_priority(scope)  # noqa: SLF001
        if _FRONTEND is not None
        else (kind.NONE, {}, None, None)
    )
    if found is None:
        return route
    front = "" if context is None else context.frontend_prefix
    _, _, page = found._match({**scope, **child}, prefix=front)  # noqa: SLF001
    return prefix + _JOIN_FRONTEND(front, page.path).rstrip("/") + "/{path}"
