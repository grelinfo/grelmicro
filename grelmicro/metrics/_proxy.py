"""The meter provider that every `Metrics` run records through.

One `PermanentMeterProvider` lives for the whole process. Its meters and
instruments hold a real one from the provider of the current run, or a no-op
one between runs. Each start and each stop binds every live meter and
instrument again, so one taken at any time records in every later run.

No lock is held while the SDK is called. An SDK collection holds its own lock
while it runs the observable callbacks, and a callback may take a meter here.
A binding therefore creates the real meters and instruments outside every
lock, and keeps each one only when no newer binding has run meanwhile.
"""

from __future__ import annotations

import logging
import threading
import weakref
from typing import TYPE_CHECKING, Any, ClassVar, Never

from opentelemetry.metrics import (
    Counter,
    Histogram,
    Meter,
    MeterProvider,
    NoOpMeter,
    NoOpMeterProvider,
    ObservableCounter,
    ObservableGauge,
    ObservableUpDownCounter,
    UpDownCounter,
)
from opentelemetry.metrics import _Gauge as Gauge

if TYPE_CHECKING:
    from collections.abc import Sequence

_logger = logging.getLogger(__name__)

_IDLE = NoOpMeterProvider()
"""The provider every meter and instrument records on between runs."""

_NOOP = NoOpMeter("grelmicro.metrics")
"""The meter that makes an instrument the SDK refuses."""

_LIVE: weakref.WeakSet[PermanentMeterProvider] = weakref.WeakSet()
"""Every permanent provider still in use, for `forget_observables`."""


def _attributes_key(attributes: Any) -> Any:  # noqa: ANN401
    """Return a hashable key for the meter `attributes`."""
    if not attributes:
        return None
    try:
        return frozenset(attributes.items())
    except TypeError:
        return id(attributes)


class PermanentMeterProvider(MeterProvider):
    """Meter provider whose meters record on the provider of the current run.

    `swap` makes a run's provider record, and `release` hands back to
    another run still going, or to no-op meters when none is left. The
    newest run records.

    An observable instrument created while a run is going belongs to that
    run. One created between runs is observed by every later run.
    """

    def __init__(self, *, strict: bool = False) -> None:
        """Start with no run, so every meter is a no-op.

        With `strict`, an instrument the SDK refuses when it is created
        raises, as the SDK does. Otherwise it is a no-op.
        """
        self._strict = strict
        _LIVE.add(self)
        self._lock = threading.Lock()
        """Guards the meters, the runs, the inner provider and the generation."""
        self._swap_lock = threading.Lock()
        """Runs one binding at a time. Never taken by a meter or a recording."""
        self._runs: list[MeterProvider] = []
        self._inner: MeterProvider = _IDLE
        self._generation = 0
        self._meters: weakref.WeakValueDictionary[Any, _Meter] = (
            weakref.WeakValueDictionary()
        )
        self._pinned: set[_Meter] = set()
        """Meters holding an observable instrument, kept for its callbacks."""

    def get_meter(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Any = None,  # noqa: ANN401
        **_kwargs: Never,
    ) -> Meter:
        """Return the meter for these arguments, the same one each time.

        It records on the provider of the current run. A meter with no name
        stays a no-op.
        """
        return self.meter(name, version, schema_url, attributes)

    def meter(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Any = None,  # noqa: ANN401
    ) -> _Meter:
        """Return the meter for these arguments."""
        key = (name, version, schema_url, _attributes_key(attributes))
        with self._lock:
            meter = self._meters.get(key)
            if meter is not None:
                return meter
            meter = _Meter(self, name, version, schema_url, attributes)
            self._meters[key] = meter
            inner, generation = self._inner, self._generation
        meter._bind(inner, generation)  # noqa: SLF001
        return meter

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        """Flush the provider of the current run. `True` between runs."""
        flush = getattr(self._inner, "force_flush", None)
        return flush(timeout_millis) if callable(flush) else True

    def shutdown(self, timeout_millis: float = 30_000) -> None:
        """Shut down the provider of the current run. Nothing between runs."""
        shutdown = getattr(self._inner, "shutdown", None)
        if callable(shutdown):
            shutdown(timeout_millis=timeout_millis)

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        """Return the attribute of the provider of the current run."""
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    @property
    def inner(self) -> MeterProvider:
        """The provider every meter records on now."""
        return self._inner

    def runs(self, provider: object) -> bool:
        """Return whether `provider` is the provider of a run not yet released."""
        with self._lock:
            return any(run is provider for run in self._runs)

    def swap(self, provider: MeterProvider) -> None:
        """Start the run of `provider` and record on it."""
        with self._swap_lock:
            with self._lock:
                self._runs.append(provider)
            self._bind_all(provider)

    def release(self, provider: MeterProvider) -> bool:
        """Stop recording on `provider`, in any order of runs.

        When `provider` records now, the run started before it records
        again, or no-op meters when none is left. Returns `False` when
        `provider` is no run.
        """
        with self._swap_lock:
            with self._lock:
                index = next(
                    (i for i, run in enumerate(self._runs) if run is provider),
                    None,
                )
                if index is None:
                    return False
                del self._runs[index]
                target = self._runs[-1] if self._runs else _IDLE
            self._bind_all(target)
            return True

    def forget_observables(self) -> None:
        """Drop every observable instrument, so no later run calls its callbacks."""
        with self._lock:
            pinned = list(self._pinned)
            self._pinned.clear()
        for meter in pinned:
            with meter._lock:  # noqa: SLF001
                meter._observables = []  # noqa: SLF001

    def _bind_all(self, provider: MeterProvider) -> None:
        """Bind every live meter to `provider`, unless it records already."""
        with self._lock:
            if provider is self._inner:
                return
            self._inner = provider
            self._generation += 1
            generation = self._generation
            meters = list(self._meters.values())
        for meter in meters:
            meter._bind(provider, generation)  # noqa: SLF001


