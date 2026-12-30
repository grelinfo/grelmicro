"""Shared logging utilities."""

import collections
import contextlib
import functools
import ipaddress
import json
import math
import os
import pathlib
import re
import sys
import warnings
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import is_dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, TypeIs, cast, get_args
from uuid import UUID

import pydantic.networks
import pydantic.types
from pydantic import AnyUrl, BaseModel, SecretBytes, SecretStr, ValidationError
from pydantic_core import MultiHostUrl, PydanticSerializationError, Url, to_json

from grelmicro._config import resolve_config
from grelmicro._diagnostics import ORJSON_SERIALIZER, diagnostic
from grelmicro._json import DICTS, elided, finite, is_dict, public_fields
from grelmicro._redact import (
    _CAMEL_CASE_BOUNDARY,
    _NAME_WORD,
    MASK,
    is_credential_name,
)
from grelmicro._timezone import SHARED_TIMEZONE_ENV, resolve_timezone
from grelmicro.errors import (
    DependencyNotFoundError,
    SettingsValidationError,
)
from grelmicro.log.config import (
    LogConfig,
    LogFormat,
)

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


def stdlib_record_dumps(obj: object, **kwargs: Any) -> str:  # noqa: ANN401
    """Serialize a log record with the standard library, keeping the line on odd keys.

    A dict key the standard library refuses, such as a ``UUID``, is written
    as text, and a dict, list or tuple met again inside itself as ``{...}``
    or ``[...]``, so the record is never lost. Only a record that holds such a
    key pays for the second pass, which walks without recursion. A field too
    deep for ``json`` to write is written as ``"<unserializable>"``.
    ``kwargs`` reaches ``json.dumps``.
    """
    try:
        return json.dumps(obj, **kwargs)
    except TypeError, ValueError, RecursionError:
        pass

    def dumps(value: object) -> str:
        return json.dumps(rebuilt(value, keys=True), **kwargs)

    try:
        return dumps(obj)
    except RecursionError:
        return dumps(shortened(obj, dumps))


_UNSERIALIZABLE: Final = "<unserializable>"
"""Written for a field too deep for `json`.

A `repr` could show a private dataclass field, so no part of it is written.
"""


def shortened(obj: object, dumps: Callable[[object], str]) -> object:
    """Return `obj` with each top-level field `dumps` cannot write replaced.

    A field too deep to write is replaced by `_UNSERIALIZABLE`, so the line
    and every other field are kept.
    """
    if not isinstance(obj, dict):
        return _UNSERIALIZABLE
    kept: dict[object, object] = {}
    for key, value in obj.items():
        try:
            dumps({key: value})
        except RecursionError:
            kept[key] = _UNSERIALIZABLE
        else:
            kept[key] = value
    return kept


def rebuilt(
    root: object,
    *,
    keys: bool = False,
    finite_floats: bool = False,
    dataclasses: bool = False,
    fields_of: Callable[[Any], dict[str, object]] = public_fields,
) -> object:
    """Return `root` rebuilt without recursion, however deep it is.

    Each dict, list and tuple is rebuilt, a tuple as a list, and one met
    again inside itself is written as ``{...}`` or ``[...]``. With `keys`,
    a dict key the standard library refuses is written as text. With
    `finite_floats`, a NaN or infinite float becomes ``None``. With
    `dataclasses`, a dataclass becomes its public fields, read with
    `fields_of`, and one inside itself its class name and ``(...)``. A
    dataclass that is also a dict, list, tuple or one of `_NOT_AS_FIELDS`
    is kept as that type. Any other value is kept.
    """
    holder: list[object] = [None]
    path: set[int] = set()
    stack: list[tuple[object, Any, object] | tuple[int]] = [(root, holder, 0)]
    while stack:
        entry = stack.pop()
        if len(entry) == 1:
            path.discard(entry[0])
            continue
        value, target, slot = entry
        marker = id(value)
        if is_dict(value) or isinstance(value, list | tuple):
            if marker in path:
                target[slot] = elided(value)
                continue
        elif (
            dataclasses
            and is_dataclass(value)
            and not isinstance(value, (type, *_NOT_AS_FIELDS))
        ):
            if marker in path:
                target[slot] = f"{type(value).__name__}(...)"
                continue
            value = fields_of(value)
        else:
            if (
                finite_floats
                and isinstance(value, float)
                and not math.isfinite(value)
            ):
                value = None
            target[slot] = value
            continue
        path.add(marker)
        stack.append((marker,))
        if is_dict(value):
            mapping = cast("Mapping[object, object]", value)
            items = [
                (_text_key(key) if keys else key, item)
                for key, item in list(mapping.items())
            ]
            new_dict: dict[object, object] = dict.fromkeys(
                key for key, _ in items
            )
            target[slot] = new_dict
            stack.extend((item, new_dict, key) for key, item in reversed(items))
        else:
            # Iterated, never sized, as 0.45.7 copied a list.
            sequence = cast("list[object] | tuple[object, ...]", value)
            children = [item for item in sequence]  # noqa: C416
            new_list: list[object] = [None] * len(children)
            target[slot] = new_list
            stack.extend(
                (item, new_list, index)
                for index, item in reversed(list(enumerate(children)))
            )
    return holder[0]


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

