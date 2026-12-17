"""Where each configuration value came from (#664).

Covers the source recorded per field when a config resolves, the values that
were set and not applied, what a live reload and a code `reconfigure` record,
the report `micro.describe_config()` builds from them, and the masking rule
on every way of printing it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
import os
import pickle
import warnings
from datetime import timedelta
from importlib.metadata import PackageNotFoundError
from typing import TYPE_CHECKING, Annotated, Any, Literal

import pytest
from pydantic import AnyUrl, BaseModel, SecretBytes, SecretStr
from pydantic_core import to_jsonable_python

from grelmicro import Grelmicro
from grelmicro import _config as config_module
from grelmicro._config import (
    FieldSource,
    Reconfigurable,
    Unapplied,
    config_sources,
    env_fallback,
    environ_value,
    reconfigure_all,
    resolve_config,
    sources_for,
)
from grelmicro._config_report import instance_report
from grelmicro._describe import _config_of as describe_config_of
from grelmicro._redact import MAX_DEPTH
from grelmicro.config import ExternalConfig
from grelmicro.coordination.lock import Lock, LockConfig
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.describe import ConfigReport, FieldReport, InstanceReport
from grelmicro.errors import EnvLoadOffWarning
from grelmicro.health import HealthChecks
from grelmicro.http import OpsServer
from grelmicro.metrics import Metrics
from grelmicro.providers._base import Provider
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.redis import RedisProvider
from grelmicro.providers.valkey import ValkeyProvider
from grelmicro.resilience import (
    ExponentialBackoff,
    Fallback,
    RateLimiter,
    Retry,
    Shield,
    Timeout,
    TimeoutConfig,
)
from grelmicro.resilience.fallback import (
    _default_variables as default_variables,
)
from grelmicro.security.jwt import JWTKey
from grelmicro.task import Tasks
from grelmicro.trace import Trace
from grelmicro.types import SecretUrl
from tests._live_patterns import only_patterns

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

_PASSWORD = "hunter2-do-not-print"
_HEADER = "Bearer hdr-do-not-print"
_KEY = "hmac-key-material-do-not-print-0123456789abcdef"
_URL_PASSWORD = "urlpass-do-not-print"
_FILE_VALUE = "from-the-secret-mount"
_TIMEOUT = 2.0
_ATTEMPTS = 3
_LIMIT = 10
_ENV_FIELDS = 2
_TWINS = 2
_SECRETS = (
    _PASSWORD,
    _HEADER,
    _KEY,
    _URL_PASSWORD,
    _FILE_VALUE,
)


def _lock(
    name: str,
    *,
    lease_duration: int | None = None,
    env_load: bool | None = None,
) -> Lock:
    return Lock(
        name,
        backend=MemoryLockAdapter(),
        lease_duration=lease_duration,
        env_load=env_load,
    )


def _source(component: Any, field: str) -> FieldSource:  # noqa: ANN401
    config = component._config
    sources = sources_for(component, config)
    assert sources is not None
    return sources.of(field)


# --- Recorded at construction -------------------------------------------


def test_a_keyword_argument_is_recorded_as_keyword() -> None:
    """A field passed in code reports `keyword`."""
    # Act
    lock = _lock("kw", lease_duration=30)

    # Assert
    assert _source(lock, "lease_duration") == FieldSource("keyword")


def test_a_field_left_out_reports_its_default() -> None:
    """A field nothing supplied reports `default`."""
    # Act
    lock = _lock("plain")

    # Assert
    assert _source(lock, "retry_interval") == FieldSource("default")


def test_an_instance_variable_is_recorded_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field read from the environment names the exact variable."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_CART_LEASE_DURATION", "120")

    # Act
    lock = _lock("cart")

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=120)
    assert _source(lock, "lease_duration") == FieldSource(
        "env", variable="GREL_LOCK_CART_LEASE_DURATION"
    )


def test_a_kind_variable_is_recorded_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kind address fills an instance and is named as the kind address."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")

    # Act
    lock = _lock("kindonly")

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=90)
    assert _source(lock, "lease_duration") == FieldSource(
        "env", variable="GREL_LOCK_LEASE_DURATION"
    )


def test_an_outranked_kind_variable_is_unapplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The instance address wins, and the kind address is listed as outranked."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_CART_LEASE_DURATION", "120")
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")

    # Act
    lock = _lock("cart")

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=120)
    assert _source(lock, "lease_duration") == FieldSource(
        "env",
        variable="GREL_LOCK_CART_LEASE_DURATION",
        unapplied=(Unapplied("GREL_LOCK_LEASE_DURATION", "outranked", "env"),),
    )


def test_an_app_wide_variable_is_recorded_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`GREL_TIMEZONE` fills a field and is named as the app-wide variable."""
    # Arrange
    monkeypatch.setenv("GREL_TIMEZONE", "Europe/Zurich")

    # Act
    tasks = Tasks()

    # Assert
    assert _source(tasks, "timezone") == FieldSource(
        "env", variable="GREL_TIMEZONE"
    )


def test_a_variable_beaten_by_a_keyword_is_unapplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword wins, and every set variable of the field is listed."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_CHECKOUT_LEASE_DURATION", "120")
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")

    # Act
    lock = _lock("checkout", lease_duration=30)

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=30)
    assert _source(lock, "lease_duration") == FieldSource(
        "keyword",
        unapplied=(
            Unapplied("GREL_LOCK_CHECKOUT_LEASE_DURATION", "keyword", "env"),
            Unapplied("GREL_LOCK_LEASE_DURATION", "keyword", "env"),
        ),
    )


def test_a_variable_is_matched_in_any_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lowercase variable is read, and reported as it is spelled."""
    # Arrange
    monkeypatch.setenv("grel_lock_lower_lease_duration", "45")

    # Act
    lock = _lock("lower")

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=45)
    assert _source(lock, "lease_duration") == FieldSource(
        "env", variable="grel_lock_lower_lease_duration"
    )


def test_a_variable_under_the_gate_is_unapplied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `GREL_ENV_LOAD=0` the default applies and the variable is listed."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_LOCK_GATED_LEASE_DURATION", "120")

    # Act
    with pytest.warns(EnvLoadOffWarning):
        lock = _lock("gated")

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=60)
    assert _source(lock, "lease_duration") == FieldSource(
        "default",
        unapplied=(
            Unapplied("GREL_LOCK_GATED_LEASE_DURATION", "env-load-off", "env"),
        ),
    )


def test_a_variable_already_reported_is_still_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The warning fires once per process, the listing on every construction."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_LOCK_TWICE_LEASE_DURATION", "120")
    with pytest.warns(EnvLoadOffWarning):
        _lock("twice")

    # Act
    second = _lock("twice")

    # Assert
    assert _source(second, "lease_duration").unapplied == (
        Unapplied("GREL_LOCK_TWICE_LEASE_DURATION", "env-load-off", "env"),
    )


def _count_environment_scans(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count each walk over every variable of the environment from now on."""
    scans = [0]
    walk = type(os.environ).__iter__

    def counted(environ: Any) -> Iterator[str]:  # noqa: ANN401
        scans[0] += 1
        return walk(environ)

    monkeypatch.setattr(type(os.environ), "__iter__", counted)
    return scans


def test_the_gate_walks_the_environment_once_however_many_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the environment off, a construction never scans it per field."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("grel_lock_scanned_lease_duration", "120")
    _lock("scanwarm")
    scans = _count_environment_scans(monkeypatch)

    # Act
    lock = _lock("scanned")

    # Assert
    assert scans[0] <= 1
    assert _source(lock, "lease_duration").unapplied == (
        Unapplied("grel_lock_scanned_lease_duration", "env-load-off", "env"),
    )


