"""Tests for the `Trace` component (Grelmicro app integration)."""

from __future__ import annotations

import asyncio
import threading
import time
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from pydantic import ValidationError

from grelmicro import Component, ComponentAlreadyRegisteredError, Grelmicro
from grelmicro.errors import MultipleActiveAppsError, SettingsValidationError
from grelmicro.trace import (
    Trace,
    TraceConfig,
)
from grelmicro.trace._component import (
    _build_exporter,
    _declared_environment,
    _exporter_kwargs,
    _resolve_exporter_type,
    _run_with_timeout,
)
from grelmicro.trace.errors import (
    TraceError,
)


def test_tracing_config_accepts_case_insensitive_enums() -> None:
    """Enum fields accept any-case strings via `_missing_`."""
    config = TraceConfig.model_validate(
        {"exporter": "NONE", "sampler": "ALWAYS_OFF"}
    )
    assert config.exporter == "none"
    assert config.sampler == "always_off"


def test_tracing_config_rejects_unknown_enum_value() -> None:
    """Enum fields reject values that no member matches."""
    with pytest.raises(ValueError, match="exporter"):
        TraceConfig.model_validate({"exporter": "bogus"})


def test_tracing_config_rejects_none_for_enum() -> None:
    """`None` does not silently resolve to `"none"`."""
    with pytest.raises(ValueError, match="exporter"):
        TraceConfig.model_validate({"exporter": None})


def test_trace_satisfies_component_protocol() -> None:
    """`Trace` is a runtime-checkable `Component`."""
    assert isinstance(Trace(exporter="none"), Component)


def test_trace_default_kind_and_name() -> None:
    """Default kind is `trace` and default name is `default`."""
    trace = Trace(exporter="none")
    assert trace.kind == "trace"
    assert trace.name == "default"


def test_trace_is_singleton() -> None:
    """`Trace` installs the global tracer provider, so a second one is refused."""
    with pytest.raises(ComponentAlreadyRegisteredError, match="singleton"):
        Grelmicro(
            uses=[
                Trace(exporter="none"),
                Trace(exporter="none", name="audit"),
            ]
        )


def test_trace_name_is_read_only() -> None:
    """`Trace.name` is a read-only property."""
    trace = Trace(exporter="none")
    with pytest.raises(AttributeError):
        trace.name = "other"  # ty: ignore[invalid-assignment]


def test_trace_config_unavailable_before_enter() -> None:
    """`Trace.config` raises before the component has been entered."""
    trace = Trace(exporter="none")
    with pytest.raises(RuntimeError, match="only available inside"):
        _ = trace.config


async def test_trace_installs_provider_on_enter() -> None:
    """Entering the app installs a TracerProvider as the global provider."""
    prior = otel_trace.get_tracer_provider()
    micro = Grelmicro(
        uses=[
            Trace(
                exporter="none",
                service_name="test-svc",
            )
        ]
    )
    async with micro:
        installed = otel_trace.get_tracer_provider()
        assert isinstance(installed, TracerProvider)
        assert micro.trace.provider is installed
    assert otel_trace.get_tracer_provider() is prior


async def test_trace_accepts_prebuilt_config() -> None:
    """`Trace.from_config(...)` uses the pre-built `TraceConfig` as-is."""
    config = TraceConfig(exporter="none", service_name="payments")
    micro = Grelmicro(uses=[Trace.from_config(config)])
    async with micro:
        assert micro.trace.config is config


def test_trace_from_config_keeps_config_and_default_name() -> None:
    """`Trace.from_config(cfg)` keeps the config and defaults the name."""
    config = TraceConfig(exporter="none", service_name="payments")
    trace = Trace.from_config(config)
    assert trace._explicit_config is config
    assert trace.name == "default"


def test_trace_from_config_keeps_name() -> None:
    """`Trace.from_config(..., name=...)` keeps the registration name."""
    config = TraceConfig(exporter="none")
    trace = Trace.from_config(config, name="audit")
    assert trace.name == "audit"


