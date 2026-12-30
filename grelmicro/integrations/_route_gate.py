"""Gate every route a Starlette router dispatches to, and list what each declares.

One walk serves both: `route_declarations` collects what it finds, and
`install_route_gate` wraps each route's `handle` with the gate its
declarations ask for, ahead of the route's own `405`.

A route added later is gated as it lands in a router's route list. On each
request a router checks that its route list and its default are the ones
it gated, and a mount or a host that its app is, and gates what replaced
them before dispatching.

Importing this module checks the installed Starlette against its floor
before anything else is read from Starlette.
"""

from __future__ import annotations

import copy
import functools
import inspect
import re
from dataclasses import replace
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Protocol,
    Self,
    SupportsIndex,
)

import starlette

from grelmicro._asgi import GrelmicroMiddleware
from grelmicro._paths import (
    ROUTE_PARAMETER,
    path_format,
    read_route,
    selects,
)
from grelmicro.http import (
    CachedResponsesMiddleware,
    ConditionalRequestsMiddleware,
    IdempotentRequestsMiddleware,
    RateLimitedRequestsMiddleware,
)
from grelmicro.http._authentication import (
    is_anonymous_declaration,
    refuse_anonymous_caller,
    template_under_root,
)
from grelmicro.http._conditional import declares_precondition_required
from grelmicro.http._gate import OpenGate, RouteGate
from grelmicro.http._idempotency_transaction import (
    TransactionIdempotencyMiddleware,
)
from grelmicro.http._requirement import declared_scopes, declares_optional
from grelmicro.http._response_cache import declared_cache, declares_shared
from grelmicro.http._route_limit import declares_rate_limit
from grelmicro.http._route_marks import declared_idempotency
from grelmicro.http._routes import (
    RouteDeclaration,
    refuse_unshared_cache,
    route_name,
)
from grelmicro.http._transaction import is_accessor
from grelmicro.integrations import _fastapi_internals as fastapi
from grelmicro.integrations._floor import STARLETTE_FLOOR, require
from grelmicro.integrations._starlette_routes import starlette_route
from grelmicro.log import AccessLogMiddleware
from grelmicro.security import ClientAddressMiddleware

require(starlette, STARLETTE_FLOOR, extra="starlette")

from starlette.applications import Starlette  # noqa: E402
from starlette.convertors import (  # noqa: E402  # codespell:ignore
    CONVERTOR_TYPES,  # codespell:ignore
)
from starlette.endpoints import HTTPEndpoint  # noqa: E402
from starlette.middleware.authentication import (  # noqa: E402
    AuthenticationMiddleware,
)
from starlette.middleware.body_limit import (  # noqa: E402
    RequestBodyLimitMiddleware,
)
from starlette.routing import (  # noqa: E402
    BaseRoute,
    Host,
    Mount,
    Route,
    Router,
    WebSocketRoute,
)

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        Iterable,
        Iterator,
        MutableMapping,
    )
    from datetime import timedelta

    from grelmicro.http import Gate

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "check_request_transactions",
    "declarations_of",
    "gate_routes",
    "shadowed_routes",
    "transaction_routes",
]

_ENDPOINT_METHODS: Final = (
    "GET",
    "HEAD",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "OPTIONS",
)
"""The methods an `HTTPEndpoint` answers from a method of its own."""

_PREFIX_KEY: Final = "grelmicro.route_prefix"
"""Where each mount a request comes through adds its path, as its route declares it."""

_HELD: Final = "_grelmicro_held"
"""Where a router, a mount or a host keeps what it was gated with."""

_TARGET: Final = "_grelmicro_gated"
"""Where a FastAPI route, or an include's context of it, keeps its gated handler."""

_READS: Final = frozenset({"GET", "HEAD"})
"""The methods whose responses may be cached."""

_ROUTERS: Final = (Router, *fastapi.ROUTERS)
"""The routers whose routes are read, of their framework's own class."""

_PASSIVE: Final[tuple[type[Any], ...]] = (
    RequestBodyLimitMiddleware,
    *fastapi.BODY_LIMITS,
    GrelmicroMiddleware,
    AccessLogMiddleware,
    CachedResponsesMiddleware,
    ClientAddressMiddleware,
    ConditionalRequestsMiddleware,
    IdempotentRequestsMiddleware,
    RateLimitedRequestsMiddleware,
    TransactionIdempotencyMiddleware,
)
"""Middleware that checks no caller: the body limit, and grelmicro's own."""


class _Visitor(Protocol):
    """What a walk hands each thing it finds."""

    def router(self, router: Router, prefix: str) -> _Visitor:
        """Take a router, found under `prefix`, before its routes.

        Returns what takes its routes.
        """

    def mount(self, mount: Mount | Host, prefix: str) -> _Visitor:
        """Take a mount or a host, before what is under it.

        Returns what takes the routes under it.
        """

    def door(
        self,
        mount: Mount | Host,
        whole: RouteDeclaration | None,
        *,
        opens: bool,
    ) -> None:
        """Take the declaration a mount or a host is gated as a whole with, if any.

        Once what is under it was walked. `opens` says a route under it
        serves a caller with no credential.
        """

    def app(self, app: Starlette, prefix: str) -> None:
        """Take a Starlette app a mount serves, found under `prefix`."""

    def route(
        self,
        owner: Any,  # noqa: ANN401
        attribute: str,
        path: str,
        declarations: list[RouteDeclaration],
    ) -> None:
        """Take what `owner.attribute` dispatches to, and what it declares."""

    def included(
        self,
        included: Any,  # noqa: ANN401
        prefix: str,
        *,
        top: bool,
    ) -> None:
        """Take a router FastAPI included, found under `prefix`, before its routes."""

    def contextual(
        self,
        route: Any,  # noqa: ANN401
        context: Any,  # noqa: ANN401
        declaration: RouteDeclaration,
        router: Any,  # noqa: ANN401
    ) -> None:
        """Take a FastAPI route of `router` dispatched as itself, through `context` or directly."""


def _walk_router(
    router: Router, prefix: str, visit: _Visitor, ancestry: frozenset[int]
) -> bool:
    """Walk every route of a router, and its default when it has one of its own.

    Returns whether a route under it serves a caller with no credential.
    """
    if id(router) in ancestry:
        return False
    ancestry |= {id(router)}
    last: list[Any] = []
    if isinstance(router, fastapi.ROUTERS):
        fastapi.require(router)
        last = list(fastapi.low_priority_routes(router))
    within = visit.router(router, prefix)
    opens = False
    for route in list(router.routes):
        opens |= _walk_route(route, prefix, within, ancestry, router)
    _walk_default(router, prefix, within)
    for route in last:
        opens |= _walk_route(route, prefix, within, ancestry, router)
    return opens


