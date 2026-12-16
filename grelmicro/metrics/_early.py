"""Bind the meters a library took before `Metrics` started.

OpenTelemetry hands out proxy meters and instruments while no global meter
provider is set. Its public `set_meter_provider()` binds them, but it works
only once per process, so `Metrics` binds them through the same proxy
provider and releases them on stop.
"""

from __future__ import annotations

import logging
from typing import Any, Never

from opentelemetry.metrics import (
    Meter,
    MeterProvider,
    NoOpCounter,
    NoOpMeter,
    NoOpMeterProvider,
)

_logger = logging.getLogger(__name__)

_PROXY = "_PROXY_METER_PROVIDER"
"""OpenTelemetry global that hands out the proxy meters."""

_PIECES = ("_real_meter_provider", "_meters", "_lock")
"""Proxy provider attributes the binding reads and writes."""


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
        **_kwargs: Never,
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
        **kwargs: Never,
    ) -> Meter:
        """Return a tolerant meter of the SDK provider.

        A meter with no name stays a no-op, as the SDK would warn about it.
        """
        if not name:
            return NoOpMeter(name, version=version, schema_url=schema_url)
        return _TolerantMeter(
            self._provider.get_meter(
                name, version, schema_url, attributes, **kwargs
            )
        )


_checked: dict[type, bool] = {}
"""Whether each proxy provider type behaves as the binding relies on."""


def _behaves_as_relied_on(proxy_type: type) -> bool:
    """Return whether a fresh `proxy_type` keeps proxying under an idle meter.

    The idle meter is falsy, so a proxy meter bound to it must still hand
    out proxy instruments that a later binding reaches.
    """
    probe = proxy_type()
    meter = probe.get_meter("grelmicro.probe")
    probe.on_set_meter_provider(_IDLE)
    instrument = meter.create_counter("grelmicro.probe")
    return (
        probe._real_meter_provider is _IDLE  # noqa: SLF001
        and list(probe._meters) == [meter]  # noqa: SLF001
        and callable(getattr(meter, "on_set_meter_provider", None))
        and not isinstance(instrument, NoOpCounter)
    )


def proxy_provider(otel_internal: Any) -> Any | None:  # noqa: ANN401
    """Return the OpenTelemetry proxy provider, or `None` to skip binding.

    The binding relies on private OpenTelemetry names. When one is missing
    or behaves differently, it is skipped, and `Metrics` works as if it
    did not exist.
    """
    proxy = getattr(otel_internal, _PROXY, None)
    usable = (
        proxy is not None
        and all(hasattr(proxy, name) for name in _PIECES)
        and callable(getattr(proxy, "on_set_meter_provider", None))
    )
    if usable:
        proxy_type = type(proxy)
        if proxy_type not in _checked:
            try:
                _checked[proxy_type] = _behaves_as_relied_on(proxy_type)
            except Exception as exc:  # noqa: BLE001
                _checked[proxy_type] = False
                _skip(exc)
        usable = _checked[proxy_type]
    if not usable:
        _skip()
        return None
    return proxy


def _skip(exc: BaseException | None = None) -> None:
    """Log that the meters taken before `Metrics` started stay no-op."""
    _logger.debug(
        "Metrics skips binding the meters taken before it started: this "
        "OpenTelemetry release differs from the one it was built against.",
        exc_info=exc,
    )


def bind(proxy: Any, provider: MeterProvider) -> MeterProvider | None:  # noqa: ANN401
    """Make the meters and instruments `proxy` handed out record on `provider`.

    Returns the provider that now backs `proxy`, to pass to `release`, or
    `None` when the binding failed and was undone.
    """
    bound = _TolerantMeterProvider(provider)
    try:
        proxy.on_set_meter_provider(bound)
    except BaseException as exc:
        release(proxy, bound)
        if not isinstance(exc, Exception):
            raise
        _skip(exc)
        return None
    return bound


def release(proxy: Any, bound: MeterProvider) -> None:  # noqa: ANN401
    """Make the early meters and instruments drop measurements again.

    Does nothing when `bound` no longer backs `proxy`. The check, the
    detach and the reset happen under the proxy lock, so a meter taken
    meanwhile is a proxy that the next run binds.
    """
    with proxy._lock:  # noqa: SLF001
        if proxy._real_meter_provider is not bound:  # noqa: SLF001
            return
        proxy._real_meter_provider = None  # noqa: SLF001
        for meter in proxy._meters:  # noqa: SLF001
            try:
                meter.on_set_meter_provider(_IDLE)
            except Exception as exc:  # noqa: BLE001
                _skip(exc)
