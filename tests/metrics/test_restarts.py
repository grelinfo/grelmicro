"""Meters taken at any time record across `Metrics` restarts.

Each case takes four meters: one before start (early), one during run 1 from
a provider object kept from before start (cached), one during run 1 through
the global (during), and grelmicro's own (own). Then it starts again.
"""

from __future__ import annotations

import ast
import logging
import re
import subprocess
import sys
import textwrap
import warnings
from typing import TYPE_CHECKING, Any

import opentelemetry.metrics._internal as otel_internal
import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.metrics import Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from grelmicro import Grelmicro, Grelmicro047Warning
from grelmicro._deprecation import (
    METER_PROVIDER_AFTER_START,
    METER_PROVIDER_LEFT_IN_PLACE,
)
from grelmicro.metrics import Metrics
from grelmicro.metrics import _hub as hub
from tests._warnings import first_warning, without_resource_warnings

if TYPE_CHECKING:
    from collections.abc import Iterable

    from opentelemetry.metrics import CallbackOptions

    from grelmicro.metrics._proxy import PermanentMeterProvider
    from tests.metrics.conftest import MetricsHarness


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch) -> Any:  # noqa: ANN401
    """Give the test a fresh OpenTelemetry proxy and no global provider."""
    fresh = otel_internal._ProxyMeterProvider()
    monkeypatch.setattr(otel_internal, "_PROXY_METER_PROVIDER", fresh)
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)
    return fresh


def _app(**kwargs: Any) -> Grelmicro:  # noqa: ANN401
    """Return an app whose metrics read back through Prometheus."""
    return Grelmicro(uses=[Metrics(exporter="prometheus")], **kwargs)


_APP_LINE = _app.__code__.co_firstlineno + 2
"""The line of `_app` that builds `Metrics`, where its warnings point."""


def _sample(micro: Grelmicro, name: str) -> float | None:
    """Return the first Prometheus sample named `name`, whatever its labels."""
    registry = micro.metrics.prometheus_registry
    assert registry is not None
    for family in registry.collect():
        for sample in family.samples:
            if sample.name == name:
                return sample.value
    return None


def _user_values(reader: InMemoryMetricReader) -> dict[str, float]:
    """Return the value of each metric the user's provider recorded."""
    data = reader.get_metrics_data()
    if data is None:
        return {}
    values: dict[str, float] = {}
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                point: Any = metric.data.data_points[0]
                values[metric.name] = point.value
    return values


