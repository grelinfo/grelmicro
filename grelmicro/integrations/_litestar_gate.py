"""The route gates and route declarations of the Litestar integration.

`grelmicro.integrations.litestar` loads this module when it gates an app's
handlers or lists what they declare.
"""

from __future__ import annotations

import functools
import re
from typing import TYPE_CHECKING, Any, Final

from litestar import Litestar

from grelmicro._paths import read_route
from grelmicro.http._authentication import (
    ANONYMOUS_OPT,
    METADATA_MARKER,
    refuse_anonymous_caller,
    template_under_root,
)
from grelmicro.http._conditional import declares_precondition_required
from grelmicro.http._gate import OpenGate
from grelmicro.http._requirement import declared_scopes
from grelmicro.http._route_marks import (
    IDEMPOTENT_OPT,
    RouteIdempotency,
    idempotency_in,
)
from grelmicro.http._routes import (
    RouteDeclaration,
    refuse_unshared_cache,
    route_name,
)
from grelmicro.http._transaction import is_accessor
from grelmicro.integrations._litestar_declare import (
    CACHE_OPT,
    cache_in,
    declares_rate_limit,
)
from grelmicro.integrations.litestar import (
    _require_router_internals,
    _trie_nodes,
)

if TYPE_CHECKING:
    from collections.abc import (
        Awaitable,
        Callable,
        MutableMapping,
        Sequence,
    )
    from datetime import timedelta

    from litestar.routes import BaseRoute

    from grelmicro.http import Gate

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "check_request_transactions",
    "declarations_of",
    "gate_handlers",
]


def gate_handlers(app: Litestar, gate: Gate) -> None:
    """Gate every handler Litestar's router dispatches to, as `install_route_gate` describes.

    Raises:
        RuntimeError: If the router lacks what this relies on, naming it.
        TypeError: If a declaration's `cache` is neither a boolean nor a
            `timedelta`.
        ValueError: If a declaration cannot hold, or a handler declares a
            `CachedResponse()` that is not `shared` and requires a caller on
            an app with authentication, naming its route.
    """
    gated: dict[int, tuple[Any, ASGIApp]] = {}
    declared: dict[tuple[int, str], RouteDeclaration] = {}

    def gated_for(asgi_app: Any, handler: Any, template: str) -> ASGIApp:  # noqa: ANN401
        """Return the gated app of one route's handler, gating it the first time."""
        known = gated.get(id(asgi_app))
        if known is not None:
            return known[1]
        key = (id(handler), template)
        if key not in declared:
            declared.update(
                ((id(found), path_format), declaration)
                for found, path_format, declaration in _handler_declarations(
                    app
                )
            )
        declaration = declared.get(key) or RouteDeclaration(template or "/")
        if (
            not isinstance(gate, OpenGate)
            and _from_above(handler, CACHE_OPT) is None
        ):
            refuse_unshared_cache(declaration)
        wrapped = gate(
            asgi_app,
            declaration,
            name=functools.partial(_gated_route, template or "/"),
        )
        gated[id(asgi_app)] = (asgi_app, wrapped)
        return wrapped

    _gate_router(app.asgi_router, gated_for)


def _gated_route(declared: str, scope: Scope) -> str:
    """Return the route a gate refused, as the app's route reader names it.

    Falls back to the path the route was declared with, under the root
    path, on an app no route reader was left for.
    """
    return read_route(scope) or template_under_root(declared, scope)


def _gate_router(
    router: Any,  # noqa: ANN401
    gated_for: Callable[[Any, Any, str], ASGIApp],
) -> None:
    """Make Litestar's router dispatch each handler through `gated_for`.

    Litestar's own router internals are touched here, in
    `_render_in_routes` and in `_trie_nodes` alone. The router gets a class
    of its own. Its `handle_routing` routes as the router did, then returns
    the gated app of the handler it matched. Its `construct_routing_trie`
    gates each handler registered later.

    Raises:
        RuntimeError: If the router lacks what this relies on, naming it.
    """
    base = type(router)
    _require_router_internals(
        router, "handle_routing", "construct_routing_trie"
    )

    routing = router.handle_routing

    def handle_routing(path: str, method: Any) -> Any:  # noqa: ANN401
        asgi_app, handler, routed, parameters, template = routing(path, method)
        return (
            gated_for(asgi_app, handler, template),
            handler,
            routed,
            parameters,
            template,
        )

    def construct_routing_trie(self: Any) -> None:  # noqa: ANN401
        base.construct_routing_trie(self)
        for asgi_app, handler, template in _trie_handlers(self):
            gated_for(asgi_app, handler, template)

    router.__class__ = type(
        f"Gated{base.__name__}",
        (base,),
        {
            "__slots__": (),
            "handle_routing": staticmethod(
                functools.lru_cache(_ROUTING_CACHE)(handle_routing)
            ),
            "construct_routing_trie": construct_routing_trie,
        },
    )
    for asgi_app, handler, template in _trie_handlers(router):
        gated_for(asgi_app, handler, template)


