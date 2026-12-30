"""Loguru Logging Backend."""

from __future__ import annotations

import traceback as tb_module
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, tzinfo
from typing import TYPE_CHECKING, Any

from grelmicro._context import merge_context_into as _merge_context_into
from grelmicro.errors import DependencyNotFoundError
from grelmicro.log._queue import get_stream
from grelmicro.log._shared import (
    LOGURU_JSON_FORMAT,
    LOGURU_LOGFMT_FORMAT,
    _stdlib_json_dumps,
    get_otel_trace_context,
    load_settings,
    logfmt_dumps,
    mask_credential_fields,
    render_pretty_lines,
    render_text_line,
)
from grelmicro.log._stdlib import build_formatter, install_root
from grelmicro.log.config import LogConfig
from grelmicro.log.types import ErrorDict

try:
    import loguru
except ImportError as exc:
    raise DependencyNotFoundError(module="loguru") from exc

if TYPE_CHECKING:
    from loguru import FormatFunction, Record

_LOGURU_INTERNAL_KEYS = frozenset(
    {
        "serialized",
        "localtime",
        "logfmt_serialized",
    }
)

JSON_FORMAT = LOGURU_JSON_FORMAT
LOGFMT_FORMAT = LOGURU_LOGFMT_FORMAT


def _build_loguru_record(
    record: Record,
    timezone: tzinfo,
    *,
    caller_enabled: bool = False,
    masking: bool = True,
) -> dict[str, Any]:
    """Build a structured record dict from a loguru Record."""
    # Context fields < log extras < core fields (last wins)
    log_record: dict[str, Any] = {}
    _merge_context_into(log_record)
    log_record.update(
        {
            k: v
            for k, v in record["extra"].items()
            if k not in _LOGURU_INTERNAL_KEYS
        }
    )
    if masking:
        mask_credential_fields(log_record)
    # combine() converts loguru's datetime subclass to stdlib datetime
    ldt = record["time"]
    log_record["time"] = datetime.combine(
        ldt.date(), ldt.time(), tzinfo=ldt.tzinfo
    ).astimezone(timezone)
    log_record["level"] = record["level"].name
    log_record["msg"] = record["message"]
    log_record["logger"] = record["name"]
    if caller_enabled:
        log_record["caller"] = f"{record['function']}:{record['line']}"

    # trace_id/span_id already merged via dict.update from record["extra"]
    exception = record["exception"]
    if exception and exception.type:
        error = ErrorDict(
            type=exception.type.__name__,
            message=str(exception.value),
        )
        if exception.traceback:  # pragma: no branch
            error["stack"] = "".join(
                tb_module.format_exception(
                    exception.type, exception.value, exception.traceback
                )
            )
        log_record["error"] = error

    return log_record


class _LoguruPatcher:
    """Internal patcher for enriching loguru records.

    Args:
        json_dumps: JSON serializer function. Falls back to ``_stdlib_json_dumps``
            when ``None`` (the default). Must be provided explicitly when
            ``enable_json=True`` and a non-stdlib serializer is desired.
    """

    def __init__(
        self,
        *,
        timezone: tzinfo = UTC,
        enable_localtime: bool = False,
        enable_json: bool = False,
        enable_logfmt: bool = False,
        enable_caller: bool = False,
        enable_otel: bool = False,
        json_dumps: Callable[[Mapping[str, Any]], str] | None = None,
        masking: bool = True,
    ) -> None:
        self.masking = masking
        self.timezone = timezone
        self.enable_localtime = enable_localtime
        self.enable_json = enable_json
        self.enable_logfmt = enable_logfmt
        self.enable_caller = enable_caller
        self.enable_otel = enable_otel
        self.json_dumps = json_dumps

    def __call__(self, record: Record) -> None:
        if self.enable_otel:
            _otel_patcher(record)
        if self.enable_localtime:
            _localtime_patcher(record, timezone=self.timezone)
        if self.enable_json:
            _json_patcher(
                record,
                timezone=self.timezone,
                caller_enabled=self.enable_caller,
                json_dumps=self.json_dumps,
                masking=self.masking,
            )
        if self.enable_logfmt:
            _logfmt_patcher(
                record,
                timezone=self.timezone,
                caller_enabled=self.enable_caller,
                masking=self.masking,
            )


def _json_patcher(
    record: Record,
    *,
    timezone: tzinfo | None = None,
    caller_enabled: bool = False,
    json_dumps: Callable[[Mapping[str, Any]], str] | None = None,
    masking: bool = True,
) -> None:
    """Patch the record with JSON serialization."""
    serializer = json_dumps or _stdlib_json_dumps
    tz = timezone or UTC
    log_record = _build_loguru_record(
        record, tz, caller_enabled=caller_enabled, masking=masking
    )
    record["extra"]["serialized"] = serializer(log_record)


def _logfmt_patcher(
    record: Record,
    *,
    timezone: tzinfo | None = None,
    caller_enabled: bool = False,
    masking: bool = True,
) -> None:
    """Patch the record with logfmt serialization."""
    tz = timezone or UTC
    log_record = _build_loguru_record(
        record, tz, caller_enabled=caller_enabled, masking=masking
    )
    record["extra"]["logfmt_serialized"] = logfmt_dumps(log_record)


def _localtime_patcher(
    record: Record,
    *,
    timezone: tzinfo | None = None,
) -> None:
    """Patch the record with localized time (format: YYYY-MM-DD HH:MM:SS.mmm)."""
    record["extra"]["localtime"] = (
        record["time"]
        .astimezone(timezone or UTC)
        .strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    )