_CACHED_NAME_LENGTH = 256
"""A field name this long or shorter is read once and the answer kept."""

_KNOWN_NAMES_LIMIT = 1024
"""How many answers are kept. The lot is dropped when it is full."""

_known_names: dict[tuple[str, bool], bool] = {}

_KEPT_NAMES = frozenset({"auth_method", "cache_key", "lock_key", "token_type"})
"""Field names a lock, cache or OAuth line writes that hold no credential.

`key` and `idempotency_key` stay masked: the first can be an API key, and
the second can replay a stored answer.
"""

_COUNTED_WORD = "tokens"
"""The last word of a number that counts LLM tokens, as in `prompt_tokens`."""


def _keeps_value(name: str, *, holds_text: bool) -> bool:
    """Return whether a log line shows the field `name` though the rule masks it."""
    if name in _KEPT_NAMES:
        return True
    if holds_text:
        return False
    words = _NAME_WORD.findall(_CAMEL_CASE_BOUNDARY.sub("_", name).casefold())
    return bool(words) and words[-1] == _COUNTED_WORD


def names_credential(name: str, holds_text: bool) -> bool:  # noqa: FBT001
    """Return whether the field name `name` names a credential, as `describe()` reads it."""
    known = _known_names.get((name, holds_text))
    if known is None:
        known = not _keeps_value(
            name, holds_text=holds_text
        ) and is_credential_name(name, holds_text=holds_text)
        if len(name) <= _CACHED_NAME_LENGTH:
            if len(_known_names) >= _KNOWN_NAMES_LIMIT:
                _known_names.clear()
            _known_names[name, holds_text] = known
    return known


def mask_credential_fields(fields: dict[str, Any]) -> None:
    """Mask in place the value of each field whose name names a credential.

    The rule is the one `describe()` masks a config field by. A `bool` or
    `None` holds no credential and keeps its value, and a number keeps it
    when its name says it counts or limits, such as `max_tokens`, or ends
    in `tokens`, such as `prompt_tokens`. `lock_key`, `cache_key`,
    `token_type` and `auth_method` keep their value. Only the
    top-level fields are read: a nested value, the message and an error are
    written as given. The field keeps its name, so a reader sees it was set.
    A name that cannot be read is masked, so the line is still written.
    """
    for key, value in fields.items():
        if value is None or isinstance(value, bool):
            continue
        try:
            credential = names_credential(
                key, not isinstance(value, (int, float))
            )
        except Exception:  # noqa: BLE001 - a log call never fails on a name
            credential = True
        if credential:
            fields[key] = MASK


def _opened(value: object) -> TypeIs[Mapping[Any, Any]]:
    """Return whether a text format opens `value` as a dict.

    A `dict` is found by `isinstance`, so a proxy that forwards to one opens
    as it does. A `frozendict` is found by its real type, never its
    `__class__`. A value that fails to open is written as its text.
    """
    return isinstance(value, dict) or issubclass(type(value), DICTS)


def _logfmt_opened(value: object) -> TypeIs[dict[Any, Any]]:
    """Return whether `logfmt` writes `value` in dot notation.

    A `dict` is found by `isinstance`. A `frozendict` is written as its
    text and warns once, until 0.47.0 opens it too. Switched in 0.47.0.
    """
    if isinstance(value, dict):
        return True
    if _opened(value):
        _warn_logfmt_frozendict()
    return False


def _logfmt_pairs(key: str, value: object) -> list[tuple[str, str]]:
    """Return the logfmt pairs of `value` under `key`.

    A dict is written in dot notation. One that fails to open, such as a
    mock of a dict, is written as its text, so the line is kept.
    """
    if _logfmt_opened(value):
        with contextlib.suppress(Exception):
            return _logfmt_flatten(value, key)
    return [(key, _logfmt_format_value(value))]


_LOGFMT_FROZENDICT_WARNED: list[bool] = []
"""Holds `True` once a `frozendict` in a `logfmt` line warned.

Switched in 0.47.0.
"""


