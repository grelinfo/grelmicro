"""Shared test helpers for logging tests."""

import json
import logging
import math
from collections.abc import Callable, Generator
from datetime import datetime
from typing import Any

import pytest
import structlog
from loguru import logger as loguru_logger

from grelmicro.log.config import LogBackend

BACKENDS: list[LogBackend] = ["loguru", "structlog", "stdlib"]

_ORJSON_INT_RANGE = range(-(2**63), 2**64)
"""Integers orjson writes. It refuses anything wider than 64 bits."""


_FOREIGN_LOGGERS = ("opentelemetry", "asyncio")
"""Loggers that write when another test's objects are collected.

A shut-down OpenTelemetry provider, or an asyncio task another test left
behind, logs in the middle of whatever test runs then.
"""


def _own(record: dict[str, Any]) -> bool:
    """Return whether `record` came from the code under test."""
    return not str(record.get("logger", "")).startswith(_FOREIGN_LOGGERS)


def parse_json_log(output: str) -> dict[str, Any]:
    """Parse the one JSON log record the code under test wrote."""
    [record] = parse_json_logs(output)
    return record


def parse_json_logs(output: str) -> list[dict[str, Any]]:
    """Parse the JSON log records the code under test wrote, in order."""
    records = (json.loads(line) for line in output.strip().splitlines() if line)
    return [record for record in records if _own(record)]


def log_message(backend: str, msg: str, **kwargs: object) -> None:
    """Log a message using the appropriate backend."""
    if backend == "loguru":
        loguru_logger.info(msg, **kwargs)
    elif backend == "structlog":
        log = structlog.get_logger()
        log.info(msg, **kwargs)
    else:
        stdlib_logger = logging.getLogger(__name__)
        stdlib_logger.info(msg, extra=kwargs)


@pytest.fixture
def reset_loguru() -> Generator[None]:
    """Reset loguru configuration."""
    loguru_logger.configure(handlers=[])
    yield
    loguru_logger.remove()


@pytest.fixture
def reset_structlog() -> Generator[None]:
    """Reset structlog configuration."""
    structlog.reset_defaults()
    yield
    structlog.reset_defaults()


@pytest.fixture
def reset_stdlib() -> Generator[None]:
    """Reset stdlib logging configuration (root and child loggers)."""
    root = logging.getLogger()
    old_handlers = root.handlers.copy()
    old_level = root.level
    manager = root.manager
    old_logger_levels = {
        name: logger.level
        for name, logger in manager.loggerDict.items()
        if isinstance(logger, logging.Logger)
    }
    root.handlers.clear()
    yield
    root.handlers.clear()
    root.handlers.extend(old_handlers)
    root.setLevel(old_level)
    for name, level in old_logger_levels.items():
        logging.getLogger(name).setLevel(level)


@pytest.fixture
def reset_backend(
    reset_loguru: None,
    reset_structlog: None,
    reset_stdlib: None,
) -> None:
    """Reset all backends before each test."""
    _ = reset_loguru, reset_structlog, reset_stdlib


class FakeOrjsonError(TypeError):
    """Stand-in for `orjson.JSONEncodeError`, which subclasses `TypeError`."""


class FakeOrjson:
    """Stand-in for the part of orjson that grelmicro calls.

    `dumps` writes compact UTF-8 bytes and a non-finite float as `null`,
    and renders a `datetime` as ISO 8601. It raises `FakeOrjsonError` on a
    non-string dict key unless `OPT_NON_STR_KEYS` is set, and on an integer
    wider than 64 bits. Any other type goes to `default`, and without one
    it raises. `calls` counts the `dumps` calls.
    """

    OPT_NON_STR_KEYS = 1 << 2
    OPT_SORT_KEYS = 1 << 5

    def __init__(self) -> None:
        """Start with no `dumps` call counted."""
        self.calls = 0

    def dumps(
        self,
        obj: object,
        default: Callable[[Any], object] | None = None,
        option: int = 0,
    ) -> bytes:
        """Serialize `obj` the way orjson does for a log record."""
        self.calls += 1
        return json.dumps(
            self._prepare(obj, default, option),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=bool(option & self.OPT_SORT_KEYS),
            allow_nan=False,
        ).encode("utf-8")

    def _prepare(
        self,
        value: object,
        default: Callable[[Any], object] | None,
        option: int,
    ) -> object:
        """Return `value` as plain JSON types, or raise as orjson would."""
        if isinstance(value, int) and value not in _ORJSON_INT_RANGE:
            msg = "Integer exceeds 64-bit range"
            raise FakeOrjsonError(msg)
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if value is None or isinstance(value, (str, int, float)):
            return value
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, dict):
            return {
                self._key(key, option): self._prepare(item, default, option)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self._prepare(item, default, option) for item in value]
        if default is None:
            msg = f"Type is not JSON serializable: {type(value).__name__}"
            raise FakeOrjsonError(msg)
        return self._prepare(default(value), default, option)

    def _key(self, key: object, option: int) -> str:
        """Return a dict key as text, or raise as orjson would."""
        if isinstance(key, str):
            return key
        if option & self.OPT_NON_STR_KEYS and (
            key is None or isinstance(key, (bool, int, float))
        ):
            return json.dumps(key)
        msg = "Dict key must be str"
        raise FakeOrjsonError(msg)


@pytest.fixture
def fake_orjson(monkeypatch: pytest.MonkeyPatch) -> FakeOrjson:
    """Install `FakeOrjson` as the orjson that grelmicro logging calls."""
    fake = FakeOrjson()
    monkeypatch.setattr("grelmicro.log._shared._orjson_dumps", fake.dumps)
    monkeypatch.setattr(
        "grelmicro.log._shared._OPT_NON_STR_KEYS", fake.OPT_NON_STR_KEYS
    )
    return fake
