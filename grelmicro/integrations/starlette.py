"""Starlette integration: the lifespan, the binding, the error responses, the route gates.

Everything here is pure ASGI, so it works on a plain Starlette app and on
anything built from one. `grelmicro.integrations.fastapi` builds on it and
adds what FastAPI has and Starlette lacks, an OpenAPI schema and a health
router.
"""

from __future__ import annotations

import sys
import weakref
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated, Any, Final

import starlette
from typing_extensions import Doc

from grelmicro._app import AmbientBindingError
from grelmicro._asgi import GrelmicroMiddleware
from grelmicro._component import authenticates, innermost, observes
from grelmicro._paths import RouteReading
from grelmicro.health._served import HealthEndpoint, health_endpoints_in
from grelmicro.integrations._floor import STARLETTE_FLOOR, require
from grelmicro.integrations._litestar_routes import (
    litestar_mount,
    litestar_route_handler,
)
from grelmicro.integrations._starlette_routes import starlette_route

require(starlette, STARLETTE_FLOOR, extra="starlette")

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterator,
        MutableMapping,
        Sequence,
    )

    from starlette.applications import Starlette

    from grelmicro import Grelmicro
    from grelmicro._paths import RouteReader
    from grelmicro.http import ErrorResponses, Gate, RouteDeclaration
    from grelmicro.integrations._starlette_auth import (
        Authenticated,
        current_token,
    )
    from grelmicro.integrations._starlette_declare import (
        Anonymous,
        CachedResponse,
        ConditionalRequired,
        Idempotent,
        RateLimited,
    )
    from grelmicro.integrations._starlette_errors import error_response
    from grelmicro.integrations._starlette_transaction import (
        transaction_connection,
    )

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "Anonymous",
    "Authenticated",
    "CachedResponse",
    "ConditionalRequired",
    "Idempotent",
    "RateLimited",
    "current_token",
    "error_response",
    "install",
    "install_error_responses",
    "install_middleware",
    "install_route_gate",
    "is_bound",
    "route_declarations",
    "transaction_connection",
]

_LAZY: dict[str, str] = {
    "Anonymous": "grelmicro.integrations._starlette_declare",
    "Authenticated": "grelmicro.integrations._starlette_auth",
    "CachedResponse": "grelmicro.integrations._starlette_declare",
    "ConditionalRequired": "grelmicro.integrations._starlette_declare",
    "Idempotent": "grelmicro.integrations._starlette_declare",
    "RateLimited": "grelmicro.integrations._starlette_declare",
    "current_token": "grelmicro.integrations._starlette_auth",
    "error_response": "grelmicro.integrations._starlette_errors",
    "transaction_connection": "grelmicro.integrations._starlette_transaction",
}
"""The submodule each public name loads from."""


if not TYPE_CHECKING:

    def __getattr__(name: str) -> object:
        """Load `name` from its submodule and cache it on the module."""
        module = _LAZY.get(name)
        if module is None:
            msg = f"module {__name__!r} has no attribute {name!r}"
            raise AttributeError(msg)
        import importlib  # noqa: PLC0415

        value = getattr(importlib.import_module(module), name)
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    """Return the loaded attributes and every public name."""
    return sorted({*globals(), *__all__})


