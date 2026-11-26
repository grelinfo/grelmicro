"""Shared logging utilities."""

import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, tzinfo
from typing import Any, Literal, NamedTuple, TypeIs, get_args

from pydantic import ValidationError

from grelmicro._config import resolve_config
from grelmicro._timezone import SHARED_TIMEZONE_ENV, resolve_timezone
from grelmicro.errors import (
    DependencyNotFoundError,
    SettingsValidationError,
)
from grelmicro.log.config import (
    LogConfig,
    LogFormat,
    LogSerializer,
)

try:
    from opentelemetry import trace
except ImportError:  # pragma: no cover
    trace: Any = None  # type: ignore[no-redef]

from grelmicro._json import has_orjson

try:
    from orjson import OPT_NON_STR_KEYS as _OPT_NON_STR_KEYS
    from orjson import dumps as _orjson_dumps
except ImportError:  # pragma: no cover
    _orjson_dumps: Any = None  # type: ignore[no-redef]
    _OPT_NON_STR_KEYS = 0

_LEVEL_WIDTH = 8
"""Column the level is padded to in the text format."""

KeyMode = Literal["logger", "level", "global", "template", "rendered"]
"""Shared key strategy vocabulary for the log filters."""


def _log_json_default(obj: object) -> str:
    """Encode a value a log record carried that JSON has no representation for.

    Falls back to ``repr`` rather than raising. A log call must not be able to
    take down logging: an ``extra={"url": httpx.URL(...)}`` is a record whose
    author wanted it written down, and rendering it as text keeps the line and
    every field beside it. Elsewhere `json_default` still raises, because a
    cache value that cannot round-trip is a real error.
    """
    if isinstance(obj, datetime):
        return obj.isoformat()
    return repr(obj)


def orjson_record_dumps(obj: object, **kwargs: Any) -> bytes:  # noqa: ANN401
    """Serialize a log record with orjson, keeping the line on odd values.

    orjson refuses a non-string dict key, where the standard library writes
    it as a string. The retry writes the record the same way rather than
    losing it, and only a record that carries such a key pays for it:
    `OPT_NON_STR_KEYS` costs about 80% on every call when it is always on.

    `kwargs` reaches `orjson.dumps`, so a caller keeps its own `default`.
    An `option` a caller passed is merged rather than replaced, since
    overwriting it would raise a second, more confusing `TypeError`.

    Anything orjson still refuses goes to the standard library, which
    writes values orjson has no encoding for, an integer wider than 64 bits
    among them. `orjson.JSONEncodeError` subclasses `TypeError`, so both
    arms of this catch every way orjson can decline a record. The fallback
    keeps the caller's `default`, so one field taking this route does not
    change how the rest of the record renders. Non-ASCII text still comes
    back escaped, because that is what the standard library writes.

    A dict key the standard library also refuses, a tuple among them,
    raises from here. Both libraries decline it, so there is nothing left
    to fall back to.
    """
    try:
        return _orjson_dumps(obj, **kwargs)
    except TypeError:
        option = kwargs.pop("option", 0) | _OPT_NON_STR_KEYS
        try:
            return _orjson_dumps(obj, option=option, **kwargs)
        except TypeError:
            return json.dumps(
                obj,
                separators=(",", ":"),
                default=kwargs.get("default", _log_json_default),
            ).encode("utf-8")


def orjson_record_dumps_str(obj: object, **kwargs: Any) -> str:  # noqa: ANN401
    """Return `orjson_record_dumps` as text, for a writer that takes `str`."""
    return orjson_record_dumps(obj, **kwargs).decode("utf-8")


def _orjson_log_dumps(obj: Mapping[str, Any]) -> str:
    """Serialize a log record with orjson, rendering odd values as text."""
    return orjson_record_dumps_str(obj, default=repr)


def _stdlib_json_dumps(obj: object) -> str:
    """Serialize object to JSON string using stdlib json.

    Always uses the standard library ``json`` module regardless of
    whether ``orjson`` is installed. Used when the user explicitly
    selects ``LOG_JSON_SERIALIZER=stdlib``.
    """
    return json.dumps(obj, separators=(",", ":"), default=_log_json_default)