def test_the_default_variables_of_a_fallback_walk_the_environment_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Looking up the `default` variables never scans the environment per name."""
    # Arrange
    monkeypatch.setenv("grel_fallback_default", "[]")
    default_variables("GREL_FALLBACK_SCANWARM_", "GREL_FALLBACK_")
    scans = _count_environment_scans(monkeypatch)

    # Act
    names = default_variables("GREL_FALLBACK_SCANNED_", "GREL_FALLBACK_")

    # Assert
    assert scans[0] <= 1
    assert names == ["grel_fallback_default"]
    assert default_variables("GREL_FALLBACK_", None) == names


def test_a_variable_set_after_a_lookup_is_found_in_any_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup in any case sees the environment as it is now."""
    # Arrange
    monkeypatch.delenv("GREL_SCAN_LATE", raising=False)
    before = environ_value("GREL_SCAN_LATE")
    monkeypatch.setenv("grel_scan_late", "1")

    # Act
    found = environ_value("GREL_SCAN_LATE")
    monkeypatch.setenv("grel_scan_late", "2")
    changed = environ_value("GREL_SCAN_LATE")
    monkeypatch.setenv("GREL_SCAN_LATE", "3")
    exact = environ_value("GREL_SCAN_LATE")
    monkeypatch.delenv("grel_scan_late")
    monkeypatch.delenv("GREL_SCAN_LATE")

    # Assert
    assert before is None
    assert found == "1"
    assert changed == "2"
    assert exact == "3"
    assert environ_value("GREL_SCAN_LATE") is None


def test_an_environment_of_another_type_is_read_on_every_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replaced `os.environ` is still read, in any case, as it is now."""
    # Arrange
    replaced = {"grel_scan_other": "1"}
    monkeypatch.setattr(os, "environ", replaced)

    # Act
    found = environ_value("GREL_SCAN_OTHER")
    replaced["grel_scan_other"] = "2"

    # Assert
    assert found == "1"
    assert environ_value("GREL_SCAN_OTHER") == "2"


def test_a_variable_is_reported_as_it_is_spelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The variable a report names is the one the environment holds, in its case."""
    # Arrange
    monkeypatch.setenv("grel_lock_spelled_lease_duration", "120")
    monkeypatch.setenv("Grel_Lock_Lease_Duration", "90")

    # Act
    read = _lock("spelled")
    passed = _lock("spelled", lease_duration=30)
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    off = _lock("spelled")

    # Assert
    assert read.config.lease_duration == timedelta(seconds=120)
    assert _source(read, "lease_duration") == FieldSource(
        "env",
        variable="grel_lock_spelled_lease_duration",
        unapplied=(Unapplied("Grel_Lock_Lease_Duration", "outranked", "env"),),
    )
    assert _source(passed, "lease_duration").unapplied == (
        Unapplied("grel_lock_spelled_lease_duration", "keyword", "env"),
        Unapplied("Grel_Lock_Lease_Duration", "keyword", "env"),
    )
    assert _source(off, "lease_duration").unapplied == (
        Unapplied("grel_lock_spelled_lease_duration", "env-load-off", "env"),
        Unapplied("Grel_Lock_Lease_Duration", "env-load-off", "env"),
    )


def test_a_provider_variable_is_reported_as_it_is_spelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider names the variable it read in the case the environment has."""
    # Arrange
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("redis_url", "redis://localhost:6379/0")

    # Act
    provider = RedisProvider()

    # Assert
    assert provider._sources["url"].variable == "redis_url"


def test_a_default_variable_in_another_case_stays_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a `default` variable in its exact name is read as JSON."""
    # Arrange
    monkeypatch.setenv("grel_fallback_lowercase_default", "123")
    monkeypatch.setenv("Grel_Fallback_DEFAULT", "[1, 2]")
    monkeypatch.setenv("GREL_FALLBACK_EXACTCASE_DEFAULT", "123")

    # Act
    lower = Fallback("lowercase", when=ValueError)
    kind = Fallback("mixedcase", when=ValueError)
    exact = Fallback("exactcase", when=ValueError)

    # Assert
    assert lower.config.default == "123"
    assert kind.config.default == "[1, 2]"
    assert exact.config.default == 123  # noqa: PLR2004
    assert _source(lower, "default") == FieldSource(
        "env",
        variable="grel_fallback_lowercase_default",
        unapplied=(Unapplied("Grel_Fallback_DEFAULT", "outranked", "env"),),
    )
    assert _source(kind, "default") == FieldSource(
        "env", variable="Grel_Fallback_DEFAULT"
    )
    assert _source(exact, "default") == FieldSource(
        "env",
        variable="GREL_FALLBACK_EXACTCASE_DEFAULT",
        unapplied=(Unapplied("Grel_Fallback_DEFAULT", "outranked", "env"),),
    )


@pytest.mark.parametrize("gate", ["1", "0"], ids=["env-on", "env-off"])
def test_the_sources_are_worked_out_when_first_read(
    monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    """A construction keeps what it saw, and builds the record once, when asked."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", gate)
    monkeypatch.setenv("GREL_LOCK_LAZYSRC_LEASE_DURATION", "120")
    built: list[str] = []
    for name in ("sources_from_env", "sources_gate_off"):
        real = getattr(config_module, name)

        def counted(
            *args: Any,  # noqa: ANN401
            _real: Callable[..., Any] = real,
            _name: str = name,
        ) -> Any:  # noqa: ANN401
            built.append(_name)
            return _real(*args)

        monkeypatch.setattr(config_module, name, counted)
    warnings.simplefilter("ignore", EnvLoadOffWarning)

    # Act
    lock = _lock("lazysrc")
    after_construction = list(built)
    first = _source(lock, "lease_duration")
    second = _source(lock, "lease_duration")

    # Assert
    assert after_construction == []
    assert len(built) == 1
    assert first is second
    assert "GREL_LOCK_LAZYSRC_LEASE_DURATION" in (
        first.variable,
        *(lost.variable for lost in first.unapplied),
    )


def test_a_keyword_under_the_gate_names_the_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A keyword outranks a variable whether or not the gate is on."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_LOCK_GATEKW_LEASE_DURATION", "120")

    # Act
    lock = _lock("gatekw", lease_duration=30)

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "keyword",
        unapplied=(
            Unapplied("GREL_LOCK_GATEKW_LEASE_DURATION", "keyword", "env"),
        ),
    )


def test_an_explicit_opt_out_lists_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`env_load=False` says the code is the whole truth, so nothing is looked up."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_OPTOUT_LEASE_DURATION", "120")

    # Act
    lock = _lock("optout", env_load=False)

    # Assert
    assert _source(lock, "lease_duration") == FieldSource("default")


def test_a_service_link_is_not_a_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Kubernetes service link is dropped before reading, so it is not listed."""
    # Arrange
    monkeypatch.setenv("GREL_OPS_PORT", "tcp://10.0.0.5:8080")
    monkeypatch.setenv("GREL_OPS_PORT_8080_TCP", "tcp://10.0.0.5:8080")

    # Act
    server = OpsServer()

    # Assert
    assert _source(server, "port") == FieldSource("default")


def test_a_service_link_under_the_gate_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With `GREL_ENV_LOAD=0`, a Kubernetes service link is not an ignored value."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_OPS_PORT", "tcp://10.0.0.5:8080")
    monkeypatch.setenv("GREL_OPS_PORT_8080_TCP", "tcp://10.0.0.5:8080")

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("error", EnvLoadOffWarning)
        server = OpsServer()

    # Assert
    assert _source(server, "port") == FieldSource("default")


def test_an_unrelated_variable_is_never_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the names a field declares are looked up, never a prefix sweep."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_SWEEP_SERVICE_HOST", "10.0.0.1")

    # Act
    lock = _lock("sweep")

    # Assert
    sources = config_sources(lock.config)
    assert sources is not None
    assert all(
        not sources.of(field).unapplied for field in LockConfig.model_fields
    )