def install(
    app: Annotated[
        Starlette,
        Doc("The Starlette application to wire."),
    ],
    micro: Annotated[
        Grelmicro,
        Doc(
            "The `Grelmicro` app to open in the lifespan and bind per request."
        ),
    ],
    *,
    ambient: Annotated[
        bool,
        Doc(
            "Add `GrelmicroMiddleware` so patterns resolve ambiently inside "
            "request handlers. Default `True`. Pass `False` to skip it."
        ),
    ] = True,
) -> None:
    """Wire `micro` into a Starlette app.

    Chains `async with micro:` around the app's existing lifespan, so any
    lifespan already passed to the framework keeps running and the components
    are open before the first request. When `ambient` is `True`, adds
    `GrelmicroMiddleware` so patterns resolve through `Grelmicro.current()`
    inside request handlers, and keeps it outside every other middleware
    however they were added, so one that resolves a backend ambiently, such
    as `IdempotentRequestsMiddleware`, always runs inside the request scope. The
    placement is read back on startup and raises `AmbientBindingError` if it
    did not hold.

    With `Trace` or `Metrics` registered, records the request span and the
    HTTP server metrics of every request. The request span, the access
    record and the security event of a request name the same route.

    Prefer the polymorphic `micro.install(app)`, which detects the framework
    and calls this for you.

    Raises:
        TypeError: If the app's own `RateLimitedRequestsMiddleware` would stand in for
            a registered flood limit, before anything is wired.
        RuntimeError: If a rate limit meters by `by_caller` or
            `by_claim(...)` and runs before any authentication, before
            anything is wired.
    """
    _wire(app, micro, ambient=ambient)
    reader = _wire_route_reading(app)
    _wire_request_telemetry(app, micro, reader)


def _wire(app: Starlette, micro: Grelmicro, *, ambient: bool) -> None:
    """Chain the lifespan and add the binding, as `install` describes.

    Raises:
        TypeError: If the app's own `RateLimitedRequestsMiddleware` would stand in for
            a registered flood limit, before anything is wired.
        RuntimeError: If a rate limit meters by `by_caller` or
            `by_claim(...)` and runs before any authentication, before
            anything is wired.
    """
    _refuse_replaced_flood(
        app,
        [
            component
            for component in micro.components
            if hasattr(component, "asgi_middleware")
        ],
    )
    _refuse_unverified_callers(app, micro.components)
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[Any]:
        _check_binding_outermost(app)
        _refuse_unverified_callers(app, micro.components)
        _check_request_transactions(app, micro.components)
        _answer_in_mounted_apps(app)
        async with previous(app) as state, micro:
            _answer_in_mounted_apps(app)
            yield state

    app.router.lifespan_context = lifespan
    if not ambient:
        micro._on_ambient_disabled()  # noqa: SLF001
    elif not is_bound(app):
        # Once. Installing twice is a wiring mistake, and a second binding
        # would set the same context variable again on every request.
        app.add_middleware(GrelmicroMiddleware, micro=micro)
        _keep_binding_outermost(app)


def _wire_route_reading(
    app: Starlette,
    read: Callable[[Any], RouteReader] | None = None,
) -> RouteReader:
    """Leave the route reader of `app` in the scope of every request, and return it.

    `read` builds the reader, the Starlette one by default. The reading
    wraps the whole stack, and every layer reads the same one. The first
    install wires it, and a later one returns the same reader.
    """
    reader = _ROUTE_READERS.get(app)
    if reader is not None:
        return reader
    reader = _ROUTE_READERS[app] = (read or _route_reader)(app)
    build = app.build_middleware_stack

    def build_middleware_stack() -> ASGIApp:
        return RouteReading(build(), reader=reader)

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]
    return reader


_ROUTE_READERS: Final[weakref.WeakKeyDictionary[Starlette, RouteReader]] = (
    weakref.WeakKeyDictionary()
)
"""The route reader each installed app leaves in the scope."""


