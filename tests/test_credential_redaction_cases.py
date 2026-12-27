"""One table of query strings, read by every place that records a request URL.

The request span (`url.query`), uvicorn's access line and uvicorn's WebSocket
handshake lines each mask a credential in the query. They run on the same
cases here, so they cannot drift apart. A case says what is masked and what
stays readable; where the span and the log lines differ on purpose, the case
says so in `log_keeps` and `span_keeps`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from http import HTTPStatus
from urllib.parse import unquote

import pytest

from grelmicro.integrations._request_telemetry import _query
from grelmicro.log.uvicorn import UvicornAccessFormatter, UvicornFormatter

SECRET = "s3cr3t"


@dataclass(frozen=True)
class Case:
    """A query, and what must stay readable wherever it is recorded."""

    query: str
    keeps: tuple[str, ...] = ()
    span_keeps: tuple[str, ...] = ()
    """Readable on the span only. The span redacts one parameter at a time, as
    the OpenTelemetry conventions do; the log lines mask from the first
    credential to the end, since a raw line cannot tell where it stops."""
    log_keeps: tuple[str, ...] = ()
    """Readable in the log lines only. The span redacts a parameter's whole
    value; a log line masks from the credential inside the value onwards."""
    masked: bool = True
    extra: dict[str, str] = field(default_factory=dict)


CASES = {
    "token": Case(f"token={SECRET}&page=2", span_keeps=("page=2",)),
    "code": Case(f"code={SECRET}"),
    "password": Case(f"password={SECRET}"),
    "api_key": Case(f"api_key={SECRET}"),
    "api-key": Case(f"api-key={SECRET}"),
    "x-api-key": Case(f"x-api-key={SECRET}"),
    "access_token": Case(f"access_token={SECRET}"),
    "client_secret": Case(f"client_secret={SECRET}"),
    "nested raw": Case(
        f"redirect=/fr/bienvenue?code={SECRET}", log_keeps=("/fr/bienvenue",)
    ),
    "nested encoded": Case(f"redirect=%2Ffr%2Fbienvenue%3Fcode%3D{SECRET}"),
    "nested encoded twice": Case(
        f"redirect=%252Ffr%252Fbienvenue%253Fcode%253D{SECRET}"
    ),
    "nested absolute": Case(f"next=https://app.example/reset?token={SECRET}"),
    "nested userinfo": Case(f"next=https://user:{SECRET}@app.example/"),
    "after a semicolon": Case(f"a=1;token={SECRET}", log_keeps=("a=1;",)),
    "path then semicolon": Case(f"r=/x;token={SECRET}", log_keeps=("r=/x;",)),
    "credential then another": Case(
        f"password={SECRET}&b=c", span_keeps=("b=c",)
    ),
    "kept: filter": Case(
        "filter=status:open", keeps=("filter=status:open",), masked=False
    ),
    "kept: colon": Case("q=a:b", keeps=("q=a:b",), masked=False),
    "kept: address": Case(
        "email=alice@example.com", keeps=("alice@example.com",), masked=False
    ),
    "kept: redirect": Case(
        "redirect=/fr/bienvenue", keeps=("/fr/bienvenue",), masked=False
    ),
    "kept: nested query": Case(
        "next=/a?b=1;c=2", keeps=("b=1;c=2",), masked=False
    ),
    "kept: semicolon": Case("q=a;b", keeps=("q=a;b",), masked=False),
    "kept: dates": Case(
        "from=2026-03-30&to=2026-04-05",
        keeps=("from=2026-03-30", "to=2026-04-05"),
        masked=False,
    ),
}

_PARAMS = pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())


@pytest.fixture(autouse=True)
def _plain_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GREL_LOG_OTEL_ENABLED", "false")


def _record(name: str, msg: str, args: tuple[object, ...]) -> logging.LogRecord:
    return logging.LogRecord(name, logging.INFO, "", 0, msg, args, None)


def _access_line(query: str) -> str:
    record = _record(
        "uvicorn.access",
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:5000", "GET", f"/p?{query}", "1.1", HTTPStatus.OK),
    )
    return UvicornAccessFormatter().format(record)


def _websocket_lines(query: str) -> list[str]:
    lines = []
    for formatter in (UvicornFormatter(), UvicornAccessFormatter()):
        for msg, extra in (
            ('%s - "WebSocket %s" [accepted]', ()),
            ('%s - "WebSocket %s" 403', ()),
            ('%s - "WebSocket %s" %d', (HTTPStatus.UNAUTHORIZED,)),
        ):
            args = ("10.0.0.1:5000", f"/ws?{query}", *extra)
            lines.append(formatter.format(_record("uvicorn.error", msg, args)))
    return lines


def _span(query: str) -> str:
    return _query(query.encode())


def _check(
    line: str, case: Case, own: tuple[str, ...], other: tuple[str, ...]
) -> None:
    if case.masked:
        assert SECRET not in line
    else:
        assert "REDACTED" not in line
        assert "***" not in line
    for kept in (*case.keeps, *own):
        assert kept in line
    for gone in other:
        assert gone not in line


@_PARAMS
def test_the_span_masks_the_case(case: Case) -> None:
    """`url.query` on the request span, read decoded."""
    _check(unquote(_span(case.query)), case, case.span_keeps, case.log_keeps)


@_PARAMS
def test_the_access_line_masks_the_case(case: Case) -> None:
    """Uvicorn's access line through `UvicornAccessFormatter`."""
    line = _access_line(case.query)
    assert json.loads(line)["full_path"].startswith("/p?")
    _check(line, case, case.log_keeps, case.span_keeps)


@_PARAMS
def test_the_websocket_lines_mask_the_case(case: Case) -> None:
    """Uvicorn's WebSocket handshake lines, through both formatters."""
    for line in _websocket_lines(case.query):
        assert "/ws?" in json.loads(line)["msg"]
        _check(line, case, case.log_keeps, case.span_keeps)