def _walk_route(
    route: Any,  # noqa: ANN401
    prefix: str,
    visit: _Visitor,
    ancestry: frozenset[int],
    router: Any,  # noqa: ANN401
) -> bool:
    """Walk one route of `router`, and the router behind a mount or a host.

    A mount or a host whose app is not a Starlette router is gated as one
    protected route, and the router found behind the app, if any, is
    walked too. Returns whether a route it leads to serves a caller with
    no credential.
    """
    if isinstance(route, Mount | Host):
        under = f"{prefix}{route.path}" if isinstance(route, Mount) else prefix
        inner, app = _inner_router(route.app)
        within = visit.mount(route, prefix)
        if app is not None:
            within.app(app, under)
        opens = inner is not None and _walk_router(
            inner, under, within, ancestry
        )
        whole = None if inner is route.app else RouteDeclaration(under or "/")
        visit.door(route, whole, opens=opens)
        return opens
    path = f"{prefix}{getattr(route, 'path', '')}" or "/"
    if fastapi.is_included(route):
        return _walk_included(route, prefix, visit, ancestry, top=True)
    if fastapi.is_dispatched_as_itself(route):
        declaration = _dependant_declaration(route, route, path, router)
        visit.contextual(route, None, declaration, router)
        return declaration.anonymous
    declarations = (
        [_dependant_declaration(route, route, path, router)]
        if fastapi.is_websocket_route(route)
        else _declarations(route, path, ancestry)
    )
    visit.route(route, "handle", path, declarations)
    return any(declaration.anonymous for declaration in declarations)


def _walk_included(
    included: Any,  # noqa: ANN401
    prefix: str,
    visit: _Visitor,
    ancestry: frozenset[int],
    *,
    top: bool,
) -> bool:
    """Walk what FastAPI dispatches to through an included router.

    A `top` include, one a router holds itself, is walked with its
    frontend routes.
    """
    visit.included(included, prefix, top=top)
    router = fastapi.router_of(included)
    opens = False
    for candidate in fastapi.candidates(included, top=top):
        opens |= _walk_candidate(candidate, prefix, visit, ancestry, router)
    return opens


def _walk_candidate(
    candidate: Any,  # noqa: ANN401
    prefix: str,
    visit: _Visitor,
    ancestry: frozenset[int],
    router: Any,  # noqa: ANN401
) -> bool:
    """Walk one context FastAPI built for an include of `router`, or an include within it."""
    if fastapi.is_included(candidate):
        return _walk_included(candidate, prefix, visit, ancestry, top=False)
    copy = fastapi.copy_of(candidate)
    if copy is not None:
        return _walk_route(copy, prefix, visit, ancestry, router)
    path = f"{prefix}{fastapi.path_of(candidate)}" or "/"
    route = fastapi.original_of(candidate)
    declaration = _dependant_declaration(candidate, route, path, router)
    visit.contextual(route, candidate, declaration, router)
    return declaration.anonymous


def _walk_default(router: Router, prefix: str, visit: _Visitor) -> None:
    """Walk a router's default, unless it is the router's own `404`."""
    default = router.default
    if (
        getattr(default, "__func__", None) is Router.not_found
        and getattr(default, "__self__", None) is router
    ):
        return
    visit.route(router, "default", prefix or "/", [])


def _inner_router(
    app: Any,  # noqa: ANN401
) -> tuple[Router | None, Starlette | None]:
    """Return the Starlette router an app routes with, and the Starlette app holding it.

    What wraps the app is looked through, and a bound `Router.app` reads
    as its router. Only a router of Starlette's own class is read, and an
    app's router when the app is a Starlette app. Anything else is not
    read.
    """
    seen: set[int] = set()
    while app is not None and id(app) not in seen:
        seen.add(id(app))
        owner = getattr(app, "__self__", None)
        if getattr(app, "__name__", None) == "app" and type(owner) in _ROUTERS:
            return owner, None
        if type(app) in _ROUTERS:
            return app, None
        if isinstance(app, Starlette):
            router = app.router
            return (router if type(router) in _ROUTERS else None), app
        if isinstance(app, BaseRoute | Router):
            return None, None
        app = getattr(app, "app", None)
    return None, None


def _declarations(
    route: Any,  # noqa: ANN401
    path: str,
    ancestry: frozenset[int],
) -> list[RouteDeclaration]:
    """Return what a route declares, one declaration per method set.

    A function endpoint declares the scopes its `@Authenticated` names, for
    the methods its route answers. An `HTTPEndpoint` declares each of its
    methods on its own. Any other route is authenticated. A route running
    checks of its own before its endpoint declares them on every method.
    """
    if not isinstance(route, Route | WebSocketRoute):
        return [RouteDeclaration(path)]
    endpoint = route.endpoint
    own_checks = _runs_own_checks(route, ancestry)
    if isinstance(route, WebSocketRoute):
        return [
            RouteDeclaration(
                path, scopes=_scopes(endpoint), own_checks=own_checks
            )
        ]
    methods = frozenset(route.methods) if route.methods else None
    if isinstance(endpoint, type) and issubclass(endpoint, HTTPEndpoint):
        return _endpoint_declarations(
            endpoint, path, methods, own_checks=own_checks
        )
    return [
        _endpoint_declaration(endpoint, path, methods, own_checks=own_checks)
    ]


def _runs_own_checks(
    route: Route | WebSocketRoute, ancestry: frozenset[int]
) -> bool:
    """Return whether a route runs checks of its own before its endpoint.

    Middleware on the route is one, except the body limit `max_body_size`
    adds. A route whose endpoint is a router runs the checks the routes of
    that router declare.
    """
    app = route.app
    while isinstance(app, RequestBodyLimitMiddleware):
        app = app.app
    if app is not route.endpoint and not inspect.isfunction(app):
        return True
    inner = _inner_router(route.endpoint)[0]
    if inner is None:
        return False
    listing = _Listing()
    _walk_router(inner, "", listing, ancestry)
    return any(declaration.own_checks for declaration in listing.found)


def _mount_runs_checks(mount: Mount | Host) -> bool:
    """Return whether a mount or a host runs checks before the routes under it.

    Middleware on it is one, except the body limit `max_body_size` adds
    and grelmicro's own, and so is middleware the app it serves declares.
    An app the walk cannot read runs checks of its own.
    """
    app = mount.app
    seen: set[int] = set()
    while not isinstance(app, Starlette | BaseRoute | Router):
        inner = getattr(app, "app", None)
        if inner is None or not isinstance(app, _PASSIVE) or id(app) in seen:
            return True
        seen.add(id(app))
        app = inner
    return isinstance(app, Starlette) and any(
        not (isinstance(cls, type) and issubclass(cls, _PASSIVE))
        for cls in (
            getattr(middleware, "cls", None)
            for middleware in app.user_middleware
        )
    )


def _authenticates(app: Starlette) -> bool:
    """Return whether an app runs Starlette's authentication before its routes."""
    return any(
        isinstance(cls, type) and issubclass(cls, AuthenticationMiddleware)
        for cls in (
            getattr(middleware, "cls", None)
            for middleware in app.user_middleware
        )
    )


def _router_runs_checks(router: Router) -> bool:
    """Return whether a router runs middleware of its own before its routes.

    The body limit `max_body_size` adds and grelmicro's own are not.
    """
    held = router.__dict__.get(_HELD)
    app: Any = (
        router.middleware_stack
        if held is None or held.stack is None
        else held.stack
    )
    while app is not None and app != router.app:
        if not isinstance(app, _PASSIVE):
            return True
        app = getattr(app, "app", None)
    return False


