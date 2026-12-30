"""Every float or timedelta field on a `*Config` is listed by what it is."""

import importlib
import pkgutil
import typing
from collections.abc import Callable, Collection
from datetime import timedelta

from pydantic import BaseModel

import grelmicro
from grelmicro._duration import Duration, Retention

WAITS = frozenset(
    {
        ("BulkheadConfig", "max_wait"),
        ("DiscoveryConfig", "retry_interval"),
        ("DiscoveryConfig", "timeout"),
        ("HealthChecksConfig", "timeout"),
        ("IdempotentRequestsConfig", "max_wait"),
        ("IdempotentRequestsConfig", "pool_timeout"),
        ("JWKSConfig", "retry_interval"),
        ("JWKSConfig", "timeout"),
        ("LeaderElectionConfig", "backend_timeout"),
        ("LeaderElectionConfig", "error_interval"),
        ("LeaderElectionConfig", "retry_interval"),
        ("LockConfig", "retry_interval"),
        ("MetricsConfig", "export_interval"),
        ("MetricsConfig", "export_timeout"),
        ("MetricsConfig", "shutdown_timeout"),
        ("OAuthClientConfig", "retry_interval"),
        ("OAuthClientConfig", "timeout"),
        ("OpsServerConfig", "request_timeout"),
        ("OpsServerConfig", "shutdown_timeout"),
        ("OutboxConfig", "poll_interval"),
        ("OutboxConfig", "retry_base"),
        ("OutboxConfig", "retry_max"),
        ("PostgresConfig", "command_timeout"),
        ("RateLimitedRequestsConfig", "max_wait"),
        ("RedisConfig", "connect_timeout"),
        ("RedisConfig", "socket_timeout"),
        ("ReadWriteLockConfig", "retry_interval"),
        ("RetryConfig", "max_seconds"),
        ("SemaphoreConfig", "retry_interval"),
        ("TasksConfig", "shutdown_timeout"),
        ("TimeoutConfig", "seconds"),
        ("TraceConfig", "shutdown_timeout"),
        ("ValkeyConfig", "connect_timeout"),
        ("ValkeyConfig", "socket_timeout"),
    }
)
"""Waits, timeouts passed to I/O and loop cadences, which stay float seconds."""

NOT_MOVED_YET: frozenset[tuple[str, str]] = frozenset()
"""Stored or enforced durations that do not take the shared duration type yet."""

NOT_DURATIONS = frozenset(
    {
        ("ApiShieldConfig", "max_rate"),
        ("FailureRateConfig", "failure_rate"),
        ("InternalShieldConfig", "max_rate"),
        ("LeaderElectionConfig", "retry_jitter"),
        ("LockConfig", "retry_jitter"),
        ("OutboxConfig", "retry_jitter"),
        ("RateLimitFilterConfig", "cost"),
        ("RateLimitFilterConfig", "refill_rate"),
        ("ReadWriteLockConfig", "retry_jitter"),
        ("SemaphoreConfig", "retry_jitter"),
        ("SlowShieldConfig", "max_rate"),
        ("TokenBucketConfig", "refill_rate"),
        ("TraceConfig", "sample_ratio"),
        ("_BaseShieldConfig", "max_rate"),
    }
)
"""Floats that are rates, ratios or fractions, not durations."""

_SHARED_CHECKS = [
    typing.get_args(shared)[1:] for shared in (Duration, Retention)
]
"""The validators of each shared duration type."""


def _shared(metadata: Collection[object]) -> bool:
    """Return whether `metadata` carries every check of one shared type."""
    return any(
        all(check in metadata for check in checks) for checks in _SHARED_CHECKS
    )


def _import_all() -> None:
    for module in pkgutil.walk_packages(
        grelmicro.__path__, prefix="grelmicro."
    ):
        importlib.import_module(module.name)


def _subclasses(cls: type[BaseModel]) -> set[type[BaseModel]]:
    found = set()
    for sub in cls.__subclasses__():
        found.add(sub)
        found |= _subclasses(sub)
    return found


def _bare(annotation: object, kind: type) -> bool:
    """Return whether `kind` appears in `annotation` outside a shared type."""
    if annotation is kind:
        return True
    if isinstance(annotation, list):
        return any(_bare(arg, kind) for arg in annotation)
    args = typing.get_args(annotation)
    if typing.get_origin(annotation) is typing.Annotated:
        if _shared(args[1:]):
            return False
        return _bare(args[0], kind)
    return any(_bare(arg, kind) for arg in args)


def _unshared(config: type[BaseModel], name: str) -> bool:
    field = config.model_fields[name]
    if _bare(field.annotation, float):
        return True
    if _shared(field.metadata):
        return False
    return _bare(field.annotation, timedelta)


def _configs() -> list[type[BaseModel]]:
    _import_all()
    return [
        config
        for config in _subclasses(BaseModel)
        if config.__module__.startswith("grelmicro")
        and config.__name__.endswith("Config")
    ]


def _listed_fields() -> set[tuple[str, str]]:
    return {
        (config.__name__, name)
        for config in _configs()
        for name in config.model_fields
        if _unshared(config, name)
    }


def test_every_float_or_timedelta_field_is_listed() -> None:
    """A float or timedelta field not on the shared type is listed."""
    assert _listed_fields() - WAITS - NOT_MOVED_YET - NOT_DURATIONS == set()


def test_every_listed_duration_still_exists() -> None:
    """Each listed field is still a float or timedelta on its `*Config`."""
    assert (WAITS | NOT_MOVED_YET | NOT_DURATIONS) - _listed_fields() == set()


def test_no_duration_is_both_a_wait_and_not_moved() -> None:
    """A field is in one list at most."""
    assert not WAITS & NOT_MOVED_YET
    assert not (WAITS | NOT_MOVED_YET) & NOT_DURATIONS


def test_every_config_name_is_unique() -> None:
    """No two `*Config` classes share a name, so the lists name one each."""
    names = [config.__name__ for config in _configs()]
    assert sorted(name for name in set(names) if names.count(name) > 1) == []


class _OptionalDuration(BaseModel):
    ttl: Duration | None = None


class _Kept(BaseModel):
    keep: Retention


class _FloatsInside(BaseModel):
    delays: tuple[float, ...] = ()
    by_name: dict[str, timedelta] = {}
    on_wait: Callable[[float], None] | None = None


def test_an_optional_duration_is_shared() -> None:
    """A `Duration | None` field is on the shared type."""
    assert not _unshared(_OptionalDuration, "ttl")


def test_duration_contract_retention_counts_as_shared() -> None:
    """A `Retention` field is on a shared type."""
    # Act / Assert
    assert not _unshared(_Kept, "keep")


def test_a_float_or_timedelta_inside_a_container_is_found() -> None:
    """A float or timedelta inside a tuple or a dict is found."""
    assert _unshared(_FloatsInside, "delays")
    assert _unshared(_FloatsInside, "by_name")
    assert _unshared(_FloatsInside, "on_wait")