def _warn_logfmt_frozendict() -> None:
    """Warn once per process that `logfmt` opens a `frozendict` in 0.47.0.

    A warning cannot fail a log call, so an error from it is dropped.
    Switched in 0.47.0.
    """
    if _LOGFMT_FROZENDICT_WARNED:
        return
    # Marked before the warning, unlike `warn_once`, on purpose: this runs
    # inside a log call, which must neither raise nor recurse into itself
    # when a `showwarning` logs. The error is dropped below.
    _LOGFMT_FROZENDICT_WARNED.append(True)
    with contextlib.suppress(Exception):
        from grelmicro._deprecation import LOGFMT_FROZENDICT  # noqa: PLC0415

        LOGFMT_FROZENDICT.warn(outside=True)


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
        pairs.extend(_logfmt_pairs(full_key, value))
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
        pairs.extend(_logfmt_pairs(key, value))

    for key, value in record.items():
        if key in _CORE_KEYS or value is None:
            continue
        pairs.extend(_logfmt_pairs(key, value))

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
    if _opened(error):
        try:
            shown = (
                f"error.type={error.get('type', '')} "
                f"error.message={error.get('message', '')}"
            )
            if error.get("stack"):
                stack = "".join(
                    f"\n    {_one_line(line)}"
                    for line in error["stack"].rstrip().split("\n")
                )
        except Exception:  # noqa: BLE001
            shown, stack = f"error={error}", ""
        fields.append(shown)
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
    if error and _opened(error):
        try:
            lines.extend(_render_pretty_error(error, colors=colors))
        except Exception:  # noqa: BLE001
            lines.append(_render_pretty_field("error", error, colors=colors))

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# JSON log lines, written with pydantic_core
# ---------------------------------------------------------------------------
#
# A record is walked once before `pydantic_core.to_json` writes it, for two
# rules that stay: a dataclass is written as its public fields, as 0.45.7
# wrote it, and a container met again inside itself is elided. The walk calls
# into the transitional section at the end of this module at each place
# marked "Transitional", which keeps the line 0.45.7 wrote.


_PLAIN: Final = frozenset({str, int, bool, type(None)})
"""Types written as they are, with nothing inside to walk."""

_NOT_AS_FIELDS: Final = (str, int, float, datetime, date, time, UUID, Enum)
"""Types written as themselves, even when they are also a dataclass."""


class _Walk(set[int]):
    """The containers being walked, and the dataclass fields read so far.

    The fields of each dataclass are read once per record, and every writer
    of that record reuses them.
    """

    __slots__ = ("_fields", "exponent")

    def __init__(self) -> None:
        super().__init__()
        # Transitional, removed in 0.48.0: whether a float met so far is one
        # Python writes with an exponent.
        self.exponent = False
        self._fields: dict[int, tuple[object, dict[str, object]]] = {}

    def fields_of(self, value: Any) -> dict[str, object]:  # noqa: ANN401
        """Return the public fields of the dataclass `value`, read once."""
        read = self._fields.get(id(value))
        if read is None:
            read = (value, public_fields(value))
            self._fields[id(value)] = read
        return read[1]


def record_dumps(obj: object, **_: Any) -> str:  # noqa: ANN401
    """Serialize a log record to one compact JSON line with pydantic_core.

    UTF-8, a NaN or infinite float as `null`, and a value pydantic_core has
    no form for as its `repr`. A dataclass is written as its public fields.
    A dict, list or tuple met again inside itself is written as `{...}` or
    `[...]`, and a dataclass as its class name and `(...)`. An iterator is
    written as its `repr` and never consumed. Extra keyword arguments, such
    as the `default` a renderer passes, are ignored.

    Each line is the one 0.45.7's `auto` wrote: a record pydantic_core
    cannot write the same, or cannot write at all, is written by
    `compatible_record_dumps`.
    """
    walk = _Walk()
    try:
        prepared = _prepare(obj, walk)
        if walk.exponent:
            return _exponent_dumps(prepared)
        return to_json(prepared, fallback=repr, inf_nan_mode="null").decode()
    # Transitional, removed in 0.48.0: the 0.45.7 writer takes any record
    # pydantic_core cannot write the same, so no line is lost. A type the
    # walk cannot look up, such as one with an unhashable metaclass, raises
    # `TypeError` and is written by it too.
    except _UseLegacy, PydanticSerializationError, RecursionError, TypeError:
        _warn_every_kind(obj, walk.fields_of)
        return compatible_record_dumps(obj, fields_of=walk.fields_of)