def _wire_request_telemetry(
    app: Starlette, micro: Grelmicro, reader: RouteReader
) -> None:
    """Record the request telemetry of `app` when `micro` exports it.

    The recorder wraps the whole stack, outside the server error handler,
    and the exception recorder sits inside it, outside every middleware
    the app adds. `reader` names the route. A `Trace` that is off, or
    whose `instrument` leaves out `starlette`, turns the request spans off
    and keeps the metrics.
    """
    from grelmicro.trace._autoinstrument import request_spans  # noqa: PLC0415

    tracing = request_spans(micro.components, "starlette")
    if tracing is None or app in _TELEMETRY_WIRED:
        return
    from starlette.middleware import Middleware  # noqa: PLC0415

    from grelmicro.integrations._request_telemetry import (  # noqa: PLC0415
        RaisedExceptions,
        RequestTelemetry,
        exceptions_on_spans,
        excluding,
        known_methods,
    )

    _TELEMETRY_WIRED.add(app)
    entry = Middleware(RaisedExceptions)
    app.user_middleware.insert(0, entry)
    _keep_watching_outside(app, [entry])
    build = app.build_middleware_stack
    options: dict[str, Any] = {
        "route": reader,
        "tracing": tracing,
        "exclude": excluding("starlette"),
        "methods": known_methods(),
        "events": exceptions_on_spans(),
    }

    def build_middleware_stack() -> ASGIApp:
        return RequestTelemetry(build(), **options)

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]


_TELEMETRY_WIRED: Final[weakref.WeakSet[Starlette]] = weakref.WeakSet()
"""Apps whose request telemetry is wired. The first `Grelmicro` wires it."""


def _route_reader(app: Starlette) -> RouteReader:
    """Return the route reader of `app`.

    The template starts with the request's root path, then reads as
    `starlette_route` reads it: each mount the request went through, then
    the route the innermost router matched. A mounted Litestar app reads
    its own route under the mount. A request no router reached names no
    route, unless `reach` asks for the route its path would reach, a
    mounted Litestar app's own route included.
    """
    router = app.router

    def route(
        scope: Scope,
        root_path: str,
        path: str,
        status: int | None,
        /,
        *,
        reach: bool = False,
    ) -> str | None:
        found = starlette_route(
            router,
            scope,
            root_path,
            path,
            status,
            mounted=_litestar_route,
            reaching=_litestar_reached,
            reach=reach,
        )
        return None if found is None else root_path.rstrip("/") + found

    return route


def _litestar_route(
    scope: Scope,
    app: Any,  # noqa: ANN401
    entered: Scope | None,
) -> str | None:
    """Return the route a Litestar app mounted under this one matched.

    A route of a Litestar app mounted in the mounted Litestar app `app`
    reads after the mounts the request went through in between, matched
    in `entered`, the scope under the mount. A mount of an ASGI app
    inside it reads as `{path}` under that mount. `None` when the request
    did not reach a Litestar app that routed it.
    """
    handler = litestar_route_handler(scope)
    if handler is None:
        return None
    outer = _litestar_app(app)
    if (
        entered is not None
        and outer is not None
        and outer is not scope["litestar_app"]
    ):
        from grelmicro.integrations.litestar import (  # noqa: PLC0415
            _mounted_template,
        )

        return _mounted_template(
            outer, scope, entered.get("root_path", ""), entered["path"]
        )
    if getattr(handler, "is_mount", False):
        mount = litestar_mount(scope["litestar_app"], handler)
        return mount.rstrip("/") + "/{path}"
    template = scope.get("path_template")
    return template if isinstance(template, str) else None


def _litestar_reached(app: Any, scope: Scope) -> str | None:  # noqa: ANN401
    """Return the route a Litestar app mounted under this one would route a request to.

    Read through any middleware wrapping the app, before it routed the
    request. `None` when the mount holds no Litestar app, when what wraps
    it loops back on itself, or when no route of it matches the path.
    """
    app = _litestar_app(app)
    if app is None:
        return None
    from grelmicro.integrations.litestar import (  # noqa: PLC0415
        _reached_template,
    )

    return _reached_template(
        app, scope.get("root_path", ""), scope["path"], scope.get("method")
    )


def _litestar_app(app: Any) -> Any | None:  # noqa: ANN401
    """Return the Litestar app `app` is, read through any middleware wrapping it.

    `None` when it holds no Litestar app, or when what wraps it loops back
    on itself.
    """
    seen: set[int] = set()
    while app is not None and not hasattr(app, "asgi_router"):
        if id(app) in seen:
            return None
        seen.add(id(app))
        app = getattr(app, "app", None)
    return app