def _trie_handlers(router: Any) -> list[tuple[Any, Any, str]]:  # noqa: ANN401
    """Return each handler the router's trie dispatches to, its app and its template."""
    return [
        (entry.asgi_app, entry.handler, node.path_template)
        for node in _trie_nodes(router)
        for entry in node.asgi_handlers.values()
    ]


_ROUTING_CACHE: Final = 1024
"""How many routed paths and methods each gated router keeps, as Litestar's own does."""


def declarations_of(app: Litestar) -> list[RouteDeclaration]:
    """Return what every handler of the app requires, as `route_declarations` describes."""
    return [
        declaration
        for handler, _, declaration in _handler_declarations(app)
        if not getattr(handler.fn, METADATA_MARKER, False)
    ]


def _handler_declarations(
    app: Litestar,
) -> list[tuple[Any, str, RouteDeclaration]]:
    """Return every handler of the app beside its route's path and what it declares.

    The path is the route's own, as Litestar's router names it.
    """
    found: list[tuple[Any, str, RouteDeclaration]] = []
    for route in app.routes:
        handlers = getattr(route, "route_handlers", None) or [
            route.route_handler  # type: ignore[union-attr]  # ty: ignore[missing-union-attribute]
        ]
        found.extend(
            (
                handler,
                route.path_format,
                _declaration(_template(route, handler), handler),
            )
            for handler in handlers
        )
    return found


def _template(route: BaseRoute, handler: Any) -> str:  # noqa: ANN401
    """Return the path a handler answers, a `path` parameter spanning segments.

    A mounted handler answers its path and every path under it.
    """
    template = route.path_format
    for name, parameter in route.path_parameters.items():
        if parameter.full.endswith(":path"):
            template = template.replace(f"{{{name}}}", f"{{{name}:path}}")
    if getattr(handler, "is_mount", False):
        template = f"{template.rstrip('/') or '/'}{{path:path}}"
    return template


def _declaration(template: str, handler: Any) -> RouteDeclaration:  # noqa: ANN401
    """Return what one handler declares.

    The route grelmicro adds for the protected resource metadata is not
    anonymous.

    Raises:
        TypeError: If the handler declares `Anonymous()` and an
            `Authenticated` guard, naming it.
    """
    methods = getattr(handler, "http_methods", None)
    answered = frozenset(methods) if methods else None
    guards = handler.resolve_guards()
    required = [declared_scopes(guard) for guard in guards]
    own_checks = _runs_own_checks(handler, guards)
    rate_limited = any(
        declares_rate_limit(entry) for entry in _middleware_of(handler)
    )
    cache, shared = _cache_of(handler, template, answered, own_checks)
    idempotency = _idempotency_of(handler, answered)
    declaration = RouteDeclaration(
        template,
        methods=answered,
        anonymous=bool(handler.opt.get(ANONYMOUS_OPT))
        and not getattr(handler.fn, METADATA_MARKER, False),
        scopes=frozenset(
            scope for scopes in required for scope in scopes or ()
        ),
        own_checks=own_checks,
        cache=cache,
        shared=shared,
        precondition_required=any(
            declares_precondition_required(guard) for guard in guards
        ),
        rate_limited=rate_limited,
        idempotent=idempotency is not None,
        idempotency_key_required=idempotency is not None
        and idempotency.required,
    )
    if declaration.anonymous and any(scopes is not None for scopes in required):
        refuse_anonymous_caller(declaration)
    return declaration


_READS: Final = frozenset({"GET", "HEAD"})
"""The methods whose responses may be cached."""

