"""The error responses of the Starlette integration.

`grelmicro.integrations.starlette` loads this module when an app renders
its errors through grelmicro, and when `error_response` is first read.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Final, cast

from starlette.applications import Starlette
from starlette.middleware.exceptions import ExceptionMiddleware
from starlette.routing import Host, Mount, Router
from typing_extensions import Doc

from grelmicro.http import ErrorResponses, merge_headers
from grelmicro.http._kinds import BODYLESS_STATUSES, HANDLED
from grelmicro.integrations import _fastapi_internals as fastapi
from grelmicro.integrations.starlette import (
    HANDLED_STATE as _HANDLED,
)
from grelmicro.integrations.starlette import HTTP_422_UNPROCESSABLE_CONTENT

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from starlette.exceptions import HTTPException
    from starlette.requests import Request
    from starlette.responses import Response

__all__ = [
    "answer_for",
    "answer_in_mounted_apps",
    "error_response",
    "wire_error_responses",
]

_HANDED: Final = "grelmicro_handed"
"""The `app.state` attribute naming the rejections an app above handed down."""


def wire_error_responses(app: Starlette, errors: ErrorResponses) -> None:
    """Render grelmicro rejections and the framework's own errors with `errors`.

    `install_error_responses` describes what this registers.
    """
    # Recorded so `error_response` reads the format the app actually
    # answers in, rather than assuming RFC 9457.
    app.state.grelmicro_error_responses = errors

    async def handler(request: Request, exc: Exception) -> Response:
        """Render one rejection, taking the occurrence from the request path."""
        from starlette.responses import Response  # noqa: PLC0415

        rendered = errors.render(exc, instance=request.url.path)
        if rendered is None:  # pragma: no cover
            raise exc
        return Response(
            content=rendered.body,
            status_code=rendered.status,
            media_type=rendered.media_type,
            headers=merge_headers(rendered, getattr(exc, "headers", None)),
        )

    async def http_error(request: Request, exc: Exception) -> Response:
        """Reshape the framework's own error into the registered format."""
        from starlette.responses import Response  # noqa: PLC0415

        http_exc = cast("HTTPException", exc)
        headers = http_exc.headers or {}
        if http_exc.status_code in BODYLESS_STATUSES:
            # A `204` or a `304` carries no body by the protocol, whatever
            # format the app answers in. Starlette guards this in its own
            # handler and so must this one.
            return Response(status_code=http_exc.status_code, headers=headers)
        detail = http_exc.detail
        rendered = errors.render_status(
            http_exc.status_code,
            detail=detail if isinstance(detail, str) else None,
            extensions=_structured_detail(detail),
            instance=request.url.path,
        )
        return Response(
            content=rendered.body,
            status_code=rendered.status,
            media_type=rendered.media_type,
            headers=merge_headers(rendered, headers),
        )

    async def validation_error(
        request: Request,
        exc: Exception,
    ) -> Response:
        """Reshape a request that did not match the endpoint's shape."""
        from starlette.responses import Response  # noqa: PLC0415

        rendered = errors.render_validation(
            _field_errors(exc),
            status=HTTP_422_UNPROCESSABLE_CONTENT,
            instance=request.url.path,
        )
        return Response(
            content=rendered.body,
            status_code=rendered.status,
            media_type=rendered.media_type,
            headers=rendered.headers,
        )

    _install_framework_handlers(app, http_error, validation_error)

    for klass in HANDLED:
        # A handler the app registered first wins. Registering before
        # `install` is the natural order (build the app, register handlers,
        # wire grelmicro), and overwriting there would take a handler away
        # from an app that upgrades, without saying so.
        if klass not in app.exception_handlers:
            app.add_exception_handler(klass, handler)
    _record_handled(app, HANDLED)
    answer_in_mounted_apps(app)


def answer_for(app: Starlette, handled: Iterable[type[Exception]]) -> None:
    """Register a handler for the rejections a component answers itself.

    A component that carries `handled_exceptions()` names the rejections
    its registration is the opt-in for, so a service that asked for them
    gets the status on the wire rather than a `500`. The format is read
    per request from whichever `ErrorResponses` the app registered, and is
    RFC 9457 when it registered none.

    A handler the app registered first wins, and so does the one
    `install_error_responses` registered, which renders the same way.

    A rejection carrying `headers` puts them on the answer, so what the
    refusal has to tell the client, the quota it just spent above all,
    travels with the status.
    """

    async def handler(request: Request, exc: Exception) -> Response:
        """Render one rejection in the format the app answers in."""
        from starlette.responses import Response  # noqa: PLC0415

        errors = (
            getattr(app.state, "grelmicro_error_responses", None)
            or ErrorResponses()
        )
        rendered = errors.render(exc, instance=request.url.path)
        if rendered is None:  # pragma: no cover
            raise exc
        return Response(
            content=rendered.body,
            status_code=rendered.status,
            media_type=rendered.media_type,
            headers=merge_headers(rendered, getattr(exc, "headers", None)),
        )

    handled = tuple(handled)
    for klass in handled:
        if klass not in app.exception_handlers:
            app.add_exception_handler(klass, handler)
    _record_handled(app, handled)
    answer_in_mounted_apps(app)