def _prepare(value: object, path: _Walk) -> object:  # noqa: PLR0911
    """Return `value` ready for `to_json`.

    `path` holds the containers being walked, to find one inside itself.
    """
    if type(value) in _PLAIN:
        return value
    convert = _BY_TYPE.get(type(value))
    if convert is not None:
        return convert(value, path)
    kind = type(value)
    if issubclass(kind, _MAPPINGS):
        return _prepare_dict(cast("dict[Any, Any]", value), path)
    if issubclass(kind, list | tuple):
        return _prepare_list(cast("list[Any]", value), path)
    # Transitional, removed in 0.48.0: a value whose `__class__` claims a
    # container or a float, such as a weak proxy or a mock, is written by
    # the 0.45.7 writer, which opened it when the record held a NaN.
    if isinstance(value, _CLAIMED_TYPES):
        raise _UseLegacy
    if isinstance(value, Enum):
        return _prepare_enum(value, path)
    if is_dataclass(value) and not isinstance(value, type):
        if isinstance(value, _NOT_AS_FIELDS):
            return _prepare_scalar(value, path)
        return _prepare_dataclass(value, path)
    if isinstance(value, Iterator) and not isinstance(value, _AS_TEXT):
        return repr(value)
    # Transitional: from 0.48.0 a type in `_NATIVE_TYPES` is returned as is,
    # and any other value is still written as its `repr`.
    return _legacy_value(value, path)


def _prepare_enum(value: Enum, path: _Walk) -> object:
    """Return an Enum member as 0.45.7 wrote it.

    A member that is also a `str`, an `int`, a `float`, a `datetime`, a
    `date` or a `time` is written as that scalar, even when its value
    differs. Any other member is written as its value.
    """
    if issubclass(type(value), _JSON_SCALARS):
        return _prepare_scalar(value, path)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    return _prepare(value.value, path)


_MAPPINGS: Final = DICTS
"""The mappings written as a dict: `dict`, and `frozendict` where Python has it."""


_CLAIMED_TYPES: Final = (dict, list, tuple, float)
"""Types the 0.45.7 writer found by `isinstance` when it rewrote a record.

Removed in 0.48.0.
"""

_JSON_SCALARS: Final = (str, int, float)
"""Types JSON writes natively, checked on the real type of a value."""


_AS_TEXT: Final = (datetime, date, time, UUID)
"""Types written as text, also for a proxy that defines every method."""


def _prepare_scalar(value: object, path: _Walk) -> object:
    """Return a dataclass that is also a scalar as that scalar.

    A `str`, an `int` or a `float` is written as that builtin, a
    `datetime`, `date` or `time` by `isoformat`, and a `UUID` as its text.
    The builtins are found by the real type of `value`, never its
    `__class__`.
    """
    kind = type(value)
    scalar: Any = value
    if issubclass(kind, str):
        return str.__str__(scalar)
    if issubclass(kind, int):
        return int.__int__(scalar)
    if issubclass(kind, float):
        return _float(float.__float__(scalar), path)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    return str(value)


def _prepare_dict(value: dict[Any, Any], path: _Walk) -> object:
    """Return a dict with each item prepared, or `{...}` inside itself.

    The items are copied first, so another thread that changes the dict
    meanwhile never loses the line.
    """
    marker = id(value)
    if marker in path:
        return elided(value)
    path.add(marker)
    prepared = {
        # Transitional: a key that is not a `str` is left to `to_json`
        # from 0.48.0.
        (item if type(item) is str else _legacy_key(item)): (
            entry
            if type(entry) in _PLAIN
            else _BY_TYPE.get(type(entry), _prepare)(entry, path)
        )
        for item, entry in list(value.items())
    }
    path.discard(marker)
    return prepared


def _prepare_list(value: list[Any] | tuple[Any, ...], path: _Walk) -> object:
    """Return a list with each item prepared, or `[...]` inside itself."""
    marker = id(value)
    if marker in path:
        return elided(value)
    path.add(marker)
    prepared = [
        entry
        if type(entry) in _PLAIN
        else _BY_TYPE.get(type(entry), _prepare)(entry, path)
        for entry in value
    ]
    path.discard(marker)
    return prepared


def _prepare_dataclass(value: Any, path: _Walk) -> object:  # noqa: ANN401
    """Return the public fields of a dataclass instance, prepared.

    A field named with a leading `_` is left out, as 0.45.7 wrote it.
    pydantic_core writes every field, so the fields are read here. A
    dataclass inside itself is written as its class name and `(...)`.
    """
    marker = id(value)
    if marker in path:
        return f"{type(value).__name__}(...)"
    path.add(marker)
    prepared = _prepare_dict(path.fields_of(value), path)
    path.discard(marker)
    return prepared