_SAFE: Final = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods that take no idempotency key."""


def _middleware_of(handler: Any) -> list[Any]:  # noqa: ANN401
    """Return the middleware entries of a handler and every layer above it."""
    return [
        entry
        for layer in handler.ownership_layers
        if not isinstance(layer, Litestar)
        for entry in layer.middleware or ()
    ]


def _from_above(handler: Any, key: str) -> Any | None:  # noqa: ANN401
    """Return the `opt` value a layer above `handler` gave it under `key`, if it holds.

    Litestar merges every layer's `opt` into the handler's, the handler's
    own last. The value holds from above when it is the object a router,
    a controller or the app declared, rather than one the handler wrote.
    """
    value = handler.opt.get(key)
    if value is None:
        return None
    for layer in handler.ownership_layers:
        if layer is handler:
            continue
        if (layer.opt or {}).get(key) is value:
            return value
    return None


def _cache_of(
    handler: Any,  # noqa: ANN401
    template: str,
    methods: frozenset[str] | None,
    own_checks: bool,  # noqa: FBT001
) -> tuple[bool | timedelta, bool]:
    """Return the cache a handler declares through `CachedResponse()`, and whether it is shared.

    One written on the handler holds as it is, so the gate refuses one it
    cannot honor. One a router, a controller or the app declares caches a
    read that runs no check of its own, and leaves every other handler
    alone.

    Raises:
        ValueError: If a layer above the handler declares
            `CachedResponse(shared=True)`.
    """
    declared = cache_in(handler.opt)
    if declared is None:
        return False, False
    cache: bool | timedelta = True if declared.ttl is None else declared.ttl
    if _from_above(handler, CACHE_OPT) is None:
        return cache, declared.shared
    if declared.shared:
        msg = (
            f"A router, a controller or the app declares "
            f"CachedResponse(shared=True) over {template}. Only a handler may "
            f"say its own response is the same for every caller it admits. "
            f"Declare CachedResponse() above, and CachedResponse(shared=True) "
            f"on each handler it holds for."
        )
        raise ValueError(msg)
    if own_checks or methods is None or not methods <= _READS:
        return False, False
    return cache, False


def _idempotency_of(
    handler: Any,  # noqa: ANN401
    methods: frozenset[str] | None,
) -> RouteIdempotency | None:
    """Return what a handler declares of its idempotency key through `Idempotent()`.

    One written on the handler holds as it is, so the gate refuses one on
    a read. One a router, a controller or the app declares covers the
    writes under it and leaves the reads alone.
    """
    declared = idempotency_in(handler.opt)
    if declared is None:
        return None
    if (
        _from_above(handler, IDEMPOTENT_OPT) is not None
        and methods is not None
        and methods <= _SAFE
    ):
        return None
    return declared


def _runs_own_checks(handler: Any, guards: Sequence[Any]) -> bool:  # noqa: ANN401
    """Return whether a handler runs checks of its own before it.

    A guard other than `Authenticated` is one, and so are a dependency the
    handler asks for other than `transaction_connection`, a
    `before_request` hook, middleware on the handler,
    its controller or a router it sits under, and a mounted ASGI app.
    """
    if getattr(handler, "is_mount", False) or any(
        declared_scopes(guard) is None for guard in guards
    ):
        return True
    provided = handler.resolve_dependencies()
    if any(
        name in provided
        and not is_accessor(getattr(provided[name], "dependency", None))
        for name in handler.parsed_fn_signature.parameters
    ):
        return True
    before = getattr(handler, "resolve_before_request", None)
    if before is not None and before() is not None:
        return True
    return any(
        layer.middleware
        for layer in handler.ownership_layers
        if not isinstance(layer, Litestar)
    )


def check_request_transactions(app: Litestar, components: Any) -> None:  # noqa: ANN401
    """Refuse handlers a request transaction cannot hold.

    Beside what `refuse_transaction_routes` refuses, a covered handler
    that Litestar's compression reaches is refused, since it compresses
    inside the route, behind the transaction layer, and no compressed
    response can be stored.

    Raises:
        RuntimeError: Naming the route and the fix.
    """
    from grelmicro._component import authenticates  # noqa: PLC0415
    from grelmicro.http._transaction_checks import (  # noqa: PLC0415
        covering,
        owning_reaches,
        refuse_transaction_routes,
    )
    from grelmicro.integrations.litestar import (  # noqa: PLC0415
        _declared_by_app,
    )

    owning = owning_reaches(components)
    found = _handler_declarations(app)
    routes = [
        (handler, declaration)
        for handler, _, declaration in found
        if not getattr(handler, "is_mount", False)
    ]
    refuse_transaction_routes(
        [declaration for _, declaration in routes],
        components,
        mounts=[
            (path, None)
            for handler, path, _ in found
            if getattr(handler, "is_mount", False)
        ],
        streaming=[
            declaration
            for handler, declaration in routes
            if _declares_stream(handler)
        ],
        authentication_behind=any(
            authenticates(component) and _declared_by_app(app, component)
            for component in components
        ),
        framework="Litestar",
    )
    compression = app.compression_config
    if compression is None:
        return
    exclude = compression.exclude
    pattern = (
        None
        if not exclude
        else re.compile(
            exclude if isinstance(exclude, str) else "|".join(exclude)
        )
    )
    opt_key = compression.exclude_opt_key
    for handler, declaration in routes:
        if not covering(declaration, owning):
            continue
        if (opt_key and handler.opt.get(opt_key)) or (
            pattern is not None and pattern.findall(declaration.path)
        ):
            continue
        msg = (
            f"{route_name(declaration)} is covered by a component that runs "
            f"it in a transaction, and the app's compression_config "
            f"compresses it inside the route, so its response could never "
            f"be stored. Leave it out of compression with "
            f"CompressionConfig(exclude=...)."
        )
        raise RuntimeError(msg)


def _declares_stream(handler: Any) -> bool:  # noqa: ANN401
    """Return whether a handler declares a streaming response."""
    from litestar.response import Stream  # noqa: PLC0415

    annotation = handler.parsed_fn_signature.return_type.annotation
    return isinstance(annotation, type) and issubclass(annotation, Stream)
