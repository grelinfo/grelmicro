"""Tests for the ops server, over a real socket.

Every test here talks to a listening port, because the point of `OpsServer`
is that a process running no web framework still answers an orchestrator.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import struct
import warnings
from typing import TYPE_CHECKING, Any, Self, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from starlette.status import HTTP_200_OK, HTTP_503_SERVICE_UNAVAILABLE

from grelmicro import Grelmicro
from grelmicro.errors import SettingsValidationError
from grelmicro.health import HealthChecks
from grelmicro.http import OpsServer, OpsServerConfig, OpsServerError
from grelmicro.http import _server as server_module
from grelmicro.http._server import _Answer, _call_app
from grelmicro.metrics import Metrics, MetricsConfig
from tests._logs import records_of
from tests.health.conftest import (
    healthy,
    healthy_with_details,
    slow,
    unhealthy,
)
from tools.demo_port import free_port

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

HTTP_BAD_REQUEST = 400
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
HTTP_REQUEST_TIMEOUT = 408
HTTP_URI_TOO_LONG = 414
HTTP_CONTENT_TOO_LARGE = 413
HTTP_HEADERS_TOO_LARGE = 431
HTTP_INTERNAL_SERVER_ERROR = 500
HTTP_NOT_IMPLEMENTED = 501

pytestmark = [pytest.mark.timeout(30)]


# --- Helpers -------------------------------------------------------------


async def raw(port: int, request: bytes, *, eof: bool = True) -> bytes:
    """Send bytes to the port and read everything it answers.

    `eof=False` holds the connection open after the bytes, which is what a
    client that stopped mid-request does.
    """
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(request)
        await writer.drain()
        if eof:
            writer.write_eof()
        return await reader.read()
    finally:
        writer.close()
        await writer.wait_closed()


def status_of(answer: bytes) -> int:
    """Return the status code of a raw HTTP answer."""
    return int(answer.split(b" ", 2)[1])


@pytest.fixture
def port() -> int:
    """Return a port free on both loopback families."""
    return free_port()


@pytest.fixture
def health() -> HealthChecks:
    """Return a health component with caching off and one passing check."""
    checks = HealthChecks(cache_ttl=0)
    checks.add("db", healthy())
    return checks


@pytest.fixture
async def serving(health: HealthChecks, port: int) -> AsyncIterator[Grelmicro]:
    """Open an app serving the health endpoints on a loopback port."""
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])
    async with micro:
        yield micro


@pytest.fixture
async def client(
    serving: Grelmicro,  # noqa: ARG001
    port: int,
) -> AsyncIterator[httpx.AsyncClient]:
    """Return a client pointed at the serving port."""
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        yield client


# --- What it serves ------------------------------------------------------


async def test_probes_answer_over_the_socket(
    client: httpx.AsyncClient,
) -> None:
    """The three health endpoints answer on the port, with no framework."""
    assert (await client.get("/livez")).status_code == HTTP_200_OK
    assert (await client.get("/readyz")).status_code == HTTP_200_OK

    response = await client.get("/healthz")

    assert response.status_code == HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "status": "ok",
        "checks": {"db": {"status": "ok", "critical": True}},
    }


async def test_a_failing_critical_check_answers_503(
    health: HealthChecks, client: httpx.AsyncClient
) -> None:
    """Readiness reports the aggregate the same way every door does."""
    health.add("cache", unhealthy())

    assert (
        await client.get("/readyz")
    ).status_code == HTTP_503_SERVICE_UNAVAILABLE
    assert (
        await client.get("/healthz")
    ).status_code == HTTP_503_SERVICE_UNAVAILABLE


async def test_exclude_reaches_the_component(
    health: HealthChecks, client: httpx.AsyncClient
) -> None:
    """The query string is parsed on this door too."""
    health.add("flaky", unhealthy())

    response = await client.get("/readyz?exclude=flaky")

    assert response.status_code == HTTP_200_OK


async def test_head_answers_without_a_body(
    client: httpx.AsyncClient,
) -> None:
    """A HEAD carries the length a GET would, and no bytes."""
    head = await client.head("/healthz")
    get = await client.get("/healthz")

    assert head.status_code == get.status_code
    assert head.headers["content-length"] == str(len(get.content))
    assert head.content == b""


async def test_unknown_path_and_method_are_refused(
    client: httpx.AsyncClient,
) -> None:
    """It serves its own endpoints and nothing else."""
    assert (await client.get("/")).status_code == HTTP_NOT_FOUND

    response = await client.post("/livez")

    assert response.status_code == HTTP_METHOD_NOT_ALLOWED
    assert response.headers["allow"] == "GET, HEAD"


@pytest.mark.usefixtures("serving")
async def test_the_connection_closes_after_one_answer(port: int) -> None:
    """One request per connection, and the answer says so."""
    answer = await raw(port, b"GET /livez HTTP/1.1\r\nhost: probe\r\n\r\n")

    assert b"connection: close" in answer
    assert b"date: " in answer


async def test_metrics_is_served_when_registered(
    health: HealthChecks, port: int
) -> None:
    """A worker scraped by Prometheus gets its endpoint on the same port."""
    micro = Grelmicro(
        uses=[
            health,
            Metrics(exporter="prometheus"),
            OpsServer(host="127.0.0.1", port=port),
        ]
    )
    async with micro:
        micro.metrics.counter("orders.placed", unit="1").add(1)
        assert micro.get("ops", "default").paths == (
            "/livez",
            "/readyz",
            "/healthz",
            "/metrics",
        )
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            response = await client.get("/metrics")

    assert response.status_code == HTTP_200_OK
    assert "orders_placed" in response.text


async def test_metrics_alone_is_enough(port: int) -> None:
    """An app with metrics and no health checks serves the scrape target.

    Liveness comes with the server, because it answers for the process
    rather than for a component, so a metrics-only worker still has a
    probe to point a `livenessProbe` at.
    """
    micro = Grelmicro(
        uses=[
            Metrics(exporter="prometheus"),
            OpsServer(host="127.0.0.1", port=port),
        ]
    )
    async with micro:
        assert micro.get("ops", "default").paths == ("/livez", "/metrics")
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            assert (await client.get("/metrics")).status_code == HTTP_200_OK
            assert (await client.get("/livez")).status_code == HTTP_200_OK
            assert (await client.get("/readyz")).status_code == HTTP_NOT_FOUND


async def test_a_check_resolves_the_app_ambiently(port: int) -> None:
    """The request task carries the app, as a framework's request task does."""
    health = HealthChecks(cache_ttl=0)
    seen: list[str] = []

    async def check() -> None:
        seen.append(Grelmicro.current().get("health", "default").name)

    health.add("ambient", check)
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])
    async with (
        micro,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client,
    ):
        response = await client.get("/readyz")

    assert response.status_code == HTTP_200_OK
    assert seen == ["default"]