def test_an_algorithm_is_recorded_as_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The environment never chooses an algorithm, so `kind` reports `keyword`."""
    # Arrange
    monkeypatch.setenv("GREL_RATELIMITER_ALGO_KIND", "sliding_window")

    # Act
    limiter = RateLimiter.sliding_window("algo", limit=10, window=60)

    # Assert
    assert _source(limiter, "kind") == FieldSource("keyword")
    assert _source(limiter, "limit") == FieldSource("keyword")


def test_a_config_passed_whole_reports_from_config() -> None:
    """A field the caller set reports `from_config`, one left out `default`."""
    # Arrange
    explicit = LockConfig(lease_duration=30)

    # Act
    resolved = resolve_config(
        LockConfig, explicit=explicit, kwargs={}, env_prefix="GREL_LOCK_X_"
    )

    # Assert
    sources = config_sources(resolved)
    assert sources is not None
    assert sources.of("lease_duration") == FieldSource("from_config")
    assert sources.of("retry_interval") == FieldSource("default")


def test_the_record_goes_with_its_config() -> None:
    """A record is held weakly, so building patterns in a loop keeps no memory."""
    # Arrange
    before = len(config_module._config_sources)

    # Act
    for index in range(50):
        _lock(f"loop-{index}")
    gc.collect()

    # Assert
    assert len(config_module._config_sources) <= before


def test_an_env_source_is_the_value_in_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The named variable, read again, gives the value the pattern runs on."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_TRUTH_LEASE_DURATION", "75")
    monkeypatch.setenv("GREL_LOCK_RETRY_INTERVAL", "0.5")
    lock = _lock("truth")

    # Act
    sources = config_sources(lock.config)

    # Assert
    assert sources is not None
    checked = 0
    for field in LockConfig.model_fields:
        source = sources.of(field)
        if source.source != "env":
            continue
        assert source.variable is not None
        expected = LockConfig.model_validate(
            {field: os.environ[source.variable]}
        )
        assert getattr(lock.config, field) == getattr(expected, field)
        checked += 1
    assert checked == _ENV_FIELDS


# --- Recorded after construction ---------------------------------------


async def test_an_external_key_replaces_a_keyword() -> None:
    """An external key replaces a keyword today (#1568), and the report says so."""
    # Arrange
    lock = _lock("filekw", lease_duration=60)

    # Act
    await reconfigure_all(
        {"GREL_LOCK_FILEKW_LEASE_DURATION": "30"},
        origins={"GREL_LOCK_FILEKW_LEASE_DURATION": ("/etc/grelmicro", False)},
    )

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=30)
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable="GREL_LOCK_FILEKW_LEASE_DURATION",
        location="/etc/grelmicro",
        unapplied=(Unapplied(None, "external", "keyword"),),
    )
    assert _source(lock, "retry_interval") == FieldSource("default")


async def test_an_external_key_replaces_every_variable_it_beats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Everything the field held before lost to the key, so each says `external`."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_FILEENV_LEASE_DURATION", "120")
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")
    lock = _lock("fileenv")

    # Act
    await reconfigure_all({"GREL_LOCK_FILEENV_LEASE_DURATION": "30"})

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable="GREL_LOCK_FILEENV_LEASE_DURATION",
        unapplied=(
            Unapplied("GREL_LOCK_LEASE_DURATION", "external", "env"),
            Unapplied("GREL_LOCK_FILEENV_LEASE_DURATION", "external", "env"),
        ),
    )


async def test_an_external_key_listed_before_a_keyword_loss_says_external(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A variable that lost to a keyword lost to the key once it replaced both."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")
    lock = _lock("kwthenext", lease_duration=60)

    # Act
    await reconfigure_all({"GREL_LOCK_KWTHENEXT_LEASE_DURATION": "30"})

    # Assert
    assert _source(lock, "lease_duration").unapplied == (
        Unapplied("GREL_LOCK_LEASE_DURATION", "external", "env"),
        Unapplied(None, "external", "keyword"),
    )


async def test_a_reload_that_changes_nothing_still_names_the_key() -> None:
    """A key that repeats the value in effect becomes its source all the same."""
    # Arrange
    lock = _lock("same", lease_duration=60)

    # Act
    await reconfigure_all({"GREL_LOCK_SAME_LEASE_DURATION": "60"})

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable="GREL_LOCK_SAME_LEASE_DURATION",
        unapplied=(Unapplied(None, "external", "keyword"),),
    )


async def test_a_second_reload_keeps_one_external_source() -> None:
    """A key read twice is still one source, not replaced by itself."""
    # Arrange
    lock = _lock("twicefile")
    key = "GREL_LOCK_TWICEFILE_LEASE_DURATION"

    # Act
    await reconfigure_all({key: "30"})
    await reconfigure_all({key: "40"})

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "external", variable=key
    )


async def test_a_key_removed_from_its_source_is_flagged() -> None:
    """The last value stays in effect, and the report says its key is gone."""
    # Arrange
    lock = _lock("removed")
    key = "GREL_LOCK_REMOVED_LEASE_DURATION"
    await reconfigure_all({key: "30"}, origins={key: ("/etc/grelmicro", False)})

    # Act
    await reconfigure_all({}, origins={})

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=30)
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable=key,
        location="/etc/grelmicro",
        key_removed=True,
    )


async def test_a_removed_key_that_returns_clears_the_flag() -> None:
    """A key back in its source with the same value is in effect again."""
    # Arrange
    lock = _lock("returns")
    key = "GREL_LOCK_RETURNS_LEASE_DURATION"
    origins = {key: ("/etc/grelmicro", False)}
    await reconfigure_all({key: "30"}, origins=origins)
    await reconfigure_all({}, origins={})

    # Act
    await reconfigure_all({key: "30"}, origins=origins)

    # Assert
    assert not _source(lock, "lease_duration").key_removed


async def test_two_sources_never_flag_each_other_s_keys(
    tmp_path: Path,
) -> None:
    """A reload flags only keys its own source set, never another's."""
    # Arrange
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    (first_dir / "GREL_LOCK_TWOSRC_LEASE_DURATION").write_text("30")
    (second_dir / "GREL_LOCK_TWOSRC_RETRY_INTERVAL").write_text("0.5")
    lock = _lock("twosrc")
    first = ExternalConfig(first_dir)
    second = ExternalConfig(second_dir)

    # Act
    async with Grelmicro(uses=[first, second]):
        await first.reload()
        await second.reload()
        await first.reload()

    # Assert
    assert not _source(lock, "lease_duration").key_removed
    assert not _source(lock, "retry_interval").key_removed


async def test_a_source_flags_its_own_removed_key(tmp_path: Path) -> None:
    """With two sources, a key gone from one is flagged by that one."""
    # Arrange
    first_dir = tmp_path / "first"
    second_dir = tmp_path / "second"
    first_dir.mkdir()
    second_dir.mkdir()
    key_file = first_dir / "GREL_LOCK_GONE_LEASE_DURATION"
    key_file.write_text("30")
    (second_dir / "GREL_LOCK_GONE_RETRY_INTERVAL").write_text("0.5")
    lock = _lock("gone")
    first = ExternalConfig(first_dir)
    second = ExternalConfig(second_dir)

    # Act
    async with Grelmicro(uses=[first, second]):
        key_file.unlink()
        await first.reload()
        await second.reload()

    # Assert
    assert _source(lock, "lease_duration").key_removed
    assert not _source(lock, "retry_interval").key_removed


