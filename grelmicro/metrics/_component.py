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
from grelmicro._deprecation import (
    METER_PROVIDER_AFTER_START,
    METER_PROVIDER_LEFT_IN_PLACE,
    FutureChange,
)
from grelmicro._unset import CallSite, call_site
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
        self._prometheus_registry: Any = None
        self._meters: dict[str, Meter] = {}
        self._sdk_meters: dict[str, Meter] = {}
        self._instruments: dict[tuple[str, str, str, str], Any] = {}
        self._site = call_site()
        self._own: Any = None
        """The permanent provider of the meters `meter()` hands out.

        It records on the runs of this component alone.
        """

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

        Its counters, histograms and gauges record in the run that is
        current when they record, so one kept across a restart records in
        the next run of this component. Its observable instruments belong
        to this run. Each component records its own, even while another app
        runs beside it.

        When the exporter auto-disables (default `auto` exporter, no endpoint),
        no provider is installed and this returns a no-op `Meter` from the OTel
        global, so custom instruments stay safe to use unconditionally.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        meter = self._meters.get(name)
        if meter is not None:
            return meter
        sdk_meter = self._sdk_meter(name)
        if self._provider is None:
            return sdk_meter
        if self._own is None or not self._own.runs(self._provider):
            return sdk_meter
        meter = self._own.meter(name)
        self._meters[name] = meter
        return meter

    def _sdk_meter(self, name: str) -> Meter:
        """Return the meter `name` of this run's SDK provider, cached per run.

        grelmicro's own metrics record through it. With no provider
        installed, it is the no-op meter of the OTel global.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        if not self._entered:
            msg = "Metrics.meter is only available inside `async with micro:`"
            raise RuntimeError(msg)
        if self._provider is None:
            from opentelemetry import metrics  # noqa: PLC0415

            return metrics.get_meter(name)
        meter = self._sdk_meters.get(name)
        if meter is None:
            meter = self._provider.get_meter(name)
            self._sdk_meters[name] = meter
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
        return self._instrument("create_counter", name, unit, description)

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
        return self._instrument("create_histogram", name, unit, description)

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
        return self._instrument(
            "create_up_down_counter", name, unit, description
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
        return self._instrument("create_gauge", name, unit, description)

    def _instrument(
        self, factory: str, name: str, unit: str, description: str
    ) -> Any:  # noqa: ANN401
        """Return the instrument of a typed helper, created once per run."""
        key = (factory, name, unit, description)
        instrument = self._instruments.get(key)
        if instrument is None:
            instrument = getattr(self.meter("grelmicro.metrics"), factory)(
                name, unit=unit, description=description
            )
            self._instruments[key] = instrument
        return instrument

    async def __aenter__(self) -> Self:
        """Build the `MeterProvider` and install it as the global provider.

        With no global provider installed before, the meters and instruments
        a library took through the OpenTelemetry API record on this provider.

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
        from grelmicro.metrics import _proxy  # noqa: PLC0415

        prior = otel_internal._METER_PROVIDER  # noqa: SLF001
        if prior is not None and not _proxy.PROVIDER.runs(prior):
            _warn_once(METER_PROVIDER_LEFT_IN_PLACE, self._site)
        if not _proxy.PROVIDER.runs(_proxy.PROVIDER.inner):
            _process.prior = prior
        # With no provider installed, meters taken so far are OpenTelemetry
        # proxies. They are bound to the permanent proxy until the last run
        # stops.
        proxy = None
        if prior is None and _process.early is None:
            from grelmicro.metrics import _early  # noqa: PLC0415

            proxy = _early.proxy_provider(otel_internal)
        self._provider, self._prometheus_registry = _build_provider(config)
        _warn_auto_protocol(config, self._site)
        _proxy.PROVIDER.swap(self._provider)
        self._own = self._own or _proxy.PermanentMeterProvider(strict=True)
        self._own.swap(self._provider)
        if proxy is not None:
            try:
                bound = _early.bind(proxy, _proxy.PROVIDER)
            except BaseException:
                _proxy.PROVIDER.release(self._provider)
                self._own.release(self._provider)
                raise
            if bound is not None:
                _process.early = (proxy, bound)
        otel_internal._METER_PROVIDER = self._provider  # noqa: SLF001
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

        The meters and instruments a library took before enter drop their
        measurements again, until the next `Metrics` starts.
        """
        if self._provider is None:
            # Auto-disabled on enter: nothing was installed, nothing to undo.
            self._entered = False
            self._resolved = None
            return None

        import opentelemetry.metrics._internal as otel_internal  # noqa: PLC0415

        from grelmicro.metrics import _proxy  # noqa: PLC0415

        current = otel_internal._METER_PROVIDER  # noqa: SLF001
        late = (
            METER_PROVIDER_AFTER_START
            if current is not self._provider
            and not _proxy.PROVIDER.runs(current)
            else None
        )
        _proxy.PROVIDER.release(self._provider)
        self._own.release(self._provider)
        newest = _proxy.PROVIDER.inner
        running = _proxy.PROVIDER.runs(newest)
        try:
            if not running and _process.early is not None:
                from grelmicro.metrics import _early  # noqa: PLC0415

                _early.release(*_process.early)
                _process.early = None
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
            _hub.deactivate(self)
            # The global stays the provider of another run still going, and
            # otherwise goes back to the newest run or to the one before all.
            if not _proxy.PROVIDER.runs(current):
                otel_internal._METER_PROVIDER = (  # noqa: SLF001
                    newest if running else _process.prior
                )
            self._entered = False
            self._resolved = None
            self._provider = None
            self._prometheus_registry = None
            self._meters = {}
            self._sdk_meters = {}
            self._instruments = {}
        if late is not None:
            _warn_once(late, self._site)
        return None


class _Process:
    """What the `Metrics` runs of one process share."""

    def __init__(self) -> None:
        """Start with no run and no warning given."""
        self.prior: Any = None
        """The global meter provider before the first run still going."""
        self.early: tuple[Any, Any] | None = None
        """The OpenTelemetry proxy bound to the permanent proxy, and its target."""
        self.warned: set[FutureChange] = set()
        """The changes already warned."""


_process = _Process()


def _warn_once(change: FutureChange, site: CallSite) -> None:
    """Warn `change` at `site`, the line that built `Metrics`, once per process."""
    from grelmicro._warn_once import warn_once  # noqa: PLC0415

    warn_once(_process.warned, change, change.warn_at, site)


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


def _warn_auto_protocol(config: MetricsConfig, site: CallSite) -> None:
    """Warn once at `site` when `auto` exports over HTTP beside a `grpc` protocol.

    `auto` exports over HTTP whatever protocol the environment names, and
    follows it from 0.47.0.
    """
    if (
        config.exporter != "auto"
        or _resolve_exporter_type(config) != "otlp-http"
    ):
        return
    from grelmicro._deprecation import auto_otlp_protocol  # noqa: PLC0415

    change = auto_otlp_protocol(
        "Metrics", "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL"
    )
    if change is not None:
        _warn_once(change, site)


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
