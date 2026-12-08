"""Instruments a library created before `Metrics` started record inside it."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Any

import opentelemetry.metrics._internal as otel_internal
import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider

from grelmicro import Grelmicro
from grelmicro.metrics import Metrics
from grelmicro.metrics.errors import MetricsError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from opentelemetry.metrics import CallbackOptions


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """Give the test a fresh OpenTelemetry proxy and no global provider."""
    fresh = otel_internal._ProxyMeterProvider()
    monkeypatch.setattr(otel_internal, "_PROXY_METER_PROVIDER", fresh)
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)
    return fresh


def _sample(micro: Grelmicro, name: str) -> float | None:
    """Return the first Prometheus sample named `name`, whatever its labels."""
    registry = micro.metrics.prometheus_registry
    assert registry is not None
    for family in registry.collect():
        for sample in family.samples:
            if sample.name == name:
                return sample.value
    return None


def _one(_options: CallbackOptions) -> Iterable[Observation]:
    """Report a level of 1."""
    return [Observation(1)]


async def _eventually(micro: Grelmicro, name: str) -> float | None:
    """Return the sample named `name` once it shows, or `None` after 5s."""
    for _ in range(500):
        value = _sample(micro, name)
        if value is not None:
            return value
        await asyncio.sleep(0.01)
    return None  # pragma: no cover


def _app() -> Grelmicro:
    """Return an app whose metrics read back through Prometheus."""
    return Grelmicro(uses=[Metrics(exporter="prometheus")])


@pytest.mark.usefixtures("proxy")
async def test_instruments_created_before_start_record() -> None:
    """Each kind of instrument a library created early records inside."""
    meter = otel_metrics.get_meter("early.lib")
    counter = meter.create_counter("early.calls")
    histogram = meter.create_histogram("early.seconds")
    meter.create_observable_gauge("early.level", callbacks=[_one])
    up_down = meter.create_up_down_counter("early.open")
    gauge = meter.create_gauge("early.size")
    meter.create_observable_counter("early.ticks", callbacks=[_one])
    meter.create_observable_up_down_counter("early.queue", callbacks=[_one])

    async with _app() as micro:
        counter.add(2)
        histogram.record(0.5)
        up_down.add(-1)
        gauge.set(3)

        assert _sample(micro, "early_calls_total") == 2.0  # noqa: PLR2004
        assert _sample(micro, "early_seconds_sum") == 0.5  # noqa: PLR2004
        assert _sample(micro, "early_level") == 1
        assert _sample(micro, "early_open") == -1
        assert _sample(micro, "early_size") == 3  # noqa: PLR2004
        assert _sample(micro, "early_ticks_total") == 1
        assert _sample(micro, "early_queue") == 1


@pytest.mark.usefixtures("proxy")
async def test_an_early_instrument_the_sdk_refuses_stays_silent() -> None:
    """An early instrument the SDK refuses neither fails start nor the rest."""
    meter = otel_metrics.get_meter("early.lib")
    refused = meter.create_counter("not a valid name!")
    counter = meter.create_counter("early.calls")

    async with _app() as micro:
        refused.add(1)
        counter.add(1)
        late = meter.create_counter("also not valid!")
        late.add(1)

        assert _sample(micro, "early_calls_total") == 1


@pytest.mark.usefixtures("proxy")
async def test_early_instruments_record_in_each_run() -> None:
    """Each start binds the early instruments to its own provider."""
    counter = otel_metrics.get_meter("early.lib").create_counter("early.calls")

    async with _app() as micro:
        counter.add(1)
        assert _sample(micro, "early_calls_total") == 1
    counter.add(5)
    async with _app() as micro:
        counter.add(1)
        assert _sample(micro, "early_calls_total") == 1


@pytest.mark.usefixtures("proxy")
async def test_meters_and_instruments_taken_between_runs_record() -> None:
    """A meter or instrument taken after a stop records in the next run."""
    early = otel_metrics.get_meter("early.lib")
    async with _app():
        pass
    late_meter = otel_metrics.get_meter("late.lib")
    late = late_meter.create_counter("late.calls")
    again = early.create_counter("again.calls")

    async with _app() as micro:
        late.add(1)
        again.add(1)

        assert _sample(micro, "late_calls_total") == 1
        assert _sample(micro, "again_calls_total") == 1


@pytest.mark.usefixtures("proxy")
async def test_meters_taken_in_a_run_stay_quiet_after_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Meters taken during a run neither log nor block after it stops.

    A meter taken through the proxy before the run hands out instruments
    that record in the next run. One taken during the run belongs to that
    run's provider, as in OpenTelemetry.
    """
    early = otel_metrics.get_meter("early.lib")
    async with _app():
        inside = otel_metrics.get_meter("inside.lib")
        kept = early.create_counter("kept.calls")

    with caplog.at_level(logging.DEBUG, logger="opentelemetry"):
        inside.create_counter("inside.calls").add(1)
        kept.add(1)
        after = early.create_counter("after.calls")

    async with _app() as micro:
        after.add(1)
        assert _sample(micro, "after_calls_total") == 1
        assert _sample(micro, "inside_calls_total") is None
    assert caplog.records == []