def _checked(
    declarations: list[RouteDeclaration], *, checks: bool
) -> list[RouteDeclaration]:
    """Return `declarations`, each checked above when `checks`."""
    if not checks:
        return declarations
    return [
        replace(declaration, checked_above=True) for declaration in declarations
    ]


def _endpoint_declarations(
    endpoint: type[HTTPEndpoint],
    path: str,
    methods: frozenset[str] | None,
    *,
    own_checks: bool,
) -> list[RouteDeclaration]:
    """Return what each method of an `HTTPEndpoint` declares, grouped by scopes.

    `HEAD` is answered by `get` when the class has no `head`, as the
    endpoint dispatches it. A method the class does not answer is left to
    the route's own gate.
    """
    grouped: dict[object, tuple[object, set[str]]] = {}
    for method in methods or _ENDPOINT_METHODS:
        name = method.lower()
        if method == "HEAD" and getattr(endpoint, "head", None) is None:
            name = "get"
        handler = getattr(endpoint, name, None)
        if handler is None:
            continue
        marks = _marks(handler)
        grouped.setdefault(marks, (handler, set()))[1].add(method)
    return [
        _endpoint_declaration(
            handler, path, frozenset(answered), own_checks=own_checks
        )
        for handler, answered in sorted(
            grouped.values(), key=lambda item: sorted(item[1])
        )
    ]


def _marks(target: object) -> tuple[object, ...]:
    """Return what a Starlette endpoint declares, to group methods declaring alike."""
    return (
        _scopes(target),
        declared_scopes(target) is not None,
        is_anonymous_declaration(target),
        declared_cache(target),
        declares_shared(target),
        declares_precondition_required(target),
        declares_rate_limit(target),
        declared_idempotency(target),
    )


def _endpoint_declaration(
    endpoint: object,
    path: str,
    methods: frozenset[str] | None,
    *,
    own_checks: bool,
) -> RouteDeclaration:
    """Return what one Starlette endpoint declares through its decorators.

    `@Authenticated` names its scopes, `@Anonymous()` serves it without a
    credential, `@CachedResponse(...)` caches it, `@ConditionalRequired()`
    requires a precondition, `@Idempotent(...)` takes an idempotency key,
    and `@RateLimited(...)` is a rate limit and a check of its own.

    Raises:
        TypeError: If the endpoint declares `@Anonymous()` and
            `@Authenticated`, naming it.
    """
    rate_limited = declares_rate_limit(endpoint)
    idempotency = declared_idempotency(endpoint)
    declaration = RouteDeclaration(
        path,
        methods=methods,
        anonymous=is_anonymous_declaration(endpoint),
        scopes=_scopes(endpoint),
        own_checks=own_checks or rate_limited,
        cache=declared_cache(endpoint),
        shared=declares_shared(endpoint),
        precondition_required=declares_precondition_required(endpoint),
        rate_limited=rate_limited,
        idempotent=idempotency is not None,
        idempotency_key_required=idempotency is not None
        and idempotency.required,
    )
    if declaration.anonymous and declared_scopes(endpoint) is not None:
        refuse_anonymous_caller(declaration)
    return declaration


def _scopes(target: object) -> frozenset[str]:
    """Return the scopes an `@Authenticated` on `target` requires."""
    return frozenset(declared_scopes(target) or ())


def _dependant_declaration(
    owner: Any,  # noqa: ANN401
    route: Any,  # noqa: ANN401
    path: str,
    router: Any,  # noqa: ANN401
) -> RouteDeclaration:
    """Return what a FastAPI route declares through the dependencies it runs.

    See `_read_dependant`.
    """
    return _read_dependant(owner, route, path, router)[0]


def _read_dependant(
    owner: Any,  # noqa: ANN401
    route: Any,  # noqa: ANN401
    path: str,
    router: Any,  # noqa: ANN401
) -> tuple[RouteDeclaration, bool]:
    """Return what a FastAPI route declares, and whether it wrote its own cache.

    `owner` is the route, or the context an include dispatches it through,
    and `router` the router holding the route. It is anonymous when one of
    its own dependencies is `Anonymous()`, and requires the scopes of every
    `Security` around each dependency that requires the caller. Any other
    dependency is a check of its own, except `CachedResponse()` and
    `OptionalPrincipal`. A `CachedResponse()` written on the route is
    declared as it is, and one a router declares caches a read that runs
    no check of its own. `CachedResponse(shared=True)` written on a route
    declares `shared` on a route that requires a caller. A
    `ConditionalRequired` it runs declares `precondition_required`.
    `TransactionConnection` is a plain value, never a check of its own.

    Raises:
        TypeError: If the route declares `Anonymous()` and a dependency
            requiring the caller, naming it.
        ValueError: If a router or the app declares
            `CachedResponse(shared=True)`, or a route declaring it takes
            the caller as a parameter of its handler.
    """
    declared = owner.dependant.dependencies  # codespell:ignore
    above = {
        id(depends.dependency)
        for depends in getattr(router, "dependencies", ())
    }
    written = {
        id(dependency.call)
        for dependency in route.dependant.dependencies  # codespell:ignore
    } - above
    anonymous = any(
        is_anonymous_declaration(dependency.call) for dependency in declared
    )
    cache, kept_here, shared_here = _caches_of(declared, written, path, router)
    shared = False
    scopes: set[str] = set()
    own_checks = False
    caller = False
    precondition_required = False
    rate_limited = False
    pending = list(declared)
    while pending:
        dependency = pending.pop()
        call = dependency.call
        precondition_required = (
            precondition_required or declares_precondition_required(call)
        )
        rate_limited = rate_limited or declares_rate_limit(call)
        if declared_scopes(call) is not None:
            caller = True
            scopes.update(dependency.parent_oauth_scopes or ())
            scopes.update(dependency.own_oauth_scopes or ())
        elif not (
            is_anonymous_declaration(call)
            or declares_optional(call)
            or declared_cache(call) is not False
            or declared_idempotency(call) is not None
            or is_accessor(call)
        ):
            own_checks = True
            pending.extend(dependency.dependencies)
    methods = fastapi.methods_of(owner)
    idempotent, key_required = _idempotency_of(declared, written, methods)
    here = kept_here is not False
    if here:
        cache, shared = kept_here, shared_here
    elif own_checks or methods is None or not methods <= _READS:
        cache = False
    declaration = RouteDeclaration(
        path,
        methods=methods,
        anonymous=anonymous,
        scopes=frozenset(scopes),
        own_checks=own_checks,
        cache=cache,
        shared=shared,
        precondition_required=precondition_required,
        rate_limited=rate_limited,
        idempotent=idempotent,
        idempotency_key_required=key_required,
    )
    if anonymous and caller:
        refuse_anonymous_caller(declaration)
    if shared:
        _refuse_shared_reader(declaration, route)
    return declaration, here


