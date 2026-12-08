"""Bind the meters a library took before `Metrics` started.

OpenTelemetry hands out proxy meters and instruments while no global meter
provider is set. Its public `set_meter_provider()` binds them, but it works
only once per process, so `Metrics` binds them through the same proxy
provider and releases them on stop.
"""

from __future__ import annotations

import logging
from typing import Any

from opentelemetry.metrics import (
    Meter,
    MeterProvider,
    NoOpMeter,
    NoOpMeterProvider,
)

from grelmicro.metrics.errors import MetricsError

_logger = logging.getLogger(__name__)

_PROXY = "_PROXY_METER_PROVIDER"
"""OpenTelemetry global that hands out the proxy meters."""

_BINDING = "_real_meter_provider"
"""Proxy provider attribute that holds the provider it routes to."""


class _IdleMeter(NoOpMeter):
    """Meter the early proxy meters hold between two `Metrics` runs.

    It is falsy, so a proxy meter keeps handing out proxy instruments that
    the next run binds. The instruments it makes drop every measurement.
    """

    def __bool__(self) -> bool:
        """Return `False`."""
        return False


class _IdleMeterProvider(NoOpMeterProvider):
    """Provider that hands out idle meters."""

    def get_meter(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Any = None,  # noqa: ANN401, ARG002
    ) -> Meter:
        """Return an idle meter."""
        return _IdleMeter(name, version=version, schema_url=schema_url)


_IDLE = _IdleMeterProvider()

_NOOP = NoOpMeter("grelmicro.metrics")


class _TolerantMeter(Meter):
    """Meter that makes an instrument the SDK refuses a no-op one.

    Before `Metrics` started, such an instrument recorded nothing and raised
    nothing. It stays that way, and the other early instruments still bind.
    """

    def __init__(self, meter: Meter) -> None:
        """Wrap the SDK `meter`."""
        super().__init__(
            meter.name, version=meter.version, schema_url=meter.schema_url
        )
        self._meter = meter

    def _create(self, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Return `method` of the SDK meter, or a no-op one if it raises."""
        try:
            return getattr(self._meter, method)(*args, **kwargs)
        except Exception:
            _logger.debug(
                "OpenTelemetry refused an instrument of meter %r",
                self.name,
                exc_info=True,
            )
            return getattr(_NOOP, method)(*args, **kwargs)

    def create_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_counter", *args, **kwargs)

    def create_up_down_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_up_down_counter", *args, **kwargs)

    def create_histogram(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_histogram", *args, **kwargs)

    def create_gauge(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_gauge", *args, **kwargs)

    def create_observable_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_observable_counter", *args, **kwargs)

    def create_observable_up_down_counter(
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        return self._create(
            "create_observable_up_down_counter", *args, **kwargs
        )

    def create_observable_gauge(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._create("create_observable_gauge", *args, **kwargs)


class _TolerantMeterProvider(MeterProvider):
    """Provider that hands out tolerant meters of the SDK `provider`."""

    def __init__(self, provider: MeterProvider) -> None:
        """Wrap the SDK `provider`."""
        self._provider = provider

    def get_meter(
        self,
        name: str,
        version: str | None = None,
        schema_url: str | None = None,
        attributes: Any = None,  # noqa: ANN401
    ) -> Meter:
        """Return a tolerant meter of the SDK provider."""
        return _TolerantMeter(
            self._provider.get_meter(name, version, schema_url, attributes)
        )


def proxy_provider(otel_internal: Any) -> Any:  # noqa: ANN401
    """Return the OpenTelemetry proxy provider.

    Raises:
        MetricsError: If OpenTelemetry no longer exposes the private names
            the binding relies on.
    """
    proxy = getattr(otel_internal, _PROXY, None)
    for owner, name in ((otel_internal, _PROXY), (proxy, _BINDING)):
        if not hasattr(owner, name):
            msg = (
                f"opentelemetry.metrics no longer exposes `{name}`. Metrics "
                "relies on it to bind the meters taken before it started. "
                "Pin a compatible opentelemetry-api release or open an "
                "issue against grelmicro."
            )
            raise MetricsError(msg)
    return proxy


def bind(proxy: Any, provider: MeterProvider) -> MeterProvider:  # noqa: ANN401
    """Make the meters and instruments `proxy` handed out record on `provider`.

    Returns the provider that now backs `proxy`, to pass to `release`.
    """
    bound = _TolerantMeterProvider(provider)
    proxy.on_set_meter_provider(bound)
    return bound


def release(proxy: Any, bound: MeterProvider) -> None:  # noqa: ANN401
    """Make the early meters and instruments drop measurements again.

    Does nothing when `bound` no longer backs `proxy`. Meters taken after
    the release are proxies again, so the next run binds them.
    """
    if getattr(proxy, _BINDING) is not bound:
        return
    proxy.on_set_meter_provider(_IDLE)
    setattr(proxy, _BINDING, None)