async def test_show_details_reaches_the_report(port: int) -> None:
    """The server's own `show_details` decides what /healthz carries."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", healthy_with_details({"version": "7.2"}))
    micro = Grelmicro(
        uses=[
            health,
            OpsServer(host="127.0.0.1", port=port, show_details=True),
        ]
    )
    async with (
        micro,
        httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client,
    ):
        response = await client.get("/healthz")

    assert response.json()["checks"]["redis"]["details"] == {"version": "7.2"}


# --- What it refuses to start on -----------------------------------------


async def test_an_app_with_nothing_to_serve_is_refused(port: int) -> None:
    """A server with no endpoint says so instead of listening."""
    micro = Grelmicro(uses=[OpsServer(host="127.0.0.1", port=port)])

    with pytest.raises(OpsServerError, match="nothing to serve"):
        async with micro:
            pass  # pragma: no cover


async def test_outside_an_app_is_refused(port: int) -> None:
    """It serves what an app registers, so it needs one."""
    server = OpsServer(host="127.0.0.1", port=port)

    with pytest.raises(OpsServerError, match="registered on one"):
        async with server:
            pass  # pragma: no cover


@pytest.mark.usefixtures("serving")
async def test_a_taken_port_is_refused(health: HealthChecks, port: int) -> None:
    """The second bind names the address it could not have."""
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])

    with pytest.raises(OpsServerError, match=f"127.0.0.1:{port}"):
        async with micro:
            pass  # pragma: no cover


# --- What it does with a request that is not one -------------------------


@pytest.mark.parametrize(
    ("request_bytes", "expected"),
    [
        pytest.param(b"nonsense\r\n\r\n", HTTP_BAD_REQUEST, id="request-line"),
        pytest.param(
            b"GET /livez HTTP/1.1\r\nbroken\r\n\r\n",
            HTTP_BAD_REQUEST,
            id="header-without-colon",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\ncontent-length: nine\r\n\r\n",
            HTTP_BAD_REQUEST,
            id="length-not-a-number",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\ncontent-length: -1\r\n\r\n",
            HTTP_BAD_REQUEST,
            id="negative-length",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\ncontent-length: 99999\r\n\r\n",
            HTTP_CONTENT_TOO_LARGE,
            id="body-too-large",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\ntransfer-encoding: chunked\r\n\r\n",
            HTTP_NOT_IMPLEMENTED,
            id="chunked",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\nx: " + b"a" * 9000 + b"\r\n\r\n",
            HTTP_HEADERS_TOO_LARGE,
            id="header-too-long",
        ),
        pytest.param(
            b"GET /healthz?exclude=" + b"a" * 9000 + b" HTTP/1.1\r\n\r\n",
            HTTP_URI_TOO_LONG,
            id="request-line-too-long",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\n"
            + b"".join(b"x-%d: 1\r\n" % index for index in range(70))
            + b"\r\n",
            HTTP_HEADERS_TOO_LARGE,
            id="too-many-headers",
        ),
        pytest.param(
            b"GET /livez HTTP/1.1\r\nhost: probe\r\n",
            HTTP_BAD_REQUEST,
            id="headers-never-end",
        ),
    ],
)
@pytest.mark.usefixtures("serving")
async def test_a_request_it_cannot_read_is_refused(
    port: int, request_bytes: bytes, expected: int
) -> None:
    """Each malformed request gets the status that names what went wrong."""
    answer = await raw(port, request_bytes)

    assert status_of(answer) == expected


@pytest.mark.usefixtures("serving")
async def test_a_body_it_can_drop_is_answered(port: int) -> None:
    """A small body is read and discarded, and the request still answers."""
    answer = await raw(
        port,
        b"GET /livez HTTP/1.1\r\ncontent-length: 2\r\n\r\nhi",
    )

    assert status_of(answer) == HTTP_200_OK


async def test_a_connection_that_sends_nothing_is_dropped(
    port: int, client: httpx.AsyncClient
) -> None:
    """A TCP check of the port gets no answer, and the server stays up."""
    answer = await raw(port, b"")

    assert answer == b""
    assert (await client.get("/livez")).status_code == HTTP_200_OK


async def test_a_request_that_never_finishes_times_out(
    health: HealthChecks, port: int
) -> None:
    """A connection that goes quiet mid-request is answered and closed."""
    micro = Grelmicro(
        uses=[
            health,
            OpsServer(host="127.0.0.1", port=port, request_timeout=0.1),
        ]
    )
    async with micro:
        answer = await raw(
            port, b"GET /livez HTTP/1.1\r\nhost: probe\r\n", eof=False
        )

    assert status_of(answer) == HTTP_REQUEST_TIMEOUT


async def test_an_exporter_that_renders_nothing_serves_no_metrics(
    port: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Only the prometheus exporter has an exposition to serve."""
    micro = Grelmicro(
        uses=[
            Metrics(exporter="none"),
            OpsServer(host="127.0.0.1", port=port),
        ]
    )
    with caplog.at_level(logging.WARNING, logger="grelmicro.http"):
        async with micro:
            assert micro.get("ops", "default").paths == ("/livez",)
            answer = await raw(
                port, b"GET /metrics HTTP/1.1\r\nhost: probe\r\n\r\n"
            )

    assert status_of(answer) == HTTP_NOT_FOUND
    assert "only 'prometheus' renders an exposition" in caplog.text