async def test_external_config_records_its_location_and_secrets(
    tmp_path: Path,
) -> None:
    """`ExternalConfig` names the source a key came from, and marks a secret."""
    # Arrange
    config_dir = tmp_path / "config"
    secrets_dir = tmp_path / "secrets"
    config_dir.mkdir()
    secrets_dir.mkdir()
    (config_dir / "GREL_LOCK_EXT_LEASE_DURATION").write_text("30")
    (secrets_dir / "GREL_LOCK_EXT_RETRY_INTERVAL").write_text("0.5")
    lock = _lock("ext")
    external = ExternalConfig(config_dir, secrets=secrets_dir)

    # Act
    async with Grelmicro(uses=[external]):
        pass

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable="GREL_LOCK_EXT_LEASE_DURATION",
        location=str(config_dir),
    )
    assert _source(lock, "retry_interval") == FieldSource(
        "external",
        variable="GREL_LOCK_EXT_RETRY_INTERVAL",
        location=str(secrets_dir),
        secret=True,
    )


async def test_a_code_reconfigure_reports_reconfigure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field `reconfigure` changed reports it, and lists what it replaced."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_MANUAL_LEASE_DURATION", "120")
    lock = _lock("manual")

    # Act
    await lock.reconfigure(
        LockConfig(worker=lock.config.worker, lease_duration=30)
    )

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "reconfigure",
        unapplied=(
            Unapplied("GREL_LOCK_MANUAL_LEASE_DURATION", "reconfigure", "env"),
        ),
    )
    assert _source(lock, "retry_interval") == FieldSource("default")


# --- The report ---------------------------------------------------------


def _report_of(
    item: object, report: ConfigReport | None = None
) -> InstanceReport:
    return (report or Grelmicro().describe_config()).of(item)


def test_a_pattern_and_a_component_are_reported_by_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`of()` finds an object's fields by name, whatever it is called."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_COLLECT_LEASE_DURATION", "120")
    lock = _lock("collect")
    health = HealthChecks(timeout=_TIMEOUT)
    micro = Grelmicro(uses=[health])

    # Act
    report = micro.describe_config()

    # Assert
    fields = report.of(lock)
    assert (fields.kind, fields.name) == ("lock", "collect")
    assert fields["lease_duration"].source == "env"
    assert fields["lease_duration"].value == timedelta(seconds=120)
    assert report.of(health)["timeout"].source == "keyword"
    assert report.of(health)["timeout"].value == _TIMEOUT


def test_a_name_with_a_dot_is_reported_as_written() -> None:
    """A name such as `cart.v2` stays one name, since lookup goes by instance."""
    # Arrange
    lock = _lock("cart.v2")

    # Act
    fields = _report_of(lock)

    # Assert
    assert fields.name == "cart.v2"
    assert fields["lease_duration"].source == "default"


def test_two_instances_with_one_name_are_both_reported() -> None:
    """Two `Lock("twin")` keep their own fields, and neither hides the other."""
    # Arrange
    first = _lock("twin", lease_duration=10)
    second = _lock("twin", lease_duration=20)

    # Act
    report = Grelmicro().describe_config()

    # Assert
    assert report.of(first)["lease_duration"].value == timedelta(seconds=10)
    assert report.of(second)["lease_duration"].value == timedelta(seconds=20)
    twins = [
        item for item in report if (item.kind, item.name) == ("lock", "twin")
    ]
    assert len(twins) == _TWINS


def test_an_object_not_reported_raises() -> None:
    """`of()` refuses an object with no config rather than answering empty."""
    with pytest.raises(KeyError):
        Grelmicro().describe_config().of(object())


def test_a_nested_model_adds_a_segment() -> None:
    """A nested config is reported field by field under its parent."""
    # Arrange
    retry = Retry("nested", when=ValueError)

    # Act
    fields = _report_of(retry)

    # Assert
    assert fields["backoff.base_delay"].source == "default"
    assert fields["attempts"].value == _ATTEMPTS


@pytest.mark.parametrize(
    ("build", "kind", "variable"),
    [
        pytest.param(RedisProvider, "redis", "REDIS_URL", id="redis"),
        pytest.param(ValkeyProvider, "valkey", "VALKEY_URL", id="valkey"),
        pytest.param(
            PostgresProvider,
            "postgres",
            "POSTGRES_URL",
            id="postgres",
        ),
    ],
)
def test_a_provider_reports_its_url_and_masks_the_password(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Provider],
    kind: str,
    variable: str,
) -> None:
    """A provider is reported under its own prefix, its password masked."""
    # Arrange
    scheme = "postgresql" if kind == "postgres" else kind
    monkeypatch.setenv(variable, f"{scheme}://app:{_PASSWORD}@db:1234/0")
    provider = build()
    micro = Grelmicro(uses=[provider])

    # Act
    fields = micro.describe_config().of(provider)

    # Assert
    assert fields.kind == kind
    assert fields["url"].source == "env"
    assert fields["url"].variable == variable
    assert fields["url"].sensitive
    assert _PASSWORD not in str(fields["url"].value)
    assert "app:***@db:1234" in str(fields["url"].value)


def test_a_provider_from_config_reports_from_config() -> None:
    """A provider built from a config reports the fields that config set."""
    # Arrange
    provider = PostgresProvider.from_config(
        PostgresConfig(url="postgresql://app:pw@db:5432/app")
    )

    # Act
    fields = _report_of(provider, Grelmicro(uses=[provider]).describe_config())

    # Assert
    assert fields["url"].source == "from_config"
    assert fields["command_timeout"].source == "default"


def test_a_provider_keyword_reports_keyword() -> None:
    """A URL passed in code reports `keyword`."""
    # Arrange
    provider = RedisProvider("redis://localhost:6379/0")

    # Act
    fields = _report_of(provider, Grelmicro(uses=[provider]).describe_config())

    # Assert
    assert fields["url"].source == "keyword"
    assert fields["url"].value == "redis://localhost:6379/0"


def test_render_groups_fields_under_each_instance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The text heads each instance, then names each field's source."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "90")
    lock = _lock("rendered", lease_duration=30)
    report = Grelmicro().describe_config()

    # Act
    text = report.of(lock).render()

    # Assert
    lines = text.splitlines()
    assert lines[0] == "lock/rendered"
    lease = next(
        index
        for index, line in enumerate(lines)
        if line.split()[0] == "lease_duration"
    )
    assert lines[lease].split() == ["lease_duration", "PT30S", "keyword"]
    assert lines[lease + 1].strip() == (
        "not applied: env GREL_LOCK_LEASE_DURATION (keyword)"
    )
    assert text in report.render()


def test_the_report_of_the_whole_process_renders() -> None:
    """With every pattern alive in the process, the report still answers."""
    # Arrange
    lock = Lock("wholeprocess", backend=MemoryLockAdapter())
    micro = Grelmicro()

    # Act
    report = micro.describe_config()
    text = report.render()

    # Assert
    assert report.of(lock).name == "wholeprocess"
    assert "wholeprocess" in text
    assert repr(report)


_OTLP_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"