async def test_stop_releases_the_proxy(proxy: Any) -> None:  # noqa: ANN401
    """After stop, no early meter or instrument points at the SDK."""
    meter: Any = otel_metrics.get_meter("early.lib")
    counter: Any = meter.create_counter("early.calls")

    async with _app():
        assert type(counter._real_instrument).__module__.startswith(
            "opentelemetry.sdk"
        )

    assert proxy._real_meter_provider is None
    assert not type(meter._real_meter).__module__.startswith(
        "opentelemetry.sdk"
    )
    assert not type(counter._real_instrument).__module__.startswith(
        "opentelemetry.sdk"
    )


@pytest.mark.usefixtures("proxy")
async def test_meter_taken_after_stop_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A `get_meter()` after stop does not reach the shut-down provider."""
    otel_metrics.get_meter("early.lib")
    async with _app():
        pass

    with caplog.at_level(logging.WARNING):
        otel_metrics.get_meter("late.lib").create_counter("late.calls").add(1)

    assert caplog.records == []


async def test_installed_provider_keeps_the_proxy(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a provider already installed, `Metrics` leaves the proxy alone."""
    installed = MeterProvider()
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", installed)
    proxy.on_set_meter_provider(installed)

    async with _app():
        assert proxy._real_meter_provider is installed
    assert proxy._real_meter_provider is installed
    installed.shutdown()


async def test_stop_keeps_a_provider_set_while_running(
    proxy: Any,  # noqa: ANN401
) -> None:
    """A provider bound to the proxy during the run is not released on stop."""
    other = MeterProvider()

    async with _app():
        proxy.on_set_meter_provider(other)

    assert proxy._real_meter_provider is other
    other.shutdown()


@pytest.mark.usefixtures("proxy")
async def test_recording_threads_survive_repeated_runs() -> None:
    """Threads recording on early instruments never hang across restarts."""
    meter = otel_metrics.get_meter("early.lib")
    counter = meter.create_counter("early.calls")
    histogram = meter.create_histogram("early.seconds")
    stop = threading.Event()

    def _record() -> None:
        while not stop.is_set():
            counter.add(1)
            histogram.record(0.1)
            meter.create_counter("early.made").add(1)
            time.sleep(0.001)

    workers = [threading.Thread(target=_record, daemon=True) for _ in range(4)]
    for worker in workers:
        worker.start()
    try:
        for _ in range(10):
            async with _app() as micro:
                assert await _eventually(micro, "early_calls_total")
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=5)

    assert not any(worker.is_alive() for worker in workers)


async def test_metrics_raises_when_the_proxy_global_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A future OTel that renames the proxy global surfaces a clear error."""
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)
    monkeypatch.delattr(otel_internal, "_PROXY_METER_PROVIDER")

    with pytest.raises(MetricsError, match="_PROXY_METER_PROVIDER"):
        async with Grelmicro(uses=[Metrics(exporter="none")]):
            pass  # pragma: no cover


async def test_metrics_raises_when_the_proxy_binding_is_missing(
    proxy: Any,  # noqa: ANN401
) -> None:
    """A future OTel that renames the proxy binding surfaces a clear error."""
    del proxy._real_meter_provider

    with pytest.raises(MetricsError, match="_real_meter_provider"):
        async with Grelmicro(uses=[Metrics(exporter="none")]):
            pass  # pragma: no cover