def has_opentelemetry() -> bool:
    """Check if OpenTelemetry is available."""
    return trace is not None


def get_otel_trace_context() -> dict[str, str]:
    """Extract OpenTelemetry trace context from current span.

    Returns:
        Dictionary with trace_id and span_id if active span exists,
        otherwise empty dictionary.
    """
    if not trace:
        return {}

    span = trace.get_current_span()
    span_context = span.get_span_context()

    if not span_context.is_valid:
        return {}

    return {
        "trace_id": format(span_context.trace_id, "032x"),
        "span_id": format(span_context.span_id, "016x"),
    }


# ---------------------------------------------------------------------------
# ANSI Color Support
# ---------------------------------------------------------------------------

_RESET = "\033[0m"
_DIM = "\033[2m"
_BOLD = "\033[1m"

_LEVEL_COLORS: dict[str, str] = {
    "DEBUG": "\033[34m",  # Blue
    "INFO": "\033[32m",  # Green
    "WARNING": "\033[33m",  # Yellow
    "ERROR": "\033[31m",  # Red
    "CRITICAL": "\033[1;31m",  # Bold Red
}

_CALLER_COLOR = "\033[36m"  # Cyan


LOGURU_JSON_FORMAT = "{extra[serialized]}"
"""Loguru template that renders the serialized record, and nothing else."""

LOGURU_LOGFMT_FORMAT = "{extra[logfmt_serialized]}"
"""Loguru template that renders the logfmt record, and nothing else."""


_FORMATS: frozenset[str] = frozenset(get_args(LogFormat.__value__))
"""The built-in format names in lowercase, which no loguru template spells."""


def _is_format(value: str) -> TypeIs[LogFormat]:
    """Return whether `value` names a built-in format."""
    return value in _FORMATS


def resolve_template_format(
    resolved_format: LogFormat | str,
) -> LogFormat:
    """Return the format a loguru template renders, as one of ours.

    A loguru template is loguru's, and nothing else in the process can
    read one: not a `logging.Formatter`, not the uvicorn formatter. Two
    templates render exactly what a format of ours renders, and a template
    that is one of those is read as that format, so every writer in the
    process agrees.

    A template that merely mentions the serialized record renders it
    inside something else, `"{time} | {extra[serialized]}"` for one, and
    nothing else here produces that. It reads as text, which is a format
    of ours rather than half of the app's.
    """
    if _is_format(resolved_format):
        return resolved_format
    template = resolved_format.strip()
    if template == LOGURU_JSON_FORMAT:
        return "json"
    if template == LOGURU_LOGFMT_FORMAT:
        return "logfmt"
    return "text"


def should_colorize() -> bool:
    """Determine whether output should use ANSI colors.

    Follows the NO_COLOR (https://no-color.org) and FORCE_COLOR conventions.
    Falls back to TTY detection on sys.stdout.
    """
    if os.environ.get("FORCE_COLOR") is not None:
        return True
    if os.environ.get("NO_COLOR") is not None:
        return False
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def as_log_config(
    config: LogConfig | Mapping[str, Any] | None,
) -> LogConfig | None:
    """Read `config` as a `LogConfig`, whatever shape it arrived in.

    A `dictConfig` document carries its settings as a plain mapping, so it
    stays JSON, and the factories it names take them back as a config.

    Raises:
        SettingsValidationError: If the mapping is not a valid config.
    """
    if config is None or isinstance(config, LogConfig):
        return config
    try:
        return LogConfig.model_validate(config)
    except ValidationError as error:
        # The raw pydantic error carries `input_value`, and a document is
        # written from settings that can name a credential.
        # `SettingsValidationError` renders the field and the reason
        # without the input, the same as every other way in.
        raise SettingsValidationError(error) from None