@pytest.mark.parametrize(
    ("component", "signal_variable"),
    [
        (Trace, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        (Metrics, "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"),
    ],
)
def test_an_otlp_endpoint_from_the_environment_is_reported(
    monkeypatch: pytest.MonkeyPatch,
    component: type[Trace | Metrics],
    signal_variable: str,
) -> None:
    """The endpoint the exporter falls back on is reported, masked, with its variable."""
    # Arrange
    monkeypatch.setenv(_OTLP_ENDPOINT, "https://app:hunter2@collector:4318")
    monkeypatch.delenv(signal_variable, raising=False)
    item = component()
    micro = Grelmicro(uses=[item])
    item._resolve()

    # Act
    row = micro.describe_config().of(item)["endpoint"]

    # Assert
    assert row == FieldReport(
        name="endpoint",
        value="https://app:***@collector:4318",
        source="env",
        variable=_OTLP_ENDPOINT,
        sensitive=True,
    )


def test_the_signal_endpoint_outranks_the_shared_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The exporter reads the signal variable first, so the shared one lost."""
    # Arrange
    monkeypatch.setenv(_OTLP_ENDPOINT, "https://shared:4318")
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "https://traces:4318/v1/traces"
    )
    trace = Trace()
    micro = Grelmicro(uses=[trace])
    trace._resolve()

    # Act
    row = micro.describe_config().of(trace)["endpoint"]

    # Assert
    assert (row.value, row.variable, row.unapplied) == (
        "https://traces:4318/v1/traces",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        (Unapplied(_OTLP_ENDPOINT, "outranked", "env"),),
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda: Trace(exporter="console"),
        lambda: Trace(endpoint="https://kept:4318"),
    ],
    ids=["console", "keyword"],
)
def test_an_otlp_endpoint_the_exporter_does_not_read_is_not_reported(
    monkeypatch: pytest.MonkeyPatch, build: Callable[[], Trace]
) -> None:
    """A console exporter, or an endpoint set in code, leaves the variable unread."""
    # Arrange
    monkeypatch.setenv(_OTLP_ENDPOINT, "https://shared:4318")
    trace = build()
    micro = Grelmicro(uses=[trace])
    trace._resolve()

    # Act
    row = micro.describe_config().of(trace)["endpoint"]

    # Assert
    assert row.variable is None
    assert row.value != "https://shared:4318"


_HTTP_EXPORTER = "opentelemetry-exporter-otlp-proto-http"


def _installed(version: str | None) -> Callable[[str], str]:
    """Return a stand-in that reports the OTLP HTTP exporter at `version`."""

    def installed_version(name: str) -> str:
        assert name == _HTTP_EXPORTER
        if version is None:
            raise PackageNotFoundError(name)
        return version

    return installed_version


@pytest.mark.parametrize(
    ("exporter", "version", "signal", "shared", "expected"),
    [
        ("otlp-http", "1.44.0", "", "https://shared:4318", ("", "signal")),
        ("otlp-http", "1.44.0", None, "", ("", "shared")),
        (
            "otlp-http",
            "1.45.0",
            "",
            "https://shared:4318",
            ("https://shared:4318", "shared"),
        ),
        ("otlp-http", "1.46.0", "", "", None),
        ("otlp-http", "odd", "", "", None),
        ("otlp-http", None, "", "", None),
        (
            "otlp-grpc",
            "1.44.0",
            "",
            "https://shared:4317",
            ("https://shared:4317", "shared"),
        ),
        ("otlp-grpc", "1.46.0", "", "", ("", "shared")),
    ],
)
@pytest.mark.parametrize(
    ("component", "signal_variable"),
    [
        (Trace, "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        (Metrics, "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT"),
    ],
)
def test_an_empty_otlp_endpoint_variable_is_reported_as_the_exporter_reads_it(
    monkeypatch: pytest.MonkeyPatch,
    component: type[Trace | Metrics],
    signal_variable: str,
    exporter: Literal["otlp-http", "otlp-grpc"],
    version: str | None,
    signal: str | None,
    shared: str,
    expected: tuple[str, str] | None,
) -> None:
    """An empty variable supplies the endpoint only where the exporter uses it."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro._config.installed_version", _installed(version)
    )
    monkeypatch.setenv(_OTLP_ENDPOINT, shared)
    if signal is None:
        monkeypatch.delenv(signal_variable, raising=False)
    else:
        monkeypatch.setenv(signal_variable, signal)
    item = component(exporter=exporter)
    micro = Grelmicro(uses=[item])
    item._resolve()

    # Act
    row = micro.describe_config().of(item)["endpoint"]

    # Assert
    if expected is None:
        assert (row.value, row.source, row.variable) == (None, "default", None)
    else:
        value, variable = expected
        names = {"signal": signal_variable, "shared": _OTLP_ENDPOINT}
        assert (row.value, row.source, row.variable) == (
            value,
            "env",
            names[variable],
        )


def test_an_empty_signal_endpoint_the_exporter_uses_outranks_the_shared_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before 1.45 the HTTP exporter takes the empty signal variable, so the shared one lost."""
    # Arrange
    monkeypatch.setattr(
        "grelmicro._config.installed_version", _installed("1.44.0")
    )
    monkeypatch.setenv(_OTLP_ENDPOINT, "https://shared:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "")
    trace = Trace()
    micro = Grelmicro(uses=[trace])
    trace._resolve()

    # Act
    row = micro.describe_config().of(trace)["endpoint"]

    # Assert
    assert (row.value, row.variable, row.unapplied) == (
        "",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        (Unapplied(_OTLP_ENDPOINT, "outranked", "env"),),
    )


class _PortConfig(BaseModel):
    port: int | None = None


def test_a_fallback_its_field_type_refuses_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value the field type cannot read is masked whole, never shown raw."""
    # Arrange
    monkeypatch.setenv("GREL_TEST_FALLBACK_PORT", "hunter2")
    config = _PortConfig()

    # Act
    fallback = env_fallback(config, "port", ("GREL_TEST_FALLBACK_PORT",))
    report = instance_report("test", "default", config, None, fallback)

    # Assert
    assert (report["port"].value, report["port"].source) == ("***", "env")


def test_no_fallback_without_a_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no variable set, the field reports its own value."""
    # Arrange
    monkeypatch.delenv("GREL_TEST_FALLBACK_PORT", raising=False)

    # Act
    fallback = env_fallback(_PortConfig(), "port", ("GREL_TEST_FALLBACK_PORT",))

    # Assert
    assert fallback == {}


# --- Masking ------------------------------------------------------------


class _SecretBearing(BaseModel, frozen=True):
    """A config shaped like every kind of credential grelmicro carries."""

    password: SecretStr = SecretStr(_PASSWORD)
    headers: dict[str, SecretStr] = {"Authorization": SecretStr(_HEADER)}
    keys: list[JWTKey] = []
    endpoint: SecretUrl[str] = SecretUrl(
        f"https://user:{_URL_PASSWORD}@collector:4318"
    )
    jwks_url: str = f"https://user:{_URL_PASSWORD}@issuer/jwks"
    material: Annotated[SecretBytes, "raw"] = SecretBytes(_KEY.encode())
    plain: str = _FILE_VALUE
    limit: int = _LIMIT


def _secret_values() -> InstanceReport:
    config = _SecretBearing(keys=[JWTKey.secret(_KEY, algorithm="HS256")])
    sources = config_module.ConfigSources(
        whole="default",
        fields={"plain": FieldSource("external", variable="X", secret=True)},
    )
    return instance_report("secret", "default", config, sources)


def test_every_credential_is_masked_and_flagged() -> None:
    """Each kind of credential is replaced and flagged, the rest is shown."""
    # Act
    values = _secret_values()

    # Assert
    for field in ("password", "keys", "material", "plain"):
        assert values[field].value == "***", field
        assert values[field].sensitive, field
    assert values["headers"].value == {"Authorization": "***"}
    assert values["headers"].sensitive
    assert values["endpoint"].value == "https://user:***@collector:4318"
    assert values["endpoint"].sensitive
    assert values["jwks_url"].value == "https://user:***@issuer/jwks"
    assert values["jwks_url"].sensitive
    assert values["limit"].value == _LIMIT
    assert not values["limit"].sensitive


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(repr, id="repr"),
        pytest.param(str, id="str"),
        pytest.param(dataclasses.asdict, id="asdict"),
        pytest.param(
            lambda value: json.dumps(
                to_jsonable_python(dataclasses.asdict(value), fallback=str)
            ),
            id="json",
        ),
    ],
)
def test_no_output_of_a_field_holds_a_credential(
    output: Callable[[FieldReport], object],
) -> None:
    """No way of printing a reported field can reveal a credential."""
    # Arrange
    values = _secret_values()

    # Act
    texts = [str(output(value)) for value in values.values()]

    # Assert
    for text in texts:
        for secret in _SECRETS:
            assert secret not in text


def test_no_render_holds_a_credential() -> None:
    """The rendered text and the report's repr reveal no credential."""
    # Arrange
    values = _secret_values()

    # Act
    text = values.render() + repr(values)

    # Assert
    for secret in _SECRETS:
        assert secret not in text


