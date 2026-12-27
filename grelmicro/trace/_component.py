"""Trace component for the Grelmicro app object."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from contextlib import suppress
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self

from typing_extensions import Doc

from grelmicro._config import resolve_config
from grelmicro._environment import resolve_environment
from grelmicro._unset import CallSite, call_site
from grelmicro.errors import DependencyNotFoundError
from grelmicro.trace.config import (
    TraceConfig,
    TraceExporter,
    TraceProcessor,
    TraceSampler,
)
from grelmicro.trace.errors import (
    TraceError,
)

if TYPE_CHECKING:
    from types import TracebackType

    from opentelemetry.sdk.trace import TracerProvider

    from grelmicro._deprecation import FutureChange
    from grelmicro.trace._autoinstrument import InstrumentDirective
    from grelmicro.types import Environment


_logger = logging.getLogger(__name__)


class Trace:
    """Trace component: installs an OTel `TracerProvider` for the app's lifetime.

    Registered as `micro.trace` after `Grelmicro.use(Trace(...))`. On enter,
    builds a `TracerProvider` from the resolved config and installs it as the
    process-global provider. On exit, the provider is shut down and the
    previously-installed provider (if any) is restored.

    OTel's `set_tracer_provider` refuses to override an already-installed
    provider, so `Trace` writes the process-global directly. This means a
    single process should not run two `Grelmicro` apps with `Trace`
    components concurrently: their lifecycles share one OTel global.
    Sequential apps (the common test scenario) work fine.

    Example:
        ```python
        from grelmicro import Grelmicro
        from grelmicro.trace import Trace

        micro = Grelmicro(uses=[Trace(service_name="payments-api")])

        async with micro:
            ...
        ```

    The OTLP exporters are lazy-imported when selected. Install the matching
    exporter package: `opentelemetry-exporter-otlp-proto-http` or
    `opentelemetry-exporter-otlp-proto-grpc`.

    Read more in the [Tracing](../tracing.md) docs.
    """

    kind: ClassVar[str] = "trace"
    singleton: ClassVar[bool] = True

    def __init__(  # noqa: PLR0913
        self,
        *,
        name: Annotated[
            str,
            Doc(
                """
                Registration name. `Trace` installs the process-global OTel
                tracer provider, so only one may be registered per app.
                """
            ),
        ] = "default",
        service_name: Annotated[
            str | None, Doc("Service name resource attribute.")
        ] = None,
        exporter: Annotated[
            TraceExporter | None,
            Doc("Span exporter."),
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
                From the environment, set `GREL_TRACE_BASIC_AUTH_USERNAME`
                and `GREL_TRACE_BASIC_AUTH_PASSWORD` instead.
                """
            ),
        ] = None,
        processor: Annotated[
            TraceProcessor | None,
            Doc("Span processor."),
        ] = None,
        sampler: Annotated[
            TraceSampler | None,
            Doc("Sampler."),
        ] = None,
        sample_ratio: Annotated[
            float | None, Doc("Sample ratio for `traceidratio` sampler.")
        ] = None,
        resource_attributes: Annotated[
            dict[str, str] | None, Doc("Extra resource attributes.")
        ] = None,
        instrument: Annotated[
            InstrumentDirective,
            Doc(
                """
                Auto-instrumentation selection for active providers and the
                FastAPI request spans, bound to this app's tracer provider.
                `True` (the default) instruments every active provider and
                keeps the FastAPI request spans. A missing
                `opentelemetry-instrumentation-*` package is a no-op, so a
                provider is traced once its extra is installed.

                - `False`: instrument nothing (the `@instrument` decorator
                  still works).
                - `"redis"` or `["redis", "fastapi"]`: instrument only the
                  named targets. An unknown name raises.
                - `{"redis": False}`: instrument every active target except
                  the named ones.
                """
            ),
        ] = True,
        shutdown_timeout: Annotated[
            float | None,
            Doc(
                "Maximum seconds to wait for the `TracerProvider.shutdown()` "
                "flush. On timeout the call is abandoned (the daemon "
                "shutdown thread keeps running but cannot block loop "
                "teardown), a warning is logged, and the rest of "
                "`__aexit__` proceeds. Pending spans may be dropped."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read `GREL_TRACE_*` environment variables. "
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
                "processor": processor,
                "sampler": sampler,
                "sample_ratio": sample_ratio,
                "resource_attributes": resource_attributes,
                "shutdown_timeout": shutdown_timeout,
            },
            env_load=env_load,
            instrument=instrument,
        )

    def _setup(
        self,
        *,
        name: str,
        config: TraceConfig | None,
        kwargs: dict[str, Any],
        env_load: bool | None,
        instrument: InstrumentDirective,
    ) -> None:
        """Wire the deferred configuration onto the instance."""
        self._name = name
        self._explicit_config = config
        self._kwargs = kwargs
        self._env_load = env_load
        self._instrument = instrument
        self._site: CallSite | None = call_site()
        """The line that built this `Trace`, until a start warns there."""
        self._resolved: TraceConfig | None = None
        self._provider: Any = None
        self._prior_provider: Any = None

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            TraceConfig,
            Doc(
                """
                The pre-built trace configuration.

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
        instrument: Annotated[
            InstrumentDirective,
            Doc(
                """
                Auto-instrumentation selection for active providers and the
                FastAPI request spans, as `Trace(instrument=...)` takes it.
                `True` (the default) instruments every active provider,
                `False` instruments nothing.
                """
            ),
        ] = True,
    ) -> Self:
        """Construct a `Trace` from a pre-built `TraceConfig`."""
        instance = cls.__new__(cls)
        instance._setup(  # noqa: SLF001
            name=name,
            config=config,
            kwargs={},
            env_load=None,
            instrument=instrument,
        )
        return instance

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    @property
    def instrument(self) -> InstrumentDirective:
        """Return the auto-instrumentation selection directive."""
        return self._instrument

    @property
    def config(self) -> TraceConfig:
        """Return the resolved `TraceConfig`.

        Raises:
            RuntimeError: If accessed before the component has been entered.
        """
        if self._resolved is None:
            msg = "Trace.config is only available inside `async with micro:`"
            raise RuntimeError(msg)
        return self._resolved

    @property
    def provider(self) -> TracerProvider:
        """Return the installed OTel `TracerProvider`.

        Raises:
            RuntimeError: If accessed before the component has been entered,
                or when the exporter auto-disables so no provider is installed.
        """
        if self._provider is None:
            msg = (
                "Trace.provider is only available inside `async with micro:` "
                "and only when the exporter is active. An auto-disabled Trace "
                "(default exporter with no endpoint) installs no provider."
            )
            raise RuntimeError(msg)
        return self._provider

    @property
    def active(self) -> bool:
        """Whether entering installs a `TracerProvider` for this app.

        `False` when the exporter auto-disables: the default `auto` exporter
        with no endpoint configured. An auto-disabled `Trace` is a no-op, so
        it can be registered unconditionally in dev, test, and CI.
        """
        return not self._auto_disabled()

    def owns_global_state(self) -> bool:
        """Whether entering patches the process-global tracer provider.

        Consulted by the app's single-active-app guard. An auto-disabled
        `Trace` installs nothing, so overlapping apps may each carry one.
        """
        return self.active

    def _auto_disabled(self) -> bool:
        """Return True when the exporter was left `auto` and resolves to `none`."""
        config = self._resolve()
        return (
            config.exporter == "auto"
            and _resolve_exporter_type(config) == "none"
        )

    def _resolve(self) -> TraceConfig:
        """Resolve the config once per open cycle (cleared on exit)."""
        if self._resolved is None:
            self._resolved = resolve_config(
                TraceConfig,
                explicit=self._explicit_config,
                kwargs=self._kwargs,
                env_prefix="GREL_TRACE_",
                env_load=self._env_load,
            )
        return self._resolved

    async def __aenter__(self) -> Self:
        """Build the `TracerProvider` and install it as the global provider.

        When the exporter auto-disables (default `auto` exporter, no endpoint),
        this is a true no-op: no provider is built, the process-global tracer
        provider is left untouched, and auto-instrumentation is skipped.
        """
        config = self._resolve()
        if not self.active:
            return self
        try:
            from opentelemetry import trace  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover
            raise DependencyNotFoundError(module="opentelemetry-api") from exc

        # `opentelemetry.trace.set_tracer_provider()` refuses to replace an
        # already-installed provider, so `Trace` patches the private
        # `trace._TRACER_PROVIDER` global directly. A future OTel release
        # can rename or remove this attribute; the guard below turns that
        # into a clear error rather than a silent no-op patch.
        if not hasattr(trace, "_TRACER_PROVIDER"):
            msg = (
                "opentelemetry.trace no longer exposes `_TRACER_PROVIDER`. "
                "Trace relies on this private global to override the "
                "installed provider. Pin a compatible opentelemetry-api "
                "release or open an issue against grelmicro."
            )
            raise TraceError(msg)
        self._prior_provider = trace._TRACER_PROVIDER  # noqa: SLF001
        self._provider = _build_provider(config, _declared_environment())
        change = _auto_protocol_change(config)
        if change is not None and self._site is not None:
            change.warn_at(self._site)
            self._site = None
        trace._TRACER_PROVIDER = self._provider  # noqa: SLF001
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Shut down the provider and restore the prior global provider.

        `TracerProvider.shutdown()` blocks while the batch span processor
        flushes. A slow or broken exporter must not hang application
        shutdown, so the call runs in a daemon thread bounded by
        `shutdown_timeout`. The daemon thread sidesteps the default
        executor: if the timeout fires, the abandoned thread does not
        keep the asyncio loop alive on close, and is reaped at process
        exit. On timeout a warning is logged and the global provider is
        restored regardless.
        """
        if self._provider is None:
            # Auto-disabled on enter: nothing was installed, nothing to undo.
            self._resolved = None
            self._prior_provider = None
            return None

        from opentelemetry import trace  # noqa: PLC0415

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
                        "TracerProvider.shutdown timed out after %ss; "
                        "spans may be dropped.",
                        timeout,
                    )
        finally:
            trace._TRACER_PROVIDER = self._prior_provider  # noqa: SLF001
            self._provider = None
            self._prior_provider = None
            self._resolved = None
        return None