_BY_TYPE: Final[dict[type, Callable[[Any, _Walk], object]]] = {
    dict: _prepare_dict,
    list: _prepare_list,
    tuple: _prepare_list,
}
"""The preparation of each common exact type, found in one lookup.

The transitional section at the end of this module adds its own types.
"""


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
        from grelmicro._deprecation import (  # noqa: PLC0415
            ORJSON_SERIALIZER_REFUSED,
        )

        warnings.warn(
            diagnostic(ORJSON_SERIALIZER, ORJSON_SERIALIZER_REFUSED.message),
            ORJSON_SERIALIZER_REFUSED.category,
            skip_file_prefixes=(_PACKAGE_DIR,),
        )
    json_dumps: Callable[[Mapping[str, Any]], str] = (
        _stdlib_json_dumps
        if settings.json_serializer == "stdlib"
        else record_dumps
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


# ---------------------------------------------------------------------------
# Transitional, removed in 0.48.0 (see the map issue #1561)
# ---------------------------------------------------------------------------
#
# Everything below keeps each `auto` line byte-identical to the one 0.45.7
# wrote. Each docstring names the release that switches or removes it: the
# warned values take their pydantic_core form in 0.47.0, and the rest goes
# in 0.48.0.


class _UseLegacy(Exception):  # noqa: N818
    """Raised to write the whole record with `compatible_record_dumps`.

    Removed in 0.48.0.
    """


# ---------------------------------------------------------------------------
# The 0.45.7 writer, used for a record pydantic_core cannot write the same.
# Removed in 0.48.0.
# ---------------------------------------------------------------------------


def _text_key(key: object) -> object:
    """Return a dict key the standard library writes, the way orjson writes it.

    A string, a finite number, a bool and ``None`` are left alone. A NaN or
    infinite float becomes ``"null"``. A ``datetime``,
    ``date`` or ``time`` becomes ISO 8601, an ``Enum`` its value, and any
    other key its ``str``.

    Removed in 0.48.0.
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


def _compatible_json_default(
    obj: object,
    fields_of: Callable[[Any], dict[str, object]] = public_fields,
) -> object:
    """Encode a value a log record carried the way orjson wrote it, else as its ``repr``.

    A ``datetime``, ``date`` or ``time`` becomes ISO 8601, a ``UUID`` its
    text, an ``Enum`` its value, and a dataclass instance its public fields,
    read with `fields_of`. Any other value is written as its ``repr``, so a
    record is never lost.

    Removed in 0.48.0.
    """
    if isinstance(obj, datetime | date | time):
        return obj.isoformat()
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return rebuilt(
            obj.value,
            keys=True,
            finite_floats=True,
            dataclasses=True,
            fields_of=fields_of,
        )
    if is_dataclass(obj) and not isinstance(obj, type):
        return finite(fields_of(obj))
    return repr(obj)


_LONE_SURROGATE: Final = re.compile("[\ud800-\udfff]")
"""A lone surrogate, which UTF-8 cannot encode."""


def _escaped(match: re.Match[str]) -> str:
    """Return a lone surrogate as the JSON escape that keeps it.

    Removed in 0.48.0.
    """
    return f"\\u{ord(match[0]):04x}"


def compatible_record_dumps(
    obj: object,
    *,
    fields_of: Callable[[Any], dict[str, object]] = public_fields,
    **_: Any,  # noqa: ANN401
) -> str:
    """Serialize a log record the way 0.45.7's `auto` did, with the standard library.

    Compact, UTF-8, a NaN or infinite float as ``null``, and a value or a
    dict key JSON has no form for written as orjson wrote it. A dict, list
    or tuple met again inside itself is written as ``{...}`` or ``[...]``,
    and a dataclass as its class name and ``(...)``.
    A lone surrogate, which UTF-8 cannot encode, is written escaped, and the
    rest of the line stays UTF-8. The fields of a dataclass are read with
    `fields_of`. Other keyword arguments are ignored.

    Removed in 0.48.0.
    """
    default = functools.partial(_compatible_json_default, fields_of=fields_of)
    try:
        text = _compatible_dumps(obj, default)
    except TypeError, ValueError, RecursionError:

        def dumps(value: object) -> str:
            return _compatible_dumps(
                rebuilt(
                    value,
                    keys=True,
                    finite_floats=True,
                    dataclasses=True,
                    fields_of=fields_of,
                ),
                default,
            )

        try:
            text = dumps(obj)
        except RecursionError:
            text = dumps(shortened(obj, dumps))
    return _escape_surrogates(text)


def _escape_surrogates(text: str) -> str:
    """Return a JSON line with each lone surrogate escaped, which UTF-8 cannot hold.

    Removed in 0.48.0.
    """
    if text.isascii() or _LONE_SURROGATE.search(text) is None:
        return text
    return _LONE_SURROGATE.sub(_escaped, text)


def _compatible_dumps(obj: object, default: Callable[[Any], object]) -> str:
    """Serialize ``obj`` compact, refusing a non-finite float.

    Removed in 0.48.0.
    """
    return json.dumps(
        obj,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=default,
    )


# ---------------------------------------------------------------------------
# Values written as 0.45.7 wrote them. Removed in 0.48.0.
# ---------------------------------------------------------------------------


def _isoformat(value: datetime | date | time, _: object) -> str:
    """Return `value` in ISO 8601 as `isoformat` writes it.

    A UTC offset stays `+00:00` and an offset in seconds keeps its seconds.
    Removed in 0.48.0.
    """
    return value.isoformat()


def _same(value: object, _: object) -> object:
    """Return `value`, which pydantic_core writes as 0.45.7 did.

    Removed in 0.48.0.
    """
    return value


# ---------------------------------------------------------------------------
# Values pydantic_core writes differently: old form and a warning.
# Switched in 0.47.0.
# ---------------------------------------------------------------------------

_LOG_JSON_WARNED: set[str] = set()
"""The kinds that warned in this process.

Switched in 0.47.0.
"""

_LOG_JSON_BECOMES: Final[dict[str, str]] = {
    "`set`": "as a JSON array",
    "`frozenset`": "as a JSON array",
    "`bytes`": "as its UTF-8 text",
    "`bytearray`": "as its UTF-8 text",
    "pydantic model": "as a JSON object of its fields, with secret fields masked",
    "`None` dict key": 'as `"None"`, not `"null"`',
    "NaN or infinite dict key": 'as `pydantic_core` writes it, not as `"null"`',
}
"""How pydantic_core writes each kind, by kind."""


def _warn(kind: str, *, key: bool = False) -> None:
    """Warn once per process that `kind` takes its pydantic_core form in 0.47.0.

    A warning cannot fail a log call: an error from the warning, such as a
    warning turned into an error by a filter or a `showwarning` that
    raises, is dropped, and the kind counts as warned. Switched in 0.47.0.
    """
    if kind in _LOG_JSON_WARNED:
        return
    # Marked before the warning, unlike `warn_once`, on purpose: this runs
    # inside a log call, which must neither raise nor recurse into itself
    # when a `showwarning` logs. The error is dropped below.
    _LOG_JSON_WARNED.add(kind)
    becomes = _LOG_JSON_BECOMES.get(kind) or (
        "as `pydantic_core` writes it, not as its `str`"
        if key
        else "as `pydantic_core` writes it, not as its `repr`"
    )
    with contextlib.suppress(Exception):
        from grelmicro._deprecation import log_json_value  # noqa: PLC0415

        log_json_value(kind=kind, becomes=becomes).warn(outside=True)


def _float(value: float, path: _Walk) -> float | None:
    """Return `value`, or `None` for a NaN or an infinite one.

    `value` is an exact `float`: a subclass is converted with
    `float.__float__` first, so none of its methods are called. Python
    writes a finite float below `1e-4` or from `1e16` up in exponent
    notation, such as `1.2e-05` or `1e+22`, and pydantic_core writes
    exponents in a form that changes between its versions. Such a float is
    noted in `path`, and `_exponent_dumps` then writes the record. The
    number is the same, so it warns nothing. Removed in 0.48.0.
    """
    size = abs(value)
    if 1e-4 <= size < 1e16 or not size:  # noqa: PLR2004
        return value
    if size < math.inf:
        path.exponent = True
        return value
    return None


def _exponent_dumps(prepared: object) -> str:
    """Return the line of a prepared record that holds an exponent float.

    `prepared` holds plain values and `UUID`s alone, so the standard library
    writes it whole, each float as 0.45.7 wrote it. Removed in 0.48.0.
    """
    return _escape_surrogates(_EXPONENT_ENCODER.encode(prepared))


_EXPONENT_ENCODER: Final = json.JSONEncoder(
    separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=str
)
"""The compact encoder of `_exponent_dumps`, built once. Removed in 0.48.0."""


def _in_exponent_form(value: float) -> bool:
    """Return whether Python writes the finite float `value` with an exponent.

    True below `1e-4` and from `1e16` up, except for zero. `value` is an
    exact `float`. Removed in 0.48.0.
    """
    size = abs(value)
    return 0 < size < 1e-4 or 1e16 <= size < math.inf  # noqa: PLR2004


_SAME_AS_JSON: Final = (str, int, float)
"""Builtins whose subclasses pydantic_core writes as 0.45.7 did.

A float is checked for its notation first. Switched in 0.47.0.
"""

_NATIVE_TYPES: Final = (
    set,
    frozenset,
    collections.deque,
    bytes,
    bytearray,
    complex,
    Decimal,
    Fraction,
    pathlib.Path,
    re.Pattern,
    timedelta,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    Url,
    MultiHostUrl,
    BaseModel,
    getattr(pydantic.networks, "_BaseUrl", AnyUrl),
    getattr(pydantic.networks, "_BaseMultiHostUrl", AnyUrl),
    getattr(pydantic.types, "_SecretBase", SecretStr),
    SecretBytes,
)
"""The types pydantic_core writes natively, where 0.45.7 wrote their `repr`.

Checked with `isinstance`, so a value is never read to find its kind. The
pydantic URL and secret bases are private, so a missing one falls back to a
public type. A test probes every public type of pydantic, pydantic_core and
these standard modules, and fails when one is missing. Switched in 0.47.0.
"""


_DIFFERING_KEYS: Final = (
    tuple,
    frozenset,
    bytes,
    bytearray,
    complex,
    Iterator,
    re.Pattern,
    *_MAPPINGS[1:],
)
"""Dict key types pydantic_core writes differently from 0.45.7, or refuses.

A test probes every public type of pydantic, pydantic_core and the standard
modules the values table covers, and fails when one is missing. Switched
in 0.47.0.
"""

_SAME_KEY_TEXT: Final = (
    UUID,
    Decimal,
    Fraction,
    pathlib.Path,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
    ipaddress.IPv4Network,
    ipaddress.IPv6Network,
    ipaddress.IPv4Interface,
    ipaddress.IPv6Interface,
    Url,
    MultiHostUrl,
    datetime,
    date,
    time,
)
"""Key types with their own `str` that keep their 0.45.7 text.

pydantic_core writes these as 0.45.7 did. A `datetime`, `date` or `time`
key keeps its 0.45.7 form until 0.48.0, as its value does. Switched in
0.47.0.
"""


def _key_differs(key: object) -> bool:
    """Return whether pydantic_core writes the dict key `key` differently from 0.45.7.

    0.45.7 wrote an odd key as its `str`, and pydantic_core writes its
    `repr`, so a type with its own `__str__` differs unless it is in
    `_SAME_KEY_TEXT`. A subclass of `str` is written as its text by both.
    A `None`, a NaN or infinite float and a type in
    `_DIFFERING_KEYS` differ too. An `Enum` key is decided by the type of
    its value. Decided from types alone. Switched in 0.47.0.
    """
    if isinstance(key, Enum):
        value = key.value
        return (
            type(value) is not str
            and not _key_kept(value)
            and _key_differs(value)
        )
    if isinstance(key, str):
        return False
    if key is None or (isinstance(key, float) and not math.isfinite(key)):
        return True
    if isinstance(key, _DIFFERING_KEYS):
        return True
    if isinstance(key, _SAME_KEY_TEXT):
        return False
    return type(key).__str__ is not object.__str__


def _kind(value: object) -> str:
    """Return the kind a warning names for `value`, never the value itself.

    Switched in 0.47.0.
    """
    if isinstance(value, BaseModel):
        return "pydantic model"
    return f"`{type(value).__name__}`"


def _legacy_value(value: object, path: _Walk) -> object:
    """Return a value of a type the walk does not know, in its 0.45.7 form.

    A float is returned as `_float` does. A `datetime`, `date`
    or `time` is written by `isoformat`, and a `UUID` as its `str`. A
    subclass of `str` or `int` is returned as is. A type in
    `_NATIVE_TYPES`, such as a `set`, a `SecretStr` or a pydantic model,
    warns and raises `_UseLegacy`. A `float`, a `str`, an `int` and a
    native type are found by the real type of `value`, never its
    `__class__`, as the standard library's JSON encoder does. The value
    itself is never read. Any other value is written as its `repr`
    here: `to_json` would open an object that forwards its attributes to a
    dataclass or a pydantic model, `_` fields included. Switched in 0.47.0.
    """
    kind = type(value)
    if issubclass(kind, float):
        number: Any = value
        return _float(float.__float__(number), path)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if issubclass(kind, _SAME_AS_JSON):
        return value
    if issubclass(kind, _NATIVE_TYPES):
        _warn(_kind(value))
        raise _UseLegacy
    return repr(value)


def _key_kind(key: object) -> str:
    """Return the kind a warning names for a dict key.

    Switched in 0.47.0.
    """
    if key is None:
        return "`None` dict key"
    if isinstance(key, float) and not math.isfinite(key):
        return "NaN or infinite dict key"
    return f"`{type(key).__name__}` dict key"


def _key_kept(key: object) -> bool:
    """Return whether `to_json` writes the dict key `key` as 0.45.7 did.

    True for an `int`, a `bool` and a finite `float` Python writes without
    an exponent. Switched in 0.47.0.
    """
    return (
        type(key) is int
        or type(key) is bool
        or (
            type(key) is float
            and math.isfinite(key)
            and not _in_exponent_form(key)
        )
    )


def _legacy_key(key: object) -> object:
    """Return a dict key that is not a `str`, or raise `_UseLegacy`.

    An `int`, a `bool` and a finite `float` are returned as is. Any other
    key raises `_UseLegacy`, because 0.45.7 rewrote the keys of the whole
    record, and two keys could then merge. A key `_key_differs` finds
    also warns. The key is never serialized to decide. Switched in 0.47.0.
    """
    if _key_kept(key):
        return key
    if _key_differs(key):
        _warn(_key_kind(key), key=True)
    raise _UseLegacy


_SCAN_LIMIT: Final = 100_000
"""The most values `_warn_every_kind` reads in one record."""


def _warn_every_kind(
    record: object,
    fields_of: Callable[[Any], dict[str, object]] = public_fields,
) -> None:
    """Warn for each kind in `record` that pydantic_core writes differently.

    The walk stops at the first value that sends the record to the 0.45.7
    writer, so this reads the whole record again, and a kind after that
    value warns too. It looks at types only, reads each container once and
    the fields of a dataclass with `fields_of`. It stops after reading
    `_SCAN_LIMIT` values that hold something or warn, so empty containers
    and plain values do not use up the scan. A value that raises while it
    is read, such as one whose
    type cannot be hashed, is skipped and the rest is read. No error
    escapes, so the line is still written. Switched in 0.47.0.
    """
    with contextlib.suppress(Exception):
        stack = [record]
        # Holds each container read, so a temporary dict made for a
        # dataclass stays alive and its id is not reused.
        seen: dict[int, object] = {}
        budget = _SCAN_LIMIT
        while stack and budget:
            try:
                counted = _scan(stack.pop(), stack, seen, fields_of)
            except Exception:  # noqa: BLE001
                counted = True
            if counted:
                budget -= 1


def _scan(
    value: object,
    stack: list[object],
    seen: dict[int, object],
    fields_of: Callable[[Any], dict[str, object]],
) -> bool:
    """Warn if `value` is a kind that changes, and push what it holds.

    The items of a `set`, `frozenset` or `deque` are read after it warns.
    Types are found by the real type of `value`, never its `__class__`.
    Items are found by iteration, never by length or truth. Return whether
    `value` held something or warned. Follows the order of `_prepare`.
    Switched in 0.47.0.
    """
    held = _held(value, fields_of)
    warned = held is None and _warn_native(value)
    if warned and issubclass(type(value), _HOLDING_NATIVE_TYPES):
        held = cast("Collection[object]", value)
    if held is None or id(value) in seen:
        return warned
    seen[id(value)] = value
    held_any = False
    for item in held:
        held_any = True
        try:
            if type(item) in _NOTHING_TO_SCAN:
                continue
        except TypeError:
            pass
        stack.append(item)
    if issubclass(type(value), _MAPPINGS):
        for key in cast("dict[object, object]", value):
            if type(key) is not str:
                _warn_key(key)
    return warned or held_any


def _warn_key(key: object) -> None:
    """Warn if pydantic_core writes the dict key `key` differently.

    A key whose type cannot be checked is skipped. Switched in 0.47.0.
    """
    try:
        differs = not _key_kept(key) and _key_differs(key)
    except Exception:  # noqa: BLE001
        return
    if differs:
        _warn(_key_kind(key), key=True)


def _warn_native(value: object) -> bool:
    """Warn and return True if `value` is in `_NATIVE_TYPES`.

    Switched in 0.47.0.
    """
    if isinstance(value, Iterator) or not issubclass(
        type(value), _NATIVE_TYPES
    ):
        return False
    _warn(_kind(value))
    return True


_HOLDING_NATIVE_TYPES: Final = (set, frozenset, collections.deque)
"""Types in `_NATIVE_TYPES` whose items the scan reads too.

Switched in 0.47.0.
"""


def _held(
    value: object, fields_of: Callable[[Any], dict[str, object]]
) -> Collection[object] | None:
    """Return the values `value` holds, or `None` for a value that holds none.

    Switched in 0.47.0.
    """
    kind = type(value)
    if issubclass(kind, _MAPPINGS):
        return cast("dict[object, object]", value).values()
    if issubclass(kind, list | tuple):
        return cast("list[object]", value)
    if (
        isinstance(value, Enum)
        and not issubclass(kind, _JSON_SCALARS)
        and not isinstance(value, datetime | date | time)
    ):
        return (value.value,)
    if is_dataclass(value) and not isinstance(value, (type, *_NOT_AS_FIELDS)):
        return (fields_of(value),)
    return None


_LEGACY_BY_TYPE: Final[dict[type, Callable[[Any, Any], object]]] = {
    float: _float,
    datetime: _isoformat,
    date: _isoformat,
    time: _isoformat,
    UUID: _same,
}
"""The conversion of each common exact type, so the walk skips `_legacy_value`.

Removed in 0.48.0.
"""

_BY_TYPE.update(_LEGACY_BY_TYPE)

_NOTHING_TO_SCAN: Final = _PLAIN | _LEGACY_BY_TYPE.keys()
"""Exact types `_scan` skips: they hold nothing and keep their form.

Switched in 0.47.0.
"""
