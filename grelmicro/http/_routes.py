"""What each route requires of a request, as the framework integration declares it."""

from __future__ import annotations

from dataclasses import KW_ONLY, dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any, Final, Protocol

from typing_extensions import Doc

from grelmicro._discovery import load_integration
from grelmicro._duration import in_range
from grelmicro.errors import _scope_tokens

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, MutableMapping

    Scope = MutableMapping[str, Any]
    Message = MutableMapping[str, Any]
    Receive = Callable[[], Awaitable[Message]]
    Send = Callable[[Message], Awaitable[None]]
    ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

__all__ = [
    "DeclaredRoutes",
    "Gate",
    "RouteDeclaration",
    "listed_routes",
    "refuse_impossible",
    "refuse_unshared_cache",
    "route_name",
    "routes_listed_by",
    "runs_checks",
]

_READS: Final = frozenset({"GET", "HEAD"})
"""The methods whose responses may be cached."""


@dataclass(frozen=True, slots=True)
class RouteDeclaration:
    """What one route requires of a request, as the integration declares it.

    An integration lists one per route, or one per method set where the
    methods of a route declare differently, such as a public `GET` beside a
    protected `POST`. A declaration with nothing but a path is an
    authenticated route.

    ```python
    from grelmicro.http import RouteDeclaration

    RouteDeclaration(
        "/orders/{order_id}",
        methods=frozenset({"DELETE"}),
        scopes=frozenset({"orders:write"}),
    )
    ```

    Read more in the [Plugins](../architecture/plugins.md#declare-the-routes)
    docs.
    """

    path: Annotated[
        str,
        Doc(
            "The path template, as the router matches it, such as "
            "`/orders/{order_id}`."
        ),
    ]
    _: KW_ONLY
    methods: Annotated[
        frozenset[str] | None,
        Doc(
            "The methods the router answers on this route, in capitals. "
            "`None` is every request the route takes, as a mount or a "
            "websocket route takes them."
        ),
    ] = None
    anonymous: Annotated[
        bool,
        Doc("The route serves a caller with no credential."),
    ] = False
    scopes: Annotated[
        frozenset[str],
        Doc("The scopes the caller must hold, every one of them."),
    ] = frozenset()
    own_checks: Annotated[
        bool,
        Doc(
            "The route runs checks of its own before the handler, so its "
            "answer can depend on the caller. Its response is never cached "
            "or replayed across callers."
        ),
    ] = False
    checked_above: Annotated[
        bool,
        Doc(
            "Checks run before the route that are not its own, such as "
            "middleware on a mount around it, so its answer can depend on "
            "the caller. Its response is never replayed across callers, "
            "nor cached by an `include=` pattern, and a `cache` it declares "
            "still holds."
        ),
    ] = False
    cache: Annotated[
        bool | timedelta,
        Doc(
            "`CachedResponses` may store the route's response. `True` keeps "
            "it for the TTL the component is configured with, a "
            "`timedelta` keeps it that long, and a number is refused."
        ),
    ] = False
    shared: Annotated[
        bool,
        Doc(
            "The route requires a caller and answers every caller it admits "
            "the same, so `CachedResponses` serves one stored response to "
            "all of them, a credential included. Without it, a request "
            "carrying a credential is answered by the handler."
        ),
    ] = False
    precondition_required: Annotated[
        bool,
        Doc(
            "The route answers `428` to a request carrying neither "
            "`If-Match` nor `If-None-Match`. The OpenAPI schema marks the "
            "header required on its methods."
        ),
    ] = False
    rate_limited: Annotated[
        bool,
        Doc(
            "The route spends a rate limit of its own, such as "
            "`RateLimited(...)`, so it can answer `429`. The OpenAPI schema "
            "lists that `429`. Its response is never cached."
        ),
    ] = False
    idempotent: Annotated[
        bool,
        Doc(
            "The route takes an `Idempotency-Key` on each of its methods "
            "other than `GET`, `HEAD` and `OPTIONS`, whatever methods and "
            "paths `IdempotentRequests` covers. The OpenAPI schema lists "
            "the header on those methods."
        ),
    ] = False
    idempotency_key_required: Annotated[
        bool,
        Doc(
            "The route answers `400` to a request that sends no "
            "`Idempotency-Key`, even when `IdempotentRequests` does not "
            "require one. The OpenAPI schema marks the header required."
        ),
    ] = False

    def __post_init__(self) -> None:
        """Hold `methods` and `scopes` as frozen sets, whatever set was passed.

        Raises:
            TypeError: If `methods` or `scopes` is a single string, which
                would read as one entry per character.
        """
        for name in ("methods", "scopes"):
            value = getattr(self, name)
            if value is None or isinstance(value, frozenset):
                continue
            if isinstance(value, str):
                msg = (
                    f"RouteDeclaration({self.path!r}) takes a set of {name}, "
                    f"not a single string. Write {name}=frozenset({{{value!r}}})."
                )
                raise TypeError(msg)
            object.__setattr__(self, name, frozenset(value))


