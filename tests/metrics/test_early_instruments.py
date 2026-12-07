"""Instruments a library created before `Metrics` started record inside it."""

from __future__ import annotations

import sys
import threading
import time
from typing import TYPE_CHECKING, Any

import opentelemetry.metrics._internal as otel_internal
import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from grelmicro import Grelmicro
from grelmicro.metrics import Metrics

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


async def test_an_instrument_created_before_start_records(proxy: Any) -> None:  # noqa: ANN401
    """A library counter and gauge created before start record inside it."""
    meter = otel_metrics.get_meter("early.lib")
    counter = meter.create_counter("early.calls")
    meter.create_observable_gauge("early.level", callbacks=[_one])

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter.add(1)
        assert _sample(micro, "early_calls_total") == 1
        assert _sample(micro, "early_level") == 1

    assert proxy._real_meter_provider is None


@pytest.mark.usefixtures("proxy")
async def test_an_early_instrument_records_again_after_a_restart() -> None:
    """Each start binds the early instruments to its own provider."""
    meter = otel_metrics.get_meter("early.lib")
    counter = meter.create_counter("early.calls")

    for _ in range(2):
        async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
            counter.add(1)
            assert _sample(micro, "early_calls_total") == 1


@pytest.mark.usefixtures("proxy")
async def test_an_instrument_created_between_two_starts_records() -> None:
    """An early meter hands out instruments that bind at the next start."""
    meter = otel_metrics.get_meter("early.lib")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        meter.create_counter("early.during").add(1)
        assert _sample(micro, "early_during_total") == 1

    between = meter.create_counter("early.between")
    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        between.add(1)
        assert _sample(micro, "early_between_total") == 1


async def test_an_early_instrument_records_nothing_after_stop(
    proxy: Any,  # noqa: ANN401
) -> None:
    """After stop, an early instrument drops what it records, as before start."""
    counter = otel_metrics.get_meter("early.lib").create_counter("early.calls")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter.add(1)
        registry = micro.metrics.prometheus_registry
        assert registry is not None

    counter.add(5)
    histogram = otel_metrics.get_meter("early.lib").create_histogram("h")
    histogram.record(1.0)
    assert proxy._real_meter_provider is None


async def test_metrics_leaves_a_proxy_bound_elsewhere_alone(
    proxy: Any,  # noqa: ANN401
) -> None:
    """Early instruments that already record somewhere keep recording there."""
    counter = proxy.get_meter("early.lib").create_counter("early.calls")
    reader = InMemoryMetricReader()
    earlier = MeterProvider(metric_readers=[reader])
    proxy.on_set_meter_provider(earlier)

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter.add(1)
        assert _sample(micro, "early_calls_total") is None

    assert proxy._real_meter_provider is earlier
    data = reader.get_metrics_data()
    assert data is not None
    names = [
        metric.name
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    ]
    assert "early.calls" in names
    earlier.shutdown()


async def test_metrics_keeps_a_proxy_rebound_while_it_ran(
    proxy: Any,  # noqa: ANN401
) -> None:
    """A provider set while `Metrics` ran keeps the early instruments on stop."""
    proxy.get_meter("early.lib").create_counter("early.calls")
    later = MeterProvider()

    async with Grelmicro(uses=[Metrics(exporter="none")]):
        proxy.on_set_meter_provider(later)

    assert proxy._real_meter_provider is later
    later.shutdown()


async def test_metrics_starts_without_the_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OpenTelemetry release without the proxy still starts and stops."""
    monkeypatch.delattr(otel_internal, "_PROXY_METER_PROVIDER")
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)

    async with Grelmicro(uses=[Metrics(exporter="none")]) as micro:
        assert micro.metrics.provider is otel_metrics.get_meter_provider()


THREADS = 4
GAUGES = 32
CYCLES = 10


class _Churn:
    """Threads that record, create instruments and collect metrics."""

    def __init__(self, meters: list[Any], component: Metrics) -> None:
        """Start one thread per hammered meter and one collector."""
        self.meters = meters
        self.component = component
        self.stop = threading.Event()
        self.errors: list[BaseException] = []
        self.threads = [
            threading.Thread(target=self._hammer, args=(i,), daemon=True)
            for i in range(THREADS)
        ]
        self.threads.append(threading.Thread(target=self._collect, daemon=True))
        for thread in self.threads:
            thread.start()

    def _hammer(self, index: int) -> None:
        meter = self.meters[index]
        shared = meter.create_counter(f"early.shared.{index}")
        made = 0
        try:
            while not self.stop.is_set():
                shared.add(1)
                meter.create_histogram(f"early.made.{index}.{made % 4}").record(
                    1.0
                )
                otel_metrics.get_meter(f"late.lib.{index}").create_counter(
                    f"late.{index}"
                ).add(1)
                made += 1
                time.sleep(0.0005)
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover
            self.errors.append(exc)

    def _collect(self) -> None:
        try:
            while not self.stop.is_set():
                registry = self.component._prometheus_registry
                if registry is not None:
                    list(registry.collect())
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover
            self.errors.append(exc)

    def finish(self) -> list[threading.Thread]:
        """Stop the threads and return the ones still running."""
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=10)
        return [thread for thread in self.threads if thread.is_alive()]


@pytest.mark.timeout(20)
async def test_threads_record_while_metrics_starts_and_stops(
    proxy: Any,  # noqa: ANN401
) -> None:
    """Threads create, record and collect while `Metrics` starts and stops.

    A gauge callback reaches the proxies while a collector thread reads the
    provider being started, the pattern that deadlocks a binding that holds
    the proxy locks. No thread hangs or raises, and every early instrument
    records after each start.
    """
    early_provider = otel_metrics.get_meter_provider()
    meters = [early_provider.get_meter(f"early.lib.{i}") for i in range(GAUGES)]
    probe = meters[0].create_counter("early.probe")

    def touch_the_proxies(_options: CallbackOptions) -> Iterable[Observation]:
        time.sleep(0)
        early_provider.get_meter("early.from.callback")
        meters[-1].create_counter("early.from.callback").add(1)
        return [Observation(1)]

    for meter in meters:
        meter.create_observable_gauge(
            f"{meter.name}.level", callbacks=[touch_the_proxies]
        )
    component = Metrics(exporter="prometheus")
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    churn = _Churn(meters, component)
    try:
        for cycle in range(CYCLES):
            between = meters[2].create_counter(f"early.between.{cycle}")
            async with Grelmicro(uses=[component]) as micro:
                probe.add(1)
                between.add(1)
                assert _sample(micro, "early_probe_total") == 1
                assert _sample(micro, f"early_between_{cycle}_total") == 1
                assert _sample(micro, "early_lib_1_level") == 1
    finally:
        running = churn.finish()
        sys.setswitchinterval(interval)

    assert running == []
    assert churn.errors == []
    assert proxy._real_meter_provider is None