def test_a_reported_value_holds_no_secret_object() -> None:
    """A masked value is a plain string, so nothing can unwrap it later."""
    # Act
    values = _secret_values()

    # Assert
    for value in values.values():
        assert not isinstance(value.value, (SecretStr, SecretBytes, SecretUrl))


def test_an_unapplied_value_is_never_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A variable that lost is named, and its value appears nowhere."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_LEASE_DURATION", "4242")
    lock = _lock("unread", lease_duration=30)

    # Act
    fields = _report_of(lock)

    # Assert
    assert "4242" not in fields.render()
    assert "4242" not in repr(fields)


# --- One masking function, one record per object ------------------------


class _LabelConfig(BaseModel, frozen=True):
    """A config whose only field names no credential."""

    label: str = "public"


class _Labelled(Reconfigurable[_LabelConfig]):
    """A reconfigurable object holding a plain-text field."""

    def __init__(self) -> None:
        self._config = _LabelConfig()
        self._reconfigure_lock = asyncio.Lock()
        self._track_reconfigure("GREL_LABELLED_SWEEP_")


async def test_a_value_from_a_secret_mount_is_masked_in_both_reports() -> None:
    """`describe()` masks it as `describe_config()` does, whatever its field."""
    # Arrange
    item = _Labelled()
    key = "GREL_LABELLED_SWEEP_LABEL"

    # Act
    await reconfigure_all(
        {key: _FILE_VALUE}, origins={key: ("/etc/secrets", True)}
    )

    # Assert
    assert item.config.label == _FILE_VALUE
    assert describe_config_of(item)["label"] == "***"
    assert _report_of(item)["label"].value == "***"


async def test_a_config_copied_from_another_object_reports_reconfigure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`b.reconfigure(a.config)` is a code reconfigure of `b`, not `a`'s story."""
    # Arrange
    monkeypatch.setenv("GREL_TIMEOUT_SHAREDA_SECONDS", "3")
    first = Timeout("shareda")
    second = Timeout("sharedb", seconds=1.0)

    # Act
    await second.reconfigure(first.config)

    # Assert
    report = Grelmicro().describe_config()
    assert report.of(first)["seconds"].source == "env"
    assert report.of(second)["seconds"].source == "reconfigure"


def test_a_config_shared_through_from_config_reports_from_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config another object resolved, passed whole, is `from_config` here."""
    # Arrange
    monkeypatch.setenv("GREL_HEALTH_SHAREDA_TIMEOUT", "3")
    first = HealthChecks(name="shareda")

    # Act
    second = HealthChecks.from_config(first.config, name="sharedb")

    # Assert
    report = Grelmicro(uses=[first, second]).describe_config()
    assert report.of(first)["timeout"].source == "env"
    assert report.of(second)["timeout"].source == "from_config"


def test_a_shared_config_keeps_its_source_once_the_first_owner_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config passed whole stays `from_config` after its resolver is freed."""
    # Arrange
    monkeypatch.setenv("GREL_HEALTH_GONEA_TIMEOUT", "3")
    first = HealthChecks(name="gonea")
    second = HealthChecks.from_config(first.config, name="goneb")

    # Act
    del first
    gc.collect()

    # Assert
    report = Grelmicro(uses=[second]).describe_config()
    assert report.of(second)["timeout"].source == "from_config"


async def test_concurrent_reconfigures_record_the_config_in_effect() -> None:
    """Two `reconfigure()` calls at once leave the record of the last one."""
    # Arrange
    timeout = Timeout("concurrent", seconds=1.0)

    async def slow_apply(new_config: object) -> None:  # noqa: ARG001
        await asyncio.sleep(0)

    timeout._apply_reconfigure = slow_apply  # type: ignore[method-assign]

    # Act
    await asyncio.gather(
        timeout.reconfigure(timeout.config.model_copy(update={"seconds": 2.0})),
        timeout.reconfigure(timeout.config.model_copy(update={"seconds": 3.0})),
    )

    # Assert
    field = _report_of(timeout)["seconds"]
    assert field.value == timeout.config.seconds
    assert field.source == "reconfigure"


async def test_an_external_key_equal_to_the_value_in_effect_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key that says what the variable said still becomes the source."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_EQUALENV_LEASE_DURATION", "30")
    lock = _lock("equalenv")
    key = "GREL_LOCK_EQUALENV_LEASE_DURATION"

    # Act
    await reconfigure_all({key: "30"}, origins={key: ("/etc/grelmicro", False)})

    # Assert
    assert _source(lock, "lease_duration") == FieldSource(
        "external",
        variable=key,
        location="/etc/grelmicro",
        unapplied=(Unapplied(key, "external", "env"),),
    )


async def test_an_equal_key_from_a_secret_mount_is_marked_secret() -> None:
    """A key from `secrets=` is masked even when it repeats the value in effect."""
    # Arrange
    lock = _lock("equalsecret", lease_duration=60)
    key = "GREL_LOCK_EQUALSECRET_LEASE_DURATION"

    # Act
    await reconfigure_all({key: "60"}, origins={key: ("/etc/secrets", True)})

    # Assert
    source = _source(lock, "lease_duration")
    assert (source.source, source.secret) == ("external", True)
    assert _report_of(lock)["lease_duration"].value == "***"


async def test_an_equal_key_removed_later_is_flagged() -> None:
    """The removal of a key that only repeated the value is tracked too."""
    # Arrange
    lock = _lock("equalgone", lease_duration=60)
    key = "GREL_LOCK_EQUALGONE_LEASE_DURATION"
    await reconfigure_all({key: "60"}, origins={key: ("/etc/grelmicro", False)})

    # Act
    await reconfigure_all({}, origins={})

    # Assert
    assert _source(lock, "lease_duration").key_removed


def test_a_blank_shield_variable_is_not_a_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A blank `max_rate` is ignored by the shield, so it is not reported."""
    # Arrange
    monkeypatch.setenv("GREL_SHIELD_BLANK_MAX_RATE", "  ")

    # Act
    shield = Shield("blank", when=ValueError)

    # Assert
    assert _report_of(shield)["max_rate"].source == "default"


class _UserCreds(BaseModel, frozen=True):
    """A model of the user's own, holding a credential as plain text."""

    user: str = "app"
    password: str = _PASSWORD


class _TypedCreds(BaseModel, frozen=True):
    """A model of the user's own, holding a credential typed as a secret."""

    host: str = "db.internal"
    password: SecretStr = SecretStr(_PASSWORD)


class _TypedUrl(BaseModel, frozen=True):
    """A model of the user's own, holding a URL typed as a secret."""

    host: str = "db.internal"
    url: SecretUrl[AnyUrl] = SecretUrl(
        AnyUrl(f"redis://app:{_PASSWORD}@db:6379")
    )


@pytest.mark.parametrize(
    ("model", "type_name"),
    [
        pytest.param(_UserCreds, "_UserCreds", id="plain-text-password"),
        pytest.param(_TypedCreds, "_TypedCreds", id="secret-str"),
        pytest.param(_TypedUrl, "_TypedUrl", id="secret-url"),
    ],
)
def test_a_user_model_is_shown_as_its_type_in_both_reports(
    model: type[BaseModel], type_name: str
) -> None:
    """A model of yours is never opened: both reports show its type alone."""
    # Arrange
    fallback = Fallback("usermodel", when=ValueError, default=model())

    # Act
    described = describe_config_of(fallback)
    reported = _report_of(fallback)

    # Assert
    assert reported["default"].value == f"<{type_name}>"
    assert reported["default"].sensitive
    assert described["default"] == f"<{type_name}>"
    assert _PASSWORD not in json.dumps(described)
    assert "default.password" not in reported


# --- Nested fields, rejected reloads, rendering, providers ----------------