async def test_a_failing_endpoint_answers_500(
    port: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An endpoint that raises is logged and answered, not left hanging."""
    micro = Grelmicro(
        uses=[
            Metrics(exporter="prometheus"),
            OpsServer(host="127.0.0.1", port=port),
        ]
    )
    async with micro:
        assert micro.get("ops", "default").paths == ("/livez", "/metrics")
        # The component the route resolves per request stops being able to
        # render, which is every way an endpoint raises at request time.
        monkeypatch.setattr(
            micro.metrics,
            "_resolved",
            MetricsConfig(exporter="none"),
        )
        answer = await raw(
            port, b"GET /metrics HTTP/1.1\r\nhost: probe\r\n\r\n"
        )

    assert status_of(answer) == HTTP_INTERNAL_SERVER_ERROR


async def test_beyond_max_connections_a_caller_is_turned_away(
    port: int,
) -> None:
    """A flood is refused rather than allowed to exhaust the process."""
    health = HealthChecks(cache_ttl=0)
    health.add("slow", slow(0.5))
    micro = Grelmicro(
        uses=[
            health,
            OpsServer(host="127.0.0.1", port=port, max_connections=1),
        ]
    )
    async with micro:
        held = asyncio.create_task(
            raw(port, b"GET /readyz HTTP/1.1\r\nhost: probe\r\n\r\n")
        )
        await asyncio.sleep(0.1)
        turned_away = await raw(
            port, b"GET /livez HTTP/1.1\r\nhost: probe\r\n\r\n"
        )
        assert status_of(await held) == HTTP_200_OK

    assert status_of(turned_away) == HTTP_503_SERVICE_UNAVAILABLE


# --- How it stops --------------------------------------------------------


async def test_shutdown_lets_an_answer_finish(port: int) -> None:
    """A request in flight when the app closes still gets its answer."""
    health = HealthChecks(cache_ttl=0)
    health.add("slow", slow(0.2))
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])
    async with micro:
        held = asyncio.create_task(
            raw(port, b"GET /readyz HTTP/1.1\r\nhost: probe\r\n\r\n")
        )
        await asyncio.sleep(0.05)

    assert status_of(await held) == HTTP_200_OK


async def test_shutdown_cancels_what_does_not_finish(port: int) -> None:
    """With no grace, a request still running when the app closes is cut."""
    health = HealthChecks(cache_ttl=0)
    health.add("slow", slow(5.0))
    micro = Grelmicro(
        uses=[
            health,
            OpsServer(host="127.0.0.1", port=port, shutdown_timeout=0),
        ]
    )
    async with micro:
        held = asyncio.create_task(
            raw(port, b"GET /readyz HTTP/1.1\r\nhost: probe\r\n\r\n")
        )
        await asyncio.sleep(0.05)

    assert await held == b""


async def test_the_port_is_free_again_after_shutdown(
    health: HealthChecks, port: int
) -> None:
    """The listener is closed, so the same port binds again."""
    for _ in range(2):
        micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])
        async with micro:
            server = micro.get("ops", "default")
            assert server.paths
        assert server.paths == ()


# --- Configuration -------------------------------------------------------


def test_defaults_are_the_documented_ones() -> None:
    """The bare constructor binds every interface on 8080."""
    server = OpsServer()

    assert server.name == "default"
    assert server.config.host == ""
    assert server.config.port == 8080  # noqa: PLR2004
    assert server.config.show_details is False


def test_the_environment_tunes_the_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment moves the port without touching the code."""
    monkeypatch.setenv("GREL_OPS_PORT", "9100")

    assert OpsServer().config.port == 9100  # noqa: PLR2004


def test_a_named_server_reads_its_own_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second server on one app has a namespace of its own."""
    monkeypatch.setenv("GREL_OPS_ADMIN_PORT", "9200")

    assert OpsServer(name="admin").config.port == 9200  # noqa: PLR2004


_SERVICE_LINK = "tcp://10.0.0.5:9100"
"""What Kubernetes injects in `GREL_OPS_PORT` for a Service named `grel-ops`."""


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        pytest.param("default", "GREL_OPS_PORT", id="default"),
        pytest.param("admin", "GREL_OPS_ADMIN_PORT", id="named"),
    ],
)
@pytest.mark.parametrize(
    ("value", "companion"),
    [
        pytest.param("tcp://10.0.0.5:9100", "9100_TCP", id="tcp"),
        pytest.param("udp://10.0.0.5:9100", "9100_UDP", id="udp"),
        pytest.param("sctp://10.0.0.5:9100", "9100_SCTP", id="sctp"),
        pytest.param("quic://10.0.0.5:9100", "9100_QUIC", id="any-protocol"),
        pytest.param("tcp://[fd00::1]:9100", "9100_TCP", id="ipv6"),
    ],
)
def test_a_kubernetes_service_link_in_the_port_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    variable: str,
    value: str,
    companion: str,
) -> None:
    """A Service named after the variable leaves the default port in place."""
    monkeypatch.setenv(variable, value)
    monkeypatch.setenv(f"{variable}_{companion}", value)

    assert OpsServer(name=name).config.port == 8080  # noqa: PLR2004


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        pytest.param("default", "GREL_OPS_PORT", id="default"),
        pytest.param("admin", "GREL_OPS_ADMIN_PORT", id="named"),
    ],
)
@pytest.mark.parametrize(
    ("companion", "companion_value"),
    [
        pytest.param(None, None, id="no-companion"),
        pytest.param("9100_TCP", "tcp://10.0.0.6:9100", id="other-value"),
        pytest.param("9200_TCP", _SERVICE_LINK, id="other-port"),
    ],
)
def test_a_link_kubernetes_did_not_set_names_the_fix(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    variable: str,
    companion: str | None,
    companion_value: str | None,
) -> None:
    """A link-shaped port without its companion is refused, never echoed."""
    monkeypatch.setenv(variable, _SERVICE_LINK)
    if companion and companion_value:
        monkeypatch.setenv(f"{variable}_{companion}", companion_value)

    with pytest.raises(SettingsValidationError) as caught:
        OpsServer(name=name)

    message = str(caught.value)
    assert f"- {variable}: looks like a Kubernetes service link" in message
    assert "Set a plain port number" in message
    assert "enableServiceLinks: false" in message
    assert "10.0.0.5" not in message


def test_a_keyword_port_still_wins_over_a_service_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword port wins, as it does over any variable."""
    monkeypatch.setenv("GREL_OPS_PORT", _SERVICE_LINK)

    assert OpsServer(port=9100).config.port == 9100  # noqa: PLR2004


def test_the_service_link_companions_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other variables Kubernetes injects for the Service change nothing."""
    companions = {
        "GREL_OPS_SERVICE_HOST": "10.0.0.5",
        "GREL_OPS_SERVICE_PORT": "8080",
        "GREL_OPS_SERVICE_PORT_HTTP": "8080",
        "GREL_OPS_PORT_8080_TCP": _SERVICE_LINK,
        "GREL_OPS_PORT_8080_TCP_PROTO": "tcp",
        "GREL_OPS_PORT_8080_TCP_PORT": "8080",
        "GREL_OPS_PORT_8080_TCP_ADDR": "10.0.0.5",
    }
    for key, value in companions.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GREL_OPS_PORT", "9100")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        server = OpsServer()

    assert server.config.port == 9100  # noqa: PLR2004


def test_from_config_takes_the_config_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The declarative door bypasses the environment."""
    monkeypatch.setenv("GREL_OPS_PORT", "9100")

    server = OpsServer.from_config(OpsServerConfig(port=9300), name="admin")

    assert server.config.port == 9300  # noqa: PLR2004
    assert server.name == "admin"


def test_it_is_switched_on_by_default() -> None:
    """The bare constructor serves."""
    # Arrange / Act
    server = OpsServer()

    # Assert
    assert server.config.enabled is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param("false", False, id="false"),
        pytest.param("FALSE", False, id="false-upper"),
        pytest.param("0", False, id="zero"),
        pytest.param("true", True, id="true"),
        pytest.param("True", True, id="true-title"),
        pytest.param("1", True, id="one"),
    ],
)
def test_the_environment_switches_it(
    monkeypatch: pytest.MonkeyPatch, value: str, *, expected: bool
) -> None:
    """`GREL_OPS_ENABLED` reads a boolean the way every other flag does."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_ENABLED", value)

    # Act
    server = OpsServer()

    # Assert
    assert server.config.enabled is expected


def test_a_named_server_reads_its_own_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A named server reads `GREL_OPS_{NAME}_ENABLED`."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_ADMIN_ENABLED", "false")

    # Act
    server = OpsServer(name="admin")

    # Assert
    assert server.config.enabled is False


def test_the_keyword_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`enabled=` set in code wins over `GREL_OPS_ENABLED`."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_ENABLED", "false")

    # Act
    server = OpsServer(enabled=True)

    # Assert
    assert server.config.enabled is True


def _port_is_free(port: int) -> bool:
    """Return whether the loopback port binds."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


