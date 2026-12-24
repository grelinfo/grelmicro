"""Shared logging utilities."""

import json
import math
import os
import re
import sys
import warnings
from collections.abc import Callable, Mapping
from dataclasses import is_dataclass
from datetime import date, datetime, time, tzinfo
from enum import Enum
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    NamedTuple,
    TypeIs,
    cast,
    get_args,
)
from uuid import UUID

from pydantic import ValidationError

from grelmicro._config import resolve_config
from grelmicro._diagnostics import ORJSON_SERIALIZER, diagnostic
from grelmicro._json import finite, public_fields
from grelmicro._timezone import SHARED_TIMEZONE_ENV, resolve_timezone
from grelmicro.errors import (
    DependencyNotFoundError,
    OrjsonSerializerWarning,
    SettingsValidationError,
)
from grelmicro.log.config import (
    LogConfig,
    LogFormat,
)

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

try:
    from opentelemetry import trace
except ImportError:  # pragma: no cover
    trace: Any = None  # type: ignore[no-redef]

_PACKAGE_DIR: Final = f"{Path(__file__).parent.parent}{os.sep}"
"""The grelmicro package directory, skipped when a warning names its caller."""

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


def _text_key(key: object) -> object:
    """Return a dict key the standard library writes, the way orjson writes it.

    A string, a finite number, a bool and ``None`` are left alone. A NaN or
    infinite float becomes ``"null"``. A ``datetime``,
    ``date`` or ``time`` becomes ISO 8601, an ``Enum`` its value, and any
    other key its ``str``.
    """
    if isinstance(key, float) and not math.isfinite(key):
        return "null"
    if key is None or isinstance(key, str | int | float | bool):
        return key
    if isinstance(key, datetime | date | time):
        return key.isoformat()
    if isinstance(key, Enum):
        return _text_key(key.value)
    return str(key)


def _plain(
    obj: object, *, opened: bool, _above: frozenset[int] = frozenset()
) -> object:
    """Return ``obj`` as containers the standard library can write.

    A dict key it refuses becomes text. A container met again inside itself
    becomes ``{...}``, ``[...]``, or the class name and ``(...)``. With
    ``opened``, a dataclass instance becomes its public fields and an
    ``Enum`` its value.
    """
    while opened and isinstance(obj, Enum):
        obj = obj.value
    fields = opened and is_dataclass(obj) and not isinstance(obj, type)
    if not fields and not isinstance(obj, dict | list | tuple):
        return obj
    if id(obj) in _above:
        if fields:
            return f"{type(obj).__name__}(...)"
        return "{...}" if isinstance(obj, dict) else "[...]"
    above = _above | {id(obj)}
    if fields:
        obj = public_fields(cast("DataclassInstance", obj))
    if isinstance(obj, dict):
        return {
            _text_key(key): _plain(value, opened=opened, _above=above)
            for key, value in obj.items()
        }
    return [
        _plain(value, opened=opened, _above=above)
        for value in cast("list[object] | tuple[object, ...]", obj)
    ]


def stdlib_record_dumps(obj: object, **kwargs: Any) -> str:  # noqa: ANN401
    """Serialize a log record with the standard library, keeping the line on odd keys.

    A dict key the standard library refuses, such as a ``UUID``, is written
    as text, and a container met again inside itself as ``{...}`` or
    ``[...]``, so the record is never lost. Only a record that holds one
    pays for the second pass. ``kwargs`` reaches ``json.dumps``.
    """
    try:
        return json.dumps(obj, **kwargs)
    except TypeError, ValueError:
        return json.dumps(_plain(obj, opened=False), **kwargs)


def _compatible_json_default(obj: object) -> object:
    """Encode a value a log record carried the way orjson wrote it, else as its ``repr``.

    A ``datetime``, ``date`` or ``time`` becomes ISO 8601, a ``UUID`` its
    text, an ``Enum`` its value, and a dataclass instance its fields. Any
    other value is written as its ``repr``, so a record is never lost.
    """
    if isinstance(obj, datetime | date | time):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return finite(obj.value)
    if is_dataclass(obj) and not isinstance(obj, type):
        return finite(public_fields(obj))
    return repr(obj)


_SURROGATE: Final = re.compile("[\ud800-\udfff]")
"""A lone surrogate, which UTF-8 cannot encode."""


def _escaped(match: re.Match[str]) -> str:
    """Return a lone surrogate as the JSON escape that keeps it."""
    return f"\\u{ord(match[0]):04x}"


def compatible_record_dumps(obj: object, **_: Any) -> str:  # noqa: ANN401
    """Serialize a log record the way orjson wrote it, with the standard library.

    Compact, UTF-8, a NaN or infinite float as ``null``, and a value or a
    dict key JSON has no form for written as orjson wrote it. A container met
    again inside itself is written as ``{...}``, ``[...]`` or the class name
    and ``(...)``. Only a record that holds a non-finite float, an odd key or
    such a container pays for the second pass. A
    lone surrogate, which UTF-8 cannot encode, is written escaped, and the
    rest of the line stays UTF-8. Extra
    keyword arguments, such as the ``default`` a renderer passes, are
    ignored.
    """
    try:
        text = _compatible_dumps(obj)
    except TypeError, ValueError:
        text = _compatible_dumps(finite(_plain(obj, opened=True)))
    if text.isascii() or _SURROGATE.search(text) is None:
        return text
    return _SURROGATE.sub(_escaped, text)


def _compatible_dumps(obj: object, *, ensure_ascii: bool = False) -> str:
    """Serialize ``obj`` compact, refusing a non-finite float."""
    return json.dumps(
        obj,
        separators=(",", ":"),
        ensure_ascii=ensure_ascii,
        allow_nan=False,
        default=_compatible_json_default,
    )


def _stdlib_json_dumps(obj: object) -> str:
    """Serialize a log record to compact JSON with the standard library's own text.

    Used when ``stdlib`` is named. A value JSON has no encoding for is written as
    its ``repr``, and a dict key it has none for as text.
    """
    return stdlib_record_dumps(
        obj, separators=(",", ":"), default=_log_json_default
    )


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
    escaped = _one_line(s.replace("\\", "\\\\").replace('"', '\\"'))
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
        DependencyNotFoundError: If OpenTelemetry is enabled but not installed.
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

    if settings.json_serializer == "orjson":
        warnings.warn(
            diagnostic(
                ORJSON_SERIALIZER,
                "The orjson log serializer is set, but grelmicro no longer "
                "uses orjson, which has unpatched advisories. Log records "
                "are written the way orjson wrote them, with the standard "
                "library. Remove GREL_LOG_JSON_SERIALIZER=orjson or "
                'json_serializer="orjson".',
            ),
            OrjsonSerializerWarning,
            skip_file_prefixes=(_PACKAGE_DIR,),
        )
    json_dumps: Callable[[Mapping[str, Any]], str] = (
        _stdlib_json_dumps
        if settings.json_serializer == "stdlib"
        else compatible_record_dumps
    )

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