def test_a_nested_field_left_out_reports_default() -> None:
    """Only the nested fields code set take the keyword source."""
    # Arrange
    retry = Retry(
        "nestedkw", ExponentialBackoff(base_delay=0.2), when=ValueError
    )

    # Act
    fields = _report_of(retry)

    # Assert
    assert fields["backoff.base_delay"].source == "keyword"
    assert fields["backoff.max_delay"].source == "default"
    assert fields["backoff.jitter"].source == "default"


async def test_a_nested_reconfigure_marks_only_the_changed_field() -> None:
    """A `reconfigure` changing one nested field leaves its siblings alone."""
    # Arrange
    retry = Retry(
        "nestedre",
        ExponentialBackoff(base_delay=0.2, max_delay=5.0),
        when=ValueError,
    )
    backoff = retry.config.backoff
    assert isinstance(backoff, ExponentialBackoff)

    # Act
    await retry.reconfigure(
        retry.config.model_copy(
            update={"backoff": backoff.model_copy(update={"base_delay": 0.3})}
        )
    )

    # Assert
    fields = _report_of(retry)
    assert fields["backoff.base_delay"].source == "reconfigure"
    assert fields["backoff.base_delay"].unapplied == (
        Unapplied(None, "reconfigure", "keyword"),
    )
    assert fields["backoff.max_delay"].source == "keyword"
    assert fields["backoff.jitter"].source == "default"


async def test_a_reload_of_another_field_keeps_nested_sources() -> None:
    """A reload of a sibling field leaves a nested default as `default`."""
    # Arrange
    retry = Retry(
        "reloadnest", ExponentialBackoff(base_delay=0.2), when=ValueError
    )

    # Act
    await reconfigure_all({"GREL_RETRY_RELOADNEST_ATTEMPTS": "5"})

    # Assert
    fields = _report_of(retry)
    assert fields["attempts"].source == "external"
    assert fields["backoff.base_delay"].source == "keyword"
    assert fields["backoff.max_delay"].source == "default"
    assert fields["backoff.jitter"].source == "default"


async def test_repeated_reconfigures_keep_a_bounded_history() -> None:
    """Alternating a value lists each replaced source once, not each call."""
    # Arrange
    timeout = Timeout("alternate", seconds=1.0)

    # Act
    for seconds in (2.0, 1.0, 2.0, 1.0, 2.0):
        await timeout.reconfigure(
            timeout.config.model_copy(update={"seconds": seconds})
        )

    # Assert
    assert _report_of(timeout)["seconds"].unapplied == (
        Unapplied(None, "reconfigure", "keyword"),
        Unapplied(None, "reconfigure", "reconfigure"),
    )


async def test_a_rejected_reload_still_flags_a_removed_key() -> None:
    """A key gone from the source is flagged even if another key is invalid."""
    # Arrange
    lock = _lock("rejected")
    key = "GREL_LOCK_REJECTED_LEASE_DURATION"
    await reconfigure_all({key: "30"}, origins={key: ("/etc/grelmicro", False)})

    # Act
    bad = "GREL_LOCK_REJECTED_RETRY_INTERVAL"
    await reconfigure_all({bad: "not-a-number"}, origins={bad: (None, False)})

    # Assert
    assert lock.config.lease_duration == timedelta(seconds=30)
    assert _source(lock, "lease_duration").key_removed


class _Handed(Reconfigurable[_LabelConfig]):
    """A reconfigurable object running on a config built in code."""

    def __init__(self) -> None:
        self._config = _LabelConfig(label="handed")
        self._reconfigure_lock = asyncio.Lock()
        self._track_reconfigure("GREL_HANDED_RENDER_")


async def test_a_replaced_value_is_rendered_by_its_source() -> None:
    """A value a reload replaced is named by where it came from."""
    # Arrange
    timeout = Timeout("renderre", seconds=1.0)
    await timeout.reconfigure(
        timeout.config.model_copy(update={"seconds": 2.0})
    )
    handed = _Handed()

    # Act
    await reconfigure_all(
        {"GREL_TIMEOUT_RENDERRE_SECONDS": "4", "GREL_HANDED_RENDER_LABEL": "x"}
    )

    # Assert
    report = Grelmicro().describe_config()
    timeout_report = report.of(timeout)
    handed_report = report.of(handed)
    assert timeout_report["seconds"].unapplied[-1] == Unapplied(
        None, "external", "reconfigure"
    )
    assert handed_report["label"].unapplied[-1] == Unapplied(
        None, "external", "from_config"
    )
    assert (
        "not applied: reconfigure() call (external)" in timeout_report.render()
    )
    assert "not applied: from_config (external)" in handed_report.render()
    assert "keyword argument" not in handed_report.render()


async def test_a_variable_that_lost_is_rendered_with_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A variable and a reloaded key of one name read as two different lines."""
    # Arrange
    monkeypatch.setenv("GREL_LOCK_LOSTSRC_LEASE_DURATION", "120")
    lock = _lock("lostsrc")
    await reconfigure_all({"GREL_LOCK_LOSTSRC_LEASE_DURATION": "60"})
    reloaded = Grelmicro().describe_config().of(lock).render()

    # Act
    await lock.reconfigure(
        lock.config.model_copy(update={"lease_duration": timedelta(seconds=30)})
    )

    # Assert
    lines = Grelmicro().describe_config().of(lock).render().splitlines()
    assert (
        "    not applied: env GREL_LOCK_LOSTSRC_LEASE_DURATION (external)"
        in reloaded.splitlines()
    )
    assert [line.strip() for line in lines if "not applied" in line] == [
        "not applied: env GREL_LOCK_LOSTSRC_LEASE_DURATION (reconfigure)",
        "not applied: external GREL_LOCK_LOSTSRC_LEASE_DURATION (reconfigure)",
    ]


def test_a_provider_keyword_lists_the_variable_it_beat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provider keyword argument lists each competing variable, as components do."""
    # Arrange
    monkeypatch.setenv("POSTGRES_COMMAND_TIMEOUT", "9")
    provider = PostgresProvider(
        "postgresql://app@db:5432/app", command_timeout=3.0
    )

    # Act
    fields = _report_of(provider, Grelmicro(uses=[provider]).describe_config())

    # Assert
    assert fields["command_timeout"].source == "keyword"
    assert fields["command_timeout"].unapplied == (
        Unapplied("POSTGRES_COMMAND_TIMEOUT", "keyword", "env"),
    )


async def test_a_removed_key_flags_the_nested_fields_it_set() -> None:
    """A nested field the key set says the key is gone, as its parent does."""
    # Arrange
    retry = Retry(
        "leafremoved",
        ExponentialBackoff(base_delay=0.2, max_delay=5.0),
        when=ValueError,
    )
    key = "GREL_RETRY_LEAFREMOVED_BACKOFF"
    await reconfigure_all(
        {key: '{"kind": "exponential", "base_delay": 0.2, "max_delay": 6.0}'},
        origins={key: ("/etc/grelmicro", False)},
    )
    backoff = retry.config.backoff
    assert isinstance(backoff, ExponentialBackoff)
    await retry.reconfigure(
        retry.config.model_copy(
            update={"backoff": backoff.model_copy(update={"base_delay": 0.3})}
        )
    )

    # Act
    await reconfigure_all({}, origins={})

    # Assert
    fields = _report_of(retry)
    assert fields["backoff.max_delay"].source == "external"
    assert fields["backoff.max_delay"].key_removed
    assert fields["backoff.base_delay"].source == "reconfigure"
    assert not fields["backoff.base_delay"].key_removed


class _Touchy:
    """A key that refuses to be compared with another one."""

    def __hash__(self) -> int:
        return 1

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        msg = "no comparison"
        raise RuntimeError(msg)


def test_comparing_values_never_raises() -> None:
    """Two dicts whose keys refuse comparison count as changed."""
    # Act
    same = config_module._same({_Touchy(): 1}, {_Touchy(): 1})

    # Assert
    assert not same


