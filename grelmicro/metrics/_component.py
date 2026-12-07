"""Metrics component for the Grelmicro app object."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self

from typing_extensions import Doc

from grelmicro._config import resolve_config
from grelmicro.errors import DependencyNotFoundError
from grelmicro.metrics import _hub
from grelmicro.metrics.config import (
    MetricsConfig,
    MetricsExporter,
)
from grelmicro.metrics.errors import (
    MetricsError,
)

if TYPE_CHECKING:
    from types import TracebackType

    from opentelemetry.metrics import (
        Counter,
        Histogram,
        Meter,
        UpDownCounter,
    )
    from opentelemetry.metrics import (
        _Gauge as Gauge,
    )
    from opentelemetry.sdk.metrics import MeterProvider
    from prometheus_client import CollectorRegistry

_logger = logging.getLogger(__name__)


class Metrics:
    """Metrics component: installs an OTel `MeterProvider` for the app's lifetime.

    Registered as `micro.metrics` after `Grelmicro.use(Metrics(...))`. On
    enter, builds a `MeterProvider` from the resolved config and installs it
    as the process-global provider. On exit, the provider is shut down and the
    previously-installed provider (if any) is restored.

    OTel's `set_meter_provider` refuses to override an already-installed
    provider, so `Metrics` writes the process-global directly. This means a
    single process should not run two `Grelmicro` apps with `Metrics`
    components concurrently: their lifecycles share one OTel global.
    Sequential apps (the common test scenario) work fine.

    Example:
        ```python
        from grelmicro import Grelmicro
        from grelmicro.metrics import Metrics

        micro = Grelmicro(uses=[Metrics(service_name="payments-api")])

        async with micro:
            ...
        ```

    The OTLP and Prometheus exporters are lazy-imported when selected.
    Install the matching exporter package:
    `opentelemetry-exporter-otlp-proto-http`,
    `opentelemetry-exporter-otlp-proto-grpc`, or
    `opentelemetry-exporter-prometheus`.

    Read more in the [Metrics](../metrics.md) docs.
    """

    kind: ClassVar[str] = "metrics"
    singleton: ClassVar[bool] = True

    def __init__(  # noqa: PLR0913
        self,
        *,
        name: Annotated[
            str,
            Doc(
                """
                Registration name. `Metrics` installs the process-global OTel
                meter provider, so only one may be registered per app.
                """
            ),
        ] = "default",
        service_name: Annotated[
            str | None, Doc("Service name resource attribute.")
        ] = None,
        exporter: Annotated[
            MetricsExporter | None,
            Doc("Metric exporter."),
        ] = None,
        endpoint: Annotated[str | None, Doc("Exporter endpoint.")] = None,
        headers: Annotated[
            dict[str, str] | None, Doc("Exporter headers.")
        ] = None,
        basic_auth: Annotated[
            tuple[str, str] | None,
            Doc(
                """
                HTTP Basic auth credentials as a `(username, password)`
                pair. grelmicro builds the `Authorization: Basic` header and
                attaches it to the OTLP exporter directly, so it never goes
                through the fragile `OTEL_EXPORTER_OTLP_HEADERS` encoding.
                From the environment, set `GREL_METRICS_BASIC_AUTH_USERNAME`
                and `GREL_METRICS_BASIC_AUTH_PASSWORD` instead.
                """
            ),
        ] = None,
        export_interval: Annotated[
            float | None, Doc("Seconds between periodic exports.")
        ] = None,
        export_timeout: Annotated[
            float | None, Doc("Maximum seconds a single export may take.")
        ] = None,
        resource_attributes: Annotated[
            dict[str, str] | None, Doc("Extra resource attributes.")
        ] = None,
        shutdown_timeout: Annotated[
            float | None,
            Doc(
                "Maximum seconds to wait for the `MeterProvider.shutdown()` "
                "flush. On timeout the call is abandoned (the daemon "
                "shutdown thread keeps running but cannot block loop "
                "teardown), a warning is logged, and the rest of "
                "`__aexit__` proceeds. Pending metrics may be dropped."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read `GREL_METRICS_*` environment variables. "
                "When None (default), follow `GREL_ENV_LOAD`."
            ),
        ] = None,
    ) -> None:
        """Initialize the component (defer provider build until `__aenter__`)."""
        if basic_auth is not None and len(basic_auth) != 2:  # noqa: PLR2004
            msg = "basic_auth must be a (username, password) tuple."
            raise TypeError(msg)
        self._setup(
            name=name,
            config=None,
            kwargs={
                "service_name": service_name,
                "exporter": exporter,
                "endpoint": endpoint,
                "headers": headers,
                "basic_auth_username": basic_auth[0] if basic_auth else None,
                "basic_auth_password": basic_auth[1] if basic_auth else None,
                "export_interval": export_interval,
                "export_timeout": export_timeout,
                "resource_attributes": resource_attributes,
                "shutdown_timeout": shutdown_timeout,
            },
            env_load=env_load,
        )

    def _setup(
        self,
        *,
        name: str,
        config: MetricsConfig | None,
        kwargs: dict[str, Any],
        env_load: bool | None,
    ) -> None:
        """Wire the deferred configuration onto the instance."""
        self._name = name
        self._explicit_config = config
        self._kwargs = kwargs
        self._env_load = env_load
        self._resolved: MetricsConfig | None = None
        self._entered: bool = False
        self._provider: Any = None
        self._prior_provider: Any = None
        self._prometheus_registry: Any = None
        self._meters: dict[str, Meter] = {}

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            MetricsConfig,
            Doc(
                """
                The pre-built metrics configuration.

                Use this path when the configuration is assembled at
                startup from a settings tree (for example YAML, Vault,
                or a `pydantic-settings` aggregator). The environment
                path is bypassed and the config is used as-is.
                """,
            ),
        ],
        *,
        name: Annotated[
            str,
            Doc("Registration name. Defaults to `'default'`."),
        ] = "default",
    ) -> Self:
        """Construct a `Metrics` from a pre-built `MetricsConfig`."""
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            name=name, config=config, kwargs={}, env_load=None
        )
        return instance

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def config(self) -> MetricsConfig:
        """Return the resolved `MetricsConfig`.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        if self._resolved is None:
            msg = "Metrics.config is only available inside `async with micro:`"
            raise RuntimeError(msg)
        return self._resolved

    @property
    def provider(self) -> MeterProvider:
        """Return the installed OTel `MeterProvider`.

        Raises:
            RuntimeError: If accessed before the component has been entered,
                or when the exporter auto-disables so no provider is installed.
        """
        if self._provider is None:
            msg = (
                "Metrics.provider is only available inside `async with micro:` "
                "and only when the exporter is active. An auto-disabled Metrics "
                "(default exporter with no endpoint) installs no provider."
            )
            raise RuntimeError(msg)
        return self._provider

    @property
    def active(self) -> bool:
        """Whether entering installs a `MeterProvider` for this app.

        `False` when the exporter auto-disables: the default `auto` exporter
        with no endpoint configured. An auto-disabled `Metrics` is a no-op, so
        it can be registered unconditionally in dev, test, and CI.
        """
        return not self._auto_disabled()

    def owns_global_state(self) -> bool:
        """Whether entering patches the process-global meter provider.

        Consulted by the app's single-active-app guard. An auto-disabled
        `Metrics` installs nothing, so overlapping apps may each carry one.
        """
        return self.active

    def _auto_disabled(self) -> bool:
        """Return True when the exporter was left `auto` and resolves to `none`."""
        config = self._resolve()
        return (
            config.exporter == "auto"
            and _resolve_exporter_type(config) == "none"
        )

    def _resolve(self) -> MetricsConfig:
        """Resolve the config once per open cycle (cleared on exit)."""
        if self._resolved is None:
            self._resolved = resolve_config(
                MetricsConfig,
                explicit=self._explicit_config,
                kwargs=self._kwargs,
                env_prefix="GREL_METRICS_",
                env_load=self._env_load,
            )
        return self._resolved

    @property
    def prometheus_registry(self) -> CollectorRegistry | None:
        """Return the Prometheus `CollectorRegistry` feeding `/metrics`.

        Only the `prometheus` exporter sets this. For every other exporter
        the value is `None`. The FastAPI `metrics_router` reads this registry
        to render the exposition format.
        """
        return self._prometheus_registry

    def meter(
        self,
        name: Annotated[
            str,
            Doc("Instrumentation scope name, usually the module name."),
        ],
    ) -> Meter:
        """Return an OTel `Meter` for `name`, cached per scope name.

        When the exporter auto-disables (default `auto` exporter, no endpoint),
        no provider is installed and this returns a no-op `Meter` from the OTel
        global, so custom instruments stay safe to use unconditionally.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        if not self._entered:
            msg = "Metrics.meter is only available inside `async with micro:`"
            raise RuntimeError(msg)
        if self._provider is None:
            from opentelemetry import metrics  # noqa: PLC0415

            return metrics.get_meter(name)
        meter = self._meters.get(name)
        if meter is None:
            meter = self._provider.get_meter(name)
            self._meters[name] = meter
        return meter

    def counter(
        self,
        name: Annotated[str, Doc("Instrument name, e.g. `orders.placed`.")],
        *,
        unit: Annotated[str, Doc("Unit of measure, e.g. `1` or `By`.")] = "",
        description: Annotated[str, Doc("Human-readable description.")] = "",
    ) -> Counter:
        """Create (or reuse) a `Counter`. Monotonic, increase-only.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        return self.meter("grelmicro.metrics").create_counter(
            name, unit=unit, description=description
        )

    def histogram(
        self,
        name: Annotated[str, Doc("Instrument name, e.g. `request.duration`.")],
        *,
        unit: Annotated[str, Doc("Unit of measure, e.g. `s` or `By`.")] = "",
        description: Annotated[str, Doc("Human-readable description.")] = "",
    ) -> Histogram:
        """Create (or reuse) a `Histogram` for value distributions.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        return self.meter("grelmicro.metrics").create_histogram(
            name, unit=unit, description=description
        )

    def up_down_counter(
        self,
        name: Annotated[str, Doc("Instrument name, e.g. `queue.depth`.")],
        *,
        unit: Annotated[str, Doc("Unit of measure, e.g. `1`.")] = "",
        description: Annotated[str, Doc("Human-readable description.")] = "",
    ) -> UpDownCounter:
        """Create (or reuse) an `UpDownCounter` that can rise and fall.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        return self.meter("grelmicro.metrics").create_up_down_counter(
            name, unit=unit, description=description
        )

    def gauge(
        self,
        name: Annotated[str, Doc("Instrument name, e.g. `pool.size`.")],
        *,
        unit: Annotated[str, Doc("Unit of measure, e.g. `1`.")] = "",
        description: Annotated[str, Doc("Human-readable description.")] = "",
    ) -> Gauge:
        """Create (or reuse) a synchronous `Gauge` recording last-set values.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        return self.meter("grelmicro.metrics").create_gauge(
            name, unit=unit, description=description
        )

    async def __aenter__(self) -> Self:
        """Build the `MeterProvider` and install it as the global provider.

        Instruments a library created through the OpenTelemetry API before
        any provider was installed start recording on this provider.

        When the exporter auto-disables (default `auto` exporter, no endpoint),
        this is a true no-op: no provider is built, the process-global meter
        provider is left untouched, and no instruments are emitted.
        """
        config = self._resolve()
        self._entered = True
        if not self.active:
            return self
        try:
            import opentelemetry.metrics._internal as otel_internal  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover
            raise DependencyNotFoundError(module="opentelemetry-api") from exc

        # `opentelemetry.metrics.set_meter_provider()` refuses to replace an
        # already-installed provider, so `Metrics` patches the private
        # `_METER_PROVIDER` global directly. A future OTel release can rename
        # or remove this attribute; the guard below turns that into a clear
        # error rather than a silent no-op patch.
        if not hasattr(otel_internal, "_METER_PROVIDER"):
            msg = (
                "opentelemetry.metrics no longer exposes `_METER_PROVIDER`. "
                "Metrics relies on this private global to override the "
                "installed provider. Pin a compatible opentelemetry-api "
                "release or open an issue against grelmicro."
            )
            raise MetricsError(msg)
        self._prior_provider = otel_internal._METER_PROVIDER  # noqa: SLF001
        self._provider, self._prometheus_registry = _build_provider(config)
        otel_internal._METER_PROVIDER = self._provider  # noqa: SLF001
        _bind_early_instruments(otel_internal, self._provider)
        _hub.activate(self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Shut down the provider and restore the prior global provider.

        `MeterProvider.shutdown()` blocks while the periodic reader flushes.
        A slow or broken exporter must not hang application shutdown, so the
        call runs in a daemon thread bounded by `shutdown_timeout`. On timeout
        a warning is logged and the global provider is restored regardless.

        Instruments created before the provider was installed record nothing
        again until the next `Metrics` starts.
        """
        if self._provider is None:
            # Auto-disabled on enter: nothing was installed, nothing to undo.
            self._entered = False
            self._resolved = None
            self._prior_provider = None
            return None

        import opentelemetry.metrics._internal as otel_internal  # noqa: PLC0415

        try:
            shutdown = getattr(self._provider, "shutdown", None)
            if callable(shutdown):  # pragma: no branch
                timeout = (
                    self._resolved.shutdown_timeout
                    if self._resolved is not None
                    else 5.0
                )
                if not await _run_with_timeout(shutdown, timeout):
                    _logger.warning(
                        "MeterProvider.shutdown timed out after %ss; "
                        "metrics may be dropped.",
                        timeout,
                    )
        finally:
            _unbind_early_instruments(otel_internal, self._provider)
            _hub.deactivate(self)
            otel_internal._METER_PROVIDER = self._prior_provider  # noqa: SLF001
            self._entered = False
            self._resolved = None
            self._provider = None
            self._prior_provider = None
            self._prometheus_registry = None
            self._meters = {}
        return None