class _Meter(Meter):
    """Meter whose instruments record on the provider of the current run.

    Extra keyword arguments of a `create_*` call, such as
    `_attributes_advisory`, reach the real meter.
    """

    def __init__(
        self,
        owner: PermanentMeterProvider,
        name: str,
        version: str | None,
        schema_url: str | None,
        attributes: Any,  # noqa: ANN401
    ) -> None:
        """Start as a no-op meter, until the first binding."""
        super().__init__(name, version=version, schema_url=schema_url)
        self._owner = owner
        self._attributes = attributes
        self._lock = threading.Lock()
        self._real: Meter = _NOOP
        self._generation = -1
        self._instruments: weakref.WeakSet[_Instrument] = weakref.WeakSet()
        self._observables: list[_Instrument] = []

    def _bind(self, provider: MeterProvider, generation: int) -> None:
        """Take the real meter of `provider` and bind every instrument to it."""
        real: Meter
        if not self.name:
            real = NoOpMeter(self.name)
        else:
            try:
                real = provider.get_meter(
                    self.name, self.version, self.schema_url, self._attributes
                )
            except Exception:
                _logger.debug(
                    "OpenTelemetry refused meter %r", self.name, exc_info=True
                )
                real = NoOpMeter(self.name)
        with self._lock:
            if generation < self._generation:
                return
            self._real, self._generation = real, generation
            instruments = [*self._instruments, *self._observables]
        for instrument in instruments:
            instrument._bind(real, generation)  # noqa: SLF001

    def _add(self, cls: type[_Instrument], kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
        """Return a `cls` instrument bound to the current real meter."""
        strict = self._owner._strict  # noqa: SLF001
        observable = cls._record is None
        if observable and self._owner._inner is not _IDLE:  # noqa: SLF001
            return _create(self._real, cls._factory, kwargs, strict=strict)
        instrument = cls(self, kwargs)
        with self._lock:
            if observable:
                twin = next(
                    (o for o in self._observables if _same(o, instrument)),
                    None,
                )
                if twin is not None:
                    if _callbacks(twin) == _callbacks(instrument):
                        return twin
                    self._observables.remove(twin)
                self._observables.append(instrument)
            else:
                self._instruments.add(instrument)
            real, generation = self._real, self._generation
        if observable:
            with self._owner._lock:  # noqa: SLF001
                self._owner._pinned.add(self)  # noqa: SLF001
        instrument._bind(real, generation, strict=strict)
        return instrument

    def create_counter(
        self,
        name: str,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> Counter:
        """Return a counter that records on the current run."""
        return self._add(
            _Counter,
            {"name": name, "unit": unit, "description": description, **kwargs},
        )

    def create_up_down_counter(
        self,
        name: str,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> UpDownCounter:
        """Return an up-down counter that records on the current run."""
        return self._add(
            _UpDownCounter,
            {"name": name, "unit": unit, "description": description, **kwargs},
        )

    def create_histogram(
        self,
        name: str,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> Histogram:
        """Return a histogram that records on the current run.

        Extra keyword arguments, such as
        `explicit_bucket_boundaries_advisory`, reach the real meter.
        """
        return self._add(
            _Histogram,
            {"name": name, "unit": unit, "description": description, **kwargs},
        )

    def create_gauge(
        self,
        name: str,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> Gauge:
        """Return a gauge that records on the current run."""
        return self._add(
            _Gauge,
            {"name": name, "unit": unit, "description": description, **kwargs},
        )

    def create_observable_counter(
        self,
        name: str,
        callbacks: Sequence[Any] | None = None,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> ObservableCounter:
        """Return an observable counter observed by every run."""
        return self._add(
            _ObservableCounter,
            {
                "name": name,
                "callbacks": callbacks,
                "unit": unit,
                "description": description,
                **kwargs,
            },
        )

    def create_observable_up_down_counter(
        self,
        name: str,
        callbacks: Sequence[Any] | None = None,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> ObservableUpDownCounter:
        """Return an observable up-down counter observed by every run."""
        return self._add(
            _ObservableUpDownCounter,
            {
                "name": name,
                "callbacks": callbacks,
                "unit": unit,
                "description": description,
                **kwargs,
            },
        )

    def create_observable_gauge(
        self,
        name: str,
        callbacks: Sequence[Any] | None = None,
        unit: str = "",
        description: str = "",
        **kwargs: Any,  # noqa: ANN401
    ) -> ObservableGauge:
        """Return an observable gauge observed by every run."""
        return self._add(
            _ObservableGauge,
            {
                "name": name,
                "callbacks": callbacks,
                "unit": unit,
                "description": description,
                **kwargs,
            },
        )


def _create(
    meter: Meter,
    factory: str,
    kwargs: dict[str, Any],
    *,
    strict: bool = False,
) -> Any:  # noqa: ANN401
    """Return `factory` of `meter`, or a no-op instrument if it raises.

    With `strict`, the error is raised instead.
    """
    try:
        return getattr(meter, factory)(**kwargs)
    except Exception:
        if strict:
            raise
        _logger.debug(
            "OpenTelemetry refused instrument %r",
            kwargs.get("name"),
            exc_info=True,
        )
        return getattr(_NOOP, factory)(**kwargs)


class _Instrument:
    """Instrument that records on the real one of the current run.

    A synchronous instrument sets the bound recording method of the real
    instrument on itself at each binding, so a recording calls the SDK with
    no extra call in between.
    """

    _factory: ClassVar[str]
    """The meter method that creates the real instrument."""

    _record: ClassVar[str | None] = None
    """The recording method, or `None` for an observable instrument."""

    def __init__(self, meter: _Meter, kwargs: dict[str, Any]) -> None:
        """Keep `meter`, so the instrument is bound again on each run."""
        self._meter = meter
        self._kwargs = kwargs
        self._real: Any = None
        self._generation = -1

    @property
    def name(self) -> str:
        """The instrument name."""
        return self._kwargs["name"]

    @property
    def unit(self) -> str:
        """The unit of measure."""
        return self._kwargs["unit"]

    @property
    def description(self) -> str:
        """The description."""
        return self._kwargs["description"]

    def _bind(
        self, meter: Meter, generation: int, *, strict: bool = False
    ) -> None:
        """Take the real instrument of `meter`, unless a newer binding ran."""
        real = _create(meter, self._factory, self._kwargs, strict=strict)
        with self._meter._lock:  # noqa: SLF001
            if generation < self._generation:
                return
            self._generation = generation
            self._real = real
            if self._record is not None:
                setattr(self, self._record, getattr(real, self._record))


def _same(first: _Instrument, second: _Instrument) -> bool:
    """Return whether two observable instruments name the same instrument.

    Their callbacks may differ. The newer one then replaces the older one.
    """
    mine, theirs = first._kwargs, second._kwargs  # noqa: SLF001
    return (
        type(first) is type(second)
        and mine["name"].strip().lower() == theirs["name"].strip().lower()
        and mine["unit"] == theirs["unit"]
        and mine["description"] == theirs["description"]
    )


def _callbacks(instrument: _Instrument) -> tuple[Any, ...]:
    """Return the callbacks of an observable instrument."""
    return tuple(instrument._kwargs["callbacks"] or ())  # noqa: SLF001


class _Counter(_Instrument, Counter):
    _factory = "create_counter"
    _record = "add"

    def add(
        self, amount: float, attributes: object = None, context: object = None
    ) -> None:
        """Add `amount` on the current run."""
        self._real.add(amount, attributes, context)


class _UpDownCounter(_Instrument, UpDownCounter):
    _factory = "create_up_down_counter"
    _record = "add"

    def add(
        self, amount: float, attributes: object = None, context: object = None
    ) -> None:
        """Add `amount` on the current run."""
        self._real.add(amount, attributes, context)


class _Histogram(_Instrument, Histogram):
    _factory = "create_histogram"
    _record = "record"

    def record(
        self,
        amount: float,
        attributes: object = None,
        context: object = None,
    ) -> None:
        """Record `amount` on the current run."""
        self._real.record(amount, attributes, context)


class _Gauge(_Instrument, Gauge):
    _factory = "create_gauge"
    _record = "set"

    def set(
        self, amount: float, attributes: object = None, context: object = None
    ) -> None:
        """Set `amount` on the current run."""
        self._real.set(amount, attributes, context)


class _ObservableCounter(_Instrument, ObservableCounter):
    _factory = "create_observable_counter"


class _ObservableUpDownCounter(_Instrument, ObservableUpDownCounter):
    _factory = "create_observable_up_down_counter"


class _ObservableGauge(_Instrument, ObservableGauge):
    _factory = "create_observable_gauge"


PROVIDER = PermanentMeterProvider()
"""The provider the meters of other libraries record through."""


def forget_observables() -> None:
    """Drop the observable instruments every live provider keeps."""
    for provider in list(_LIVE):
        provider.forget_observables()