async def test_switched_off_it_binds_nothing(
    monkeypatch: pytest.MonkeyPatch, health: HealthChecks, port: int
) -> None:
    """`GREL_OPS_ENABLED=false` leaves the port free and the app runs."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_ENABLED", "false")
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])

    # Act
    async with micro:
        server = micro.get("ops", "default")
        free = _port_is_free(port)
        paths = server.paths

    # Assert
    assert free
    assert paths == ()


async def test_switched_off_by_keyword_it_binds_nothing(
    health: HealthChecks, port: int
) -> None:
    """`enabled=False` leaves the port free."""
    # Arrange
    micro = Grelmicro(
        uses=[health, OpsServer(host="127.0.0.1", port=port, enabled=False)]
    )

    # Act
    async with micro:
        free = _port_is_free(port)

    # Assert
    assert free


async def test_switched_off_it_needs_nothing_to_serve(port: int) -> None:
    """A switched-off server opens on an app that registers nothing."""
    # Arrange
    micro = Grelmicro(uses=[OpsServer(port=port, enabled=False)])

    # Act / Assert
    async with micro:
        assert micro.get("ops", "default").paths == ()


async def test_switched_off_it_logs_that_it_is_off(
    caplog: pytest.LogCaptureFixture, health: HealthChecks, port: int
) -> None:
    """Opening a switched-off server says so in the log."""
    # Arrange
    caplog.set_level(logging.INFO, logger="grelmicro.http")
    micro = Grelmicro(uses=[health, OpsServer(port=port, enabled=False)])

    # Act
    async with micro:
        pass

    # Assert
    messages = [r.getMessage() for r in records_of(caplog, "grelmicro.http")]
    assert any("switched off" in message for message in messages)
    assert not any("listening" in message for message in messages)


def test_from_config_takes_the_switch_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The declarative door reads `enabled` from the config."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_ENABLED", "true")

    # Act
    server = OpsServer.from_config(OpsServerConfig(enabled=False))

    # Assert
    assert server.config.enabled is False


def test_describe_shows_a_switched_off_server() -> None:
    """The report keeps the server and says it is switched off."""
    # Arrange
    micro = Grelmicro(
        uses=[HealthChecks(), OpsServer(enabled=False)],
        environment="development",
    )

    # Act
    report = micro.describe()

    # Assert
    ops = next(c for c in report.components if c.kind == "ops")
    assert ops.config["enabled"] is False
    assert "OpsServer (switched off)" in report.render()


def test_describe_shows_a_running_server_plainly() -> None:
    """A switched-on server renders with no suffix."""
    # Arrange
    micro = Grelmicro(uses=[OpsServer()], environment="development")

    # Act
    text = micro.describe().render()

    # Assert
    assert "switched off" not in text


def test_a_port_outside_the_range_is_refused() -> None:
    """A port is a port, and the error says so at construction."""
    with pytest.raises(ValueError, match="less than or equal to 65535"):
        OpsServer(port=70000)


# --- The ASGI side of the server -----------------------------------------


async def test_it_drives_an_asgi_app_to_completion() -> None:
    """The server hands the app an empty body and joins what it sends back."""

    async def app(_scope: Any, receive: Any, send: Any) -> None:  # noqa: ANN401
        assert await receive() == {
            "type": "http.request",
            "body": b"",
            "more_body": False,
        }
        await send(
            {
                "type": "http.response.start",
                "status": HTTP_200_OK,
                "headers": [(b"content-length", b"5")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"one", "more_body": True}
        )
        await send({"type": "http.response.body", "body": b"two"})

    status, headers, body = await _call_app(app, {"type": "http"})

    assert status == HTTP_200_OK
    assert headers == [(b"content-length", b"5")]
    assert body == b"onetwo"


async def test_two_servers_run_on_two_ports(health: HealthChecks) -> None:
    """A second server under its own name listens beside the first."""
    first, second = free_port(), free_port()
    micro = Grelmicro(
        uses=[
            health,
            OpsServer(host="127.0.0.1", port=first),
            OpsServer(name="admin", host="127.0.0.1", port=second),
        ]
    )
    async with micro, httpx.AsyncClient() as client:
        for port in (first, second):
            response = await client.get(f"http://127.0.0.1:{port}/livez")
            assert response.status_code == HTTP_200_OK


@pytest.mark.usefixtures("serving")
async def test_two_lengths_that_disagree_are_refused(port: int) -> None:
    """A pair of `Content-Length` headers is how a request is smuggled."""
    answer = await raw(
        port,
        b"GET /livez HTTP/1.1\r\ncontent-length: 0\r\ncontent-length: 5\r\n\r\n",
    )

    assert status_of(answer) == HTTP_BAD_REQUEST


@pytest.mark.usefixtures("serving")
async def test_the_same_length_twice_is_read_once(port: int) -> None:
    """Repeated and agreeing is not malformed, so the request answers."""
    answer = await raw(
        port,
        b"GET /livez HTTP/1.1\r\ncontent-length: 2\r\ncontent-length: 2\r\n\r\nhi",
    )

    assert status_of(answer) == HTTP_200_OK


# --- While the app is still starting -------------------------------------


class _SlowToOpen:
    """A component that takes its time, the way a broker connection does."""

    kind = "slowdep"
    name = "default"

    def __init__(self, *, ready: asyncio.Event, release: asyncio.Event) -> None:
        self._ready = ready
        self._release = release

    async def __aenter__(self) -> Self:
        self._ready.set()
        await self._release.wait()
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


async def test_it_is_alive_but_not_ready_while_the_app_opens(
    port: int,
) -> None:
    """A pod is not Ready while the component after this one is connecting.

    `OpsServer` is registered first, so it binds its port while the rest of
    the app is still opening, and a `HealthChecks` after it has not
    registered its checks yet. Readiness must not answer for a check table
    that is still being built.
    """
    ready, release, opened, done = (asyncio.Event() for _ in range(4))
    micro = Grelmicro(
        uses=[
            OpsServer(host="127.0.0.1", port=port),
            _SlowToOpen(ready=ready, release=release),
            HealthChecks(),
        ]
    )

    async def run() -> None:
        async with micro:
            opened.set()
            await done.wait()

    running = asyncio.create_task(run())
    try:
        await ready.wait()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            assert (await client.get("/livez")).status_code == HTTP_200_OK
            assert (
                await client.get("/readyz")
            ).status_code == HTTP_503_SERVICE_UNAVAILABLE
            assert (
                await client.get("/healthz")
            ).status_code == HTTP_503_SERVICE_UNAVAILABLE

            release.set()
            await opened.wait()

            assert (await client.get("/readyz")).status_code == HTTP_200_OK
            assert (await client.get("/healthz")).status_code == HTTP_200_OK
    finally:
        release.set()
        done.set()
        await running


async def test_while_starting_it_answers_the_way_it_will_when_open(
    port: int,
) -> None:
    """A wrong method or an unknown path is refused during startup too.

    A probe pointed at the wrong verb must not look healthy for the first
    second and broken after it.
    """
    ready, release, opened, done = (asyncio.Event() for _ in range(4))
    micro = Grelmicro(
        uses=[
            OpsServer(host="127.0.0.1", port=port),
            _SlowToOpen(ready=ready, release=release),
            HealthChecks(),
        ]
    )

    async def run() -> None:
        async with micro:
            opened.set()
            await done.wait()

    running = asyncio.create_task(run())
    try:
        await ready.wait()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            starting = await client.post("/livez")
            unknown = await client.get("/nope")
        release.set()
        await opened.wait()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            assert (
                await client.post("/livez")
            ).status_code == starting.status_code
            assert (
                await client.get("/nope")
            ).status_code == unknown.status_code
    finally:
        release.set()
        done.set()
        await running

    assert starting.status_code == HTTP_METHOD_NOT_ALLOWED
    assert unknown.status_code == HTTP_NOT_FOUND


# --- Answering exactly once ----------------------------------------------


async def test_nothing_is_written_over_a_response_already_sent() -> None:
    """A deadline that lands mid-write closes rather than appending.

    Two status lines on one connection is worse than a truncated body: the
    client reads the second one as part of the first response.
    """
    server = OpsServer()
    writer = AsyncMock()
    answer = _Answer(writer, started=True, status=HTTP_REQUEST_TIMEOUT)

    await server._close(AsyncMock(), writer, answer)

    assert writer.write.call_args_list == []
    writer.close.assert_called_once()


# --- Refusals reach the caller -------------------------------------------


@pytest.mark.usefixtures("serving")
async def test_a_refused_body_still_reads_its_answer(port: int) -> None:
    """A caller mid-body gets the 413, not a reset connection.

    The refusal is written on a socket that still holds the body it
    refused, so the bytes are read and dropped before the close.
    """
    answer = await raw(
        port,
        b"GET /livez HTTP/1.1\r\ncontent-length: 99999\r\n\r\n" + b"x" * 9000,
        eof=False,
    )

    assert status_of(answer) == HTTP_CONTENT_TOO_LARGE


@pytest.mark.usefixtures("serving")
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        pytest.param(
            b"content-length: 0\r\ncontent-length: 00\r\n",
            HTTP_200_OK,
            id="same-length-written-twice",
        ),
        pytest.param(
            b"content-length: 1_0\r\n", HTTP_BAD_REQUEST, id="underscore"
        ),
        pytest.param(b"content-length: +2\r\n", HTTP_BAD_REQUEST, id="signed"),
        pytest.param(
            b"content-length: " + b"9" * 5000 + b"\r\n",
            HTTP_CONTENT_TOO_LARGE,
            id="more-digits-than-an-int-reads",
        ),
        pytest.param(
            b"content-length: " + b"0" * 5000 + b"\r\n",
            HTTP_200_OK,
            id="zero-written-with-many-digits",
        ),
        pytest.param(
            b"content-length: 0\r\ncontent-length: " + b"9" * 5000 + b"\r\n",
            HTTP_BAD_REQUEST,
            id="huge-length-disagreeing",
        ),
    ],
)
async def test_content_length_is_read_as_a_number(
    port: int, headers: bytes, expected: int
) -> None:
    """Only digits are a length, and repeated ones have to agree."""
    answer = await raw(port, b"GET /livez HTTP/1.1\r\n" + headers + b"\r\n")

    assert status_of(answer) == expected


class _StalledWriter:
    """A writer whose close never completes.

    What a caller that stops reading leaves behind: the response sits in
    the socket buffers, and `close()` waits for a flush that never comes.
    """

    def __init__(self) -> None:
        self.transport = Mock()
        self.written: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        await asyncio.Event().wait()

    def get_extra_info(self, _name: str) -> tuple[str, int]:
        return ("127.0.0.1", 9999)


class _ClosedReader:
    """A reader at end of stream, so the request reads as no request."""

    async def readuntil(self, _separator: bytes) -> bytes:
        empty = b""
        raise asyncio.IncompleteReadError(empty, None)

    async def read(self, _count: int) -> bytes:
        return b""


class _IdleReader:
    """A reader whose caller connected and never sent a byte."""

    async def readuntil(self, _separator: bytes) -> bytes:
        await asyncio.Event().wait()
        return b""

    async def read(self, _count: int) -> bytes:
        return b""


async def test_a_connection_starting_after_shutdown_began_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler that starts once the drain is done waits no longer than it."""
    monkeypatch.setattr(server_module, "_CLOSE_SECONDS", 0.05)
    server = OpsServer(shutdown_timeout=0.1, request_timeout=10)
    await server.__aexit__(None, None, None)

    handling = asyncio.create_task(
        server._handle(
            cast("asyncio.StreamReader", _IdleReader()),
            cast("asyncio.StreamWriter", _StalledWriter()),
        )
    )

    await asyncio.wait_for(handling, timeout=2)


