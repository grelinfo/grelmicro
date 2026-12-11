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

from grelmicro import Grelmicro, Grelmicro047Warning
from grelmicro.metrics import Metrics, _early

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
        assert type(counter._real_instrument._real).__module__.startswith(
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

    with pytest.warns(Grelmicro047Warning):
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


def test_opentelemetry_still_has_what_the_binding_relies_on() -> None:
    """The installed OpenTelemetry has every private piece the binding uses.

    A release that renames or reshapes one of them fails here, in CI, while
    `Metrics` itself skips the binding at runtime.
    """
    proxy: Any = otel_internal._PROXY_METER_PROVIDER
    assert hasattr(proxy, "_real_meter_provider")
    assert hasattr(proxy, "_meters")
    assert hasattr(proxy, "_lock")
    assert callable(proxy.on_set_meter_provider)
    assert _early.proxy_provider(otel_internal) is proxy


def _early_counter() -> Any:  # noqa: ANN401
    """Return a counter a library created before start."""
    return otel_metrics.get_meter("early.lib").create_counter("early.calls")


async def _starts_unbound(
    caplog: pytest.LogCaptureFixture,
    counter: Any,  # noqa: ANN401
) -> None:
    """Assert `Metrics` starts as before, with `counter` a no-op."""
    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        async with _app() as micro:
            counter.add(1)
            assert _sample(micro, "early_calls_total") is None

    assert "skips binding" in caplog.text


@pytest.mark.parametrize(
    "name",
    ["_real_meter_provider", "_meters", "_lock", "on_set_meter_provider"],
)
async def test_a_missing_proxy_piece_skips_the_binding(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
) -> None:
    """A future OTel without a piece the binding needs starts as before."""
    counter = _early_counter()
    monkeypatch.setattr(proxy, name, None)
    if name != "on_set_meter_provider":
        monkeypatch.delattr(proxy, name)

    await _starts_unbound(caplog, counter)


async def test_a_missing_proxy_global_skips_the_binding(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A future OTel without the proxy global starts as before."""
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)
    monkeypatch.delattr(otel_internal, "_PROXY_METER_PROVIDER")

    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        async with _app():
            pass

    assert "skips binding" in caplog.text


async def test_a_truthy_idle_meter_skips_the_binding(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An OTel that ignores the idle meter's falsiness starts as before."""
    fresh = _ExplicitProxyProvider()
    monkeypatch.setattr(otel_internal, "_PROXY_METER_PROVIDER", fresh)
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)

    await _starts_unbound(caplog, _early_counter())


class _ExplicitProxyMeter(otel_internal._ProxyMeter):
    """Proxy meter that tests `is not None`, not truthiness."""

    def create_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        if self._real_meter is not None:
            return self._real_meter.create_counter(*args, **kwargs)
        return super().create_counter(*args, **kwargs)


class _ExplicitProxyProvider(otel_internal._ProxyMeterProvider):
    """Proxy provider whose meters test `is not None`."""

    def get_meter(self, name: str, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        with self._lock:
            if self._real_meter_provider is not None:
                return self._real_meter_provider.get_meter(name)
            meter = _ExplicitProxyMeter(name)
            self._meters.append(meter)
            return meter


class _PausingLock:
    """Lock that pauses after each release, to widen any race window."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    def __enter__(self) -> None:
        self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()
        if threading.current_thread() is threading.main_thread():
            time.sleep(0.005)


async def test_release_hands_out_no_untracked_meter(proxy: Any) -> None:  # noqa: ANN401
    """A meter taken while a run stops is still bound by the next run."""
    proxy._lock = _PausingLock()
    otel_metrics.get_meter("early.lib")
    taken: list[Any] = []
    stop = threading.Event()

    def _take() -> None:
        while not stop.is_set():
            taken.append(proxy.get_meter("racing.lib"))
            time.sleep(0.0002)

    worker = threading.Thread(target=_take, daemon=True)
    worker.start()
    try:
        for _ in range(5):
            async with _app():
                pass
    finally:
        stop.set()
        worker.join(timeout=5)

    assert not [
        meter for meter in taken if isinstance(meter, _early._IdleMeter)
    ]


@pytest.mark.usefixtures("proxy")
async def test_an_early_meter_with_no_name_logs_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A meter with an empty name taken early logs nothing at start."""
    otel_metrics.get_meter("").create_counter("nameless.calls")

    with caplog.at_level(logging.WARNING):
        async with _app():
            pass

    assert caplog.records == []


async def test_a_failed_binding_starts_as_before(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A binding that raises is undone, and `Metrics` starts as before."""
    meter: Any = otel_metrics.get_meter("early.lib")
    counter: Any = meter.create_counter("early.calls")
    broken: Any = otel_metrics.get_meter("broken.lib")

    def _raise(_provider: object) -> None:
        raise RuntimeError

    monkeypatch.setattr(broken, "on_set_meter_provider", _raise)

    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        async with _app() as micro:
            counter.add(1)
            assert _sample(micro, "early_calls_total") is None
            assert proxy._real_meter_provider is None
            assert not type(counter._real_instrument).__module__.startswith(
                "opentelemetry.sdk"
            )

    assert "skips binding" in caplog.text


class _UnprobeableProxyProvider(otel_internal._ProxyMeterProvider):
    """Proxy provider that cannot be built again, so the probe fails."""

    built = False

    def __init__(self) -> None:
        if _UnprobeableProxyProvider.built:
            raise TypeError
        _UnprobeableProxyProvider.built = True
        super().__init__()


async def test_a_failed_probe_skips_the_binding(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An OTel whose proxy provider cannot be probed starts as before."""
    monkeypatch.setattr(
        otel_internal, "_PROXY_METER_PROVIDER", _UnprobeableProxyProvider()
    )
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)

    await _starts_unbound(caplog, _early_counter())


class _Interrupt(BaseException):
    """Stands in for an interrupt raised while binding."""


async def test_an_interrupted_binding_leaves_state_as_before(
    proxy: Any,  # noqa: ANN401
    permanent_provider: Any,  # noqa: ANN401
) -> None:
    """An interrupt while binding undoes it and leaves no global installed."""
    counter: Any = _early_counter()
    broken: Any = otel_metrics.get_meter("broken.lib")

    def _interrupt(_provider: object) -> None:
        del broken.on_set_meter_provider
        raise _Interrupt

    broken.on_set_meter_provider = _interrupt

    with pytest.raises(_Interrupt):
        async with _app():
            pass  # pragma: no cover

    assert otel_internal._METER_PROVIDER is None
    assert proxy._real_meter_provider is None
    assert not permanent_provider.runs(permanent_provider.inner)
    assert not type(counter._real_instrument).__module__.startswith(
        "opentelemetry.sdk"
    )
