"""`exporter="auto"` beside an OTLP protocol of `grpc`, and the 0.47.0 switch.

`auto` exports over HTTP when an endpoint is set, even when
`OTEL_EXPORTER_OTLP_PROTOCOL` says the collector speaks gRPC, so nothing
arrives. From 0.47.0 `auto` follows the protocol variable. Until then `Trace`
and `Metrics` warn once, when they start, at the line that built them. An explicit exporter
is not affected.
"""

import warnings
from typing import Any

import pytest

from grelmicro import Grelmicro
from grelmicro.errors import Grelmicro047Warning
from grelmicro.metrics import Metrics
from grelmicro.metrics import _component as metrics_component
from grelmicro.trace import Trace

pytestmark = [pytest.mark.timeout(10)]

ENDPOINT = "http://127.0.0.1:9"
"""A local endpoint nothing listens on, so a final export fails at once."""

VARIABLES = [
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
]


@pytest.fixture(autouse=True)
def _clean_otlp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test without an OTLP variable or a metrics warning given."""
    for variable in VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(
        metrics_component, "_process", metrics_component._Process()
    )


async def _trace(**fields: Any) -> None:  # noqa: ANN401
    """Start and stop an app that uses a `Trace` built from `fields`."""
    trace = Trace(endpoint=ENDPOINT, processor="simple", **fields)
    async with Grelmicro(uses=[trace]):
        pass


async def _metrics(**fields: Any) -> None:  # noqa: ANN401
    """Start and stop an app that uses a `Metrics` built from `fields`."""
    metrics = Metrics(endpoint=ENDPOINT, export_timeout=1, **fields)
    async with Grelmicro(uses=[metrics]):
        pass


@pytest.mark.parametrize(
    ("build", "component", "variable"),
    [
        pytest.param(
            _trace, "Trace", "OTEL_EXPORTER_OTLP_PROTOCOL", id="trace"
        ),
        pytest.param(
            _trace,
            "Trace",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
            id="trace-signal",
        ),
        pytest.param(
            _metrics, "Metrics", "OTEL_EXPORTER_OTLP_PROTOCOL", id="metrics"
        ),
        pytest.param(
            _metrics,
            "Metrics",
            "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
            id="metrics-signal",
        ),
    ],
)
async def test_auto_with_a_grpc_protocol_warns_at_the_build_line(
    build: Any,  # noqa: ANN401
    component: str,
    variable: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`auto` warns once when the protocol variable of its signal says `grpc`."""
    monkeypatch.setenv(variable, "grpc")

    with pytest.warns(Grelmicro047Warning) as caught:
        await build()

    assert len(caught) == 1
    assert caught[0].filename == __file__
    message = str(caught[0].message)
    assert f'`{component}` with `exporter="auto"` exports over gRPC' in message
    assert f"`{variable}` is `grpc`" in message
    assert "from 0.47.0" in message
    assert '`exporter="otlp-http"`' in message
    assert '`exporter="otlp-grpc"`' in message


async def test_the_variable_of_the_signal_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal variable of `http/protobuf` overrides a general `grpc`."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "http/protobuf")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        await _trace()


@pytest.mark.parametrize("exporter", ["otlp-http", "otlp-grpc", "console"])
async def test_an_explicit_exporter_is_silent(
    exporter: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Naming the exporter silences the warning, for both components."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        await _trace(exporter=exporter)
        await _metrics(exporter=exporter)


async def test_auto_with_an_http_protocol_or_none_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`http/protobuf`, or no protocol variable, warns nothing."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        await _trace()
        await _metrics()
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
        await _trace()
        await _metrics()


async def test_a_restarted_app_warns_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `Trace` started twice warns at its first start only."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", ENDPOINT)
    micro = Grelmicro(uses=[Trace(processor="simple")])

    with pytest.warns(Grelmicro047Warning) as caught:
        async with micro:
            pass
    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with micro:
            pass

    assert len(caught) == 1


async def test_auto_without_an_endpoint_is_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`auto` that exports nothing is not affected by the protocol."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with Grelmicro(uses=[Trace(), Metrics()]):
            pass
