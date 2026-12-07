"""Instruments a library created before `Metrics` started record inside it."""

from __future__ import annotations

import asyncio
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
from grelmicro.metrics._component import (
    _bind_early_instruments,
    _bind_later,
    _unbind_early_instruments,
)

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


def _names(reader: InMemoryMetricReader) -> list[str]:
    """Return the metric names `reader` collects."""
    data = reader.get_metrics_data()
    assert data is not None
    return [
        metric.name
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    ]


async def _eventually(micro: Grelmicro, name: str) -> float | None:
    """Return the sample named `name` once it shows, or `None` after 5s."""
    for _ in range(500):
        value = _sample(micro, name)
        if value is not None:
            return value
        await asyncio.sleep(0.01)
    return None  # pragma: no cover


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
    counter = proxy.get_meter("early.lib").create_counter("early.calls")
    reader = InMemoryMetricReader()
    later = MeterProvider(metric_readers=[reader])

    async with Grelmicro(uses=[Metrics(exporter="none")]):
        proxy.on_set_meter_provider(later)

    assert proxy._real_meter_provider is later
    counter.add(1)
    assert "early.calls" in _names(reader)
    later.shutdown()


async def test_a_provider_set_during_the_binding_keeps_the_instruments(
    proxy: Any,  # noqa: ANN401
) -> None:
    """A provider set while the binding runs keeps every early instrument."""
    counter = proxy.get_meter("early.lib").create_counter("early.calls")
    reader = InMemoryMetricReader()
    other = MeterProvider(metric_readers=[reader])
    ours = MeterProvider()

    class _Racing:
        """A provider whose meter lookup lets another provider take over."""

        def get_meter(self, *args: Any) -> Any:  # noqa: ANN401
            proxy.on_set_meter_provider(other)
            return ours.get_meter(*args)

    racing = _Racing()
    _bind_early_instruments(otel_internal, racing)
    _unbind_early_instruments(otel_internal, racing)

    assert proxy._real_meter_provider is other
    counter.add(1)
    assert "early.calls" in _names(reader)
    other.shutdown()
    ours.shutdown()


class _TakeoverLock:
    """A proxy meter lock that lets a provider take over when it can.

    On its first use while the proxy lock is free, it installs `other`, as
    another thread would.
    """

    def __init__(self, proxy: Any, lock: Any, other: Any) -> None:  # noqa: ANN401
        """Wrap `lock` of a meter under `proxy`."""
        self.proxy = proxy
        self.lock = lock
        self.other = other

    def __enter__(self) -> Any:  # noqa: ANN401
        """Let `other` take over if the proxy lock is free, then lock."""
        other, self.other = self.other, None
        if other is not None and self.proxy._lock.acquire(blocking=False):
            self.proxy._lock.release()
            self.proxy.on_set_meter_provider(other)
        return self.lock.__enter__()

    def __exit__(self, *exc: object) -> None:
        """Unlock."""
        self.lock.__exit__(*exc)


async def test_a_provider_set_during_the_stop_keeps_the_instruments(
    proxy: Any,  # noqa: ANN401
) -> None:
    """A provider set while `Metrics` stops is never left with silent proxies."""
    meter = proxy.get_meter("early.lib")
    counter = meter.create_counter("early.calls")
    reader = InMemoryMetricReader()
    other = MeterProvider(metric_readers=[reader])

    async with Grelmicro(uses=[Metrics(exporter="none")]):
        meter._lock = _TakeoverLock(proxy, meter._lock, other)

    counter.add(1)
    if proxy._real_meter_provider is other:  # pragma: no cover
        assert "early.calls" in _names(reader)
    else:
        assert proxy._real_meter_provider is None
        assert counter._real_instrument is not None
    other.shutdown()


async def test_an_invalid_early_instrument_does_not_stop_metrics(
    proxy: Any,  # noqa: ANN401
) -> None:
    """An early instrument OpenTelemetry refuses stays silent, start goes on."""
    meter = otel_metrics.get_meter("early.lib")
    refused = meter.create_counter("1 refused")
    counter = meter.create_counter("early.calls")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        refused.add(1)
        counter.add(1)
        assert _sample(micro, "early_calls_total") == 1

    assert proxy._real_meter_provider is None


