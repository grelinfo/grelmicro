"""One table of query strings, read by every place that records a request URL.

The request span of every integration (`url.query`), the access log,
uvicorn's access line and uvicorn's WebSocket handshake lines each mask
every value of the query and keep each plain name. A part with no value,
or a name that could hold one, is masked whole. They run on the same cases
here, so no surface and no framework can drift apart unseen.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from typing import TYPE_CHECKING, Annotated, Any
from urllib.parse import quote

import anyio
import pytest
from fastapi import FastAPI
from fastapi import WebSocket as FastAPIWebSocket
from litestar import Litestar, get
from litestar.params import Parameter
from litestar.testing import TestClient as LitestarTestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import SpanKind
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient

from grelmicro import Grelmicro
from grelmicro.integrations._span_masking import redact_span_attributes
from grelmicro.log import AccessLogMiddleware
from grelmicro.log.uvicorn import UvicornAccessFormatter, UvicornFormatter
from grelmicro.trace import Trace

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.requests import Request
    from starlette.websockets import WebSocket

SECRET = "s3cr3t"

CASES = {
    "token": (f"token={SECRET}&page=2", "token=***&page=***"),
    "code": (f"code={SECRET}", "code=***"),
    "password": (f"password={SECRET}", "password=***"),
    "api_key": (f"api_key={SECRET}", "api_key=***"),
    "api-key": (f"api-key={SECRET}", "api-key=***"),
    "x-api-key": (f"x-api-key={SECRET}", "x-api-key=***"),
    "access_token": (f"access_token={SECRET}", "access_token=***"),
    "client_secret": (f"client_secret={SECRET}", "client_secret=***"),
    "run together": (f"accesstoken={SECRET}", "accesstoken=***"),
    "plural": (f"tokens={SECRET}", "tokens=***"),
    "jwt": (f"jwt={SECRET}", "jwt=***"),
    "socket.io": (
        f"EIO=4&transport=websocket&sid={SECRET}",
        "EIO=***&transport=***&sid=***",
    ),
    "unknown name": (f"ticket={SECRET}", "ticket=***"),
    "bare value": (SECRET, "***"),
    "bare value after another": (f"a=1&{SECRET}", "a=***&***"),
    "empty value": (f"{SECRET}=", "***"),
    "empty value after another": (f"page=2&{SECRET}=", "page=***&***"),
    "encoded = in the name": (f"token%3D{SECRET}=1", "***"),
    "semicolon in the name": (f"{SECRET};a=1", "***"),
    "control characters in the name": (f"a%0D%0A{SECRET}=1", "***"),
    "encoded name": (f"%74oken={SECRET}", "***"),
    "brackets and dots": (f"a[]=1&b.c-d={SECRET}", "a[]=***&b.c-d=***"),
    "nested raw": (f"redirect=/fr/bienvenue?code={SECRET}", "redirect=***"),
    "nested encoded": (
        f"redirect=%2Ffr%2Fbienvenue%3Fcode%3D{SECRET}",
        "redirect=***",
    ),
    "nested encoded twice": (
        f"redirect=%252Ffr%252Fbienvenue%253Fcode%253D{SECRET}",
        "redirect=***",
    ),
    "nested absolute": (
        f"next=https://app.example/reset?token={SECRET}",
        "next=***",
    ),
    "nested userinfo": (f"next=https://user:{SECRET}@app.example/", "next=***"),
    "after a semicolon": (f"a=1;token={SECRET}", "a=***"),
    "path then semicolon": (f"r=/x;token={SECRET}", "r=***"),
    "credential then another": (f"password={SECRET}&b=c", "password=***&b=***"),
    "plain values": ("from=2026-03-30&to=2026-04-05", "from=***&to=***"),
    "filter": ("filter=status:open", "filter=***"),
    "colon": ("q=a:b", "q=***"),
    "address": ("email=alice@example.com", "email=***"),
    "redirect": ("redirect=/fr/bienvenue", "redirect=***"),
    "nested query": ("next=/a?b=1;c=2", "next=***"),
    "semicolon": ("q=a;b", "q=***"),
}
"""Each query, and the query every surface records for it, `***` the mask."""

_PARAMS = pytest.mark.parametrize(
    ("query", "masked"), CASES.values(), ids=CASES.keys()
)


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
    attributes = redact_span_attributes({"url.query": query}) or {}
    return attributes["url.query"]


@_PARAMS
def test_the_span_masks_the_case(query: str, masked: str) -> None:
    """`url.query` on the request span records `REDACTED` for each value."""
    assert _span(query) == masked.replace("***", "REDACTED")


@_PARAMS
def test_the_access_line_masks_the_case(query: str, masked: str) -> None:
    """Uvicorn's access line through `UvicornAccessFormatter`."""
    line = _access_line(query)
    assert json.loads(line)["full_path"] == f"/p?{masked}"
    assert SECRET not in line


@_PARAMS
def test_the_websocket_lines_mask_the_case(query: str, masked: str) -> None:
    """Uvicorn's WebSocket handshake lines, through both formatters."""
    for line in _websocket_lines(query):
        assert f"/ws?{masked}" in json.loads(line)["msg"]
        assert SECRET not in line


# --- Every integration and every surface, end to end -----------------------

_PLAIN = f"page={SECRET}"
_ODD = f"jwt={SECRET}"
_CREDENTIAL_PATH = f"/proxy/https://app:{SECRET}@db.example/x"