def install_error_responses(
    app: Annotated[
        Starlette,
        Doc("The Starlette application to wire."),
    ],
    errors: Annotated[
        ErrorResponses,
        Doc("The registered component that renders each rejection."),
    ],
) -> None:
    """Render grelmicro rejections in a standard format on a Starlette app.

    Registers one exception handler per rejection grelmicro raises to turn a
    caller away, and reshapes the framework's own errors into the same
    format, so the whole API answers in one shape.

    Starlette looks a handler up through the raised exception's class
    hierarchy, so registering `AdmissionError` covers every rejection under
    it, including one a later release adds.

    `micro.install(app)` calls this when `ErrorResponses()` is registered.
    Call it directly only on an app that never goes through `install`.

    Read more in the [Error Responses](../http/errors.md) docs.
    """
    from grelmicro.integrations._starlette_errors import (  # noqa: PLC0415
        wire_error_responses,
    )

    wire_error_responses(app, errors)


def _refuse_replaced_flood(app: Starlette, components: Sequence[Any]) -> None:
    """Refuse a flood limit the app's own rate limit would stand in for.

    A middleware the app added itself is kept, and the component's is not
    added beside it, so its flood limit would never run. One any component
    added, on an install that failed later, carries that component's cell
    and is not the app's.

    Raises:
        TypeError: If the app added `RateLimitedRequestsMiddleware` and a component
            carries a flood limit.
    """
    carried = [component.asgi_middleware() for component in components]
    if not any(options.get("flood") is not None for _, options in carried):
        return
    from grelmicro.http import RateLimitedRequestsMiddleware  # noqa: PLC0415

    limiting = [
        options
        for middleware, options in carried
        if middleware is RateLimitedRequestsMiddleware
    ]
    ours = {id(options.get("live")) for options in limiting}
    if any(options.get("flood") is not None for options in limiting) and any(
        entry.cls is RateLimitedRequestsMiddleware
        and id(entry.kwargs.get("live")) not in ours
        for entry in app.user_middleware
    ):
        msg = (
            "RateLimitedRequests(flood=...) is not added: the app passed "
            "its own RateLimitedRequestsMiddleware to its middleware list, which "
            "stands in for the registered one. Pass flood= to that one, "
            "or remove it and keep the registered component."
        )
        raise TypeError(msg)


_RATE_LIMIT_MODULE: Final = "grelmicro.http._ratelimit"
"""The module of `RateLimitedRequestsMiddleware`, loaded once a rate limit is built."""


def _refuse_unverified_callers(
    app: Starlette, components: Sequence[Any]
) -> None:
    """Refuse a rate limit keyed by the caller that runs before authentication.

    Reads the registered components, the app's own middleware, the
    `RateLimited` dependencies of its routes and the apps it mounts.
    Nothing is read when no rate limit was ever built.

    Raises:
        RuntimeError: Naming the rate limit and the fix.
    """
    if _RATE_LIMIT_MODULE not in sys.modules:
        return
    from grelmicro.integrations._caller_layout import (  # noqa: PLC0415
        refuse_unverified_callers,
    )

    refuse_unverified_callers(app, components)