async def test_a_reconfigure_never_raises_after_the_swap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure to record where values came from leaves the new config live."""
    # Arrange
    timeout = Timeout("swapsafe", seconds=1.0)

    def _broken(*_args: object) -> None:
        msg = "recording failed"
        raise RuntimeError(msg)

    monkeypatch.setattr(config_module, "record_reconfigure", _broken)

    # Act
    await timeout.reconfigure(
        timeout.config.model_copy(update={"seconds": 2.0})
    )

    # Assert
    assert timeout.config.seconds == 2.0  # noqa: PLR2004
    assert _report_of(timeout)["seconds"].source == "reconfigure"


def test_a_keyword_copy_of_an_unrecorded_config_has_no_record() -> None:
    """A config nothing resolved stays unrecorded when copied."""
    # Arrange
    config = LockConfig(lease_duration=30)

    # Act
    copied = config_module.copy_with_keywords(config, {"lease_duration": 40})

    # Assert
    assert config_sources(copied) is None
    assert copied.lease_duration == 40  # noqa: PLR2004


def _deep(value: object, levels: int) -> object:
    for _ in range(levels):
        value = [value]
    return value


def test_a_secret_mark_stops_at_the_depth_limit() -> None:
    """A config nested past the limit is not reached, and nothing raises."""
    # Arrange
    near = Timeout("marknear", seconds=1.0).config
    far = Timeout("markfar", seconds=1.0).config
    config = Fallback(
        "markdeep",
        when=ValueError,
        default={"near": [near], "far": _deep(far, MAX_DEPTH + 2)},
    ).config

    # Act
    config_module._mark_secret(config, {"default"})

    # Assert
    assert config_module.secret_fields(near) == {"seconds"}
    assert config_module.secret_fields(far) == frozenset()


def test_a_secret_mark_stops_at_the_depth_limit_of_configs() -> None:
    """A chain of configs deeper than the limit is marked up to it."""
    # Arrange
    inner = Fallback("markchain", when=ValueError, default="plain").config
    for _ in range(MAX_DEPTH + 2):
        inner = Fallback("markchain", when=ValueError, default=inner).config

    # Act
    config_module._mark_secret(inner, {"default"})

    # Assert
    assert "default" in config_module.secret_fields(inner)


class _CollidingKey:
    """A key equal in hash to its twin, that refuses comparison with it."""

    def __init__(self, label: str) -> None:
        self.label = label

    def __hash__(self) -> int:
        return 1

    def __eq__(self, other: object) -> bool:
        if other is self:
            return True
        msg = "no comparison"
        raise RuntimeError(msg)


async def test_keys_that_refuse_comparison_carry_nothing() -> None:
    """A dict whose keys refuse comparison carries no mark, and never raises."""
    # Arrange
    fallback = Fallback(
        "touchykeys", when=ValueError, default={_CollidingKey("a"): 1}
    )

    # Act
    await fallback.reconfigure(
        fallback.config.model_copy(update={"default": {_CollidingKey("b"): 2}})
    )

    # Assert
    assert _report_of(fallback)["default"].source == "reconfigure"


async def test_a_nested_config_whose_fields_set_fails_is_recorded_whole() -> (
    None
):
    """A nested config that cannot say which fields it was given reports `reconfigure`."""
    # Arrange
    broken = TimeoutConfig(seconds=1.0)
    object.__setattr__(broken, "__pydantic_fields_set__", None)
    fallback = Fallback("fieldssetfails", when=ValueError, default=broken)

    # Act
    await fallback.reconfigure(
        fallback.config.model_copy(
            update={"default": TimeoutConfig(seconds=2.0)}
        )
    )

    # Assert
    assert _report_of(fallback)["default.seconds"].source == "reconfigure"


class _NoWeakref:
    """An object that takes no weak reference."""

    __slots__ = ()


def test_an_object_without_weak_references_is_still_recorded() -> None:
    """The record falls back to the config when the object takes no weakref."""
    # Arrange
    config = resolve_config(
        LockConfig, explicit=None, kwargs={}, env_prefix="GREL_LOCK_NOREF_"
    )
    item = _NoWeakref()

    # Act
    built = config_module.new_from_config(_NoWeakref, config)
    config_module.claim(item, config)
    config_module._record_for(item, config, config_module.passed_whole(config))

    # Assert
    assert type(built) is _NoWeakref
    assert config_sources(config) is not None


def test_an_algorithm_with_the_environment_off_is_recorded_as_keyword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the environment off, a set `kind` variable stays out of the list."""
    # Arrange
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    monkeypatch.setenv("GREL_RATELIMITER_ALGOOFF_KIND", "token_bucket")
    monkeypatch.setenv("GREL_RATELIMITER_ALGOOFF_WINDOW", "5")

    # Act
    with pytest.warns(EnvLoadOffWarning):
        limiter = RateLimiter.sliding_window("algooff", limit=10, window=60)

    # Assert
    assert _source(limiter, "kind") == FieldSource("keyword")
    assert _source(limiter, "window") == FieldSource(
        "keyword",
        unapplied=(
            Unapplied("GREL_RATELIMITER_ALGOOFF_WINDOW", "keyword", "env"),
        ),
    )


def test_a_config_recorded_twice_is_forgotten_once() -> None:
    """The older record of a collected config finds its entry already gone."""
    # Arrange
    config = resolve_config(
        LockConfig, explicit=None, kwargs={}, env_prefix="GREL_LOCK_TWICEGONE_"
    )
    sources = config_sources(config)
    assert sources is not None
    key = id(config)
    older = config_module._config_sources[key]
    config_module._record(config, sources)

    # Act
    del config
    gc.collect()

    # Assert
    assert key not in config_module._config_sources
    assert older[0]() is None


def test_removed_keys_of_an_object_with_no_record_change_nothing() -> None:
    """An object with no record has no key to flag."""
    config_module._flag_removed_keys(object(), LockConfig(), {}, None)


@pytest.mark.parametrize("component", [Trace, Metrics])
@pytest.mark.parametrize("passed", ["keyword", "variable"])
def test_an_empty_endpoint_reports_the_one_the_exporter_uses(
    monkeypatch: pytest.MonkeyPatch,
    component: type[Trace | Metrics],
    passed: str,
) -> None:
    """The exporter reads an empty endpoint as unset, so the report does too."""
    # Arrange
    monkeypatch.setenv(_OTLP_ENDPOINT, "https://collector:4318")
    if passed == "variable":
        monkeypatch.setenv(f"GREL_{component.__name__.upper()}_ENDPOINT", "")
        item = component(exporter="otlp-http")
    else:
        item = component(exporter="otlp-http", endpoint="")
    micro = Grelmicro(uses=[item])
    item._resolve()

    # Act
    row = micro.describe_config().of(item)["endpoint"]

    # Assert
    assert (row.value, row.variable) == (
        "https://collector:4318",
        _OTLP_ENDPOINT,
    )


@pytest.mark.parametrize("env_load", [False, True])
def test_a_pickled_report_holds_no_credential(
    monkeypatch: pytest.MonkeyPatch, *, env_load: bool
) -> None:
    """The rows are pickled, and the objects they describe are left out."""
    # Arrange
    monkeypatch.setenv("GREL_TRACE_SERVICE_NAME", "shop")
    trace = Trace(
        endpoint="https://app:hunter2@collector:4318",
        basic_auth=("app", "hunter2"),
        env_load=env_load,
    )
    micro = Grelmicro(uses=[trace])
    trace._resolve()
    with only_patterns():
        report = micro.describe_config()

    # Act
    written = pickle.dumps(report)
    read = pickle.loads(written)  # noqa: S301

    # Assert
    assert b"hunter2" not in written
    assert read.render() == report.render()
    assert len(read) == len(report)
    with pytest.raises(KeyError, match="no configuration"):
        read.of(trace)