def _record_handled(app: Starlette, handled: Iterable[type[Exception]]) -> None:
    """Add `handled` to the rejections grelmicro answers on `app`."""
    recorded: set[type[Exception]] = getattr(app.state, _HANDLED, set())
    setattr(app.state, _HANDLED, recorded | set(handled))


def answer_in_mounted_apps(app: Starlette) -> None:
    """Answer in every app mounted under `app` the rejections grelmicro answers on `app`.

    A mounted app answers an error its route raised with its own handlers,
    and with a `500` when it has none, before the error reaches `app`. Each
    Starlette or FastAPI app mounted under `app` takes the handler `app`
    answers each grelmicro rejection with, whoever registered it, and the
    format `app` registered. An app further down takes them from the
    mounted app above it, so an app installed with a format of its own
    hands that one down.

    A handler the mounted app registered itself for a rejection, or for a
    base class of it, is left alone.
    """
    _hand_down(app, {id(app), id(app.router)})


def _hand_down(app: Starlette, seen: set[int]) -> None:
    """Hand the rejections `app` answers to each app mounted right under it, then below."""
    handled: set[type[Exception]] = getattr(app.state, _HANDLED, set())
    errors = getattr(app.state, "grelmicro_error_responses", None)
    for mounted in _mounted_apps(app.router, seen):
        handed: set[type[Exception]] = getattr(mounted.state, _HANDED, set())
        own = set(mounted.exception_handlers) - handed
        for klass, handler in list(app.exception_handlers.items()):
            if not _is_rejection(klass, handled) or _answers_itself(klass, own):
                continue
            mounted.exception_handlers[klass] = handler
            _add_to_built(mounted, klass, handler)
            handed = handed | {klass}
        setattr(mounted.state, _HANDED, handed)
        _record_handled(mounted, handed)
        if errors is not None and not hasattr(
            mounted.state, "grelmicro_error_responses"
        ):
            mounted.state.grelmicro_error_responses = errors
        _hand_down(mounted, seen)


def _is_rejection(klass: Any, handled: set[type[Exception]]) -> bool:  # noqa: ANN401
    """Return whether `klass` is a rejection grelmicro answers, or a narrower one."""
    return isinstance(klass, type) and issubclass(klass, tuple(handled))


def _answers_itself(klass: type[Exception], own: set[type[Exception]]) -> bool:
    """Return whether an app answers `klass` with a handler of its own.

    Its own handler for `klass` or a base class of it, `Exception` aside,
    which Starlette answers as a server error.
    """
    return any(
        base in own
        for base in klass.__mro__
        if base not in (Exception, BaseException, object)
    )


def _add_to_built(app: Starlette, klass: type[Exception], handler: Any) -> None:  # noqa: ANN401
    """Add a handler to the error middleware of an app that already served.

    An app builds its middleware once, with the handlers it held then.
    """
    node: Any = app.middleware_stack
    passed: set[int] = set()
    while (
        not isinstance(node, ExceptionMiddleware | None)
        and id(node) not in passed
    ):
        passed.add(id(node))
        node = getattr(node, "app", None)
    if isinstance(node, ExceptionMiddleware):
        node.add_exception_handler(klass, handler)


def _mounted_apps(router: Any, seen: set[int]) -> Iterator[Starlette]:  # noqa: ANN401
    """Yield each Starlette app mounted right under `router`, each once.

    A mount's middleware is looked through, and so are the mounts a
    mounted router and a router FastAPI included hold. The apps a mounted
    app holds are its own to hand down to.
    """
    for route in _routes_of(router):
        if not isinstance(route, Mount | Host):
            continue
        node: Any = route.app
        passed: set[int] = set()
        while not isinstance(node, Starlette | Router | None) and (
            id(node) not in passed
        ):
            passed.add(id(node))
            node = getattr(node, "app", None)
        if not isinstance(node, Starlette | Router) or id(node) in seen:
            continue
        if isinstance(node, Starlette):
            seen.update((id(node), id(node.router)))
            yield node
        else:
            seen.add(id(node))
            yield from _mounted_apps(node, seen)


def _routes_of(router: Any) -> Iterator[Any]:  # noqa: ANN401
    """Yield the routes of `router`, the copies a FastAPI include runs included."""
    for route in getattr(router, "routes", ()):
        if fastapi.is_included(route):
            yield from _included_routes(route, top=True)
        else:
            yield route


def _included_routes(included: Any, *, top: bool) -> Iterator[Any]:  # noqa: ANN401
    """Yield the route copies FastAPI dispatches to through an include."""
    for candidate in fastapi.candidates(included, top=top):
        if fastapi.is_included(candidate):
            yield from _included_routes(candidate, top=False)
        elif (copy := fastapi.copy_of(candidate)) is not None:
            yield copy