_SAFE: Final = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods that take no idempotency key."""


def _idempotency_of(
    declared: Any,  # noqa: ANN401
    written: set[int],
    methods: frozenset[str] | None,
) -> tuple[bool, bool]:
    """Return whether a FastAPI route takes an idempotency key, and requires one.

    An `Idempotent()` written on the route holds as it is, so one on a
    route answering only safe methods is refused when it is gated. One a
    router or the app declares covers the writes under it and leaves the
    reads alone.
    """
    idempotent = False
    required = False
    for dependency in declared:
        call = dependency.call
        found = declared_idempotency(call)
        if found is None:
            continue
        if id(call) not in written and methods is not None and methods <= _SAFE:
            continue
        idempotent = True
        required = required or found.required
    return idempotent, required


def _caches_of(
    declared: Any,  # noqa: ANN401
    written: set[int],
    path: str,
    router: Any,  # noqa: ANN401
) -> tuple[bool | timedelta, bool | timedelta, bool]:
    """Return the cache a router declares, the one the route writes, and whether it is shared.

    Raises:
        ValueError: If a router or the app declares
            `CachedResponse(shared=True)`.
    """
    cache: bool | timedelta = False
    kept_here: bool | timedelta = False
    shared_here = False
    for dependency in declared:
        call = dependency.call
        kept = declared_cache(call)
        if kept is False:
            continue
        if id(call) in written:
            kept_here, shared_here = kept, declares_shared(call)
        elif declares_shared(call):
            _refuse_shared_above(path, router)
        else:
            cache = kept
    return cache, kept_here, shared_here


def _refuse_shared_above(path: str, router: Any) -> None:  # noqa: ANN401
    """Refuse `CachedResponse(shared=True)` a router or the app declares.

    Raises:
        ValueError: Always, naming the route under it and the router's
            prefix.
    """
    prefix = getattr(router, "prefix", "")
    under = f" with the prefix {prefix!r}" if prefix else ""
    msg = (
        f"A router{under} declares CachedResponse(shared=True) over {path}. "
        f"Only a route may say its own response is the same for every "
        f"caller it admits. Declare CachedResponse() on the router, and "
        f"CachedResponse(shared=True) on each route it holds for."
    )
    raise ValueError(msg)


def _refuse_shared_reader(declaration: RouteDeclaration, route: Any) -> None:  # noqa: ANN401
    """Refuse a shared route whose handler takes the caller as a parameter.

    Raises:
        ValueError: If a parameter of the handler is `CurrentPrincipal`,
            `OptionalPrincipal`, `Claims`, `CurrentToken` or one annotated
            with `Authenticated()`, naming the route and the parameter.
    """
    for dependency in route.dependant.dependencies:  # codespell:ignore
        call = dependency.call
        if dependency.name is None or not (
            declared_scopes(call) is not None or declares_optional(call)
        ):
            continue
        msg = (
            f"{route_name(declaration)} declares CachedResponse(shared=True) "
            f"and its handler takes the caller as {dependency.name!r}, so "
            f"every caller would be handed the first caller's response. "
            f"Cache per caller with @cached keyed by the caller, or remove "
            f"CachedResponse()."
        )
        raise ValueError(msg)


class _Listing:
    """Collects every declaration a walk finds.

    `checks` says the routes it takes sit under checks of their own, such
    as middleware on a mount around them.
    """

    def __init__(self, *, checks: bool = False) -> None:
        """Start with none."""
        self.found: list[RouteDeclaration] = []
        self._mounts: list[int] = []
        self.checks = checks

    def _under(self, *, checks: bool) -> Self:
        """Return what lists the routes under further checks, into the same list."""
        if not checks or self.checks:
            return self
        under = copy.copy(self)
        under.checks = True
        return under

    def router(self, router: Router, prefix: str) -> Self:  # noqa: ARG002
        """Return what lists the router's routes, under its authentication if any."""
        return self._under(checks=_router_runs_checks(router))

    def mount(
        self,
        mount: Mount | Host,
        prefix: str,  # noqa: ARG002
    ) -> Self:
        """Keep the place of a mount, and return what lists what is under it."""
        self._mounts.append(len(self.found))
        return self._under(checks=_mount_runs_checks(mount))

    def door(
        self,
        mount: Mount | Host,
        whole: RouteDeclaration | None,
        *,
        opens: bool,
    ) -> None:
        """List what a mount is gated as a whole with, unless a route under it opens it."""
        place = self._mounts.pop()
        if whole is not None and not opens:
            whole = replace(whole, own_checks=_mount_runs_checks(mount))
            self.found.insert(place, *_checked([whole], checks=self.checks))

    def app(self, app: Starlette, prefix: str) -> None:
        """List nothing for an app, whose router is listed on its own."""

    def route(
        self,
        owner: Any,  # noqa: ANN401, ARG002
        attribute: str,  # noqa: ARG002
        path: str,
        declarations: list[RouteDeclaration],
    ) -> None:
        """List what one route declares, or the default a router answers with."""
        self.found.extend(
            _checked(
                declarations or [RouteDeclaration(path)], checks=self.checks
            )
        )

    def included(
        self,
        included: Any,  # noqa: ANN401
        prefix: str,
        *,
        top: bool,
    ) -> None:
        """List nothing for an include, whose routes are listed on their own."""

    def contextual(
        self,
        route: Any,  # noqa: ANN401, ARG002
        context: Any,  # noqa: ANN401, ARG002
        declaration: RouteDeclaration,
        router: Any,  # noqa: ANN401, ARG002
    ) -> None:
        """List what a FastAPI route declares where it is dispatched."""
        self.found.extend(_checked([declaration], checks=self.checks))


class _Beneath(_Listing):
    """Collects what a mount brings up to date before its door, beside the declarations.

    Each router under it, and each include a router holds, that a walk
    gated, by identity.
    """

    def __init__(self) -> None:
        """Start with none."""
        super().__init__()
        self.refreshes: dict[int, Callable[[], object]] = {}

    def router(self, router: Router, prefix: str) -> Self:
        """Keep what refreshes `router`, once gated."""
        self._keep(router)
        return super().router(router, prefix)

    def included(
        self,
        included: Any,  # noqa: ANN401
        prefix: str,  # noqa: ARG002
        *,
        top: bool,
    ) -> None:
        """Keep what refreshes an include a router holds, once gated."""
        if top:
            self._keep(included)

    def _keep(self, owner: Any) -> None:  # noqa: ANN401
        """Keep what refreshes `owner`, if a walk gated it."""
        held = owner.__dict__.get(_HELD)
        if held is not None and held.refresh is not None:
            self.refreshes[id(owner)] = held.refresh