def test_trace_from_config_instrument_given_is_kept() -> None:
    """`Trace.from_config(..., instrument=...)` keeps the selection."""
    # Arrange
    config = TraceConfig(exporter="none")

    # Act
    trace = Trace.from_config(config, instrument=["redis"])

    # Assert
    assert trace.instrument == ["redis"]


def test_trace_from_config_instrument_omitted_instruments_everything() -> None:
    """`Trace.from_config(cfg)` instruments every active target."""
    # Arrange
    config = TraceConfig(exporter="none")

    # Act
    trace = Trace.from_config(config)

    # Assert
    assert trace.instrument is True


def test_trace_provider_unavailable_before_enter() -> None:
    """`Trace.provider` raises before the component has been entered."""
    trace = Trace(exporter="none")
    with pytest.raises(RuntimeError, match="only available inside"):
        _ = trace.provider


async def test_trace_console_exporter() -> None:
    """`exporter=console` builds a console exporter pipeline."""
    micro = Grelmicro(uses=[Trace(exporter="console")])
    async with micro:
        assert isinstance(micro.trace.provider, TracerProvider)


async def test_trace_always_off_sampler() -> None:
    """`sampler=always_off` drops all spans."""
    micro = Grelmicro(
        uses=[
            Trace(
                exporter="none",
                sampler="always_off",
            )
        ]
    )
    async with micro:
        assert micro.trace.config.sampler == "always_off"


async def test_trace_always_on_sampler() -> None:
    """`sampler=always_on` keeps all spans."""
    micro = Grelmicro(
        uses=[
            Trace(
                exporter="none",
                sampler="always_on",
            )
        ]
    )
    async with micro:
        assert micro.trace.config.sampler == "always_on"


async def test_trace_sampler_ratio() -> None:
    """`sampler=traceidratio` builds a TraceIdRatioBased sampler."""
    micro = Grelmicro(
        uses=[
            Trace(
                exporter="none",
                sampler="traceidratio",
                sample_ratio=0.25,
            )
        ]
    )
    async with micro:
        assert micro.trace.config.sample_ratio == 0.25  # noqa: PLR2004


async def test_trace_shutdown_timeout_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A slow `TracerProvider.shutdown()` is bounded by `shutdown_timeout`.

    Real path: the daemon thread keeps running past the timeout but does
    not block the asyncio loop's executor teardown (verified by this
    test exiting cleanly without the timeout-on-teardown error).
    """
    import time  # noqa: PLC0415

    caplog.set_level("WARNING", logger="grelmicro.trace._component")

    micro = Grelmicro(
        uses=[
            Trace(
                exporter="none",
                service_name="slow-svc",
                shutdown_timeout=0.05,
            )
        ]
    )
    async with micro:
        provider = micro.trace.provider
        # Replace shutdown with a sleep that outlives the configured
        # timeout. The daemon-thread wrapper means this is safe.
        provider.shutdown = lambda: time.sleep(0.3)

    assert any(
        "TracerProvider.shutdown timed out" in record.message
        for record in caplog.records
    )


async def test_trace_shutdown_exception_logged_not_propagated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raise from `TracerProvider.shutdown` is captured and logged."""
    caplog.set_level("WARNING", logger="grelmicro.trace._component")

    def _raise() -> None:
        msg = "exporter broken"
        raise RuntimeError(msg)

    micro = Grelmicro(uses=[Trace(exporter="none")])
    async with micro:
        micro.trace.provider.shutdown = _raise

    assert any(
        "TracerProvider.shutdown raised an exception" in record.message
        and isinstance(record.exc_info, tuple)
        and isinstance(record.exc_info[1], RuntimeError)
        for record in caplog.records
    )


async def test_trace_raises_when_private_otel_global_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A future OTel that drops `_TRACER_PROVIDER` surfaces a clear error."""
    monkeypatch.delattr(otel_trace, "_TRACER_PROVIDER", raising=False)
    micro = Grelmicro(uses=[Trace(exporter="none")])
    with pytest.raises(TraceError, match="_TRACER_PROVIDER"):
        async with micro:
            pass


async def test_trace_invalid_env_config_raises_settings_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invalid env config raises a catchable `SettingsValidationError`."""
    monkeypatch.setenv("GREL_TRACE_EXPORTER", "bogus")
    micro = Grelmicro(uses=[Trace(env_load=True)])
    with pytest.raises(SettingsValidationError) as exc_info:
        async with micro:
            pass
    assert isinstance(exc_info.value, SettingsValidationError)