async def _ok(_: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


async def _socket(websocket: WebSocket) -> None:
    await websocket.accept()
    await websocket.close()


def _fastapi() -> FastAPI:
    app = FastAPI()

    @app.get("/{rest:path}")
    async def ok(rest: str) -> str:  # noqa: ARG001
        return "ok"

    @app.websocket("/ws")
    async def socket(websocket: FastAPIWebSocket) -> None:
        await websocket.accept()
        await websocket.close()

    return app


def _starlette() -> Starlette:
    return Starlette(
        routes=[WebSocketRoute("/ws", _socket), Route("/{rest:path}", _ok)]
    )


def _litestar() -> Litestar:
    @get("/{rest:path}")
    async def ok(rest: Annotated[str, Parameter()]) -> str:  # noqa: ARG001
        return "ok"

    return Litestar(route_handlers=[ok])


_APPS: dict[str, Callable[[], Any]] = {
    "fastapi": _fastapi,
    "starlette": _starlette,
    "litestar": _litestar,
}
"""Every web integration grelmicro records request spans for."""


def _server_attributes(exporter: InMemorySpanExporter) -> dict[str, Any]:
    [server] = [
        span
        for span in exporter.get_finished_spans()
        if span.kind is SpanKind.SERVER
    ]
    return dict(server.attributes or {})


def _framework_span(framework: str, target: str) -> dict[str, Any]:
    """Return the attributes of the request span one framework records."""
    micro = Grelmicro(uses=[Trace(exporter="none")])
    app = _APPS[framework]()
    exporter = InMemorySpanExporter()
    micro.install(app)
    client_type = LitestarTestClient if framework == "litestar" else TestClient
    with client_type(app, raise_server_exceptions=False) as client:
        micro.trace.provider.add_span_processor(SimpleSpanProcessor(exporter))
        client.get(target)
    return _server_attributes(exporter)


def _access_log(path: str, query: str) -> str:
    """Return the access log record of one request, its message and fields."""
    seen: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    async def app(scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401, ARG001
        await send(
            {"type": "http.response.start", "status": 200, "headers": []}
        )
        await send({"type": "http.response.body", "body": b""})

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_: object) -> None:
        return None

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": quote(path).encode(),
        "query_string": query.encode("latin-1"),
        "headers": [(b"host", b"probe")],
        "root_path": "",
        "scheme": "http",
        "http_version": "1.1",
        "client": ("10.0.0.1", 5000),
        "server": ("probe", 80),
    }
    logger = logging.getLogger("grelmicro.access")
    handler = _Keep()
    logger.addHandler(handler)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    try:
        anyio.run(AccessLogMiddleware(app), scope, receive, send)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    return "\n".join(f"{record.getMessage()} {vars(record)}" for record in seen)


@pytest.mark.parametrize("framework", sorted(_APPS))
@pytest.mark.parametrize(
    ("query", "masked"),
    [(_PLAIN, "page=REDACTED"), (_ODD, "jwt=REDACTED")],
    ids=["plain name", "odd name"],
)
def test_every_framework_span_masks_the_query(
    framework: str, query: str, masked: str
) -> None:
    """FastAPI, Starlette and Litestar record the same masked `url.query`."""
    attributes = _framework_span(framework, f"/v1/items?{query}")

    assert attributes["url.query"] == masked
    assert SECRET not in repr(attributes)


@pytest.mark.parametrize("framework", sorted(_APPS))
def test_every_framework_span_masks_a_credential_url_in_the_path(
    framework: str,
) -> None:
    """The path of every framework's span shows no password."""
    attributes = _framework_span(framework, quote(_CREDENTIAL_PATH))

    assert SECRET not in attributes["url.path"]
    assert attributes["url.path"].endswith("@db.example/x")


@pytest.mark.parametrize("framework", ["fastapi", "starlette"])
@pytest.mark.parametrize("query", [_PLAIN, _ODD], ids=["plain", "odd"])
def test_every_framework_websocket_span_shows_no_query_value(
    framework: str, query: str
) -> None:
    """A WebSocket span records no query value on any framework."""
    micro = Grelmicro(uses=[Trace(exporter="none")])
    app = _APPS[framework]()
    exporter = InMemorySpanExporter()
    micro.install(app)
    with TestClient(app) as client:
        micro.trace.provider.add_span_processor(SimpleSpanProcessor(exporter))
        with client.websocket_connect(f"/ws?{query}"):
            pass

    assert SECRET not in repr(_server_attributes(exporter))


def test_fastapi_masks_the_query_with_its_own_tracer_provider() -> None:
    """The span is masked when the app exports through a provider of its own."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = FastAPI(telemetry={"tracer_provider": provider})

    @app.get("/v1/items")
    async def items() -> str:
        return "ok"

    Grelmicro().install(app)
    with TestClient(app) as client:
        client.get(f"/v1/items?{_ODD}&{_PLAIN}")

    attributes = _server_attributes(exporter)
    assert attributes["url.query"] == "jwt=REDACTED&page=REDACTED"


@pytest.mark.parametrize(
    "surface",
    ["access log", "uvicorn access", "uvicorn websocket"],
)
@pytest.mark.parametrize("query", [_PLAIN, _ODD], ids=["plain", "odd"])
def test_every_log_surface_masks_the_query(surface: str, query: str) -> None:
    """The access log and uvicorn's lines keep the name and mask the value."""
    shown = {
        "access log": lambda: _access_log("/v1/items", query),
        "uvicorn access": lambda: _access_line(query),
        "uvicorn websocket": lambda: "\n".join(_websocket_lines(query)),
    }[surface]()

    assert SECRET not in shown
    assert f"{query.partition('=')[0]}=***" in shown


def test_the_access_log_message_shows_the_masked_path() -> None:
    """The message line and the `url.path` field show the same masked path."""
    shown = _access_log(_CREDENTIAL_PATH, "")

    [message, _, fields] = shown.partition(" {")
    assert SECRET not in shown
    assert f"'url.path': '{message.split()[1]}'" in fields