def error_response(
    request: Annotated[
        Request,
        Doc("The request being answered, which knows its app."),
    ],
    *,
    status: Annotated[int, Doc("HTTP status code of the response.")],
    detail: Annotated[
        str | None,
        Doc("Explanation of this occurrence, safe to show a client."),
    ] = None,
    extensions: Annotated[
        dict[str, Any] | None,
        Doc("Extra members to carry, where the format has room for them."),
    ] = None,
) -> Response:
    """Answer from your own exception handler in the app's error format.

    Writing a handler of your own is how one error opts out of the shape
    grelmicro installs. This is for the other case: you want your own
    handler and the same shape as everything else.

    ```python
    from grelmicro.integrations.fastapi import error_response


    @app.exception_handler(InsufficientFunds)
    async def handle(request: Request, exc: InsufficientFunds) -> Response:
        return error_response(
            request,
            status=409,
            detail="The account does not hold enough to cover this charge.",
            extensions={"balance": exc.balance},
        )
    ```

    The format is read from the app, so a service that registered
    `ErrorResponses.tmf()` answers in TMF from here too, with no second
    place to keep in step. An app that registered nothing gets RFC 9457.
    """
    from starlette.responses import Response  # noqa: PLC0415

    errors = (
        getattr(request.app.state, "grelmicro_error_responses", None)
        or ErrorResponses()
    )
    rendered = errors.render_status(
        status,
        detail=detail,
        instance=request.url.path,
        extensions=extensions,
    )
    return Response(
        content=rendered.body,
        status_code=rendered.status,
        media_type=rendered.media_type,
        headers=rendered.headers,
    )


def _framework_errors() -> list[tuple[type[Exception], bool]]:
    """Return the framework's own errors, paired with whether they validate.

    Registering these is what makes the whole API answer in one shape. An
    `HTTPException` a handler raises and a request that failed validation
    are errors the client caused, so they belong in the same format as a
    rejection.
    """
    from starlette.exceptions import HTTPException  # noqa: PLC0415

    errors: list[tuple[type[Exception], bool]] = [(HTTPException, False)]
    try:
        from fastapi.exceptions import (  # noqa: PLC0415
            RequestValidationError,
        )
    except ImportError:  # pragma: no cover
        # A plain Starlette app validates nothing, so there is no such
        # error to reshape.
        return errors
    errors.append((RequestValidationError, True))
    return errors


def _is_framework_default(app: Starlette, klass: type[Exception]) -> bool:
    """Return whether the handler for `klass` is the one FastAPI installed.

    FastAPI registers its own handlers in the constructor, so "already
    registered" cannot mean "the app chose this". Only a handler the app
    put there is left alone, which is how it opts one error back out of the
    shared format.

    A plain Starlette app registers nothing, so a missing entry is the same
    answer as a default one.
    """
    registered = app.exception_handlers.get(klass)
    if registered is None:
        return True
    try:
        from fastapi.exception_handlers import (  # noqa: PLC0415
            http_exception_handler,
            request_validation_exception_handler,
        )
    except ImportError:  # pragma: no cover
        return False
    return registered in (
        http_exception_handler,
        request_validation_exception_handler,
    )


def _field_errors(exc: Exception) -> list[dict[str, Any]]:
    """Return the field errors of a validation failure, without the input.

    `loc`, `msg` and `type` tell a client which part of the request to fix.
    `input` only repeats what the client just sent, and `ctx` carries an
    exception object that serializes to nothing useful. Both are dropped.
    """
    raw = getattr(exc, "errors", None)
    entries = raw() if callable(raw) else []
    return [
        {key: value for key, value in entry.items() if key in _FIELD_KEYS}
        for entry in entries
    ]


_FIELD_KEYS = frozenset({"loc", "msg", "type"})
"""Members of a field error that help a client fix its request."""


def _install_framework_handlers(
    app: Starlette,
    http_error: Callable[..., Any],
    validation_error: Callable[..., Any],
) -> None:
    """Reshape the framework's own errors into the registered format.

    A handler the app registered itself is left alone. The one grelmicro
    installs for validation is recorded, so anything that documents the
    schema can tell whether grelmicro is still the one answering.
    """
    for klass, validates in _framework_errors():
        if not _is_framework_default(app, klass):
            continue
        handler = validation_error if validates else http_error
        app.add_exception_handler(klass, handler)
        if validates:
            app.state.grelmicro_validation_handler = handler


def _structured_detail(detail: Any) -> dict[str, Any] | None:  # noqa: ANN401
    """Return the extension members a non-string `detail` becomes.

    FastAPI documents a dict or a list there, and dropping it would lose a
    payload the app meant the client to read.

    A mapping is what an extension member already is, so its entries are
    carried as members in their own right. Anything else goes under
    `errors`, the name RFC 9457 readers expect a list of sub-problems
    under. A name that would displace one of the five standard members is
    dropped by `build`, so merging is safe.
    """
    if detail is None or isinstance(detail, str):
        return None
    if isinstance(detail, dict):
        return dict(detail)
    return {"errors": detail}


error_response.__module__ = "grelmicro.integrations.starlette"