class _Transactions(_Listing):
    """Collects each route beside what declares its dependencies, and the mounts no walk enters.

    Each entry is the route's declaration, the route or the include context
    FastAPI dispatches it through, and the route itself.
    """

    def __init__(self, *, checks: bool = False) -> None:
        """Start with none."""
        super().__init__(checks=checks)
        self.routes: list[tuple[RouteDeclaration, Any, Any]] = []
        self.mounts: list[tuple[str, frozenset[str] | None]] = []

    def mount(self, mount: Mount | Host, prefix: str) -> Self:
        """Keep the path of a mount whose app no walk enters, and the methods it answers."""
        if _inner_router(mount.app)[0] is None:
            self.mounts.append(
                (
                    f"{prefix}{mount.path}"
                    if isinstance(mount, Mount)
                    else prefix,
                    _mount_methods(mount.app),
                )
            )
        return super().mount(mount, prefix)

    def route(
        self,
        owner: Any,  # noqa: ANN401
        attribute: str,
        path: str,
        declarations: list[RouteDeclaration],
    ) -> None:
        """Keep each declaration of a route beside the route."""
        before = len(self.found)
        super().route(owner, attribute, path, declarations)
        self.routes.extend(
            (declaration, owner, owner) for declaration in self.found[before:]
        )

    def contextual(
        self,
        route: Any,  # noqa: ANN401
        context: Any,  # noqa: ANN401
        declaration: RouteDeclaration,
        router: Any,  # noqa: ANN401
    ) -> None:
        """Keep a FastAPI route beside the context it is dispatched through."""
        before = len(self.found)
        super().contextual(route, context, declaration, router)
        self.routes.extend(
            (found, context if context is not None else route, route)
            for found in self.found[before:]
        )


_STATIC_METHODS: Final = frozenset({"GET", "HEAD"})
"""The methods Starlette's static files answer. Every other one gets `405`."""


def _mount_methods(app: Any) -> frozenset[str] | None:  # noqa: ANN401
    """Return the methods a mounted app answers, or None for any."""
    from starlette.staticfiles import StaticFiles  # noqa: PLC0415

    return _STATIC_METHODS if isinstance(app, StaticFiles) else None


def transaction_routes(
    app: Starlette,
) -> tuple[
    list[tuple[RouteDeclaration, Any, Any]],
    list[tuple[str, frozenset[str] | None]],
]:
    """Return each route of `app` beside what dispatches it, and the mounts no walk enters."""
    listing = _Transactions(checks=_app_runs_checks(app))
    _walk_router(app.router, "", listing, frozenset())
    return listing.routes, listing.mounts


def declarations_of(app: Starlette) -> list[RouteDeclaration]:
    """Return what every route of `app` declares, walked as the gates are.

    Starlette's authentication on the app is a check of their own for every
    route.
    """
    listing = _Listing(checks=_app_runs_checks(app))
    _walk_router(app.router, "", listing, frozenset())
    return listing.found


def shadowed_routes(app: Starlette) -> frozenset[tuple[str, str]]:
    """Return each anonymous route the router serves with another route, by path and method.

    Each route declaring `anonymous` is asked with a URL of its own, whose
    parameters avoid the literal paths other routes are declared with, and
    matched as the app's router matches it. When the router serves that
    URL with a route declared before it, the anonymous route is named with
    its declared path and the method. So is one declared after a route of
    the same path that takes the same method. A route no sample fits, or
    one whose URL the router routes nowhere, is not named.

    Only `grelmicro check`, `micro.describe(app)` and the OpenAPI schema
    read it. Every request is decided by the gate of the route the router
    dispatched it to.
    """
    found: set[tuple[str, str]] = set()
    declarations = declarations_of(app)
    for index, declaration in enumerate(declarations):
        if not declaration.anonymous:
            continue
        sample = _sample_url(declaration.path)
        if sample is None:
            continue
        expected = path_format(declaration.path)
        earlier = {
            method
            for before in declarations[:index]
            if path_format(before.path) == expected
            for method in before.methods or ()
        }
        for method in declaration.methods or ():
            if method in earlier:
                found.add((declaration.path, method))
                continue
            reached = starlette_route(
                app.router,
                {"type": "http", "method": method, "headers": []},
                "",
                sample,
                None,
                mounted=_unread,
                reach=True,
            )
            if reached is not None and reached != expected:
                found.add((declaration.path, method))
    return frozenset(found)


def _unread(_scope: Scope, _app: object, _entered: Scope | None, /) -> None:
    """Read no route of a mounted app of another framework."""


_SAMPLES: Final = {
    "str": "grelmicro-probe",
    "path": "grelmicro/probe",
    "int": "40961257",
    "float": "4096.1257",
    "uuid": "00000000-0000-4000-8000-00000c0ffee0",
}
"""A value for each converter that no literal route is likely declared with."""

_FALLBACK_SAMPLES: Final = (
    "4096-12-31",
    "4096-12-31T23:59:59",
    "grelmicro",
    "4096",
    "g",
)
"""Values tried for a converter the app registered itself."""


def _sample_url(template: str) -> str | None:
    """Return a URL of this route whose parameters avoid literal paths.

    Each value is one the parameter's converter accepts. `None` when no
    sample fits a converter the app registered itself.
    """
    pieces: list[str] = []
    last = 0
    for match in ROUTE_PARAMETER.finditer(template):
        name = match.group(2) or "str"
        regex = CONVERTOR_TYPES[name].regex
        candidates = (
            _SAMPLES.get(name),
            *_SAMPLES.values(),
            *_FALLBACK_SAMPLES,
        )
        value = next(
            (
                candidate
                for candidate in candidates
                if candidate is not None and re.fullmatch(regex, candidate)
            ),
            None,
        )
        if value is None:
            return None
        pieces.extend((template[last : match.start()], value))
        last = match.end()
    pieces.append(template[last:])
    return "".join(pieces)


def _app_runs_checks(app: object) -> bool:
    """Return whether Starlette's authentication runs before every route of `app`."""
    return isinstance(app, AuthenticationMiddleware) or (
        isinstance(app, Starlette) and _authenticates(app)
    )


class _Held:
    """What a router, a mount or a host was gated with, and what it held then.

    `within` is each mount it sits under, `refresh` what brings a router
    or an include up to date, and a mount's `beneath` each refresh it calls
    before its door lets a request through. `checked` is each path it
    sits under checks of their own at, and a router's `stack` is what it
    ran before it was gated.
    """

    __slots__ = (
        "app",
        "beneath",
        "checked",
        "default",
        "door",
        "gates",
        "handle",
        "prefixes",
        "refresh",
        "router",
        "routes",
        "shut",
        "size",
        "stack",
        "within",
    )

    def __init__(self, handle: Any) -> None:  # noqa: ANN401
        """Hold nothing yet, keeping the `handle` it dispatched with."""
        self.gates: list[Gate] = []
        self.prefixes: list[str] = []
        self.within: list[_Held] = []
        self.beneath: dict[int, Callable[[], object]] = {}
        self.refresh: Callable[[], object] | None = None
        self.handle = handle
        self.door: Any = None
        self.shut: Any = None
        self.routes: Any = None
        self.size = 0
        self.default: Any = None
        self.app: Any = None
        self.router: Any = None
        self.checked: set[str] = set()
        self.stack: Any = None

    def settle(self, *, opens: bool) -> None:
        """Let a mount's requests through ungated while `opens`, and refuse them otherwise."""
        self.door = self.handle if opens or self.shut is None else self.shut