def _install(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> InMemoryMetricReader:
    """Install a provider of the user, as `set_meter_provider()` does."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", provider)
    proxy.on_set_meter_provider(provider)
    return reader


@pytest.mark.usefixtures("proxy")
async def test_nothing_installed(caplog: pytest.LogCaptureFixture) -> None:
    """Early, cached and own meters record in each run, quietly."""
    app = _app()
    early = otel_metrics.get_meter("early.lib").create_counter("early.calls")
    cached_provider = otel_metrics.get_meter_provider()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with app as micro:
            cached = cached_provider.get_meter("cached.lib").create_counter(
                "cached.calls"
            )
            during = otel_metrics.get_meter("during.lib").create_counter(
                "during.calls"
            )
            own = micro.metrics.counter("own.calls")
            for instrument in (early, cached, during, own):
                instrument.add(1)
            assert _sample(micro, "early_calls_total") == 1
            assert _sample(micro, "cached_calls_total") == 1
            assert _sample(micro, "during_calls_total") == 1
            assert _sample(micro, "own_calls_total") == 1

        with caplog.at_level(logging.DEBUG, logger="opentelemetry"):
            cached_provider.get_meter("after.lib").create_counter("a").add(1)
        async with app as micro:
            for instrument in (early, cached, during, own):
                instrument.add(2)
            assert _sample(micro, "early_calls_total") == 2  # noqa: PLR2004
            assert _sample(micro, "cached_calls_total") == 2  # noqa: PLR2004
            assert _sample(micro, "during_calls_total") is None
            assert _sample(micro, "own_calls_total") == 2  # noqa: PLR2004

    assert caplog.records == []
    assert [str(w.message) for w in without_resource_warnings(caught)] == []


async def test_provider_installed_before_start(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Early and cached record on the user's provider, and W1 warns once."""
    app = _app()
    early = otel_metrics.get_meter("early.lib").create_counter("early.calls")
    reader = _install(proxy, monkeypatch)
    cached_provider = otel_metrics.get_meter_provider()

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        async with app as micro:
            cached = cached_provider.get_meter("cached.lib").create_counter(
                "cached.calls"
            )
            during = otel_metrics.get_meter("during.lib").create_counter(
                "during.calls"
            )
            own = micro.metrics.counter("own.calls")
            for instrument in (early, cached, during, own):
                instrument.add(1)
            assert _sample(micro, "early_calls_total") is None
            assert _sample(micro, "cached_calls_total") is None
            assert _sample(micro, "during_calls_total") == 1
            assert _sample(micro, "own_calls_total") == 1

    assert [
        (w.category, str(w.message), w.filename, w.lineno)
        for w in without_resource_warnings(record)
    ] == [
        (
            Grelmicro047Warning,
            METER_PROVIDER_LEFT_IN_PLACE.message,
            __file__,
            _APP_LINE,
        )
    ]
    assert _user_values(reader) == {"early.calls": 1, "cached.calls": 1}

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with app as micro:
            own.add(1)
            assert _sample(micro, "own_calls_total") == 1
    assert without_resource_warnings(caught) == []


async def test_provider_installed_during_a_run(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider installed while `Metrics` runs warns W2 at stop, once."""
    with pytest.warns(
        Grelmicro047Warning,
        match=re.escape(METER_PROVIDER_AFTER_START.message),
    ) as record:
        async with _app():
            _install(proxy, monkeypatch)

    assert (
        first_warning(record, Grelmicro047Warning).filename,
        first_warning(record, Grelmicro047Warning).lineno,
    ) == (__file__, _APP_LINE)
    assert otel_internal._METER_PROVIDER is None

    monkeypatch.setattr(otel_internal, "_METER_PROVIDER", None)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with _app():
            _install(proxy, monkeypatch)
    assert [str(w.message) for w in without_resource_warnings(caught)] == []


async def test_provider_installed_between_runs(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider installed after a run warns W1 at the next start."""
    async with _app():
        pass
    _install(proxy, monkeypatch)

    with pytest.warns(
        Grelmicro047Warning,
        match=re.escape(METER_PROVIDER_LEFT_IN_PLACE.message),
    ):
        async with _app():
            pass


async def test_auto_disabled_metrics_never_warns(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `Metrics` that installs nothing leaves any provider alone, quietly."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", raising=False)
    _install(proxy, monkeypatch)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with Grelmicro(uses=[Metrics()]):
            _install(proxy, monkeypatch)
    assert without_resource_warnings(caught) == []


@pytest.mark.usefixtures("proxy")
async def test_two_apps_stopping_out_of_order_never_warn(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """With `allow_multiple`, another app's provider is grelmicro's own."""
    first, second = _app(allow_multiple=True), _app(allow_multiple=True)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await first.__aenter__()
        await second.__aenter__()
        assert permanent_provider.inner is second.metrics.provider
        await first.__aexit__(None, None, None)
        assert permanent_provider.inner is second.metrics.provider
        await second.__aexit__(None, None, None)

    assert without_resource_warnings(caught) == []
    assert not permanent_provider.runs(None)


@pytest.mark.usefixtures("proxy")
async def test_typed_helpers_record_in_the_next_run() -> None:
    """Each typed helper hands out an instrument kept across a restart."""
    app = _app()
    async with app as micro:
        counter = micro.metrics.counter("kept.calls")
        histogram = micro.metrics.histogram("kept.seconds")
        up_down = micro.metrics.up_down_counter("kept.open")
        gauge = micro.metrics.gauge("kept.size")

    async with app as micro:
        counter.add(1)
        histogram.record(2)
        up_down.add(3)
        gauge.set(4)

        assert _sample(micro, "kept_calls_total") == 1
        assert _sample(micro, "kept_seconds_sum") == 2  # noqa: PLR2004
        assert _sample(micro, "kept_open") == 3  # noqa: PLR2004
        assert _sample(micro, "kept_size") == 4  # noqa: PLR2004


@pytest.mark.usefixtures("proxy")
async def test_an_observable_of_metrics_meter_belongs_to_its_run() -> None:
    """An observable made on `Metrics.meter()` is observed in its run alone."""
    calls: list[int] = []

    def _level(_options: CallbackOptions) -> Iterable[Observation]:
        calls.append(1)
        return [Observation(1)]

    async with _app() as micro:
        micro.metrics.meter("app").create_observable_gauge(
            "app.level", callbacks=[_level]
        )
        assert _sample(micro, "app_level") == 1

    async with _app() as micro:
        assert _sample(micro, "app_level") is None
    assert calls == [1]


def test_metrics_meter_of_a_run_not_bound_is_the_sdk_meter(
    metrics_reader: MetricsHarness,
) -> None:
    """A component the proxy does not record on hands out its SDK meter."""
    meter = metrics_reader.component.meter("x")

    assert type(meter).__module__.startswith("opentelemetry.sdk")


@pytest.mark.usefixtures("proxy")
async def test_an_early_observable_is_one_instrument_across_restarts(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """An early observable is created again in each run, and kept by none."""
    calls: list[int] = []

    def _level(_options: CallbackOptions) -> Iterable[Observation]:
        calls.append(1)
        return [Observation(1)]

    otel_metrics.get_meter("early.lib").create_observable_gauge(
        "early.level", callbacks=[_level]
    )

    for run in range(1, 4):
        async with _app() as micro:
            assert _sample(micro, "early_level") == 1
            assert len(calls) == run

    assert permanent_provider._pinned == set()


class _Pool:
    """An object of one run, read by an observable callback."""

    def __init__(self, size: int) -> None:
        self.size = size

    def observe(self, _options: CallbackOptions) -> Iterable[Observation]:
        return [Observation(self.size)]


@pytest.mark.parametrize("source", ["early", "cached", "metrics"])
async def test_an_observable_made_at_each_start_reads_its_own_run(
    proxy: Any,  # noqa: ANN401
    permanent_provider: PermanentMeterProvider,
    source: str,
) -> None:
    """An observable created during a run belongs to that run alone."""
    del proxy
    early = otel_metrics.get_meter("lib")
    cached_provider = otel_metrics.get_meter_provider()

    for run in range(1, 4):
        async with _app() as micro:
            meter = {
                "early": early,
                "cached": cached_provider.get_meter("lib"),
                "metrics": micro.metrics.meter("lib"),
            }[source]
            pool = _Pool(run * 10)
            meter.create_observable_gauge("pool.size", callbacks=[pool.observe])
            assert _sample(micro, "pool_size") == run * 10

    assert permanent_provider._pinned == set()


async def test_a_stop_warning_raised_as_an_error_still_stops_the_run(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Under `filterwarnings = error`, W2 raises only after the stop is done."""
    micro = _app()
    runs: list[Any] = []

    async def _run_and_install() -> None:
        async with micro:
            runs.append(micro.metrics.provider)
            _install(proxy, monkeypatch)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(Grelmicro047Warning):
            await _run_and_install()

    [run] = runs

    assert not permanent_provider.runs(run)
    assert run._shutdown
    assert hub.active() is None


_ORDERS = {
    "nested": "+a +b -b -a",
    "first-out-first": "+a +b -a -b",
    "restarts-beside": "+a +b -a +a -b +b -a -b",
    "restarts-alone": "+a +b -a -b +b -b +a -a",
}
"""Start (+) and stop (-) orders of two apps running side by side."""


def _keep(micro: Grelmicro, name: str) -> dict[str, Any]:
    """Return one instrument of each synchronous kind `micro` hands out."""
    return {
        "counter": micro.metrics.counter(f"{name}.calls"),
        "up_down": micro.metrics.up_down_counter(f"{name}.open"),
        "histogram": micro.metrics.histogram(f"{name}.seconds"),
        "gauge": micro.metrics.gauge(f"{name}.size"),
        "raw": micro.metrics.meter("app").create_counter(f"{name}.raw"),
    }


@pytest.mark.usefixtures("proxy")
@pytest.mark.parametrize("order", sorted(_ORDERS))
async def test_each_app_keeps_its_own_metrics_in_any_order(order: str) -> None:
    """Kept and new instruments of an app record in that app alone.

    Instruments kept from an earlier run record in the next run of the same
    app, whatever runs beside it and in whatever order the apps stop.
    """
    apps = {"a": _app(allow_multiple=True), "b": _app(allow_multiple=True)}
    kept: dict[str, dict[str, Any]] = {}
    counts = {"a": 0, "b": 0}
    running: list[str] = []

    for step, op in enumerate(_ORDERS[order].split(), start=1):
        name, micro = op[1], apps[op[1]]
        if op[0] == "+":
            await micro.__aenter__()
            running.append(name)
            counts[name] = 0
            kept.setdefault(name, _keep(micro, name))
        else:
            await micro.__aexit__(None, None, None)
            running.remove(name)
        for instruments in kept.values():
            instruments["counter"].add(1)
            instruments["up_down"].add(1)
            instruments["histogram"].record(1)
            instruments["gauge"].set(step)
            instruments["raw"].add(1)
        for name in running:
            counts[name] += 1
            micro = apps[name]
            other = "b" if name == "a" else "a"
            micro.metrics.counter(f"{name}.fresh").add(1)
            assert _sample(micro, f"{name}_fresh_total") == counts[name]
            assert _sample(micro, f"{other}_fresh_total") is None
            assert _sample(micro, f"{name}_calls_total") == counts[name]
            assert _sample(micro, f"{name}_raw_total") == counts[name]
            assert _sample(micro, f"{name}_open") == counts[name]
            assert _sample(micro, f"{name}_seconds_sum") == counts[name]
            assert _sample(micro, f"{name}_size") == step
            assert _sample(micro, f"{other}_calls_total") is None
            assert _sample(micro, f"{other}_raw_total") is None


@pytest.mark.usefixtures("proxy")
@pytest.mark.parametrize("helper", ["counter", "histogram", "gauge", "meter"])
async def test_a_name_the_sdk_refuses_raises_from_metrics(helper: str) -> None:
    """`Metrics` raises on a refused instrument name, as the SDK does."""
    async with _app() as micro:
        create = (
            micro.metrics.meter("app").create_counter
            if helper == "meter"
            else getattr(micro.metrics, helper)
        )
        with pytest.raises(Exception, match="name"):
            create("bad name!")


@pytest.mark.usefixtures("proxy")
async def test_a_typed_helper_returns_one_instrument_per_name_and_run() -> None:
    """Repeated calls return the same instrument, bound once."""
    async with _app() as micro:
        counter = micro.metrics.counter("calls", unit="1")

        assert micro.metrics.counter("calls", unit="1") is counter
        assert micro.metrics.up_down_counter("open") is (
            micro.metrics.up_down_counter("open")
        )


async def test_the_start_warning_names_the_line_that_built_metrics(
    proxy: Any,  # noqa: ANN401
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a framework lifespan, W1 still reports the user's line."""
    from starlette.applications import Starlette  # noqa: PLC0415
    from starlette.testclient import TestClient  # noqa: PLC0415

    _install(proxy, monkeypatch)
    app = Starlette()
    line = sys._getframe().f_lineno + 1
    micro = Grelmicro(uses=[Metrics(exporter="prometheus")])
    micro.install(app)

    with pytest.warns(Grelmicro047Warning) as record, TestClient(app):
        pass

    assert [
        (w.filename, w.lineno) for w in without_resource_warnings(record)
    ] == [(__file__, line)]


def test_restarts_in_a_fresh_process_keep_no_stale_observable(
    tmp_path: Any,  # noqa: ANN401
) -> None:
    """Restarting with nothing reset between runs leaves nothing behind."""
    script = tmp_path / "restarts.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio, gc
            from opentelemetry import metrics
            from opentelemetry.metrics import Observation
            from grelmicro import Grelmicro
            from grelmicro.metrics import Metrics, _proxy

            meter = metrics.get_meter("lib")
            counter = meter.create_counter("lib.calls")
            seen = []

            def sample(micro, name):
                for family in micro.metrics.prometheus_registry.collect():
                    for item in family.samples:
                        if item.name == name:
                            return item.value

            async def main():
                for run in range(1, 6):
                    app = Grelmicro(
                        uses=[Metrics(exporter="prometheus")],
                        environment="test",
                    )
                    async with app as micro:
                        size = run * 10
                        meter.create_observable_gauge(
                            "pool.size",
                            callbacks=[lambda _o, s=size: [Observation(s)]],
                        )
                        counter.add(1)
                        kept = micro.metrics.counter("own.calls")
                        kept.add(1)
                        seen.append(
                            (
                                sample(micro, "pool_size"),
                                sample(micro, "lib_calls_total"),
                                sample(micro, "own_calls_total"),
                            )
                        )
                gc.collect()
                print(seen)
                print(len(_proxy.PROVIDER._pinned), len(_proxy.PROVIDER._meters))

            asyncio.run(main())
            """
        )
    )

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(script)],
        capture_output=True,
        check=True,
        text=True,
    )

    seen, sizes = result.stdout.strip().splitlines()
    assert ast.literal_eval(seen) == [(run * 10, 1, 1) for run in range(1, 6)]
    assert sizes.split()[0] == "0"


def test_forget_observables_drops_every_kept_observable(
    tmp_path: Any,  # noqa: ANN401
) -> None:
    """With nothing reset by a fixture, both kinds of kept meter forget."""
    script = tmp_path / "forget.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio
            from opentelemetry import metrics
            from opentelemetry.metrics import Observation
            from grelmicro import Grelmicro
            from grelmicro.metrics import Metrics
            from grelmicro.testing import forget_observables

            calls = []

            def callback(tag):
                def observe(_options):
                    calls.append(tag)
                    return [Observation(1)]
                return observe

            async def main():
                micro = Grelmicro(
                    uses=[Metrics(exporter="prometheus")], environment="test"
                )
                cached = metrics.get_meter_provider()
                async with micro:
                    own = micro.metrics.meter("mine")
                    kept = cached.get_meter("kept")
                own.create_observable_gauge("own", callbacks=[callback("own")])
                kept.create_observable_gauge("kept", callbacks=[callback("kept")])
                forget_observables()
                async with micro:
                    list(micro.metrics.prometheus_registry.collect())
                print(sorted(set(calls)))

            asyncio.run(main())
            """
        )
    )

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(script)],
        capture_output=True,
        check=True,
        text=True,
    )

    assert result.stdout.strip() == "[]"