def install_middleware(
    app: Annotated[
        Starlette,
        Doc("The Starlette application to wire."),
    ],
    components: Annotated[
        Sequence[Any],
        Doc("The registered components that carry an ASGI middleware."),
    ],
) -> None:
    """Add the ASGI middleware each registered component asks for.

    A component that carries `asgi_middleware()` returns the middleware
    class and the arguments to build it with, and this adds it to the app.
    Registration order is wrapping order among them, so the first one
    registered answers first.

    A middleware that may answer a request goes innermost, behind whatever
    the app added itself, so authentication, CORS and the rest run before
    one of ours can answer on its own. One that only watches, an access
    log, goes the other way, outside the app's own, so a request an outer
    layer refuses is still seen. A component says which it is with
    `asgi_observes`.

    One that authenticates, `AuthenticatedRequests`, goes first among the
    ones that answer, whatever order it was registered in, so none of ours
    serves a request that was never authenticated. It says so with
    `asgi_authenticates`.

    Both run inside `GrelmicroMiddleware`, which stays outermost, so one
    that resolves a backend ambiently finds the app bound.

    `micro.install(app)` calls this with the components it found, so a
    direct call is only for an app that never goes through `install`.

    Raises:
        RuntimeError: If the app already started serving.
        TypeError: If the app's own `RateLimitedRequestsMiddleware` would stand in for
            a registered flood limit.
    """
    from starlette.middleware import Middleware  # noqa: PLC0415

    _refuse_replaced_flood(app, components)

    if getattr(app, "middleware_stack", None) is not None:
        # The framework built its stack, so the list this edits is no
        # longer what serves requests. `add_middleware` refuses the same
        # call for the same reason, and silence here would look installed
        # and answer nothing.
        msg = (
            "Cannot add middleware after an application has started. Call "
            "micro.install(app) before the app serves its first request."
        )
        raise RuntimeError(msg)

    wired = {
        entry.cls
        for entry in app.user_middleware
        if isinstance(entry.cls, type)
    }
    added = [
        (
            Middleware(middleware, **options),
            observes(component),
            authenticates(component),
        )
        for component, (middleware, options) in (
            (component, component.asgi_middleware())
            # One that runs innermost goes last, whatever order it was
            # registered in, so every other layer answers before it.
            for component in sorted(components, key=innermost)
        )
        # One is enough. An app that added it by hand placed it where it
        # wanted, and a second would store, tag and answer twice.
        if middleware not in wired
    ]
    watching = [entry for entry, observes, _ in added if observes]
    # Authentication goes first among the answering, whatever order it was
    # registered in, so no middleware of ours answers a request that was
    # never authenticated, a cached or replayed response included.
    answering = [
        entry
        for entry, observes, authenticates in added
        if not observes and authenticates
    ] + [
        entry
        for entry, observes, authenticates in added
        if not observes and not authenticates
    ]
    # Answering middleware goes innermost, behind every middleware the app
    # added itself. One of ours that answers a request without calling the
    # app, such as an idempotent replay, must never be the reason a request
    # skipped the authentication the app put in front of its handlers.
    # `add_middleware` prepends, which would do exactly that.
    #
    # Watching middleware goes the other way, outside the app's own, so an
    # access log sees the request an outer layer refused and times what the
    # caller waited for. It answers nothing, so it cannot skip anything.
    app.user_middleware = _binding_first(
        [*watching, *app.user_middleware, *answering], watching
    )
    _keep_watching_outside(app, watching)
    for component in components:
        read_routes = getattr(component, "read_routes", None)
        if read_routes is not None:
            read_routes(app)
        handled = getattr(component, "handled_exceptions", None)
        if handled is not None:
            from grelmicro.integrations._starlette_errors import (  # noqa: PLC0415
                answer_for,
            )

            answer_for(app, handled())


HANDLED_STATE: Final = "grelmicro_handled"
"""The `app.state` attribute naming the rejections grelmicro answers on an app."""


def _answer_in_mounted_apps(app: Starlette) -> None:
    """Answer in every app mounted under `app` the rejections it answers.

    The lifespan calls it when the app starts, and again once the app's
    own lifespan ran, for a mount added since `install`. An app that
    answers no rejection has nothing to hand down.
    """
    if getattr(app.state, HANDLED_STATE, None):
        from grelmicro.integrations._starlette_errors import (  # noqa: PLC0415
            answer_in_mounted_apps,
        )

        answer_in_mounted_apps(app)