def resolve_use_colors(
    resolved_format: LogFormat | str,
    *,
    colors: bool,
    use_colors: bool | None,
) -> bool:
    """Return whether to colorize, letting `use_colors` override the detection.

    `None` keeps what `load_settings` worked out from `NO_COLOR`,
    `FORCE_COLOR` and the terminal. A bool is the answer an application
    server was told to give, which is how `--no-use-colors` reaches a
    formatter built from a `dictConfig`.

    A format that has no colors to turn on stays uncolored either way.
    JSON and logfmt are read by a machine, and an escape sequence in a
    field would break the parse rather than brighten it.
    """
    if use_colors is None:
        return colors
    return use_colors and resolve_template_format(resolved_format) in (
        "text",
        "pretty",
    )


def colorize_level(level: str) -> str:
    """Return the level string wrapped in its ANSI color."""
    color = _LEVEL_COLORS.get(level, "")
    if not color:
        return level
    return f"{color}{level}{_RESET}"


def dim(text: str) -> str:
    """Wrap text in ANSI dim."""
    return f"{_DIM}{text}{_RESET}"


def colorize_caller(caller: str) -> str:
    """Wrap caller in cyan."""
    return f"{_CALLER_COLOR}{caller}{_RESET}"


# ---------------------------------------------------------------------------
# Logfmt Serializer
# ---------------------------------------------------------------------------

_LOGFMT_SAFE = re.compile(r"^[a-zA-Z0-9._/@:\-+]+$")


