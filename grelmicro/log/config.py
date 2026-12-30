"""Logging Configuration."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from typing_extensions import Doc

from grelmicro._config import any_case
from grelmicro._timezone import UTC_NAME
from grelmicro.types import LogLevel, TimeZoneName

try:
    import opentelemetry.trace as _otel_trace
except ImportError:  # pragma: no cover
    _otel_trace: Any = None  # type: ignore[no-redef]

type LogFormat = Literal["auto", "json", "logfmt", "text", "pretty"]
"""Built-in log format, matched in any case."""

type LogBackend = Literal["loguru", "structlog", "stdlib"]
"""Logging backend selection, matched in any case."""

type LogSerializer = Literal["auto", "stdlib", "orjson"]
"""JSON serializer selection, matched in any case."""


class LogConfig(BaseModel, frozen=True, extra="forbid"):
    """Log Config."""

    backend: Annotated[
        LogBackend,
        any_case(LogBackend),
        Field(validate_default=True),
        Doc("Logging backend implementation."),
    ] = "stdlib"
    level: Annotated[
        LogLevel,
        any_case(LogLevel),
        Field(validate_default=True),
        Doc("Log level threshold."),
    ] = "INFO"
    format: Annotated[
        LogFormat | str,
        Doc("Log format. Built-in option or a custom template string."),
        Field(union_mode="left_to_right", validate_default=True),
        any_case(LogFormat),
    ] = "auto"
    timezone: Annotated[
        TimeZoneName,
        Doc("IANA timezone for timestamps."),
    ] = TimeZoneName(UTC_NAME)
    json_serializer: Annotated[
        LogSerializer,
        any_case(LogSerializer),
        Field(validate_default=True),
        Doc(
            "JSON serializer used for structured output. `auto` writes "
            "with pydantic_core, each line as 0.45.7 wrote it. `stdlib` "
            "writes what the standard library writes on its own. `orjson` "
            "warns `OrjsonSerializerWarning` and writes as `auto`."
        ),
    ] = "auto"
    caller_enabled: Annotated[
        bool,
        Doc("Include caller (function and line) in log records."),
    ] = False
    otel_enabled: Annotated[
        bool,
        Doc("Extract OpenTelemetry trace context into log records."),
    ] = _otel_trace is not None
    uvicorn_enabled: Annotated[
        bool,
        Doc(
            "Take over uvicorn's own loggers so they match this format and "
            "write to the same stream. Uvicorn installs its own handlers with "
            "propagation off, so without this its lines keep their own format "
            "and the process emits two. Turn it off only when something "
            "other than grelmicro owns uvicorn's logging."
        ),
    ] = True
    credential_masking_enabled: Annotated[
        bool,
        Doc(
            "Write `***` for the value of a top-level field whose name "
            "names a credential, such as `password` or `api_key`, by the "
            "rule `describe()` masks config fields by. Off by default. A "
            "nested value, the message and an error are written as given."
        ),
    ] = False
    queue_enabled: Annotated[
        bool,
        Doc(
            "Hand log writes to a background thread. The record is "
            "rendered on the calling thread and queued, so a slow sink "
            "no longer blocks the event loop. A full queue drops the "
            "arriving record and reports the count."
        ),
    ] = False
    queue_size: Annotated[
        int,
        Doc("How many rendered records the queue holds before dropping."),
        Field(gt=0),
    ] = 10_000