async def test_a_close_that_cannot_flush_is_aborted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller that stops reading gets its connection dropped, not waited on."""
    monkeypatch.setattr(server_module, "_CLOSE_SECONDS", 0.05)
    server = OpsServer()
    writer = _StalledWriter()

    reader = cast("asyncio.StreamReader", _ClosedReader())
    stalled = cast("asyncio.StreamWriter", writer)

    await asyncio.wait_for(
        server._close(reader, stalled, _Answer(stalled, started=True)),
        timeout=2,
    )

    assert writer.closed
    writer.transport.abort.assert_called_once()


async def test_shutdown_cancels_a_connection_still_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler parked in its close is one shutdown can still cancel.

    Dropped from the set before the close, it would be invisible to the
    drain, and `wait_closed()` on the listener waits for every handler, so
    the app would stay open for as long as the caller felt like.
    """
    monkeypatch.setattr(server_module, "_CLOSE_SECONDS", 30)
    server = OpsServer(shutdown_timeout=0)
    writer = _StalledWriter()
    handling = asyncio.create_task(
        server._handle(
            cast("asyncio.StreamReader", _ClosedReader()),
            cast("asyncio.StreamWriter", writer),
        )
    )
    await asyncio.sleep(0.05)

    assert handling in server._connections

    await server._drain()

    assert handling.cancelled() or handling.done()
    assert not server._connections