async def _run_with_timeout(fn: Any, timeout: float) -> bool:  # noqa: ANN401, ASYNC109
    """Run a blocking `fn()` in a daemon thread, bounded by `timeout`.

    Returns `True` when the call completed in time, `False` on timeout.
    Exceptions raised by `fn` are captured and logged as a warning so
    they do not surface through Python's unhandled-exception hook from
    a background thread. The thread is a daemon so an abandoned-on-
    timeout shutdown call cannot block the asyncio loop's default-
    executor teardown or process exit. The wait runs on the event loop,
    so a busy default executor does not delay it.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()
    captured: list[Exception] = []

    def _settle() -> None:
        if not done.done():
            done.set_result(None)

    def _runner() -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            captured.append(exc)
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(_settle)

    threading.Thread(target=_runner, daemon=True).start()
    try:
        async with asyncio.timeout(timeout):
            await done
    except TimeoutError:
        return False
    if captured:
        _logger.warning(
            "TracerProvider.shutdown raised an exception; spans may be dropped",
            exc_info=captured[0],
        )
    return True


def _declared_environment() -> Environment | None:
    """Return the tier the active app declares, or `None`.

    `Trace` opens inside `async with micro:`, so the app is resolvable. A
    `Trace` opened on its own reads `GREL_ENVIRONMENT` directly.
    """
    from grelmicro._app import Grelmicro, NoActiveAppError  # noqa: PLC0415

    try:
        return Grelmicro.current().environment
    except NoActiveAppError:
        return resolve_environment(None)


def _build_provider(
    config: TraceConfig, environment: Environment | None = None
) -> Any:  # noqa: ANN401
    """Build a `TracerProvider` from a `TraceConfig`.

    A declared environment becomes the `deployment.environment.name` resource
    attribute. Passing it after the detectors is what makes it win over an
    `OTEL_RESOURCE_ATTRIBUTES` that says otherwise, so the tier that gates the
    backend check is the tier every span reports.
    """
    try:
        from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
        from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
        from opentelemetry.sdk.trace.export import (  # noqa: PLC0415
            BatchSpanProcessor,
            SimpleSpanProcessor,
        )
        from opentelemetry.sdk.trace.sampling import (  # noqa: PLC0415
            ALWAYS_OFF,
            ALWAYS_ON,
            ParentBased,
            Sampler,
            TraceIdRatioBased,
        )
    except ImportError as exc:  # pragma: no cover
        raise DependencyNotFoundError(module="opentelemetry-sdk") from exc

    resource_attrs: dict[str, Any] = dict(config.resource_attributes)
    if config.service_name is not None:
        resource_attrs["service.name"] = config.service_name
    if environment is not None:
        resource_attrs.setdefault("deployment.environment.name", environment)
    resource = Resource.create(resource_attrs) if resource_attrs else None

    sampler: Sampler
    if config.sampler == "always_on":
        sampler = ALWAYS_ON
    elif config.sampler == "always_off":
        sampler = ALWAYS_OFF
    elif config.sampler == "traceidratio":
        sampler = TraceIdRatioBased(config.sample_ratio)
    else:
        sampler = ParentBased(ALWAYS_ON)

    provider = TracerProvider(resource=resource, sampler=sampler)

    exporter_type = _resolve_exporter_type(config)
    if exporter_type != "none":
        exporter = _build_exporter(config, exporter_type)
        processor_cls = (
            BatchSpanProcessor
            if config.processor == "batch"
            else SimpleSpanProcessor
        )
        provider.add_span_processor(processor_cls(exporter))

    return provider


def _auto_protocol_change(config: TraceConfig) -> FutureChange | None:
    """Return the 0.47 change for `auto` beside a `grpc` OTLP protocol, if any.

    `auto` exports over HTTP whatever protocol the environment names, and
    follows it from 0.47.0.
    """
    if (
        config.exporter != "auto"
        or _resolve_exporter_type(config) != "otlp-http"
    ):
        return None
    from grelmicro._deprecation import auto_otlp_protocol  # noqa: PLC0415

    return auto_otlp_protocol("Trace", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")


def _resolve_exporter_type(config: TraceConfig) -> TraceExporter:
    """Resolve the `auto` exporter against the configured endpoint.

    `auto` becomes `otlp-http` when an endpoint is resolvable (the
    `endpoint` field, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, or
    `OTEL_EXPORTER_OTLP_ENDPOINT`) and `none` otherwise. Any explicit
    exporter is returned unchanged.
    """
    if config.exporter != "auto":
        return config.exporter
    endpoint_configured = (
        config.endpoint is not None
        or bool(os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"))
        or bool(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    )
    if endpoint_configured:
        return "otlp-http"
    return "none"


def _build_exporter(
    config: TraceConfig,
    exporter_type: TraceExporter,
) -> Any:  # noqa: ANN401
    """Build a span exporter for the resolved exporter type."""
    if exporter_type == "console":
        from opentelemetry.sdk.trace.export import (  # noqa: PLC0415
            ConsoleSpanExporter,
        )

        return ConsoleSpanExporter()

    if exporter_type == "otlp-http":  # pragma: no cover
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
                OTLPSpanExporter,
            )
        except ImportError as exc:
            raise DependencyNotFoundError(
                module="opentelemetry-exporter-otlp-proto-http"
            ) from exc
        return OTLPSpanExporter(**_exporter_kwargs(config))

    try:
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (  # noqa: PLC0415
            OTLPSpanExporter as GrpcOTLPSpanExporter,
        )
    except ImportError as exc:  # pragma: no cover
        raise DependencyNotFoundError(
            module="opentelemetry-exporter-otlp-proto-grpc"
        ) from exc
    return GrpcOTLPSpanExporter(**_exporter_kwargs(config))


def _exporter_kwargs(config: TraceConfig) -> dict[str, Any]:
    """Build the shared `endpoint`/`headers` kwargs for the OTLP exporters.

    Merges any configured Basic-auth credentials into the headers as an
    `Authorization: Basic` value, so the credentials ride on the exporter
    rather than the env-parsed `OTEL_EXPORTER_OTLP_HEADERS`. Header names
    are lowercase, the only form gRPC metadata accepts.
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
        headers["authorization"] = authorization
    if headers:
        kwargs["headers"] = headers
    return kwargs