class _Gating:
    """Wraps what each route dispatches to with its gates, and holds each router."""

    def __init__(
        self,
        gates: list[Gate],
        within: Iterable[_Held] = (),
        *,
        checks: bool = False,
    ) -> None:
        """Gate with every gate in `gates`, the first wrapping and the others counting.

        `within` is each mount the routes sit under, and `checks` says they
        sit under checks of their own.
        """
        self.gates = gates
        self.within = tuple(within)
        self.checks = checks

    @classmethod
    def of(cls, held: _Held, prefix: str | None = None) -> _Gating:
        """Return what gates again the routes `held` holds, at `prefix` or anywhere."""
        checks = (
            prefix in held.checked if prefix is not None else bool(held.checked)
        )
        return cls(held.gates, held.within, checks=checks)

    def _hold(self, owner: Any, prefix: str) -> tuple[_Held, bool]:  # noqa: ANN401
        """Return what `owner` is held with, and whether it was held just now."""
        held = owner.__dict__.get(_HELD)
        new = held is None
        if held is None:
            held = owner.__dict__[_HELD] = _Held(getattr(owner, "handle", None))
        for gate in self.gates:
            if all(gate is not known for known in held.gates):
                held.gates.append(gate)
        if prefix not in held.prefixes:
            held.prefixes.append(prefix)
        held.within.extend(
            mount for mount in self.within if mount not in held.within
        )
        if self.checks:
            held.checked.add(prefix)
        return held, new

    def _beneath(self, owner: Any, refresh: Callable[[], object]) -> None:  # noqa: ANN401
        """Have each mount the routes sit under call `refresh` for `owner` before its door."""
        for mount in self.within:
            mount.beneath[id(owner)] = refresh

    def settle(self) -> None:
        """Open the door of each mount the routes sit under while a route under it is anonymous.

        Each mount refreshes before its door what is under it now.
        """
        for mount in self.within:
            inner = _inner_router(mount.app)[0]
            beneath = _Beneath()
            opens = inner is not None and _walk_router(
                inner, "", beneath, frozenset()
            )
            mount.beneath = beneath.refreshes
            mount.settle(opens=opens)

    def _gated(
        self,
        app: ASGIApp,
        declarations: list[RouteDeclaration],
        name: Callable[[Scope], str],
        *,
        door: bool = False,
    ) -> ASGIApp:
        """Return `app` gated by every gate, its refusals named by `name`.

        A door runs no lane.
        """
        declarations = _checked(declarations, checks=self.checks)
        for gate in self.gates:
            app = gate(app, *declarations, name=name, door=door)
        return app

    def router(self, router: Router, prefix: str) -> _Gating:
        """Hold `router`, checking its route list and its default on each request.

        Returns what gates its routes, under its authentication if any.
        """
        held, _ = self._hold(router, prefix)
        held.routes = _own_routes(router)
        held.size = len(held.routes)
        held.default = router.default
        if isinstance(router, fastapi.ROUTERS):
            low = fastapi.low_priority_routes(router)
            if not isinstance(low, _GatedRoutes):
                fastapi.gate_low_priority(router, _GatedRoutes(low, router))
        refresh = held.refresh
        if refresh is None:
            refresh = held.refresh = functools.partial(_refresh, router, held)
            held.stack = router.middleware_stack
            router.middleware_stack = _guarded_router(  # type: ignore[assignment]
                router, held, router.middleware_stack
            )
        self._beneath(router, refresh)
        if self.checks or not _router_runs_checks(router):
            return self
        return _Gating(self.gates, self.within, checks=True)

    def mount(self, mount: Mount | Host, prefix: str) -> _Gating:
        """Hold `mount`, and return what gates the routes under it, refreshed anew."""
        held, _ = self._hold(mount, prefix)
        held.beneath = {}
        return _Gating(
            self.gates,
            (*self.within, held),
            checks=self.checks or _mount_runs_checks(mount),
        )

    def door(
        self,
        mount: Mount | Host,
        whole: RouteDeclaration | None,
        *,
        opens: bool,
    ) -> None:
        """Gate `mount` as a whole with `whole`, if any, checking its app on each request.

        Its door lets a request through ungated while `opens`.
        """
        held: _Held = mount.__dict__[_HELD]
        if held.app is not mount.app:
            held.app = mount.app
            held.shut = None
            mount.handle = _guarded_mount(mount, held)  # type: ignore[method-assign,assignment]  # ty: ignore[invalid-assignment]
        if whole is not None:
            held.shut = self._gated(
                held.shut or held.handle,
                [replace(whole, own_checks=_mount_runs_checks(mount))],
                _UNDER_MOUNTS,
                door=_inner_router(mount.app)[0] is not None,
            )
        held.settle(opens=opens)

    def app(self, app: Starlette, prefix: str) -> None:
        """Hold a mounted Starlette app, gating the router it builds its stack with.

        A stack the app built before it was held is dropped, so its next
        request builds one with the router this walk gated.
        """
        held, new = self._hold(app, prefix)
        held.router = app.router
        if not new:
            return
        app.middleware_stack = None
        build = app.build_middleware_stack

        def build_middleware_stack() -> ASGIApp:
            if app.router is not held.router:
                for under in tuple(held.prefixes):
                    _walk_router(
                        app.router, under, _Gating.of(held, under), frozenset()
                    )
                _Gating.of(held).settle()
                held.router = app.router
            return build()

        app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]

    def route(
        self,
        owner: Any,  # noqa: ANN401
        attribute: str,
        path: str,
        declarations: list[RouteDeclaration],
    ) -> None:
        """Wrap `owner.attribute` with the gate its declarations ask for.

        Each declaration is handed to every gate at every path the route
        sits under, and the route is wrapped once. A refusal names the
        route by its own path under the mounts the request came through.

        Raises:
            ValueError: If a Starlette endpoint declares
                `@CachedResponse()` that is not `shared` and requires a
                caller, on an app with authentication.
        """
        own = getattr(owner, "path", "") if attribute == "handle" else ""
        if not all(isinstance(gate, OpenGate) for gate in self.gates):
            for declaration in declarations:
                refuse_unshared_cache(declaration)
        setattr(
            owner,
            attribute,
            self._gated(
                getattr(owner, attribute),
                declarations or [RouteDeclaration(path)],
                functools.partial(_path_under_mounts, own),
            ),
        )
        if attribute == "default":
            owner.__dict__[_HELD].default = owner.default

    def included(
        self,
        included: Any,  # noqa: ANN401
        prefix: str,
        *,
        top: bool,
    ) -> None:
        """Hold an include, gating each list of contexts FastAPI builds for it later.

        A mount it sits under brings a `top` include up to date before its
        door lets a request through.
        """
        held, new = self._hold(included, prefix)
        if new:
            held.router = fastapi.router_of(included)
            fastapi.watch(
                included,
                top=top,
                changed=functools.partial(_regate_candidates, held),
            )
        if top:
            refresh = held.refresh
            if refresh is None:
                refresh = held.refresh = fastapi.track(included)
            self._beneath(included, refresh)

    def contextual(
        self,
        route: Any,  # noqa: ANN401
        context: Any,  # noqa: ANN401
        declaration: RouteDeclaration,
        router: Any,  # noqa: ANN401
    ) -> None:
        """Gate a FastAPI route of `router` where it is dispatched, directly or through `context`.

        The route dispatches each request to the gated handler of the
        context FastAPI routed it through, or of the route itself. A
        refusal names the route by its own path, under the root path the
        request arrived at, as the access log does.

        Raises:
            ValueError: If the route writes a `CachedResponse()` that is not
                `shared` and requires a caller, so a request carrying its
                credential would never be answered from the cache. An app
                without authentication requires no caller, and neither does
                a path every app's `exclude` names.
        """
        owner = route if context is None else context
        if (
            declaration.cache is not False
            and not declaration.anonymous
            and not declaration.shared
            and _gated_at(self.gates, declaration.path)
            and _read_dependant(owner, route, declaration.path, router)[1]
        ):
            refuse_unshared_cache(declaration)
        held, new = self._hold(route, "")
        held.router = router
        if new:
            route.handle = _chosen(route, held)
        if context is not None:
            fastapi.dispatch_late(context, route)
        owner.__dict__[_TARGET] = self._gated(
            owner.__dict__.get(_TARGET, held.handle),
            [declaration],
            functools.partial(_route_under_root, _own_path(route, context)),
        )