def _logfmt_format_value(value: object) -> str:
    """Format a single value for logfmt output."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat()
    s = str(value)
    if not s:
        return '""'
    if _LOGFMT_SAFE.fullmatch(s):
        return s
    escaped = (
        s.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


_CORE_KEYS_ORDER = (
    "time",
    "level",
    "msg",
    "logger",
    "caller",
    "trace_id",
    "span_id",
    "error",
)
_CORE_KEYS = frozenset(_CORE_KEYS_ORDER)


def _logfmt_flatten(
    record: Mapping[str, Any],
    prefix: str = "",
) -> list[tuple[str, str]]:
    """Flatten a record dict into logfmt key=value pairs.

    Nested dicts use dot notation (e.g. error.type=ValueError).
    None values are omitted.
    """
    pairs: list[tuple[str, str]] = []
    for key, value in record.items():
        full_key = f"{prefix}.{key}" if prefix else key
        if value is None:
            continue
        if isinstance(value, dict):
            pairs.extend(_logfmt_flatten(value, full_key))
        else:
            pairs.append((full_key, _logfmt_format_value(value)))
    return pairs


def logfmt_dumps(record: Mapping[str, Any]) -> str:
    """Serialize a record dict to logfmt format.

    Core fields are emitted first in fixed order, followed by extras.
    """
    pairs: list[tuple[str, str]] = []

    for key in _CORE_KEYS_ORDER:
        if key not in record:
            continue
        value = record[key]
        if value is None:
            continue
        if isinstance(value, dict):
            pairs.extend(_logfmt_flatten(value, key))
        else:
            pairs.append((key, _logfmt_format_value(value)))

    for key, value in record.items():
        if key in _CORE_KEYS or value is None:
            continue
        if isinstance(value, dict):
            pairs.extend(_logfmt_flatten(value, key))
        else:
            pairs.append((key, _logfmt_format_value(value)))

    return " ".join(f"{k}={v}" for k, v in pairs)


# ---------------------------------------------------------------------------
# Text & Pretty Renderers
# ---------------------------------------------------------------------------

_RED = "\033[31m"


def format_extras(
    record: Mapping[str, Any], extra_skip: frozenset[str] = frozenset()
) -> str:
    """Format extra context fields as key=value pairs."""
    skip = _CORE_KEYS | extra_skip
    return " ".join(f"{k}={v}" for k, v in record.items() if k not in skip)


def _format_localtime(moment: datetime) -> str:
    """Render a timestamp with its UTC offset.

    The offset makes a line self-describing, so a reader never has to know
    which timezone the service was configured with. UTC renders as ``Z``
    to keep the common line short. Any other zone renders the numeric
    offset, which is what tells apart the two passes of a repeated hour
    after a fall-back transition.
    """
    rendered = moment.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    offset = moment.strftime("%z")
    if not offset or offset == "+0000":
        return f"{rendered}Z"
    return f"{rendered}{offset[:-2]}:{offset[-2:]}"


_LINE_ESCAPES = {
    **{
        code: f"\\x{code:02x}"
        for code in (*range(0x20), *range(0x7F, 0xA0))
        if code != ord("\t")
    },
    ord("\n"): "\\n",
    ord("\r"): "\\r",
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}
"""Escapes for the characters that would break or rewrite a text line."""


def _one_line(text: str) -> str:
    """Return `text` with every line-breaking or control character escaped.

    A tab is kept as it is.
    """
    if text.isprintable():
        return text
    return text.translate(_LINE_ESCAPES)


def render_text_line(
    record: Mapping[str, Any],
    *,
    colors: bool,
    extra_skip: frozenset[str] = frozenset(),
) -> str:
    """Render a text log from a flat record dict.

    A newline, a carriage return, or another control character in the
    source, the message, or a field is written escaped. The stack of an
    error follows on indented lines, so no text can start a line of its own.
    """
    localtime = _format_localtime(record["time"])
    level = record["level"]
    # Padded after colorizing, not before. A padded level does not match
    # the color table, and padding the colored string counts the escape
    # sequence as width, so the columns stop lining up.
    padding = " " * max(_LEVEL_WIDTH - len(level), 0)
    logger = record["logger"]
    caller = record.get("caller")
    source = _one_line(f"{logger}:{caller}" if caller else logger)
    msg = _one_line(str(record["msg"]))
    fields = [
        f"{key}={record[key]}"
        for key in ("trace_id", "span_id")
        if record.get(key) is not None
    ]
    extras = format_extras(record, extra_skip)
    if extras:
        fields.append(extras)
    error = record.get("error")
    stack = ""
    if isinstance(error, dict):
        fields.append(
            f"error.type={error.get('type', '')} "
            f"error.message={error.get('message', '')}"
        )
        if error.get("stack"):
            stack = "".join(
                f"\n    {_one_line(line)}"
                for line in error["stack"].rstrip().split("\n")
            )
    extras_suffix = f" {_one_line(' '.join(fields))}" if fields else ""

    if colors:
        return (
            f"{dim(localtime)} {colorize_level(level)}{padding} "
            f"{colorize_caller(source)} - {msg}"
            f"{dim(extras_suffix)}{_RED + stack + _RESET if stack else ''}"
        )
    return (
        f"{localtime} {level}{padding} {source} - {msg}{extras_suffix}{stack}"
    )


def _render_pretty_field(key: str, value: object, *, colors: bool) -> str:
    """Render a single field line for pretty output."""
    if colors:
        return f"    {dim(key + ':')} {value}"
    return f"    {key}: {value}"


def _render_pretty_error(
    error: Mapping[str, Any], *, colors: bool
) -> list[str]:
    """Render error fields for pretty output."""
    lines: list[str] = [
        _render_pretty_field(
            "error.type", error.get("type", ""), colors=colors
        ),
        _render_pretty_field(
            "error.message", error.get("message", ""), colors=colors
        ),
    ]
    stack = error.get("stack")
    if stack:  # pragma: no branch
        stack_lines = stack.rstrip().splitlines()
        if colors:
            lines.append(f"    {dim('error.stack:')}")
            lines.extend(f"      {_RED}{sl}{_RESET}" for sl in stack_lines)
        else:
            lines.append("    error.stack:")
            lines.extend(f"      {sl}" for sl in stack_lines)
    return lines


def render_pretty_lines(
    record: Mapping[str, Any],
    *,
    colors: bool,
    extra_skip: frozenset[str] = frozenset(),
) -> str:
    """Render multi-line pretty output from a flat record dict."""
    localtime = _format_localtime(record["time"])
    level = record["level"]
    logger = record["logger"]
    caller = record.get("caller")
    source = f"{logger}:{caller}" if caller else logger
    msg = record["msg"]
    skip = _CORE_KEYS | extra_skip

    if colors:
        lines = [
            f"  {dim(localtime)} {colorize_level(level)} {msg}",
            f"    at {colorize_caller(source)}",
        ]
    else:
        lines = [
            f"  {localtime} {level} {msg}",
            f"    at {source}",
        ]

    for key in ("trace_id", "span_id"):
        if key in record:
            lines.append(_render_pretty_field(key, record[key], colors=colors))

    for key, value in record.items():
        if key in skip:
            continue
        lines.append(_render_pretty_field(key, value, colors=colors))

    error = record.get("error")
    if error and isinstance(error, dict):
        lines.extend(_render_pretty_error(error, colors=colors))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _resolve_format(
    log_format: str,
) -> LogFormat | str:
    """Return a built-in format in lowercase, with `auto` resolved.

    `auto` resolves from TTY and color environment detection. A template
    is returned as written.
    """
    name = log_format.lower()
    if not _is_format(name):
        return log_format
    if name == "auto":
        return "text" if should_colorize() else "json"
    return name


def resolve_serializer(
    json_serializer: LogSerializer,
) -> LogSerializer:
    """Resolve AUTO to orjson when it is installed, else to the stdlib.

    AUTO never writes less than the standard library would, which is what
    makes it safe to default: anything orjson declines falls back. They do
    not render every value the same way: orjson writes a
    `UUID`, an `Enum`, and a dataclass natively, writes non-ASCII as UTF-8,
    and writes a non-finite float as `null`, where the standard library
    falls back to `repr`, escapes, and writes `NaN`. Name a serializer to
    pin the exact bytes.

    Raises:
        DependencyNotFoundError: `orjson` was asked for and is not installed.
    """
    if json_serializer == "orjson" and not has_orjson():
        raise DependencyNotFoundError(module="orjson")
    if json_serializer == "auto":
        return "orjson" if has_orjson() else "stdlib"
    return json_serializer


class LoadedSettings(NamedTuple):
    """Validated logging settings."""

    settings: LogConfig
    timezone: tzinfo
    resolved_format: LogFormat | str
    json_dumps: Callable[[Mapping[str, Any]], str]
    colors: bool


def load_settings(
    settings: LogConfig | None = None,
    *,
    env_load: bool | None = None,
) -> LoadedSettings:
    """Validate and prepare runtime values from a logging config.

    When `settings` is `None`, reads `GREL_LOG_*` environment
    variables via `resolve_config`.

    Raises:
        DependencyNotFoundError: If orjson or OpenTelemetry is enabled but not installed.
        SettingsValidationError: If environment variables are invalid.
    """
    if settings is None:
        settings = resolve_config(
            LogConfig,
            explicit=None,
            kwargs={},
            env_prefix="GREL_LOG_",
            shared_env=SHARED_TIMEZONE_ENV,
            env_load=env_load,
        )

    json_dumps: Callable[[Mapping[str, Any]], str]
    if resolve_serializer(settings.json_serializer) == "orjson":
        json_dumps = _orjson_log_dumps
    else:
        json_dumps = _stdlib_json_dumps

    if settings.otel_enabled and not has_opentelemetry():
        raise DependencyNotFoundError(module="opentelemetry")

    timezone = resolve_timezone(str(settings.timezone))
    resolved_format = _resolve_format(settings.format)
    # Read through `resolve_template_format`, so a loguru template that
    # renders text is colorized the way `text` is. Every writer takes this
    # one answer rather than deciding again from the spelling.
    colors = (
        resolve_template_format(resolved_format)
        in (
            "text",
            "pretty",
        )
        and should_colorize()
    )

    return LoadedSettings(
        settings=settings,
        timezone=timezone,
        resolved_format=resolved_format,
        json_dumps=json_dumps,
        colors=colors,
    )