async def test_only_a_refusal_with_a_body_left_lingers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lingering read is for framing that was never finished.

    An answer decided after the request was read has nothing left to
    drain, and half a second of dead time on every refused caller is
    exactly what the connection cap exists to avoid.
    """
    lingered = AsyncMock()
    monkeypatch.setattr(server_module, "_drain_quietly", lingered)
    server = OpsServer()
    writer = AsyncMock()

    await server._close(
        AsyncMock(),
        writer,
        _Answer(writer, status=HTTP_503_SERVICE_UNAVAILABLE, unread=False),
    )

    lingered.assert_not_called()

    await server._close(
        AsyncMock(),
        writer,
        _Answer(writer, status=HTTP_CONTENT_TOO_LARGE, unread=True),
    )

    lingered.assert_awaited_once()


async def test_a_caller_that_hangs_up_is_not_an_error(
    port: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A probe that gave up is routine, not something to page on.

    A kubelet whose `timeoutSeconds` expired, an aborted `curl`, a port
    scanner: on an ops port these arrive all day, and a traceback at ERROR
    for each one buries the failures that matter.
    """
    health = HealthChecks(cache_ttl=0)
    health.add("slow", slow(0.3))
    micro = Grelmicro(uses=[health, OpsServer(host="127.0.0.1", port=port)])
    with caplog.at_level(logging.DEBUG, logger="grelmicro.http"):
        async with micro:
            sock = socket.socket()
            sock.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_LINGER,
                struct.pack("ii", 1, 0),
            )
            sock.connect(("127.0.0.1", port))
            sock.sendall(b"GET /readyz HTTP/1.1\r\nhost: probe\r\n\r\n")
            await asyncio.sleep(0.05)
            sock.close()
            await asyncio.sleep(0.5)

    assert not [
        record
        for record in records_of(caplog, "grelmicro.http")
        if record.levelno >= logging.ERROR
    ]
    assert "lost a connection before answering" in caplog.text


async def test_only_what_the_app_will_serve_answers_503_while_starting(
    port: int,
) -> None:
    """A scrape of a path this app never serves reads `404`, not `503`.

    `503` says come back, and a Prometheus scrape that starts during a
    rollout would keep coming back to an endpoint that will never exist.
    """
    ready, release, opened, done = (asyncio.Event() for _ in range(4))
    micro = Grelmicro(
        uses=[
            OpsServer(host="127.0.0.1", port=port),
            _SlowToOpen(ready=ready, release=release),
            HealthChecks(),
        ]
    )

    async def run() -> None:
        async with micro:
            opened.set()
            await done.wait()

    running = asyncio.create_task(run())
    try:
        await ready.wait()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            assert (
                await client.get("/readyz")
            ).status_code == HTTP_503_SERVICE_UNAVAILABLE
            # No Metrics registered, so /metrics is a 404 in both windows.
            starting = await client.get("/metrics")
        release.set()
        await opened.wait()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}"
        ) as client:
            opened_status = (await client.get("/metrics")).status_code
    finally:
        release.set()
        done.set()
        await running

    assert starting.status_code == HTTP_NOT_FOUND
    assert opened_status == HTTP_NOT_FOUND