@pytest.mark.usefixtures("proxy")
async def test_an_invalid_instrument_made_while_running_does_not_raise() -> (
    None
):
    """An early meter keeps handing out silent instruments for refused names."""
    meter = otel_metrics.get_meter("early.lib")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        meter.create_counter("1 refused").add(1)
        meter.create_observable_gauge("2 refused", callbacks=[_one])
        meter.create_counter("early.calls").add(1)
        assert _sample(micro, "early_calls_total") == 1


@pytest.mark.usefixtures("proxy")
async def test_an_early_meter_without_a_name_stays_silent() -> None:
    """A nameless early meter is not bound, as OpenTelemetry refuses it."""
    counter = otel_metrics.get_meter("").create_counter("early.calls")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter.add(1)
        assert _sample(micro, "early_calls_total") is None


@pytest.mark.usefixtures("proxy")
async def test_an_observable_made_while_running_records() -> None:
    """An observable gauge made on an early meter while running records."""
    meter = otel_metrics.get_meter("early.lib")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        meter.create_observable_gauge("early.level", callbacks=[_one])
        assert await _eventually(micro, "early_level") == 1


@pytest.mark.usefixtures("proxy")
async def test_an_instrument_made_while_running_records_after_a_restart() -> (
    None
):
    """An instrument made on an early meter while running records again later."""
    meter = otel_metrics.get_meter("early.lib")

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter = meter.create_counter("early.calls")
        histogram = meter.create_histogram("early.size")
        gauge = meter.create_gauge("early.depth")
        updown = meter.create_up_down_counter("early.open")
        meter.create_observable_counter("early.seen", callbacks=[_one])
        meter.create_observable_up_down_counter("early.held", callbacks=[_one])

    async with Grelmicro(uses=[Metrics(exporter="prometheus")]) as micro:
        counter.add(1)
        histogram.record(1.0)
        gauge.set(1)
        updown.add(1)
        assert _sample(micro, "early_calls_total") == 1
        assert _sample(micro, "early_size_sum") == 1
        assert _sample(micro, "early_depth") == 1
        assert _sample(micro, "early_open") == 1
        assert _sample(micro, "early_seen_total") == 1
        assert _sample(micro, "early_held") == 1


def test_a_late_binding_skips_an_instrument_no_longer_ours(
    proxy: Any,  # noqa: ANN401
) -> None:
    """An observable bound after its meter changed hands is left alone."""
    meter = proxy.get_meter("early.lib")
    gauge = meter.create_observable_gauge("early.level", callbacks=[_one])
    provider = MeterProvider()

    _bind_later(meter, object(), gauge, provider.get_meter("early.lib"))

    assert gauge._real_instrument is None
    provider.shutdown()


@pytest.mark.timeout(20)
@pytest.mark.usefixtures("proxy")
async def test_observables_made_during_a_collection_do_not_deadlock() -> None:
    """Making observables on an early meter while it is collected never hangs.

    The gauge callback makes an instrument on that same early meter.
    """
    meter = otel_metrics.get_meter("early.lib")

    def touch(_options: CallbackOptions) -> Iterable[Observation]:
        meter.create_counter("early.from.callback")
        return [Observation(1)]

    meter.create_observable_gauge("early.level", callbacks=[touch])
    component = Metrics(exporter="prometheus")
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        async with Grelmicro(uses=[component]):
            registry = component.prometheus_registry
            assert registry is not None
            done = threading.Event()

            def make() -> None:
                for n in range(300):
                    meter.create_observable_gauge(
                        f"early.level.{n}", callbacks=[touch]
                    )
                done.set()

            maker = threading.Thread(target=make, daemon=True)
            maker.start()
            while not done.is_set():
                list(registry.collect())
                await asyncio.sleep(0)
            maker.join(timeout=10)
    finally:
        sys.setswitchinterval(interval)
    assert done.is_set()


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

    def __init__(
        self,
        meters: list[Any],
        component: Metrics,
        callback: Any,  # noqa: ANN401
    ) -> None:
        """Start one thread per hammered meter and one collector."""
        self.meters = meters
        self.component = component
        self.callback = callback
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
                if made % 8 == 0:
                    self.meters[-1].create_observable_gauge(
                        f"early.made.level.{index}", callbacks=[self.callback]
                    )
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
    churn = _Churn(meters, component, touch_the_proxies)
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