class _Dropped:
    """Instrument that drops every measurement."""

    def _drop(self, *_args: object, **_kwargs: object) -> None:
        """Drop the measurement."""

    add = record = set = _drop


_DROPPED = _Dropped()
"""Stands in for the real instrument of an early instrument after stop."""


_PROXY_CLASSES = {
    "create_counter": "_ProxyCounter",
    "create_up_down_counter": "_ProxyUpDownCounter",
    "create_histogram": "_ProxyHistogram",
    "create_gauge": "_ProxyGauge",
    "create_observable_counter": "_ProxyObservableCounter",
    "create_observable_up_down_counter": "_ProxyObservableUpDownCounter",
    "create_observable_gauge": "_ProxyObservableGauge",
}
"""OpenTelemetry proxy instrument class made by each `Meter` method."""


def _create_real(instrument: Any, sdk_meter: Any) -> Any:  # noqa: ANN401
    """Return the SDK instrument behind `instrument`, or `None` if refused.

    An instrument the SDK refuses, such as one with an invalid name, stays
    silent as it was before any provider was set.
    """
    try:
        return instrument._create_real_instrument(sdk_meter)  # noqa: SLF001
    except Exception:
        _logger.debug(
            "OpenTelemetry refused the early instrument %r",
            instrument._name,  # noqa: SLF001
            exc_info=True,
        )
        return None