_ACCESSOR_MODULE: Final = "grelmicro.integrations._fastapi_transaction"
"""The module of `TransactionConnection`, loaded once an endpoint can use it."""


def _check_request_transactions(
    app: Starlette, components: Sequence[Any]
) -> None:
    """Refuse the routes a request transaction cannot hold.

    `micro.install(app)` calls it, and so does the lifespan when the app
    starts, for a route added after `install`. It reads the routes only
    when a component runs requests in a transaction, or an endpoint can
    take `TransactionConnection`.

    Raises:
        RuntimeError: Naming the route and the fix.
    """
    if not any(innermost(component) for component in components) and (
        _ACCESSOR_MODULE not in sys.modules
    ):
        return
    from grelmicro.integrations._route_gate import (  # noqa: PLC0415
        check_request_transactions,
    )

    check_request_transactions(app, components)


def install_route_gate(
    app: Annotated[
        Starlette,
        Doc("The Starlette application whose routes to gate."),
    ],
    gate: Annotated[
        Gate,
        Doc(
            "Returns the app to dispatch to in place of a route, given it "
            "and the route's declarations, refusing a declaration that "
            "cannot hold."
        ),
    ],
) -> None:
    """Gate every route the app dispatches to, before its handler runs.

    Each route, websocket route and `HTTPEndpoint` method gets the gate its
    declaration asks for. A mount whose app is a Starlette router is walked
    into. Any other mount is gated as one authenticated route, and the
    Starlette routes behind it are walked into too. A route added later,
    to any router of the app, is gated as it lands.

    `micro.install(app)` calls this when `AuthenticatedRequests` is
    registered, with the gate that component builds, and otherwise when
    `CachedResponses`, `IdempotentRequests` or `ConditionalRequests` is,
    with a gate that refuses nothing and runs them at the route.

    Read more in the [Plugins](../architecture/plugins.md#declare-the-routes)
    docs.

    Raises:
        TypeError: If a declaration's `cache` is neither a boolean nor a
            `timedelta`.
        ValueError: If a declaration cannot hold, naming its route.
    """
    from grelmicro.integrations._route_gate import gate_routes  # noqa: PLC0415

    gate_routes(app, gate)


def health_endpoints(
    app: Annotated[
        Starlette,
        Doc("The Starlette application whose health endpoints to list."),
    ],
) -> Iterator[HealthEndpoint]:
    """Yield the health endpoints the app serves, mounted ones included."""
    return health_endpoints_in(app.routes)


def route_declarations(
    app: Annotated[
        Starlette,
        Doc("The Starlette application whose routes to list."),
    ],
) -> list[RouteDeclaration]:
    """Return what every route of the app requires, as its gate reads it.

    One declaration per route, or per method set of an `HTTPEndpoint` whose
    methods require different scopes. A route's scopes are the ones its
    `@Authenticated` names. A route with middleware of its own, other than
    the body limit `max_body_size` adds, runs checks of its own. A route
    under middleware on a router or a mount, or under Starlette's
    authentication on the app, is checked above. A mount serving any other
    app is listed as one authenticated route running checks of its own.
    """
    from grelmicro.integrations._route_gate import (  # noqa: PLC0415
        declarations_of,
    )

    return declarations_of(app)


def _front_middleware(app: Starlette) -> list[tuple[Any, dict[str, Any]]]:
    """Return the middleware the app runs in front of its router.

    Each entry of `app.user_middleware`, as its class and the arguments it
    is built with, the ones `install_middleware` added included.
    `micro.install(app)` reads it to find the authentication in front of
    the app.
    """
    return [(entry.cls, dict(entry.kwargs)) for entry in app.user_middleware]


def _shadowed_routes(app: Starlette) -> frozenset[tuple[str, str]]:
    """Return each anonymous route another route declared before it serves.

    By path and method, as the route gate reads the router. Reports and
    the schema read it.
    """
    from grelmicro.integrations._route_gate import (  # noqa: PLC0415
        shadowed_routes,
    )

    return shadowed_routes(app)


