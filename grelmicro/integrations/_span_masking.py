"""The request URL masked on every request span, FastAPI's own included.

Light on purpose: `micro.install(app)` loads it for every FastAPI app,
traced or not.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from opentelemetry import trace

from grelmicro._redact import _redact_query_values, redact_target, redact_url

if TYPE_CHECKING:
    from collections.abc import Mapping

    from opentelemetry.trace import Span

__all__ = ["masked_tracer", "redact_span_attributes"]


def redact_span_attributes(
    attributes: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Return span attributes with the request's URL masked, as the access log masks it.

    Every span grelmicro records or hands on passes here: Starlette's and
    Litestar's, and FastAPI's own. A URL with a password in the path is
    redacted as `redact_url` reads it, and every query value is recorded
    as `REDACTED`. A query part that has no value, or a name that could
    hold one, is recorded as `REDACTED` whole.
    """
    if attributes is None:
        return None
    masked = dict(attributes)
    for key, value in attributes.items():
        if not isinstance(value, str):
            continue
        if key == "url.path":
            masked[key] = redact_url(value)
        elif key == "url.query":
            masked[key] = _redact_query_values(value, _REDACTED) or ""
        elif key in _FULL_URL_ATTRIBUTES:
            masked[key] = _full_url(value)
        elif key == "http.target":
            masked[key] = redact_target(value, _REDACTED)
    return masked


_REDACTED: Final = "REDACTED"
"""Stands in for a query value, as the HTTP semantic conventions record it."""

_FULL_URL_ATTRIBUTES: Final = frozenset({"url.full", "http.url"})
"""The attributes that carry a whole URL: the current name and the old one."""


def _full_url(url: str) -> str:
    """Return a whole URL with its password, query values and fragment masked."""
    before, separator, _fragment = url.partition("#")
    base, mark, query = before.partition("?")
    shown = redact_url(base)
    if mark:
        shown += f"?{_redact_query_values(query, _REDACTED) or ''}"
    if separator:
        shown += f"#{_REDACTED}"
    return shown


def masked_tracer(tracer: trace.Tracer) -> trace.Tracer:
    """Return `tracer`, with each span it starts recording the URL masked.

    FastAPI records its own request spans. Its tracer is handed through
    this, so they mask the URL as grelmicro's own spans do.
    """
    return (
        tracer if isinstance(tracer, _MaskedTracer) else _MaskedTracer(tracer)
    )


class _MaskedTracer(trace.Tracer):
    """A tracer that starts its spans with `redact_span_attributes` applied.

    Each call is handed on as it came, as OpenTelemetry's own proxy tracer
    hands it on, with only the attributes replaced.
    """

    def __init__(self, tracer: trace.Tracer) -> None:
        self._tracer = tracer

    def start_span(self, *args: Any, **kwargs: Any) -> Span:  # noqa: ANN401
        return self._tracer.start_span(*_masked(args, kwargs), **kwargs)

    def start_as_current_span(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._tracer.start_as_current_span(
            *_masked(args, kwargs), **kwargs
        )


_ATTRIBUTES_AT: Final = 3
"""Where `attributes` sits among the positional arguments of a span start."""


def _masked(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[Any, ...]:
    """Mask the attributes of a span start, passed by position or by name.

    `kwargs` is changed in place, and the positional arguments returned.
    """
    if "attributes" in kwargs:
        kwargs["attributes"] = redact_span_attributes(kwargs["attributes"])
    if len(args) > _ATTRIBUTES_AT:
        masked = redact_span_attributes(args[_ATTRIBUTES_AT])
        return (*args[:_ATTRIBUTES_AT], masked, *args[_ATTRIBUTES_AT + 1 :])
    return args
