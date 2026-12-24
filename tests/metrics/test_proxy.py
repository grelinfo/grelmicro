"""The permanent proxy provider records every meter on the current run."""

from __future__ import annotations

import gc
import inspect
import logging
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest
from opentelemetry.metrics import (
    CallbackOptions,
    Meter,
    NoOpMeter,
    Observation,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from grelmicro.metrics import _proxy
from grelmicro.testing import forget_observables

if TYPE_CHECKING:
    from collections.abc import Iterable

    from grelmicro.metrics._proxy import PermanentMeterProvider


class _Run:
    """An SDK provider with an in-memory reader, as one `Metrics` run builds."""

    def __init__(self) -> None:
        self.reader = InMemoryMetricReader()
        self.provider = MeterProvider(metric_readers=[self.reader])

    def values(self) -> dict[str, float]:
        """Return the value of each metric, a histogram's sum for a histogram."""
        data = self.reader.get_metrics_data()
        found: dict[str, float] = {}
        if data is None:
            return found
        for resource in data.resource_metrics:
            for scope in resource.scope_metrics:
                for metric in scope.metrics:
                    point: Any = metric.data.data_points[0]
                    found[metric.name] = getattr(point, "value", None) or (
                        point.sum if hasattr(point, "sum") else 0
                    )
        return found


class _Counted:
    """Observable callback that counts its calls and reports a level of 1."""

    def __init__(self) -> None:
        self.calls = 0
        self.options: list[object] = []

    def __call__(self, options: CallbackOptions) -> Iterable[Observation]:
        self.calls += 1
        self.options.append(options)
        return [Observation(1)]


def _all_kinds(meter: Any, callback: _Counted) -> list[Any]:  # noqa: ANN401
    """Create one instrument of each of the seven kinds on `meter`."""
    return [
        meter.create_counter("lib.calls"),
        meter.create_up_down_counter("lib.open"),
        meter.create_histogram("lib.seconds"),
        meter.create_gauge("lib.size"),
        meter.create_observable_counter("lib.ticks", callbacks=[callback]),
        meter.create_observable_up_down_counter(
            "lib.queue", callbacks=[callback]
        ),
        meter.create_observable_gauge("lib.level", callbacks=[callback]),
    ]


def _record(instruments: list[Any], amount: float) -> None:
    """Record `amount` on each synchronous instrument."""
    counter, up_down, histogram, gauge = instruments[:4]
    counter.add(amount)
    up_down.add(-amount)
    histogram.record(amount)
    gauge.set(amount)


def test_every_kind_records_in_every_run(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Instruments taken before the first run record in each run alone."""
    callback = _Counted()
    instruments = _all_kinds(permanent_provider.get_meter("lib"), callback)

    for amount in (1, 2, 3):
        _record(instruments, 100)
        run = _Run()
        permanent_provider.swap(run.provider)
        _record(instruments, amount)

        assert run.values() == {
            "lib.calls": amount,
            "lib.open": -amount,
            "lib.seconds": amount,
            "lib.size": amount,
            "lib.ticks": 1,
            "lib.queue": 1,
            "lib.level": 1,
        }
        assert permanent_provider.release(run.provider)
        run.provider.shutdown()

    assert callback.calls == 9  # noqa: PLR2004
    assert all(isinstance(o, CallbackOptions) for o in callback.options)


def test_instruments_taken_during_and_between_runs_record_later(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """An instrument records in every run after the one it was taken in."""
    first = _Run()
    permanent_provider.swap(first.provider)
    during = permanent_provider.get_meter("lib").create_counter("during")
    permanent_provider.release(first.provider)
    between = permanent_provider.get_meter("lib").create_counter("between")

    second = _Run()
    permanent_provider.swap(second.provider)
    during.add(1)
    between.add(2)

    assert second.values() == {"during": 1, "between": 2}


def test_a_counter_whose_meter_was_dropped_still_records(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """`get_meter("x").create_counter("c")` keeps working across runs."""
    counter = permanent_provider.get_meter("dropped").create_counter("c")
    gc.collect()

    run = _Run()
    permanent_provider.swap(run.provider)
    counter.add(1)

    assert run.values() == {"c": 1}


def test_an_observable_nobody_holds_is_still_observed(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """An observable whose return value was dropped is observed in each run."""
    callback = _Counted()
    permanent_provider.get_meter("lib").create_observable_gauge(
        "level", callbacks=[callback]
    )
    gc.collect()

    run = _Run()
    permanent_provider.swap(run.provider)

    assert run.values() == {"level": 1}


def test_unused_instruments_and_meters_are_collected(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Instruments and meters nobody holds leave nothing behind."""
    meter: Any = permanent_provider.get_meter("lib")
    for index in range(10_000):
        meter.create_counter(f"throwaway.{index}")
    permanent_provider.get_meter("unused")
    gc.collect()

    assert len(meter._instruments) == 0
    assert [m.name for m in permanent_provider._meters.values()] == ["lib"]


def test_the_same_observable_created_again_is_one_instrument(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """An observable created again with the same callbacks is the same one."""
    callback = _Counted()
    meter = permanent_provider.get_meter("lib")
    first = meter.create_observable_gauge("level", callbacks=[callback])
    again = meter.create_observable_gauge("LEVEL ", callbacks=[callback])
    other = meter.create_observable_gauge("level", callbacks=[_Counted()])
    counter = meter.create_observable_counter("level", callbacks=[callback])

    assert again is first
    assert other is not first
    assert counter is not first


def test_a_meter_is_the_same_for_the_same_arguments(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Meters are cached by name, version, schema and attributes."""
    attributes = {"team": "orders"}
    unhashable = {"tags": ["a"]}
    meter = permanent_provider.get_meter("lib", "1", None, attributes)

    assert permanent_provider.get_meter("lib", "1", None, dict(attributes)) is (
        meter
    )
    assert permanent_provider.get_meter("lib", "2") is not meter
    held = permanent_provider.get_meter("lib", attributes=unhashable)
    assert permanent_provider.get_meter("lib", attributes=unhashable) is held


def test_an_instrument_the_sdk_refuses_is_a_silent_no_op(
    permanent_provider: PermanentMeterProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused instrument records nothing, and the others still record."""
    meter = permanent_provider.get_meter("lib")
    refused = meter.create_counter("not a valid name!")
    counter = meter.create_counter("ok")
    run = _Run()

    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        permanent_provider.swap(run.provider)
        refused.add(1)
        counter.add(1)

    assert run.values() == {"ok": 1}
    assert "refused instrument 'not a valid name!'" in caplog.text


class _RefusingProvider(MeterProvider):
    """Provider whose `get_meter` raises."""

    def get_meter(self, *_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        raise RuntimeError


def test_a_meter_the_provider_refuses_is_a_silent_no_op(
    permanent_provider: PermanentMeterProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A refused meter hands out no-op instruments."""
    meter: Any = permanent_provider.get_meter("lib")
    counter = meter.create_counter("calls")

    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        permanent_provider.swap(_RefusingProvider())
        counter.add(1)

    assert isinstance(meter._real, NoOpMeter)
    assert "refused meter 'lib'" in caplog.text


def test_a_meter_with_no_name_stays_a_no_op(
    permanent_provider: PermanentMeterProvider,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A nameless meter records nothing and logs nothing."""
    counter = permanent_provider.get_meter("").create_counter("calls")
    run = _Run()

    with caplog.at_level(logging.DEBUG):
        permanent_provider.swap(run.provider)
        counter.add(1)

    assert run.values() == {}
    assert caplog.records == []


def test_histogram_advice_reaches_the_sdk(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Extra keyword arguments of `create_histogram` are passed through."""
    histogram = permanent_provider.get_meter("lib").create_histogram(
        "seconds", explicit_bucket_boundaries_advisory=[1.0, 2.0]
    )
    run = _Run()
    permanent_provider.swap(run.provider)
    histogram.record(1.5)

    data: Any = run.reader.get_metrics_data()
    point = data.resource_metrics[0].scope_metrics[0].metrics[0].data
    assert list(point.data_points[0].explicit_bounds) == [1.0, 2.0]


@pytest.mark.parametrize(
    "factory",
    [
        "create_counter",
        "create_up_down_counter",
        "create_histogram",
        "create_gauge",
        "create_observable_counter",
        "create_observable_up_down_counter",
        "create_observable_gauge",
    ],
)
@pytest.mark.parametrize("running", [False, True], ids=["between", "during"])
@pytest.mark.skipif(
    "_attributes_advisory"
    not in inspect.signature(Meter.create_counter).parameters,
    reason="this OpenTelemetry takes no `_attributes_advisory`",
)
def test_extra_arguments_reach_the_sdk_for_every_kind(
    permanent_provider: PermanentMeterProvider, factory: str, *, running: bool
) -> None:
    """An argument OpenTelemetry adds later is passed on, whatever the kind."""
    seen: list[dict[str, Any]] = []

    class _Meter(NoOpMeter):
        def __getattribute__(self, name: str) -> Any:  # noqa: ANN401
            if name != factory:
                return super().__getattribute__(name)
            create = super().__getattribute__(name)

            def spy(**kwargs: Any) -> Any:  # noqa: ANN401
                seen.append(kwargs)
                return create(**kwargs)

            return spy

    class _Provider(MeterProvider):
        def get_meter(self, name: str, *_: Any, **__: Any) -> _Meter:  # noqa: ANN401
            return _Meter(name)

    provider = _Provider()
    if running:
        permanent_provider.swap(provider)
    meter = permanent_provider.get_meter("lib")
    kept = getattr(meter, factory)("x", _attributes_advisory=["route"])
    if not running:
        permanent_provider.swap(provider)

    assert kept is not None
    assert [kwargs["_attributes_advisory"] for kwargs in seen] == [["route"]]


def test_the_newest_run_records_and_stops_fall_back_in_any_order(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Runs stack: stopping one hands back to the newest one still running."""
    counter = permanent_provider.get_meter("lib").create_counter("calls")
    first, second = _Run(), _Run()
    permanent_provider.swap(first.provider)
    permanent_provider.swap(second.provider)
    counter.add(1)

    assert permanent_provider.release(first.provider)
    counter.add(1)
    assert permanent_provider.inner is second.provider
    assert permanent_provider.release(second.provider)
    assert not permanent_provider.release(second.provider)
    counter.add(1)

    assert first.values() == {}
    assert second.values() == {"calls": 2}
    assert isinstance(permanent_provider.inner, _proxy.NoOpMeterProvider)


def test_the_same_run_twice_binds_once(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """A run started twice records once, and stays until both stop."""
    run = _Run()
    permanent_provider.swap(run.provider)
    generation = permanent_provider._generation
    permanent_provider.swap(run.provider)
    permanent_provider.release(run.provider)

    assert permanent_provider._generation == generation
    assert permanent_provider.runs(run.provider)


def test_a_stale_binding_never_wins(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """A binding older than the last one keeps the newer real objects."""
    meter: Any = permanent_provider.get_meter("lib")
    counter: Any = meter.create_counter("calls")
    old, new = _Run(), _Run()
    permanent_provider.swap(new.provider)

    meter._bind(old.provider, 0)
    counter._bind(old.provider.get_meter("lib"), 0)
    counter.add(1)

    assert new.values() == {"calls": 1}
    assert old.values() == {}


def test_the_provider_forwards_to_the_current_run(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """`force_flush`, `shutdown` and other attributes reach the run."""
    assert permanent_provider.force_flush() is True
    permanent_provider.shutdown()
    run = _Run()
    permanent_provider.swap(run.provider)

    assert permanent_provider.force_flush() is True
    assert (
        permanent_provider.add_metric_reader == run.provider.add_metric_reader
    )
    with pytest.raises(AttributeError):
        permanent_provider._missing  # noqa: B018
    permanent_provider.shutdown()
    assert run.provider._shutdown


def test_an_instrument_describes_itself_and_forwards_unbound_calls(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """The class methods forward to the real instrument of the run."""
    meter = permanent_provider.get_meter("lib")
    counter = meter.create_counter("calls", unit="1", description="Calls.")
    up_down = meter.create_up_down_counter("open")
    histogram = meter.create_histogram("seconds")
    gauge = meter.create_gauge("size")
    run = _Run()
    permanent_provider.swap(run.provider)

    _proxy._Counter.add(counter, 1)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    _proxy._UpDownCounter.add(up_down, 2)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    _proxy._Histogram.record(histogram, 3)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
    _proxy._Gauge.set(gauge, 4)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    assert run.values() == {"calls": 1, "open": 2, "seconds": 3, "size": 4}
    described: Any = counter
    assert (described.name, described.unit, described.description) == (
        "calls",
        "1",
        "Calls.",
    )


def test_forget_observables_drops_their_callbacks(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """After `forget_observables()`, no later run calls the callbacks."""
    callback = _Counted()
    meter: Any = permanent_provider.get_meter("lib")
    meter.create_observable_gauge("level", callbacks=[callback])

    forget_observables()
    gc.collect()
    run = _Run()
    permanent_provider.swap(run.provider)

    assert run.values() == {}
    assert permanent_provider._pinned == set()


def test_forget_observables_without_metrics_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no `Metrics` ever started, there is nothing to forget."""
    monkeypatch.delitem(sys.modules, "grelmicro.metrics._proxy")

    forget_observables()


def test_a_swap_never_deadlocks_with_a_collection(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """A swap ends while a collection runs callbacks that take a meter.

    The SDK holds its own lock while it runs the callbacks, and a swap
    registers observables on the same provider.
    """

    def _takes_a_meter(_options: CallbackOptions) -> Iterable[Observation]:
        permanent_provider.get_meter("in.callback")
        time.sleep(0.0005)
        return [Observation(1)]

    meter = permanent_provider.get_meter("lib")
    for index in range(20):
        meter.create_observable_gauge(
            f"level.{index}", callbacks=[_takes_a_meter]
        )

    for _ in range(30):
        run = _Run()
        stop = threading.Event()

        def _collect(
            reader: InMemoryMetricReader = run.reader,
            stop: threading.Event = stop,
        ) -> None:
            while not stop.is_set():
                reader.get_metrics_data()

        collector = threading.Thread(target=_collect, daemon=True)
        collector.start()
        swapper = threading.Thread(
            target=permanent_provider.swap, args=(run.provider,), daemon=True
        )
        swapper.start()
        swapper.join(timeout=5)
        stop.set()
        collector.join(timeout=5)

        assert not swapper.is_alive()
        permanent_provider.release(run.provider)
        run.provider.shutdown()


def test_threads_record_and_create_through_many_swaps(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """Recording and creating from threads never fails across swaps.

    Every instrument created meanwhile ends bound to the last run.
    """
    meter = permanent_provider.get_meter("lib")
    counter = meter.create_counter("shared")
    created: list[Any] = []
    errors: list[BaseException] = []
    stop = threading.Event()

    def _work(worker: int) -> None:
        try:
            while not stop.is_set():
                counter.add(1)
                if len(created) < 400:  # noqa: PLR2004
                    made = permanent_provider.get_meter(
                        f"w{worker}"
                    ).create_counter(f"made.{worker}.{len(created)}")
                    made.add(1)
                    created.append(made)
                time.sleep(0.0001)
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover
            errors.append(exc)

    workers = [
        threading.Thread(target=_work, args=(index,), daemon=True)
        for index in range(8)
    ]
    for worker in workers:
        worker.start()
    try:
        for _ in range(200):
            run = _Run()
            permanent_provider.swap(run.provider)
            permanent_provider.release(run.provider)
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=5)

    last = _Run()
    permanent_provider.swap(last.provider)
    for made in created:
        made.add(1)

    assert errors == []
    assert not any(worker.is_alive() for worker in workers)
    assert sum(
        value
        for name, value in last.values().items()
        if name.startswith("made.")
    ) == len(created)


def test_an_observable_created_during_a_run_belongs_to_it(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """The next run never calls the callback of a run already stopped."""
    meter = permanent_provider.get_meter("lib")
    first, second = _Run(), _Run()
    permanent_provider.swap(first.provider)
    callback = _Counted()
    meter.create_observable_gauge("level", callbacks=[callback])
    assert first.values() == {"level": 1}
    permanent_provider.release(first.provider)

    permanent_provider.swap(second.provider)

    assert second.values() == {}
    assert permanent_provider._pinned == set()


@pytest.mark.parametrize("observable", [False, True])
def test_a_strict_provider_raises_on_a_refused_instrument(
    observable: bool,  # noqa: FBT001
) -> None:
    """With `strict=True`, a name the SDK refuses raises where it is created."""
    provider = _proxy.PermanentMeterProvider(strict=True)
    run = _Run()
    provider.swap(run.provider)
    meter = provider.get_meter("lib")

    create = (
        (lambda: meter.create_observable_gauge("bad name!", callbacks=[]))
        if observable
        else (lambda: meter.create_counter("bad name!"))
    )

    with pytest.raises(Exception, match="name"):
        create()


def test_a_strict_provider_binds_a_kept_instrument_quietly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later run that refuses a kept instrument makes it a no-op."""
    provider = _proxy.PermanentMeterProvider(strict=True)
    counter = provider.get_meter("lib").create_counter("calls")

    with caplog.at_level(logging.DEBUG, logger="grelmicro.metrics"):
        provider.swap(_RefusingProvider())
        counter.add(1)

    assert "refused meter 'lib'" in caplog.text


def test_an_observable_made_again_between_runs_takes_the_new_callbacks(
    permanent_provider: PermanentMeterProvider,
) -> None:
    """The newest callbacks win, and the meter keeps one observable."""
    meter: Any = permanent_provider.get_meter("lib")
    callbacks = [_Counted() for _ in range(3)]

    for callback in callbacks:
        meter.create_observable_gauge("level", callbacks=[callback])
        run = _Run()
        permanent_provider.swap(run.provider)
        assert run.values() == {"level": 1}
        permanent_provider.release(run.provider)

    assert [c.calls for c in callbacks] == [1, 1, 1]
    assert len(meter._observables) == 1
