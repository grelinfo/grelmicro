"""What an app's routes must hold for a component that runs them in a transaction.

Each integration lists its routes and the facts only it can read, such as
the mounts it cannot walk into and the routes that declare a stream, and
`refuse_transaction_routes` refuses what cannot hold, naming the fix. It
runs at `micro.install(app)` and again when the app starts, so a route
added after `install` is checked too.

A component takes part through `_reach()`, which returns the `Reach` it
covers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from grelmicro._component import authenticates
from grelmicro._paths import path_format, selects
from grelmicro.http._routes import RouteDeclaration, route_name

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

__all__ = [
    "Reach",
    "covering",
    "reaches_of",
    "refuse_transaction_routes",
    "selects_route",
]


@dataclass(frozen=True, slots=True)
class Reach:
    """The routes one component acts on, and whether it owns their transaction."""

    label: str
    """How an error names the component."""

    include: tuple[str, ...]
    exclude: tuple[str, ...]
    methods: frozenset[str]
    owns: bool
    """Whether it runs each request it covers in a transaction."""

    key: Callable[..., str] | None = None
    """The key function it stores under, for one that stores."""

    declared: bool = False
    """Whether it also acts on the writes of each route declaring `idempotent`."""


def reaches_of(components: Iterable[object]) -> list[Reach]:
    """Return the reach of each component that has one."""
    return [
        reach()
        for component in components
        if (reach := getattr(component, "_reach", None)) is not None
    ]


def selects_route(template: str, reach: Reach) -> bool:
    """Return whether `reach` acts on the route `template` names."""
    return selects(
        path_format(template), include=reach.include, exclude=reach.exclude
    )


def covering(
    declaration: RouteDeclaration, reaches: Iterable[Reach]
) -> dict[str, list[Reach]]:
    """Return, for each method of an HTTP route, the reaches acting on it.

    A reach acts on the methods it names on the paths it selects, and on
    the writes of a route declaring `idempotent` when it is `declared`.
    """
    methods = declaration.methods or frozenset()
    covered: dict[str, list[Reach]] = {}
    for reach in reaches:
        acting = (
            methods & reach.methods
            if selects_route(declaration.path, reach)
            else frozenset()
        )
        if reach.declared and declaration.idempotent:
            acting |= methods - _SAFE
        for method in acting:
            covered.setdefault(method, []).append(reach)
    return covered


_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})
"""The methods a route declaring `idempotent` takes no key on."""


def refuse_transaction_routes(
    declarations: Sequence[RouteDeclaration],
    components: Sequence[object],
    *,
    mounts: Iterable[tuple[str, frozenset[str] | None]] = (),
    streaming: Iterable[RouteDeclaration] = (),
    authentication_behind: bool = False,
    framework: str = "the framework",
) -> None:
    """Refuse routes a transaction cannot hold.

    `declarations` are the app's routes. One with no methods, a websocket
    route or a mount, carries no HTTP request of its own and is not
    covered. `mounts` are the path templates of the mounts the
    integration cannot walk into, each with the methods it answers, None
    for any, and `streaming` the routes that declare a streaming
    response. `authentication_behind` says authentication runs
    behind the router, after the transaction layer.

    Raises:
        RuntimeError: Naming the route, the components and the fix.
    """
    reaches = reaches_of(components)
    owning = [reach for reach in reaches if reach.owns]
    if not owning:
        return
    if authentication_behind:
        names = ", ".join(reach.label for reach in owning)
        msg = (
            f"{names} runs requests in a transaction at the route, and "
            f"AuthenticatedRequests was passed to the {framework} app's own "
            f"middleware, where it runs after that layer. Register "
            f"AuthenticatedRequests in Grelmicro(uses=[...]) instead."
        )
        raise RuntimeError(msg)
    for mount, answers in mounts:
        _refuse_mount(mount, answers, owning)
    authentication = [
        component for component in components if authenticates(component)
    ]
    excluded = tuple(
        pattern
        for component in authentication
        for pattern in getattr(
            getattr(component, "_config", None), "exclude", ()
        )
    )
    for reach in owning:
        if _is_caller_scoped(reach.key) and not authentication:
            msg = (
                f"{reach.label} keys requests with caller_scoped, and no "
                f"AuthenticatedRequests is registered, so no caller is ever "
                f"verified and every caller would share one record. Register "
                f"AuthenticatedRequests, or use route_scoped on routes that "
                f"take no credential."
            )
            raise RuntimeError(msg)
    streams = {id(declaration) for declaration in streaming}
    for declaration in declarations:
        if not declaration.methods:
            continue
        covered = covering(declaration, reaches)
        for method, acting in sorted(covered.items()):
            _refuse_route(
                declaration,
                method,
                acting,
                authenticated=bool(authentication),
                excluded=excluded,
                streams=id(declaration) in streams,
            )


def _refuse_mount(
    mount: str, answers: frozenset[str] | None, owning: Iterable[Reach]
) -> None:
    """Refuse a mount a transaction covers, which grelmicro cannot walk into.

    A mount whose app answers only methods the transaction does not cover,
    such as static files, never runs in it, so it is let through.

    Raises:
        RuntimeError: Naming the mount and `exclude=`.
    """
    under = f"{mount.rstrip('/')}/{{path}}"
    for reach in owning:
        if answers is not None and not answers & reach.methods:
            continue
        if selects_route(under, reach) or selects_route(mount or "/", reach):
            msg = (
                f"{reach.label} covers the mount at {mount or '/'}, which "
                f"serves an app grelmicro cannot walk into, so a raise there "
                f"could not roll its transaction back. Leave it out with "
                f"exclude=({mount.rstrip('/')}/*,)."
            )
            raise RuntimeError(msg)


def _refuse_route(
    declaration: RouteDeclaration,
    method: str,
    acting: list[Reach],
    *,
    authenticated: bool,
    excluded: tuple[str, ...],
    streams: bool,
) -> None:
    """Refuse one route and method a transaction cannot hold.

    Raises:
        RuntimeError: Naming the route and the fix.
    """
    owning = [reach for reach in acting if reach.owns]
    if not owning:
        return
    route = f"{method} {route_name(declaration)}"
    if len(acting) > 1:
        names = " and ".join(reach.label for reach in acting)
        msg = (
            f"{route} is covered by {names}, and one of them runs it in a "
            f"transaction. One component owns a route's transaction. Leave "
            f"the route out of all but one with exclude=."
        )
        raise RuntimeError(msg)
    reach = owning[0]
    if streams:
        msg = (
            f"{route} declares a streaming response, and {reach.label} holds "
            f"every response whole until the commit. Leave it out with "
            f"exclude=, or return a response that is not streamed."
        )
        raise RuntimeError(msg)
    if (
        _is_route_scoped(reach.key)
        and authenticated
        and not declaration.anonymous
        and selects(path_format(declaration.path), include=(), exclude=excluded)
    ):
        msg = (
            f"{route} requires a credential, and {reach.label} keys it with "
            f"route_scoped, so two callers who send the same key would "
            f"share one record. Use key=caller_scoped."
        )
        raise RuntimeError(msg)


def _is_route_scoped(key: object) -> bool:
    """Return whether `key` is grelmicro's `route_scoped`."""
    from grelmicro.http._idempotency import route_scoped  # noqa: PLC0415

    return key is route_scoped


def _is_caller_scoped(key: object) -> bool:
    """Return whether `key` is grelmicro's `caller_scoped`."""
    from grelmicro.http._idempotency import caller_scoped  # noqa: PLC0415

    return key is caller_scoped


def owning_reaches(components: Iterable[object]) -> list[Reach]:
    """Return the reach of each component that owns its requests' transaction."""
    return [reach for reach in reaches_of(components) if reach.owns]


def uncovered(
    declaration: RouteDeclaration, components: Iterable[Any]
) -> frozenset[str]:
    """Return the methods of a route no component runs in a transaction."""
    methods = declaration.methods or frozenset()
    covered = {
        method
        for method, acting in covering(
            declaration, owning_reaches(components)
        ).items()
        if acting
    }
    return frozenset(methods - covered)
