"""Every reconfigurable kind reports where its values came from (#664).

One field per kind, set four ways: a keyword argument, an environment
variable, an `ExternalConfig` key and a `reconfigure()` call from code. Each
must report its own source. A kind resolving its config outside
`resolve_config`, as `Fallback` and `Shield` do, is held to the same answer.
"""

from __future__ import annotations

import inspect
import warnings
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest

from grelmicro import Grelmicro
from grelmicro._config import reconfigure_all, sources_for
from grelmicro.coordination.leaderelection import LeaderElection
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.coordination.readwritelock import ReadWriteLock
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.health import HealthChecks
from grelmicro.http import (
    AuthenticatedRequests,
    CachedResponses,
    ConditionalRequests,
    IdempotentRequests,
    OpsServer,
    RateLimitedRequests,
)
from grelmicro.idempotency import Idempotency
from grelmicro.log import AccessLog
from grelmicro.outbox import Outbox
from grelmicro.providers.postgres import PostgresProvider
from grelmicro.resilience import (
    Bulkhead,
    CircuitBreaker,
    Fallback,
    RateLimiter,
    Retry,
    Shield,
    Timeout,
)
from grelmicro.security import ClientAuth, ClientBans, JWTVerifier, OAuthClient
from grelmicro.task import Tasks
from tests._live_patterns import only_patterns
from tests.test_config_contracts import RECONFIGURABLES

if TYPE_CHECKING:
    from collections.abc import Callable

    from grelmicro.describe import InstanceReport


@dataclass(frozen=True)
class _Kind:
    """How to build one kind, and the field the sweep sets on it."""

    build: Callable[[dict[str, Any]], Any]
    field: str
    keyword: Any
    env: str
    base: dict[str, Any]
    reloads: bool = True
    """False when every field only applies at startup, so a key is skipped."""


def _limiter() -> RateLimiter:
    return RateLimiter.sliding_window("sweep-limiter", limit=1, window=1)


_KINDS: dict[str, _Kind] = {
    "LeaderElection": _Kind(
        lambda kw: LeaderElection("sweep", **kw),
        "retry_interval",
        0.5,
        "0.7",
        {},
    ),
    "Lock": _Kind(
        lambda kw: Lock("sweep", backend=MemoryLockAdapter(), **kw),
        "retry_interval",
        0.5,
        "0.7",
        {},
    ),
    "ReadWriteLock": _Kind(
        lambda kw: ReadWriteLock("sweep", **kw),
        "retry_interval",
        0.5,
        "0.7",
        {},
    ),
    "TaskLock": _Kind(
        lambda kw: TaskLock("sweep", backend=MemoryLockAdapter(), **kw),
        "lease_duration",
        120,
        "180",
        {},
    ),
    "HealthChecks": _Kind(
        lambda kw: HealthChecks(name="sweep", **kw), "timeout", 2.0, "3", {}
    ),
    "ConditionalRequests": _Kind(
        lambda kw: ConditionalRequests(name="sweep", **kw),
        "max_body_size",
        1000,
        "2000",
        {},
        reloads=False,
    ),
    "IdempotentRequests": _Kind(
        lambda kw: IdempotentRequests(fingerprint_body=True, **kw),
        "max_body_size",
        1000,
        "2000",
        {},
        reloads=False,
    ),
    "RateLimitedRequests": _Kind(
        lambda kw: RateLimitedRequests(
            _limiter(), name="sweep", key=lambda _request: "k", **kw
        ),
        "max_wait",
        0.5,
        "0.7",
        {},
    ),
    "CachedResponses": _Kind(
        lambda kw: CachedResponses(name="sweep", **kw),
        "max_body_size",
        1000,
        "2000",
        {},
    ),
    "Idempotency": _Kind(
        lambda kw: Idempotency("sweep", **kw), "ttl", 120, "180", {}
    ),
    "AccessLog": _Kind(
        lambda kw: AccessLog(name="sweep", **kw),
        "enduser",
        True,  # noqa: FBT003
        "true",
        {},
    ),
    "Bulkhead": _Kind(
        lambda kw: Bulkhead("sweep", **kw), "max_concurrent", 3, "4", {}
    ),
    "CircuitBreaker": _Kind(
        lambda kw: CircuitBreaker.consecutive_count("sweep", **kw),
        "error_threshold",
        7,
        "8",
        {},
    ),
    "Fallback": _Kind(
        lambda kw: Fallback("sweep", when=ValueError, **kw),
        "default",
        5,
        "6",
        {"default": 1},
    ),
    "RateLimiter": _Kind(
        lambda kw: RateLimiter.sliding_window("sweep", **kw),
        "limit",
        11,
        "12",
        {"limit": 10, "window": 60},
    ),
    "Retry": _Kind(
        lambda kw: Retry("sweep", when=ValueError, **kw),
        "attempts",
        4,
        "5",
        {},
    ),
    "Shield": _Kind(
        lambda kw: Shield("sweep", when=ValueError, **kw),
        "max_rate",
        0.5,
        "0.25",
        {},
    ),
    "Timeout": _Kind(
        lambda kw: Timeout("sweep", **kw), "seconds", 2.0, "3", {"seconds": 1.0}
    ),
    "ClientBans": _Kind(
        lambda kw: ClientBans(name="sweep", **kw), "failures", 7, "8", {}
    ),
    "JWTVerifier": _Kind(
        lambda kw: JWTVerifier.jwks(
            url="https://issuer.example/jwks",
            audience="api",
            issuer="https://issuer.example",
            **kw,
        ),
        "timeout",
        2.0,
        "3",
        {},
    ),
    "OAuthClient": _Kind(
        lambda kw: OAuthClient.discover(
            "https://auth.example.com/",
            client_id="orders-api",
            client_auth=ClientAuth.secret("sweep-secret"),
            **kw,
        ),
        "timeout",
        2.0,
        "3",
        {},
    ),
    "Tasks": _Kind(lambda kw: Tasks(**kw), "shutdown_timeout", 2.0, "3", {}),
}