def _otel_patcher(record: Record) -> None:
    """Patch the record with OpenTelemetry trace context (no-op if unavailable)."""
    trace_context = get_otel_trace_context()
    if trace_context:
        record["extra"]["trace_id"] = trace_context["trace_id"]
        record["extra"]["span_id"] = trace_context["span_id"]


def _json_formatter(record: Record) -> str:  # noqa: ARG001
    """Return pre-serialized JSON from patcher. Suppresses loguru's auto-traceback."""
    return JSON_FORMAT + "\n"


def _logfmt_formatter(record: Record) -> str:  # noqa: ARG001
    """Return pre-serialized logfmt from patcher. Suppresses loguru's auto-traceback."""
    return LOGFMT_FORMAT + "\n"


def _escape_loguru_tags(text: str) -> str:
    """Escape the line so loguru writes it as it reads.

    Angle brackets are escaped for loguru's colorizer, and braces for the
    `format_map` loguru runs on the returned string.
    """
    return text.replace("<", r"\<").replace("{", "{{").replace("}", "}}")


def _discard(_message: object) -> None:
    """Sink that drops every message."""


def _make_text_formatter(
    timezone: tzinfo,
    *,
    caller_enabled: bool,
    colors: bool,
    masking: bool = True,
) -> FormatFunction:
    """Create a text format function with captured settings."""

    def _formatter(record: Record) -> str:
        log_record = _build_loguru_record(
            record, timezone, caller_enabled=caller_enabled, masking=masking
        )
        return (
            _escape_loguru_tags(render_text_line(log_record, colors=colors))
            + "\n"
        )

    return _formatter


def _make_pretty_formatter(
    timezone: tzinfo,
    *,
    caller_enabled: bool,
    colors: bool,
    masking: bool = True,
) -> FormatFunction:
    """Create a pretty format function with captured settings."""

    def _formatter(record: Record) -> str:
        log_record = _build_loguru_record(
            record, timezone, caller_enabled=caller_enabled, masking=masking
        )
        return (
            _escape_loguru_tags(render_pretty_lines(log_record, colors=colors))
            + "\n"
        )

    return _formatter


def configure(config: LogConfig | None = None) -> None:
    """Configure logging with loguru.

    Simple twelve-factor app logging configuration that logs to stdout.

    Environment Variables:
        LOG_LEVEL: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL). Default: INFO
        LOG_FORMAT: Log format (auto, json, logfmt, text, pretty). Default: auto
        LOG_TIMEZONE: IANA timezone for timestamps (e.g., "UTC", "Europe/Zurich"). Default: UTC
        LOG_CALLER_ENABLED: Include caller (function:line) in log records. Default: False
        LOG_OTEL_ENABLED: Enable OpenTelemetry trace context extraction.
            Default: True if OpenTelemetry is installed, else False.

    Raises:
        DependencyNotFoundError: If OpenTelemetry is enabled but not installed.
        SettingsValidationError: If environment variables are invalid.
    """
    settings, timezone, resolved_format, json_dumps, colors = load_settings(
        config
    )
    caller = settings.caller_enabled

    logger = loguru.logger
    log_format: str | FormatFunction = resolved_format
    needs_json = False
    needs_logfmt = False
    needs_localtime = False

    if log_format == "json" or (
        isinstance(log_format, str) and log_format.strip() == JSON_FORMAT
    ):
        log_format = _json_formatter
        needs_json = True
    elif log_format == "logfmt" or (
        isinstance(log_format, str) and log_format.strip() == LOGFMT_FORMAT
    ):
        log_format = _logfmt_formatter
        needs_logfmt = True
    elif log_format == "pretty":
        log_format = _make_pretty_formatter(
            timezone,
            caller_enabled=caller,
            colors=colors,
            masking=settings.credential_masking_enabled,
        )
    elif log_format == "text":
        log_format = _make_text_formatter(
            timezone,
            caller_enabled=caller,
            colors=colors,
            masking=settings.credential_masking_enabled,
        )
    elif isinstance(log_format, str):  # pragma: no branch
        needs_json = "extra[serialized]" in log_format
        needs_logfmt = "extra[logfmt_serialized]" in log_format
        needs_localtime = "extra[localtime]" in log_format

    # Loguru checks a format when a sink is added. A probe sink runs that
    # check before anything is replaced, so a refused format leaves the
    # earlier patcher and sinks in place.
    logger.remove(logger.add(_discard, level=settings.level, format=log_format))

    if needs_localtime or needs_json or needs_logfmt or settings.otel_enabled:
        patcher = _LoguruPatcher(
            timezone=timezone,
            enable_localtime=needs_localtime,
            enable_json=needs_json,
            enable_logfmt=needs_logfmt,
            enable_caller=caller,
            enable_otel=settings.otel_enabled,
            json_dumps=json_dumps,
            masking=settings.credential_masking_enabled,
        )
        logger.configure(patcher=patcher)
    else:
        # `configure()` replaces the patcher only when it is given one, so
        # reconfiguring from a format that needed a patcher to one that
        # does not would leave the old patcher serializing every record.
        logger.configure(patcher=lambda _record: None)

    logger.remove()
    logger.add(
        get_stream(),
        level=settings.level,
        format=log_format,
    )

    # Standard library records render through the same writers, so a
    # dependency logging through `logging` reads like the app's own lines
    # instead of falling through to `logging.lastResort`.
    install_root(
        build_formatter(
            resolved_format,
            timezone=timezone,
            json_dumps=json_dumps,
            colors=colors,
            caller_enabled=caller,
            otel_enabled=settings.otel_enabled,
            masking=settings.credential_masking_enabled,
        ),
        level=settings.level,
    )