def _gated_at(gates: Iterable[Gate], path: str) -> bool:
    """Return whether one of `gates` reads a credential at `path`.

    An app without authentication reads none, and an app reads none on a
    path its `exclude` names. A gate of another kind is taken to read one.
    """
    template = path_format(path)
    return any(
        not isinstance(gate, OpenGate)
        and (
            not isinstance(gate, RouteGate)
            or selects(template, include=(), exclude=gate.policy.exclude)
        )
        for gate in gates
    )


def gate_routes(app: Starlette, gate: Gate) -> None:
    """Wrap every route of `app` with its gate, and gate what lands later.

    The app refuses to build its middleware stack, and so to start, once
    its router is not the one gated here.

    Raises:
        RuntimeError: When the app builds its stack with another router.
    """
    router = app.router
    checks = _app_runs_checks(app)
    _walk_router(router, "", _Gating([gate], checks=checks), frozenset())
    build = app.build_middleware_stack

    def build_middleware_stack() -> ASGIApp:
        nonlocal checks
        if app.router is not router:
            msg = (
                "The app's router was replaced after micro.install(app), so "
                "its routes carry no authentication gate. Call "
                "micro.install(app) once the router is the one the app "
                "serves with."
            )
            raise RuntimeError(msg)
        if _app_runs_checks(app) and not checks:
            checks = True
            _walk_router(router, "", _Gating([gate], checks=True), frozenset())
        return build()

    app.build_middleware_stack = build_middleware_stack  # type: ignore[method-assign]


def _path_under_mounts(own: str, scope: Scope) -> str:
    """Return the route the request reached.

    On an installed app, the route its route reader names, as the request
    span names it. Otherwise the route's own path, under the mounts the
    request came through.
    """
    return read_route(scope) or f"{scope.get(_PREFIX_KEY, '')}{own}" or "/"


_UNDER_MOUNTS: Final = functools.partial(_path_under_mounts, "")
"""Names a mount's refusal by the mounts the request came through."""


def _route_under_root(own: str, scope: Scope) -> str:
    """Return the route the request reached.

    On an installed app, the route its route reader names, as the request
    span names it. Otherwise the route's own template under the root path.
    """
    return read_route(scope) or template_under_root(own, scope)


def _regate(owner: Any, held: _Held) -> None:  # noqa: ANN401
    """Gate again what `owner` holds now, at every path it sits under."""
    for prefix in tuple(held.prefixes):
        gating = _Gating.of(held, prefix)
        if isinstance(owner, Router):
            _walk_router(owner, prefix, gating, frozenset())
        else:
            _walk_route(owner, prefix, gating, frozenset(), None)
    _Gating.of(held).settle()


def _refresh(router: Router, held: _Held) -> None:
    """Gate again what a router holds, once its route list or its default is not the one gated.

    A route taken out of the list settles the doors of the mounts it sits
    under.
    """
    if router.routes is not held.routes or router.default is not held.default:
        _regate(router, held)
    elif len(router.routes) != held.size:
        held.size = len(router.routes)
        _Gating.of(held).settle()


def _guarded_router(router: Router, held: _Held, stack: ASGIApp) -> ASGIApp:
    """Return `stack`, run once the router's route list and default are the ones gated."""

    def guarded(scope: Scope, receive: Receive, send: Send) -> Awaitable[None]:
        _refresh(router, held)
        return stack(scope, receive, send)

    return guarded


def _guarded_mount(mount: Mount | Host, held: _Held) -> ASGIApp:
    """Return what the mount dispatches to, once its app is the one gated.

    A door brings what is under the mount up to date first, so it opens
    once a route under it is anonymous and shuts once none is. A mount adds its path to
    the ones the request came through, which a refusal names its route by.
    """
    own = mount.path if isinstance(mount, Mount) else ""

    def guarded(scope: Scope, receive: Receive, send: Send) -> Awaitable[None]:
        if mount.app is not held.app:
            _regate(mount, held)
            return mount.handle(scope, receive, send)
        if held.shut is not None and scope.get(fastapi.FRESH_KEY) is not True:
            for refresh in tuple(held.beneath.values()):
                refresh()
            scope[fastapi.FRESH_KEY] = True
        if own:
            scope[_PREFIX_KEY] = f"{scope.get(_PREFIX_KEY, '')}{own}"
        return held.door(scope, receive, send)

    return guarded


def _regate_candidates(held: _Held, found: list[Any]) -> None:
    """Gate the contexts FastAPI built anew for an include, at every path it sits under."""
    for prefix in tuple(held.prefixes):
        gating = _Gating.of(held, prefix)
        for candidate in found:
            _walk_candidate(candidate, prefix, gating, frozenset(), held.router)
    _Gating.of(held).settle()


def _chosen(route: Any, held: _Held) -> ASGIApp:  # noqa: ANN401
    """Return what a FastAPI route dispatches to: the gated handler of the request's context.

    That of the context FastAPI routed the request through, or of the
    route itself. One neither was gated for, reached from an app no walk
    gated, is gated where it is met, with no path above its own, and read
    with what the router holding it declares.
    """
    context_of = fastapi.context_of

    def chosen(scope: Scope, receive: Receive, send: Send) -> Awaitable[None]:
        context = context_of(scope, route)
        owner = route if context is None else context
        target = owner.__dict__.get(_TARGET)
        if target is None:
            path = _own_path(route, context) or "/"
            declaration = _dependant_declaration(
                owner, route, path, held.router
            )
            _Gating.of(held).contextual(
                route, context, declaration, held.router
            )
            target = owner.__dict__[_TARGET]
        return target(scope, receive, send)

    return chosen


def _own_path(route: Any, context: Any) -> str:  # noqa: ANN401
    """Return a FastAPI route's own path, under the include `context` dispatches it through."""
    return (
        getattr(route, "path", "")
        if context is None
        else fastapi.path_of(context)
    )


def _own_routes(router: Router) -> _GatedRoutes:
    """Return the router's route list, made one that gates what lands in it."""
    routes = router.routes
    if isinstance(routes, _GatedRoutes) and routes.owner is router:
        return routes
    owned = _GatedRoutes(routes, router)
    router.routes = owned
    return owned