def test_exporter_defaults_to_auto() -> None:
    """The exporter field defaults to `auto`."""
    assert TraceConfig().exporter == "auto"


def test_auto_exporter_resolves_none_without_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`auto` becomes `none` when no endpoint is configured."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    assert _resolve_exporter_type(TraceConfig()) == "none"


def test_auto_exporter_resolves_otlp_http_with_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`auto` becomes `otlp-http` when the endpoint field is set."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    config = TraceConfig(endpoint="https://obs.example.com/v1/traces")
    assert _resolve_exporter_type(config) == "otlp-http"


@pytest.mark.parametrize(
    "env_var",
    ["OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"],
)
def test_auto_exporter_resolves_otlp_http_with_otel_env(
    env_var: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`auto` honours the standard OTEL endpoint env vars."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    monkeypatch.setenv(env_var, "https://obs.example.com")
    assert _resolve_exporter_type(TraceConfig()) == "otlp-http"


def test_explicit_exporter_unchanged_without_endpoint() -> None:
    """An explicit exporter is never downgraded by auto-resolution."""
    config = TraceConfig(exporter="console")
    assert _resolve_exporter_type(config) == "console"


async def test_auto_exporter_enters_inert_without_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default `Trace()` is a no-op: no provider installed, global untouched."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    prior = otel_trace.get_tracer_provider()
    micro = Grelmicro(uses=[Trace(service_name="orders")])
    async with micro:
        assert micro.trace.config.exporter == "auto"
        assert micro.trace.active is False
        assert otel_trace.get_tracer_provider() is prior
    assert otel_trace.get_tracer_provider() is prior


async def test_auto_disabled_provider_access_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`Trace.provider` reports the auto-disabled state clearly."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    micro = Grelmicro(uses=[Trace()])
    async with micro:
        with pytest.raises(RuntimeError, match="auto-disabled"):
            _ = micro.trace.provider


async def test_auto_disabled_traces_allow_overlapping_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-disabled `Trace` owns no global state, so two apps overlap freely."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    async with Grelmicro(uses=[Trace()]), Grelmicro(uses=[Trace()]):
        pass  # no MultipleActiveAppsError


async def test_active_trace_still_blocks_second_app() -> None:
    """An active `Trace` (explicit exporter) still blocks an overlapping app."""
    async with Grelmicro(uses=[Trace(exporter="console")]):
        with pytest.raises(MultipleActiveAppsError):
            async with Grelmicro(uses=[Trace(exporter="console")]):
                pass


async def test_explicit_none_still_installs_provider() -> None:
    """Explicit `exporter=none` keeps installing a provider (stays active)."""
    micro = Grelmicro(uses=[Trace(exporter="none")])
    async with micro:
        assert micro.trace.active is True
        assert isinstance(micro.trace.provider, TracerProvider)


def test_basic_auth_header_is_base64_encoded() -> None:
    """`authorization_header` encodes `username:password` per RFC 7617."""
    config = TraceConfig(
        basic_auth_username="me@example.com", basic_auth_password="s3cret"
    )
    expected = b64encode(b"me@example.com:s3cret").decode("ascii")
    assert config.authorization_header == f"Basic {expected}"


def test_basic_auth_header_none_when_unset() -> None:
    """`authorization_header` is `None` without credentials."""
    assert TraceConfig().authorization_header is None


@pytest.mark.parametrize(
    "field",
    ["basic_auth_username", "basic_auth_password"],
)
def test_basic_auth_requires_both_fields(field: str) -> None:
    """Username and password must be set together."""
    with pytest.raises(ValueError, match="must be set together"):
        TraceConfig.model_validate({field: "value"})


def test_basic_auth_conflicts_with_authorization_header() -> None:
    """`basic_auth` plus an explicit Authorization header is rejected."""
    with pytest.raises(ValueError, match="Authorization header"):
        TraceConfig(
            basic_auth_username="me",
            basic_auth_password="secret",
            headers={"authorization": "Bearer abc"},
        )


def test_exporter_kwargs_injects_authorization() -> None:
    """`_exporter_kwargs` attaches the Basic header alongside other headers."""
    config = TraceConfig(
        endpoint="https://obs.example.com/v1/traces",
        headers={"X-Org": "default"},
        basic_auth_username="me",
        basic_auth_password="secret",
    )
    kwargs = _exporter_kwargs(config)
    assert kwargs["endpoint"] == "https://obs.example.com/v1/traces"
    assert kwargs["headers"]["x-org"] == "default"
    assert kwargs["headers"]["authorization"].startswith("Basic ")


def test_exporter_header_names_are_lowercase_for_every_exporter() -> None:
    """Every header name is lowercase for the HTTP and gRPC exporters alike."""
    config = TraceConfig(
        endpoint="https://obs.example.com/v1/traces",
        headers={"X-Org": "default", "X-Tenant-ID": "eu"},
        basic_auth_username="me",
        basic_auth_password="secret",
    )

    names = list(_exporter_kwargs(config)["headers"])

    assert sorted(names) == ["authorization", "x-org", "x-tenant-id"]


def test_grpc_exporter_sends_every_header_name_in_lowercase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gRPC exporter gets lowercase metadata keys, as gRPC requires."""
    from opentelemetry.exporter.otlp.proto.grpc import (  # noqa: PLC0415
        trace_exporter,
    )

    seen: dict[str, Any] = {}

    def capture(**kwargs: Any) -> object:  # noqa: ANN401
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", capture)
    config = TraceConfig(
        endpoint="https://obs.example.com:4317",
        headers={"X-Org": "default"},
        basic_auth_username="me",
        basic_auth_password="secret",
    )

    _build_exporter(config, "otlp-grpc")

    assert set(seen["headers"]) == {"x-org", "authorization"}
    assert seen["headers"]["authorization"].startswith("Basic ")


def test_grpc_exporter_without_headers_gets_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gRPC exporter gets no `headers` when none are configured."""
    from opentelemetry.exporter.otlp.proto.grpc import (  # noqa: PLC0415
        trace_exporter,
    )

    seen: dict[str, Any] = {}

    def capture(**kwargs: Any) -> object:  # noqa: ANN401
        seen.update(kwargs)
        return object()

    monkeypatch.setattr(trace_exporter, "OTLPSpanExporter", capture)

    _build_exporter(TraceConfig(), "otlp-grpc")

    assert "headers" not in seen


def test_exporter_kwargs_empty_without_endpoint_or_headers() -> None:
    """`_exporter_kwargs` is empty when nothing is configured."""
    assert _exporter_kwargs(TraceConfig()) == {}


def test_trace_basic_auth_kwarg_splits_into_fields() -> None:
    """`Trace(basic_auth=(u, p))` maps onto the two config fields."""
    trace = Trace(exporter="none", basic_auth=("me", "secret"))
    assert trace._kwargs["basic_auth_username"] == "me"
    assert trace._kwargs["basic_auth_password"] == "secret"


def test_trace_basic_auth_rejects_non_pair() -> None:
    """`Trace(basic_auth=...)` requires a 2-tuple."""
    with pytest.raises(TypeError, match="username, password"):
        Trace(basic_auth=("only",))  # ty: ignore[invalid-argument-type]


async def test_trace_basic_auth_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Credentials resolve from `GREL_TRACE_BASIC_AUTH_*`."""
    monkeypatch.setenv("GREL_TRACE_BASIC_AUTH_USERNAME", "me@example.com")
    monkeypatch.setenv("GREL_TRACE_BASIC_AUTH_PASSWORD", "s3cret")
    micro = Grelmicro(uses=[Trace(exporter="none", env_load=True)])
    async with micro:
        assert micro.trace.config.basic_auth_username == "me@example.com"
        password = micro.trace.config.basic_auth_password
        assert password is not None
        assert password.get_secret_value() == "s3cret"


def test_endpoint_repr_redacts_embedded_credentials() -> None:
    """An endpoint carrying userinfo credentials is displayed redacted."""
    config = TraceConfig(endpoint="https://usr:s3cret@otlp.example.com/v1")

    assert "s3cret" not in repr(config)
    assert "s3cret" not in config.model_dump_json()
    assert "s3cret" not in repr(config.model_dump())


def test_endpoint_without_credentials_stays_readable() -> None:
    """An ordinary endpoint is displayed in full."""
    config = TraceConfig(endpoint="http://otel-collector:4318")

    assert "otel-collector:4318" in repr(config)


def test_endpoint_accepts_scheme_less_host_port() -> None:
    """The OTLP gRPC `host:port` form is still accepted."""
    config = TraceConfig(endpoint="otel-collector:4317")

    assert config.endpoint is not None
    assert config.endpoint.get_secret_value() == "otel-collector:4317"


def test_headers_never_expose_their_values() -> None:
    """Header values carry API keys, so they are masked everywhere."""
    config = TraceConfig(headers={"api-key": "s3cret"})

    assert "s3cret" not in repr(config)
    assert "s3cret" not in config.model_dump_json()
    assert "s3cret" not in repr(config.model_dump())
    assert config.headers["api-key"].get_secret_value() == "s3cret"


def test_endpoint_scheme_less_userinfo_is_redacted() -> None:
    """A scheme-less endpoint carrying credentials is still redacted."""
    config = TraceConfig(endpoint="usr:s3cret@collector:4317")

    assert "s3cret" not in repr(config)
    assert "s3cret" not in config.model_dump_json()


def test_endpoint_is_not_normalized_for_display() -> None:
    """An endpoint with nothing to redact is displayed exactly as given."""
    config = TraceConfig(endpoint="http://otel-collector:4318")

    assert str(config.endpoint) == "http://otel-collector:4318"


def test_invalid_value_does_not_echo_the_credential() -> None:
    """A rejected field reports the failure without the input."""
    with pytest.raises(ValidationError) as excinfo:
        TraceConfig(sample_ratio=-1, endpoint="https://usr:s3cret@collector")

    assert "s3cret" not in str(excinfo.value)


async def test_declared_environment_becomes_a_resource_attribute() -> None:
    """The tier that gates the backend check names the tier in every span."""
    micro = Grelmicro(
        uses=[Trace(exporter="none")],
        environment="staging",
    )

    async with micro:
        resource = micro.trace.provider.resource
        assert resource.attributes["deployment.environment.name"] == "staging"


async def test_an_undeclared_environment_writes_no_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no tier declared, the OTel env detector is left to answer."""
    monkeypatch.delenv("GREL_ENVIRONMENT", raising=False)
    micro = Grelmicro(uses=[Trace(exporter="none")])

    async with micro:
        resource = micro.trace.provider.resource
        assert "deployment.environment.name" not in resource.attributes


def test_the_environment_is_read_without_an_active_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `Trace` opened on its own still reads `GREL_ENVIRONMENT`."""
    monkeypatch.setenv("GREL_ENVIRONMENT", "production")
    assert _declared_environment() == "production"


async def test_shutdown_wait_ignores_a_busy_default_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounded shutdown wait returns on time while the default executor is busy."""
    # Arrange
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    run_in_executor = loop.run_in_executor

    def on_the_busy_pool(pool: Any, fn: Any, *args: Any) -> Any:  # noqa: ANN401
        return run_in_executor(pool or executor, fn, *args)

    monkeypatch.setattr(loop, "run_in_executor", on_the_busy_pool)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait, 5)
    started = time.monotonic()

    # Act
    finished = await _run_with_timeout(lambda: None, 0.1)

    # Assert
    elapsed = time.monotonic() - started
    release.set()
    await busy
    executor.shutdown()
    assert finished is True
    assert elapsed < 0.5  # noqa: PLR2004


async def test_shutdown_wait_times_out_on_a_stuck_call() -> None:
    """The bounded shutdown wait gives up after its timeout."""
    # Arrange
    release = threading.Event()

    # Act
    finished = await _run_with_timeout(lambda: release.wait(5), 0.05)

    # Assert
    release.set()
    assert finished is False
