"""Instrument decorator: wraps a function to emit an OTel span and attach structured log context."""

from __future__ import annotations

import functools
import inspect
import sys
from annotationlib import Format
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    ParamSpec,
    TypeVar,
    cast,
    overload,
)

from typing_extensions import Doc

from grelmicro._async import is_async_callable
from grelmicro._context import pop_context as _pop_context
from grelmicro._context import push_context as _push_context
from grelmicro._wrapping import refuse_registered
from grelmicro.metrics._naming import callable_name, unwrap_callable
from grelmicro.trace._otel import GlobalTracer
from grelmicro.trace._otel import get as _get_otel

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Set as AbstractSet

P = ParamSpec("P")
R = TypeVar("R")

_IMPLICIT_PARAMS = frozenset({"self", "cls"})

_DEFAULT_SENSITIVE_NAMES = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "secret",
        "client_secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "apikey",
        "api_key",
        "authorization",
        "auth_header",
        "bearer",
        "credential",
        "credentials",
        "private_key",
        "privatekey",
        "client_assertion",
        "assertion",
        "subject_token",
        "cookie",
        "cookies",
        "session_id",
        "sessionid",
    }
)


def _record_exception(otel_span: Any) -> None:  # noqa: ANN401
    """Record the current exception on an OTel span."""
    if (
        otel_span is not None
        and hasattr(otel_span, "is_recording")
        and otel_span.is_recording()
    ):
        exc = sys.exc_info()[1]
        otel = _get_otel()
        if exc is not None and otel is not None:  # pragma: no branch
            otel_span.set_status(otel.status_code.ERROR, str(exc))
            otel_span.record_exception(exc)


def _make_extract_fields(
    sig: inspect.Signature,
    skip_set: AbstractSet[str],
    *,
    skip_all: bool,
) -> Callable[..., dict[str, Any]]:
    """Create a field extractor closure for the given signature.

    The entries of a `**kwargs` parameter go through the same name filter
    as the named parameters.
    """
    var_keyword = next(
        (
            param.name
            for param in sig.parameters.values()
            if param.kind is inspect.Parameter.VAR_KEYWORD
        ),
        None,
    )

    def _kept(name: str) -> bool:
        return (
            name not in skip_set
            and name not in _IMPLICIT_PARAMS
            and name.lower() not in _DEFAULT_SENSITIVE_NAMES
        )

    def _extract_fields(
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> dict[str, Any]:
        if skip_all:
            return {}
        try:
            bound = sig.bind(*args, **kwargs)
            bound.apply_defaults()
        except TypeError, ValueError:
            return {}
        fields = {k: v for k, v in bound.arguments.items() if _kept(k)}
        if var_keyword in fields:
            fields[var_keyword] = {
                k: v for k, v in fields[var_keyword].items() if _kept(k)
            }
        return fields

    return _extract_fields


@overload
def instrument[**P, R](func: Callable[P, R]) -> Callable[P, R]: ...


@overload
def instrument(
    *,
    name: str | None = None,
    skip: AbstractSet[str] | None = None,
    skip_all: bool = False,
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def instrument[**P, R](
    func: Annotated[
        Callable[P, R] | None,
        Doc(
            """
            The function to instrument. Bound automatically when `@instrument`
            is used bare. `None` when called with arguments (`@instrument(...)`)
            so the inner decorator can wrap the target.
            """,
        ),
    ] = None,
    *,
    name: Annotated[
        str | None,
        Doc(
            """
            Override the span name. Defaults to the wrapped function's
            qualified name.
            """,
        ),
    ] = None,
    skip: Annotated[
        AbstractSet[str] | None,
        Doc(
            """
            Argument names to exclude from the span attributes and log
            context, in addition to the built-in sensitive-name filter
            (`password`, `token`, `secret`, `authorization`, `cookie`,
            ... matched case-insensitively). Use this for arguments
            whose string form may carry sensitive data not covered by
            the default list (raw request bodies, custom auth headers).
            """,
        ),
    ] = None,
    skip_all: Annotated[
        bool,
        Doc(
            """
            If `True`, record no argument values at all. The span is still
            emitted and the function is still wrapped; only the per-argument
            attributes are dropped.
            """,
        ),
    ] = False,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Instrument a function with span context and logging enrichment.

    Creates an OTel span (if tracing configured) and pushes function
    arguments as context fields into log records. Like Rust's ``#[instrument]``.

    When an exception propagates, the OTel span is marked as ERROR and
    the exception is recorded on the span.

    Note:
        Argument values are stringified (``str()``) when sent to OTel.
        Arguments named like common secrets (``password``, ``token``,
        ``secret``, ``authorization``, ``cookie``, ...) are filtered out
        by default. Pass extra names via ``skip`` for arguments whose
        string representation may contain sensitive data outside the
        default list.

    Args:
        func: The function to instrument (set automatically for bare decorator).
        name: Custom span name. Defaults to the function's qualified name.
        skip: Argument names to exclude from context (any set-like collection).
        skip_all: If True, do not record any arguments.
    """
    skip_set = skip or frozenset()

    def decorator(fn: Callable[P, R]) -> Callable[P, R]:
        refuse_registered(fn, "@instrument")
        span_name = name or callable_name(fn)
        extract = _make_extract_fields(
            inspect.signature(fn, annotation_format=Format.FORWARDREF),
            skip_set,
            skip_all=skip_all,
        )
        otel = _get_otel()
        tracer = (
            GlobalTracer(otel.trace, unwrap_callable(fn).__module__)
            if otel is not None
            else None
        )

        if is_async_callable(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                fields = extract(args, kwargs)
                token = _push_context(fields)
                try:
                    if tracer is not None:
                        with tracer.get().start_as_current_span(
                            span_name,
                            attributes={k: str(v) for k, v in fields.items()},
                            record_exception=False,
                            set_status_on_exception=False,
                        ) as otel_span:
                            try:
                                return await fn(*args, **kwargs)
                            except BaseException:
                                _record_exception(otel_span)
                                raise
                    return await fn(*args, **kwargs)
                finally:
                    _pop_context(token)

            return cast("Callable[P, R]", async_wrapper)

        @functools.wraps(fn)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            fields = extract(args, kwargs)
            token = _push_context(fields)
            try:
                if tracer is not None:
                    with tracer.get().start_as_current_span(
                        span_name,
                        attributes={k: str(v) for k, v in fields.items()},
                        record_exception=False,
                        set_status_on_exception=False,
                    ) as otel_span:
                        try:
                            return fn(*args, **kwargs)
                        except BaseException:
                            _record_exception(otel_span)
                            raise
                return fn(*args, **kwargs)
            finally:
                _pop_context(token)

        return cast("Callable[P, R]", sync_wrapper)

    if func is not None:
        return decorator(func)

    return decorator