def refuse_impossible(declaration: RouteDeclaration) -> None:
    """Refuse a declaration that cannot hold, naming its route.

    Raises:
        TypeError: If `cache` is neither a boolean nor a `timedelta`.
        ValueError: If `methods` is empty or holds a method in lower case,
            the route is anonymous and requires scopes, it caches and runs
            checks of its own, it caches a method other than `GET` or
            `HEAD`, its cache TTL is not greater than zero or is over 100
            years, a scope is not an OAuth scope token, it is `shared`
            without a `cache` or while anonymous, it caches and is
            `rate_limited`, it requires an idempotency key without being
            `idempotent`, or it is `idempotent` on safe methods alone.
    """
    path = declaration.path
    methods = declaration.methods
    if methods is not None:
        if not methods:
            msg = (
                f"{path} declares methods=frozenset(), which no request "
                f"matches. Pass None for every request the route takes, or "
                f"the methods its router answers."
            )
            raise ValueError(msg)
        for method in methods:
            if not isinstance(method, str) or method != method.upper():
                msg = (
                    f"{path} declares the method {method!r}, and a request "
                    f"carries its method as a name in capitals, such as 'GET'."
                )
                raise ValueError(msg)
    route = route_name(declaration)
    try:
        _scope_tokens(tuple(declaration.scopes))
    except ValueError as error:
        msg = f"{route} declares a scope that is not an OAuth scope token: {error}"
        raise ValueError(msg) from None
    if declaration.anonymous and declaration.scopes:
        msg = (
            f"{route} declares anonymous=True and scopes "
            f"{sorted(declaration.scopes)}. A route served without a "
            f"credential cannot require a scope. Keep one of them."
        )
        raise ValueError(msg)
    _refuse_impossible_cache(declaration, route)
    _refuse_impossible_sharing(declaration, route)
    _refuse_impossible_idempotency(declaration, route)