def _bind_later(
    meter: Any,  # noqa: ANN401
    early: object,
    instrument: Any,  # noqa: ANN401
    sdk_meter: Any,  # noqa: ANN401
) -> None:
    """Bind an observable `instrument` if `early` still backs its `meter`."""
    real = _create_real(instrument, sdk_meter)
    if real is None:
        return
    with meter._lock:  # noqa: SLF001
        if meter._real_meter is early:  # noqa: SLF001
            instrument._real_instrument = real  # noqa: SLF001


class _EarlyMeter:
    """Backs an early proxy meter while `Metrics` runs.

    The proxy meter calls it with its lock held. Each call adds a proxy
    instrument to the proxy meter, so a later `Metrics` binds it too. A
    synchronous instrument is bound at once. An observable instrument is
    registered with the SDK from another thread, after the lock is released.
    """

    def __init__(self, meter: Any, sdk_meter: Any) -> None:  # noqa: ANN401
        """Back the proxy `meter` with `sdk_meter`."""
        self._meter = meter
        self._sdk_meter = sdk_meter

    def _add(self, method: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        import opentelemetry.metrics._internal.instrument as otel_instrument  # noqa: PLC0415

        instrument = getattr(otel_instrument, _PROXY_CLASSES[method])(
            *args, **kwargs
        )
        self._meter._instruments.append(instrument)  # noqa: SLF001
        if method.startswith("create_observable"):
            threading.Thread(
                target=_bind_later,
                args=(self._meter, self, instrument, self._sdk_meter),
                daemon=True,
            ).start()
        else:
            real = _create_real(instrument, self._sdk_meter)
            if real is not None:
                instrument._real_instrument = real  # noqa: SLF001
        return instrument

    def create_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_counter", *args, **kwargs)

    def create_up_down_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_up_down_counter", *args, **kwargs)

    def create_histogram(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_histogram", *args, **kwargs)

    def create_gauge(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_gauge", *args, **kwargs)

    def create_observable_counter(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_observable_counter", *args, **kwargs)

    def create_observable_up_down_counter(
        self,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        return self._add("create_observable_up_down_counter", *args, **kwargs)

    def create_observable_gauge(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        return self._add("create_observable_gauge", *args, **kwargs)


def _bind_early_instruments(otel_internal: Any, provider: Any) -> None:  # noqa: ANN401
    """Make the instruments created before any provider record on `provider`.

    OpenTelemetry hands out proxy meters and instruments until a provider is
    set. Proxies already bound to another provider are left as they are, and
    so are the ones another provider takes over while this runs. The SDK
    objects are made with no OpenTelemetry lock held. The bindings are then
    published under the proxy locks, only while `provider` still owns them.
    """
    proxy = getattr(otel_internal, "_PROXY_METER_PROVIDER", None)
    if proxy is None:
        return
    with proxy._lock:  # noqa: SLF001
        if proxy._real_meter_provider is not None:  # noqa: SLF001
            return
        proxy._real_meter_provider = provider  # noqa: SLF001
        meters = list(proxy._meters)  # noqa: SLF001
    for meter in meters:
        if not meter._name:  # noqa: SLF001
            continue
        sdk_meter = provider.get_meter(
            meter._name,  # noqa: SLF001
            meter._version,  # noqa: SLF001
            meter._schema_url,  # noqa: SLF001
        )
        early = _EarlyMeter(meter, sdk_meter)
        bound = 0
        while True:
            with meter._lock:  # noqa: SLF001
                pending = meter._instruments[bound:]  # noqa: SLF001
            created = [
                (item, _create_real(item, sdk_meter)) for item in pending
            ]
            with proxy._lock, meter._lock:  # noqa: SLF001
                if proxy._real_meter_provider is not provider:  # noqa: SLF001
                    return
                for instrument, real in created:
                    if real is not None:
                        instrument._real_instrument = real  # noqa: SLF001
                bound += len(pending)
                if len(meter._instruments) == bound:  # noqa: SLF001
                    meter._real_meter = early  # noqa: SLF001
                    break


def _unbind_early_instruments(otel_internal: Any, provider: Any) -> None:  # noqa: ANN401
    """Detach the early instruments from `provider` if it still holds them.

    The proxies hand out proxy instruments again, so the next `Metrics`
    binds them, and the existing ones drop what they record. Every write
    happens under the proxy lock.
    """
    proxy = getattr(otel_internal, "_PROXY_METER_PROVIDER", None)
    if proxy is None:
        return
    with proxy._lock:  # noqa: SLF001
        if proxy._real_meter_provider is not provider:  # noqa: SLF001
            return
        proxy._real_meter_provider = None  # noqa: SLF001
        for meter in proxy._meters:  # noqa: SLF001
            with meter._lock:  # noqa: SLF001
                meter._real_meter = None  # noqa: SLF001
                for instrument in meter._instruments:  # noqa: SLF001
                    instrument._real_instrument = _DROPPED  # noqa: SLF001


async def _run_with_timeout(fn: Any, timeout: float) -> bool:  # noqa: ANN401, ASYNC109
    """Run a blocking `fn()` in a daemon thread, bounded by `timeout`.

    Returns `True` when the call completed in time, `False` on timeout.
    Exceptions raised by `fn` are captured and logged as a warning so
    they do not surface through Python's unhandled-exception hook from
    a background thread. The thread is a daemon so an abandoned-on-
    timeout shutdown call cannot block the asyncio loop's default-
    executor teardown or process exit.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()
    captured: list[Exception] = []

    def _resolve() -> None:
        if not done.done():  # pragma: no branch
            done.set_result(None)

    def _runner() -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            captured.append(exc)
        finally:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_resolve)

    threading.Thread(target=_runner, daemon=True).start()
    try:
        async with asyncio.timeout(timeout):
            await done
    except TimeoutError:
        finished = False
    else:
        finished = True
    if finished and captured:
        _logger.warning(
            "MeterProvider.shutdown raised an exception; metrics may be dropped",
            exc_info=captured[0],
        )
    return finished


def _build_provider(config: MetricsConfig) -> tuple[Any, Any]:
    """Build a `MeterProvider` and optional Prometheus registry from config.

    Returns the provider and the Prometheus `CollectorRegistry` (or `None`
    for non-Prometheus exporters).
    """
    try:
        from opentelemetry.sdk.metrics import (  # noqa: PLC0415
            MeterProvider,
        )
        from opentelemetry.sdk.metrics.export import (  # noqa: PLC0415
            PeriodicExportingMetricReader,
        )
    except ImportError as exc:  # pragma: no cover
        raise DependencyNotFoundError(module="opentelemetry-sdk") from exc

    from grelmicro.metrics._resource import build_resource  # noqa: PLC0415

    resource = build_resource(
        service_name=config.service_name,
        resource_attributes=config.resource_attributes,
    )

    exporter_type = _resolve_exporter_type(config)

    if exporter_type == "none":
        return _make_provider(MeterProvider, resource, readers=[]), None

    if exporter_type == "prometheus":
        reader, registry = _build_prometheus_reader()
        return _make_provider(MeterProvider, resource, readers=[reader]), (
            registry
        )

    exporter = _build_exporter(config, exporter_type)
    reader = PeriodicExportingMetricReader(
        exporter,
        export_interval_millis=config.export_interval * 1000.0,
        export_timeout_millis=config.export_timeout * 1000.0,
    )
    return _make_provider(MeterProvider, resource, readers=[reader]), None


def _resolve_exporter_type(config: MetricsConfig) -> MetricsExporter:
    """Resolve the `auto` exporter against the configured endpoint.

    `auto` becomes `otlp-http` when an endpoint is resolvable (the
    `endpoint` field, `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`, or
    `OTEL_EXPORTER_OTLP_ENDPOINT`) and `none` otherwise. Any explicit
    exporter is returned unchanged.
    """
    if config.exporter != "auto":
        return config.exporter
    endpoint_configured = (
        config.endpoint is not None
        or bool(os.environ.get("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"))
        or bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    )
    if endpoint_configured:
        return "otlp-http"
    return "none"


def _make_provider(
    provider_cls: Any,  # noqa: ANN401
    resource: Any,  # noqa: ANN401
    *,
    readers: list[Any],
) -> Any:  # noqa: ANN401
    """Construct a `MeterProvider`, passing `resource` only when set."""
    kwargs: dict[str, Any] = {"metric_readers": readers}
    if resource is not None:
        kwargs["resource"] = resource
    return provider_cls(**kwargs)


def _build_prometheus_reader() -> tuple[Any, Any]:
    """Build a `PrometheusMetricReader` with a fresh `CollectorRegistry`."""
    try:
        from opentelemetry.exporter.prometheus import (  # noqa: PLC0415
            PrometheusMetricReader,
        )
        from prometheus_client import CollectorRegistry  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise DependencyNotFoundError(
            module="opentelemetry-exporter-prometheus"
        ) from exc

    registry = CollectorRegistry()
    # The reader registers its collector on the registry it is given, so
    # `/metrics` exposes only this app's metrics and concurrent apps stay
    # isolated. A release without the `registry` argument registers on the
    # default Prometheus registry, and the collector is added to the
    # dedicated one as well.
    try:
        reader = PrometheusMetricReader(registry=registry)
    except TypeError:  # pragma: no cover
        reader = PrometheusMetricReader()
        registry.register(reader._collector)  # noqa: SLF001
    return reader, registry


def _build_exporter(
    config: MetricsConfig,
    exporter_type: MetricsExporter,
) -> Any:  # noqa: ANN401
    """Build a metric exporter for the resolved exporter type."""
    if exporter_type == "console":
        from opentelemetry.sdk.metrics.export import (  # noqa: PLC0415
            ConsoleMetricExporter,
        )

        return ConsoleMetricExporter()

    if exporter_type == "otlp-http":  # pragma: no cover
        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (  # noqa: PLC0415
                OTLPMetricExporter,
            )
        except ImportError as exc:
            raise DependencyNotFoundError(
                module="opentelemetry-exporter-otlp-proto-http"
            ) from exc
        return OTLPMetricExporter(**_exporter_kwargs(config))

    try:  # pragma: no cover
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (  # noqa: PLC0415
            OTLPMetricExporter as GrpcOTLPMetricExporter,
        )
    except ImportError as exc:  # pragma: no cover
        raise DependencyNotFoundError(
            module="opentelemetry-exporter-otlp-proto-grpc"
        ) from exc
    return GrpcOTLPMetricExporter(  # pragma: no cover
        **_exporter_kwargs(config),
    )


def _exporter_kwargs(config: MetricsConfig) -> dict[str, Any]:
    """Build the shared `endpoint`/`headers` kwargs for the OTLP exporters.

    Merges any configured Basic-auth credentials into the headers as an
    `Authorization: Basic` value, so the credentials ride on the exporter
    rather than the env-parsed `OTEL_EXPORTER_OTLP_HEADERS`. With no
    configured headers, the env headers are read first so they are still
    sent beside it. Header names are lowercase, the only form gRPC
    metadata accepts.
    """
    kwargs: dict[str, Any] = {}
    if config.endpoint is not None:
        kwargs["endpoint"] = config.endpoint.get_secret_value()
    headers = {
        name.lower(): value.get_secret_value()
        for name, value in config.headers.items()
    }
    authorization = config.authorization_header
    if authorization is not None:
        if not headers:
            from opentelemetry.util.re import (  # noqa: PLC0415
                parse_env_headers,
            )

            headers = dict(
                parse_env_headers(
                    os.environ.get("OTEL_EXPORTER_OTLP_METRICS_HEADERS")
                    or os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", ""),
                    liberal=True,
                )
            )
        headers["authorization"] = authorization
    if headers:
        kwargs["headers"] = headers
    return kwargs
