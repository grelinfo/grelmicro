"""Shared fixtures for metrics tests.

`metrics_reader` activates a real `Metrics` component backed by an
in-memory reader so tests can assert the exact metrics emitted by the
hub, the emit helpers, `@measure`, and each auto-instrumentation site.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from grelmicro.metrics import _component, _hub, _proxy
from grelmicro.metrics._component import Metrics

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable


class MetricsHarness:
    """A live `Metrics` component wired to an in-memory reader.

    `collect()` returns a flat mapping of metric name to a list of
    `(value, attributes)` tuples, one entry per recorded data point.
    """

    def __init__(
        self, component: Metrics, reader: InMemoryMetricReader
    ) -> None:
        """Wire the component and reader."""
        self.component = component
        self.reader = reader
        self._latest: dict[str, list[tuple[float, dict[str, Any]]]] = {}

    def collect(self) -> dict[str, list[tuple[float, dict[str, Any]]]]:
        """Collect current metrics into a name -> data points mapping.

        Drains the reader and merges with prior collections. A synchronous
        gauge reports its value only once per `get_metrics_data()`, so
        merging keeps the latest reading visible across repeated reads.
        """
        data = self.reader.get_metrics_data()
        if data is None:  # pragma: no cover
            return self._latest
        for resource_metric in data.resource_metrics:
            for scope_metric in resource_metric.scope_metrics:
                for metric in scope_metric.metrics:
                    if metric.name.startswith("otel."):
                        continue
                    points: list[tuple[float, dict[str, Any]]] = []
                    for point in metric.data.data_points:
                        value = getattr(point, "value", None)
                        if value is None:  # histogram
                            value = getattr(point, "sum", 0.0)
                        points.append((value, dict(point.attributes or {})))
                    self._latest[metric.name] = points
        return self._latest

    def points(self, name: str) -> list[tuple[float, dict[str, Any]]]:
        """Return recorded data points for `name`, or an empty list."""
        return self.collect().get(name, [])


@pytest.fixture(autouse=True)
def permanent_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> _proxy.PermanentMeterProvider:
    """Give each test a permanent proxy provider of its own, with no run.

    Each test also starts with no warning given yet.
    """
    fresh = _proxy.PermanentMeterProvider()
    monkeypatch.setattr(_proxy, "PROVIDER", fresh)
    monkeypatch.setattr(
        _proxy, "OWN", _proxy.PermanentMeterProvider(oldest=True, strict=True)
    )
    monkeypatch.setattr(_component, "_process", _component._Process())
    return fresh


@pytest.fixture
async def metrics_reader() -> AsyncIterator[MetricsHarness]:
    """Activate a `Metrics` component with an in-memory reader."""
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    component = Metrics()
    component._provider = provider
    component._resolved = component._explicit_config
    component._entered = True
    _hub.activate(component)
    try:
        yield MetricsHarness(component, reader)
    finally:
        _hub.deactivate(component)
        provider.shutdown()


@pytest.fixture
def metrics_off() -> Callable[[], None]:
    """Assert that no `Metrics` component is active (the no-op path)."""

    def _check() -> None:
        assert _hub.active() is None

    return _check