_SAFE: Final = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods an idempotency key is never read on: they change nothing."""


def _refuse_impossible_idempotency(
    declaration: RouteDeclaration, route: str
) -> None:
    """Refuse an idempotency declaration the route cannot honor.

    Raises:
        ValueError: If the route requires a key without being `idempotent`,
            or is `idempotent` on `GET`, `HEAD` or `OPTIONS` alone.
    """
    if declaration.idempotency_key_required and not declaration.idempotent:
        msg = (
            f"{route} declares idempotency_key_required=True and not "
            f"idempotent=True, so no key is read there. Declare both."
        )
        raise ValueError(msg)
    methods = declaration.methods
    if declaration.idempotent and methods is not None and methods <= _SAFE:
        msg = (
            f"{route} declares an idempotency key and answers only "
            f"{', '.join(sorted(methods))}, which change "
            f"nothing, so no key is read there. Declare it on the write."
        )
        raise ValueError(msg)


def refuse_unshared_cache(declaration: RouteDeclaration) -> None:
    """Refuse a cache a route declares itself while it requires a caller and is not `shared`.

    An integration calls it on an app with authentication, for a cache
    written on the route rather than above it. A request carrying its
    credential is never answered from the cache there, so the declaration
    would do nothing.

    Raises:
        ValueError: Naming the route and the fix.
    """
    if (
        declaration.cache is False
        or declaration.anonymous
        or declaration.shared
    ):
        return
    msg = (
        f"{route_name(declaration)} declares CachedResponse() and "
        f"requires a caller, so a request carrying its credential is "
        f"never answered from the cache. Cache per caller with "
        f"@cached keyed by the caller, or remove CachedResponse(). "
        f"Pass CachedResponse(shared=True) only when the response is "
        f"the same for every caller the route admits."
    )
    raise ValueError(msg)


def _refuse_impossible_sharing(
    declaration: RouteDeclaration, route: str
) -> None:
    """Refuse `shared` on a route that caches nothing or requires no caller.

    Raises:
        ValueError: If the route is `shared` without a `cache`, or while
            anonymous.
    """
    if not declaration.shared:
        return
    if declaration.cache is False:
        msg = (
            f"{route} declares shared=True and no cache, so nothing is "
            f"shared. Declare a cache, or drop shared=True."
        )
        raise ValueError(msg)
    if declaration.anonymous:
        msg = (
            f"{route} declares anonymous=True and shared=True. A request "
            f"carrying a credential to a public route is answered by its "
            f"handler, so nothing is shared. Drop shared=True."
        )
        raise ValueError(msg)


def _refuse_impossible_cache(declaration: RouteDeclaration, route: str) -> None:
    """Refuse a `cache` the route cannot honor.

    Raises:
        TypeError: If `cache` is neither a boolean nor a `timedelta`.
        ValueError: If the route caches and runs checks of its own or a
            rate limit of its own, caches a method other than `GET` or
            `HEAD`, or its TTL is not greater than zero or is over 100
            years.
    """
    cache = declaration.cache
    if cache is False:
        return
    if cache is not True:
        if not isinstance(cache, timedelta):
            msg = (
                f"{route} declares cache={cache!r}. Pass True for the TTL the "
                f"component is configured with, or a timedelta."
            )
            raise TypeError(msg)
        try:
            in_range(cache, f"{route} cache")
        except ValueError as error:
            msg = (
                f"{error}. Pass a timedelta, or True for the TTL the "
                f"component is configured with."
            )
            raise ValueError(msg) from None
    if declaration.own_checks:
        msg = (
            f"{route} declares cache and own_checks=True, so one caller's "
            f"response would be served to another. Drop cache."
        )
        raise ValueError(msg)
    if declaration.rate_limited:
        msg = (
            f"{route} declares cache and a rate limit of its own, so a "
            f"cached answer would skip the rate limit. Drop one of them."
        )
        raise ValueError(msg)
    methods = declaration.methods
    if methods is None or not methods <= _READS:
        answered = "every method" if methods is None else sorted(methods)
        msg = (
            f"{route} declares cache and answers {answered}. Only a GET or "
            f"HEAD response is cached, so declare cache on the reads alone."
        )
        raise ValueError(msg)


def listed_routes(app: object) -> list[RouteDeclaration]:
    """Return what the routes of `app` declare, as its integration lists them.

    An app whose integration has no `route_declarations` declares nothing.
    """
    return routes_listed_by(load_integration(app), app)


def routes_listed_by(
    integration: object, app: object
) -> list[RouteDeclaration]:
    """Return what the routes of `app` declare, as `integration` lists them.

    An integration without `route_declarations` declares nothing.
    """
    listed = getattr(integration, "route_declarations", None)
    return [] if listed is None else list(listed(app))


class DeclaredRoutes:
    """The declarations an integration lists, found by path and method.

    A path matches a declaration written the same way.
    """

    __slots__ = ("_exact",)

    def __init__(self, declarations: Iterable[RouteDeclaration]) -> None:
        """Index each declaration under every method it answers."""
        self._exact: dict[tuple[str, str | None], RouteDeclaration] = {}
        for declaration in declarations:
            for method in declaration.methods or (None,):
                self._exact.setdefault((declaration.path, method), declaration)

    def of(self, path: str, method: str) -> RouteDeclaration | None:
        """Return the declaration of `method` on `path`, or `None`."""
        return self._exact.get((path, method)) or self._exact.get((path, None))


def runs_checks(declaration: RouteDeclaration) -> bool:
    """Return whether checks run before the route's handler, its own or above it."""
    return declaration.own_checks or declaration.checked_above


def route_name(declaration: RouteDeclaration) -> str:
    """Return the route as a refusal names it: its methods, then its path."""
    methods = declaration.methods
    if methods is None:
        return declaration.path
    return f"{' '.join(sorted(methods))} {declaration.path}"


class Gate(Protocol):
    """What an integration's `install_route_gate(app, gate)` is handed.

    Called with what the router dispatches to and the route's
    declarations, it returns the app to dispatch to in its place. That app
    refuses a request the declaration of its method does not admit, and
    serves the one it admits.

    ```python
    def install_route_gate(app, gate: Gate) -> None:
        for route in app.routes:
            route.app = gate(route.app, declare(route))
    ```

    Read more in the [Plugins](../architecture/plugins.md#declare-the-routes)
    docs.
    """

    def __call__(
        self,
        app: ASGIApp,
        /,
        *declarations: RouteDeclaration,
        name: Callable[[Scope], str] | None = None,
        door: bool = False,
    ) -> ASGIApp:
        """Return the app to dispatch to in place of `app`.

        `name`, called with the request's scope, names a refusal. With
        `door`, `app` is the entrance of a subtree whose routes carry gates
        of their own.
        """
        ...  # pragma: no cover