class _GatedRoutes(list[Any]):
    """A router's routes, gating every route put into the list."""

    __slots__ = ("owner",)

    def __init__(self, routes: Iterable[Any], owner: Router) -> None:
        """Hold `routes` for the router `owner`, gating none of them yet."""
        super().__init__(routes)
        self.owner = owner

    def landed(self, routes: Iterable[Any]) -> None:
        """Gate `routes` at every path the router sits under."""
        owner = self.owner
        held: _Held = owner.__dict__[_HELD]
        for prefix in tuple(held.prefixes):
            gating = _Gating.of(held, prefix)
            for route in routes:
                _walk_route(
                    route, prefix, gating, frozenset({id(owner)}), owner
                )
        if self is held.routes:
            held.size = len(self)
        _Gating.of(held).settle()

    def append(self, route: Any) -> None:  # noqa: ANN401
        """Add a route at the end, gated."""
        super().append(route)
        self.landed((route,))

    def insert(self, index: SupportsIndex, route: Any) -> None:  # noqa: ANN401
        """Add a route at `index`, gated."""
        super().insert(index, route)
        self.landed((route,))

    def extend(self, routes: Iterable[Any]) -> None:
        """Add routes at the end, gated."""
        added = list(routes)
        super().extend(added)
        self.landed(added)

    def __iadd__(self, routes: Iterable[Any]) -> Self:  # type: ignore[misc]
        """Add routes at the end, gated."""
        added = list(routes)
        super().__iadd__(added)
        self.landed(added)
        return self

    def __setitem__(self, index: Any, value: Any) -> None:  # noqa: ANN401
        """Put a route, or routes for a slice, in place, gated."""
        added = list(value) if isinstance(index, slice) else [value]
        super().__setitem__(index, added if isinstance(index, slice) else value)
        self.landed(added)


def check_request_transactions(app: Starlette, components: Any) -> None:  # noqa: ANN401
    """Refuse routes a request transaction cannot hold, as `refuse_transaction_routes` says.

    Beside those, a FastAPI route that takes `TransactionConnection` is
    refused when no component runs it in a transaction, by path and
    method, when the endpoint or a dependency taking it is sync, and when
    a yield dependency with the default scope takes it, itself or through
    a dependency of its own.

    Raises:
        RuntimeError: Naming the route and the fix.
    """
    from grelmicro.http._transaction_checks import (  # noqa: PLC0415
        refuse_transaction_routes,
    )

    routes, mounts = transaction_routes(app)
    refuse_transaction_routes(
        [declaration for declaration, _, _ in routes],
        components,
        mounts=mounts,
        streaming=[
            declaration
            for declaration, _, route in routes
            if _declares_stream(route)
        ],
        framework=type(app).__name__,
    )
    for declaration, owner, _ in routes:
        _refuse_accessor_misuse(declaration, owner, components)


def _declares_stream(route: Any) -> bool:  # noqa: ANN401
    """Return whether a route declares a streaming response.

    An endpoint that yields streams, and so does one whose response class
    is a `StreamingResponse`.
    """
    from starlette.responses import StreamingResponse  # noqa: PLC0415

    endpoint = inspect.unwrap(
        getattr(route, "endpoint", None) or (lambda: None)
    )
    if inspect.isasyncgenfunction(endpoint) or inspect.isgeneratorfunction(
        endpoint
    ):
        return True
    response_class = getattr(route, "response_class", None)
    response_class = getattr(response_class, "value", response_class)
    return isinstance(response_class, type) and issubclass(
        response_class, StreamingResponse
    )


def _refuse_accessor_misuse(
    declaration: RouteDeclaration,
    owner: Any,  # noqa: ANN401
    components: Any,  # noqa: ANN401
) -> None:
    """Refuse a FastAPI route that takes the transaction connection where it cannot hold.

    Raises:
        RuntimeError: Naming the route and the fix.
    """
    from grelmicro.http._transaction_checks import (  # noqa: PLC0415
        uncovered,
    )

    root = getattr(owner, "dependant", None)  # codespell:ignore
    if root is None:
        return
    users = list(_accessor_users(root))
    if not users:
        return
    route = route_name(declaration)
    left = uncovered(declaration, components)
    if declaration.methods is None or left:
        methods = " ".join(sorted(left)) if left else "its requests"
        msg = (
            f"{route} takes TransactionConnection, and no IdempotentRequests "
            f"with a Postgres source covers {methods} there, so it would "
            f"have no transaction. Cover the route and its methods with "
            f"include= and methods=."
        )
        raise RuntimeError(msg)
    for user in users:
        call = inspect.unwrap(user.call)
        name = getattr(call, "__name__", repr(call))
        if not _runs_async(call):
            msg = (
                f"{route} takes TransactionConnection in {name}, which is "
                f"sync. The connection is asyncpg, so only an async function "
                f"can use it. Make {name} async."
            )
            raise RuntimeError(msg)
    for holder in _late_holders(root):
        call = inspect.unwrap(holder.call)
        name = getattr(call, "__name__", repr(call))
        msg = (
            f"{route} takes TransactionConnection in the yield dependency "
            f"{name}, or in a dependency below it, and its code after yield "
            f"runs after the commit, on a connection already back in the "
            f'pool. Declare it with Depends({name}, scope="function").'
        )
        raise RuntimeError(msg)


def _accessor_users(root: Any) -> Iterator[Any]:  # noqa: ANN401
    """Yield each dependency in a tree that takes the transaction connection itself."""
    pending = [root]
    while pending:
        current = pending.pop()
        if any(is_accessor(sub.call) for sub in current.dependencies):
            yield current
        pending.extend(
            sub for sub in current.dependencies if not is_accessor(sub.call)
        )


def _late_holders(root: Any) -> Iterator[Any]:  # noqa: ANN401
    """Yield each default-scope yield dependency the transaction connection sits under.

    Its code after `yield` runs after the response, so after the commit,
    whether it takes the connection itself or through a dependency of its
    own.
    """
    pending = list(root.dependencies)
    while pending:
        current = pending.pop()
        if is_accessor(current.call):
            continue
        if (
            _yields(inspect.unwrap(current.call))
            and getattr(current, "scope", None) != "function"
            and _takes_accessor(current)
        ):
            yield current
        pending.extend(current.dependencies)


def _yields(call: Any) -> bool:  # noqa: ANN401
    """Return whether calling `call` gives a generator, as a yield dependency does."""
    dunder = getattr(call, "__call__", None)  # noqa: B004
    return any(
        inspect.isasyncgenfunction(target)
        or inspect.isgeneratorfunction(target)
        for target in (call, dunder)
    )


def _takes_accessor(root: Any) -> bool:  # noqa: ANN401
    """Return whether the transaction connection sits anywhere under `root`."""
    return any(True for _ in _accessor_users(root))


def _runs_async(call: Any) -> bool:  # noqa: ANN401
    """Return whether calling `call` runs on the event loop."""
    if inspect.iscoroutinefunction(call) or inspect.isasyncgenfunction(call):
        return True
    dunder = getattr(call, "__call__", None)  # noqa: B004
    return inspect.iscoroutinefunction(dunder) or inspect.isasyncgenfunction(
        dunder
    )