_IDS = sorted(_KINDS)


def _build(kind: _Kind, kwargs: dict[str, Any]) -> Any:  # noqa: ANN401
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return kind.build({**kind.base, **kwargs})


def _without_field(kind: _Kind) -> Any:  # noqa: ANN401
    """Build with every base value except the field the sweep sets."""
    base = {
        name: value for name, value in kind.base.items() if name != kind.field
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return kind.build(base)


def _report_of(item: Any) -> InstanceReport:  # noqa: ANN401
    """Return the report of `item`, alone among the live patterns."""
    with only_patterns(item):
        return Grelmicro().describe_config().of(item)


def _field(item: Any, kind: _Kind) -> Any:  # noqa: ANN401
    return _report_of(item)[kind.field]


def test_the_sweep_covers_every_reconfigurable_kind() -> None:
    """A kind added to grelmicro is added here, or the sweep says so."""
    assert {name for _, name in RECONFIGURABLES} == set(_KINDS)


@pytest.mark.parametrize("name", _IDS)
def test_a_keyword_reports_keyword(name: str) -> None:
    """The field passed in code reports `keyword`."""
    kind = _KINDS[name]
    item = _build(kind, {kind.field: kind.keyword})
    assert _field(item, kind).source == "keyword"


@pytest.mark.parametrize("name", _IDS)
def test_a_variable_reports_env(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The field read from its instance variable reports `env` and the name."""
    kind = _KINDS[name]
    prefix = _build(kind, {})._env_prefix
    variable = f"{prefix}{kind.field.upper()}"
    monkeypatch.setenv(variable, kind.env)

    item = _without_field(kind)

    field = _field(item, kind)
    assert (field.source, field.variable) == ("env", variable)


@pytest.mark.parametrize(
    "name",
    [name for name in _IDS if _KINDS[name].field not in _KINDS[name].base],
)
def test_a_variable_under_the_gate_is_unapplied(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `GREL_ENV_LOAD=0` the variable is listed as not applied."""
    kind = _KINDS[name]
    prefix = _build(kind, {})._env_prefix
    variable = f"{prefix}{kind.field.upper()}"
    monkeypatch.setenv(variable, kind.env)
    monkeypatch.setenv("GREL_ENV_LOAD", "0")

    item = _build(kind, {})

    lost = [
        (entry.variable, entry.reason) for entry in _field(item, kind).unapplied
    ]
    assert (variable, "env-load-off") in lost


@pytest.mark.parametrize(
    "name", [name for name in _IDS if _KINDS[name].reloads]
)
async def test_an_external_key_reports_external(name: str) -> None:
    """A key from a mounted source reports `external`, under the same heading."""
    kind = _KINDS[name]
    item = _build(kind, {})
    before = _report_of(item)
    key = f"{item._env_prefix}{kind.field.upper()}"

    await reconfigure_all(
        {key: kind.env}, origins={key: ("/etc/grelmicro", False)}
    )

    after = _report_of(item)
    assert (after[kind.field].source, after[kind.field].variable) == (
        "external",
        key,
    )
    assert (after.kind, after.name) == (before.kind, before.name)


@pytest.mark.parametrize("name", _IDS)
async def test_a_code_reconfigure_reports_reconfigure(name: str) -> None:
    """A field `reconfigure()` changed from code reports `reconfigure`."""
    kind = _KINDS[name]
    item = _build(kind, {})
    wanted = getattr(
        _build(kind, {kind.field: kind.keyword}).config, kind.field
    )

    await item.reconfigure(item.config.model_copy(update={kind.field: wanted}))

    assert _field(item, kind).source == "reconfigure"


@pytest.mark.parametrize("name", _IDS)
def test_a_keyword_under_the_gate_reports_keyword(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `GREL_ENV_LOAD=0` a keyword, and an algorithm, still report `keyword`."""
    kind = _KINDS[name]
    monkeypatch.setenv("GREL_ENV_LOAD", "0")

    item = _build(kind, {kind.field: kind.keyword})

    fields = _report_of(item)
    assert fields[kind.field].source == "keyword"
    if "kind" in fields:
        assert fields["kind"].source == "keyword"


def _copy(name: str, item: Any) -> Any:  # noqa: ANN401
    """Build a second object of the same kind from `item`'s config."""
    door = type(item).from_config
    first = next(iter(inspect.signature(door).parameters))
    leading = ("sweep-copy",) if first == "name" else ()
    trailing: tuple[Any, ...] = ()
    extra: dict[str, Any] = {}
    if name == "OAuthClient":
        extra["client_auth"] = ClientAuth.secret()
    if name == "RateLimitedRequests":
        trailing = (_limiter(),)
        extra["key"] = lambda _request: "k"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return door(*leading, item.config, *trailing, **extra)


@pytest.mark.parametrize("name", _IDS)
def test_from_config_of_another_config_reports_from_config(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy reports `from_config`, and the object that read the variable keeps it."""
    # Arrange
    kind = _KINDS[name]
    prefix = _build(kind, {})._env_prefix
    variable = f"{prefix}{kind.field.upper()}"
    monkeypatch.setenv(variable, kind.env)
    first = _without_field(kind)

    # Act
    copy = _copy(name, first)

    # Assert
    copied = sources_for(copy, copy.config)
    assert copied is not None
    assert copied.of(kind.field).source == "from_config"
    field = _field(first, kind)
    assert (field.source, field.variable) == ("env", variable)


def _provider() -> PostgresProvider:
    return PostgresProvider("postgresql://localhost:5432/app")


def _verifier() -> JWTVerifier:
    return JWTVerifier.jwks(
        url="https://issuer.example/jwks",
        audience="api",
        issuer="https://issuer.example",
    )


@dataclass(frozen=True)
class _Registered:
    """A component reported only once registered, and how to build it."""

    build: Callable[..., Any]
    copy: Callable[[Any], Any]
    field: str
    keyword: Any
    env: str | None
    """None for a component that reads no variable."""


_REGISTERED: dict[str, _Registered] = {
    "AuthenticatedRequests": _Registered(
        lambda **kw: AuthenticatedRequests(_verifier(), **kw),
        lambda item: AuthenticatedRequests.from_config(
            _verifier(), item.config
        ),
        "exclude",
        ("/livez",),
        None,
    ),
    "OpsServer": _Registered(
        lambda **kw: OpsServer(name="sweep", **kw),
        lambda item: OpsServer.from_config(item.config, name="sweep-copy"),
        "port",
        9001,
        "9002",
    ),
    "Outbox": _Registered(
        lambda **kw: Outbox(_provider(), name="sweep", **kw),
        lambda item: Outbox.from_config(
            _provider(), item.config, name="sweep-copy"
        ),
        "batch_size",
        7,
        "8",
    ),
}


def _registered_field(item: Any, field: str) -> Any:  # noqa: ANN401
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with only_patterns(item):
            return Grelmicro(uses=[item]).describe_config().of(item)[field]


@pytest.mark.parametrize("name", sorted(_REGISTERED))
def test_a_registered_component_reports_keyword_and_default(name: str) -> None:
    """A keyword reports `keyword`, and the same component without it `default`."""
    # Arrange
    kind = _REGISTERED[name]

    # Act
    given = kind.build(**{kind.field: kind.keyword})
    left_out = kind.build()

    # Assert
    assert _registered_field(given, kind.field).source == "keyword"
    assert _registered_field(left_out, kind.field).source == "default"


@pytest.mark.parametrize(
    "name", sorted(name for name, kind in _REGISTERED.items() if kind.env)
)
def test_a_registered_component_reports_env_and_its_copy_from_config(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The component that read the variable reports it, and its copy `from_config`."""
    # Arrange
    kind = _REGISTERED[name]
    first = kind.build()
    resolved = sources_for(first, first.config)
    assert resolved is not None
    variable = f"{resolved.env_prefix}{kind.field.upper()}"
    monkeypatch.setenv(variable, str(kind.env))
    first = kind.build()

    # Act
    copy = kind.copy(first)

    # Assert
    field = _registered_field(first, kind.field)
    assert (field.source, field.variable) == ("env", variable)
    assert _registered_field(copy, kind.field).source == "from_config"


@pytest.mark.parametrize("name", sorted(_REGISTERED))
def test_a_registered_copy_of_a_keyword_reports_from_config(name: str) -> None:
    """A copy of a component built with a keyword reports `from_config`."""
    # Arrange
    kind = _REGISTERED[name]
    first = kind.build(**{kind.field: kind.keyword})

    # Act
    copy = kind.copy(first)

    # Assert
    assert _registered_field(copy, kind.field).source == "from_config"
    assert _registered_field(first, kind.field).source == "keyword"


def _cached(**kwargs: Any) -> CachedResponses:  # noqa: ANN401
    return CachedResponses(name="sweepnone", **kwargs)


def _verifier_without_audience(**kwargs: Any) -> JWTVerifier:  # noqa: ANN401
    return JWTVerifier.jwks(
        url="https://issuer.example/jwks",
        issuer="https://issuer.example",
        name="sweepnone",
        **kwargs,
    )


@pytest.mark.parametrize(
    ("build", "field", "raw", "other", "other_raw"),
    [
        (_cached, "vary_by_query", '["page"]', "max_body_size", "2000"),
        (_verifier_without_audience, "audience", "api", "timeout", "3"),
    ],
    ids=["CachedResponses", "JWTVerifier"],
)
def test_a_none_keyword_put_back_over_a_variable_keeps_the_record(
    build: Callable[..., Any],
    field: str,
    raw: str,
    other: str,
    other_raw: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`None` passed in code reports `keyword`, and the other fields keep theirs."""
    # Arrange
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        prefix = build(**{field: None})._env_prefix
    variable = f"{prefix}{field.upper()}"
    other_variable = f"{prefix}{other.upper()}"
    monkeypatch.setenv(variable, raw)
    monkeypatch.setenv(other_variable, other_raw)

    # Act
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        item = build(**{field: None})

    # Assert
    fields = _report_of(item)
    assert getattr(item.config, field) is None
    assert fields[field].source == "keyword"
    assert variable in [lost.variable for lost in fields[field].unapplied]
    assert (fields[other].source, fields[other].variable) == (
        "env",
        other_variable,
    )