HTTP_422_UNPROCESSABLE_CONTENT = 422
"""Status FastAPI answers a request that failed validation with."""


def _is_binding(middleware: object) -> bool:
    """Return whether a `user_middleware` entry is `GrelmicroMiddleware`.

    Matches the class itself and not a subclass, so only a middleware whose
    whole body is the binding is moved.
    """
    return getattr(middleware, "cls", None) is GrelmicroMiddleware


def _check_binding_outermost(app: Starlette) -> None:
    """Raise when a registered `GrelmicroMiddleware` is not the outermost one.

    Runs once the stack is built. Reading the order back turns a placement
    that did not hold into a failure at startup, rather than an
    `OutOfContextError` on the first request that resolves a backend.
    """
    binding = [
        index
        for index, middleware in enumerate(app.user_middleware)
        if _is_binding(middleware)
    ]
    if binding and binding[0] != 0:
        outer = getattr(app.user_middleware[0].cls, "__name__", "A middleware")
        msg = (
            f"{outer} wraps GrelmicroMiddleware, so a middleware that "
            f"resolves a backend ambiently, such as IdempotentRequestsMiddleware, "
            f"raises OutOfContextError on every request that reaches it. "
            f"Add GrelmicroMiddleware last, or let micro.install(app) "
            f"place it."
        )
        raise AmbientBindingError(msg)


def _binding_first(
    entries: Sequence[Any],
    watching: Sequence[Any] | None = None,
) -> list[Any]:
    """Return the entries with the binding first and any watcher next.

    The binding goes outside every other one, so a middleware resolving a
    backend ambiently runs inside the request scope. A watcher goes next,
    outside everything the app added, so a request an outer layer refuses
    is still recorded. That has to be redone when the framework builds its
    stack, because a middleware added after `install` is prepended and
    would otherwise sit outside the watcher.

    Everything else keeps the order it was given.
    """
    known = {id(entry) for entry in watching or ()}
    return [
        *(entry for entry in entries if _is_binding(entry)),
        *(
            entry
            for entry in entries
            if not _is_binding(entry) and id(entry) in known
        ),
        *(
            entry
            for entry in entries
            if not _is_binding(entry) and id(entry) not in known
        ),
    ]


def _keep_watching_outside(app: Starlette, watching: Sequence[Any]) -> None:
    """Keep a watcher outside middleware the app adds after `install`.

    `add_middleware` prepends, so a layer added later would otherwise wrap
    the access log, and a request that layer refuses would go unrecorded.
    """
    if not watching:
        return
    build = app.build_middleware_stack

    def build_middleware_stack() -> ASGIApp:
        app.user_middleware = _binding_first(app.user_middleware, watching)
        return build()

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]


def _keep_binding_outermost(app: Starlette) -> None:
    """Move `GrelmicroMiddleware` to the front of the stack as it is built.

    The framework builds its middleware stack once, on the first request or
    lifespan event, from `app.user_middleware`. Reordering that list at build
    time puts the binding middleware outside every other one, so a middleware
    added after `install` still runs inside the grelmicro request scope.
    """
    build = app.build_middleware_stack

    def build_middleware_stack() -> ASGIApp:
        app.user_middleware = _binding_first(app.user_middleware)
        return build()

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]


def is_bound(
    app: Annotated[
        Starlette,
        Doc("The Starlette or FastAPI application to inspect."),
    ],
) -> bool:
    """Return whether `install` added the per-request binding middleware.

    Called by `Grelmicro.check_ambient_binding` and `Grelmicro.describe` to
    catch an app that never had `micro.install(app)` called on it, including
    a mounted sub-application, which otherwise resolves against the host's
    components with nothing reporting it.
    """
    return any(
        getattr(middleware, "cls", None) is GrelmicroMiddleware
        for middleware in getattr(app, "user_middleware", ())
    )
