"""A source key that replaces a keyword argument warns, until 0.47.0 keeps the keyword."""

from __future__ import annotations

import contextlib
import copy
import gc
import importlib
import logging
import pickle
import pkgutil
import sys
import warnings
import weakref
from collections import OrderedDict
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, Self

import pytest
from pydantic import BaseModel

import grelmicro
from grelmicro._config import (
    Reconfigurable,
    differs,
    reconfigure_all,
    same_config,
)
from grelmicro._deprecation import (
    KEYWORD_OVERRIDDEN,
    keyword_overridden,
    mounted_json,
)
from grelmicro._json import json_loads
from grelmicro.config import ExternalConfig, FileConfigAdapter
from grelmicro.coordination.leaderelection import LeaderElection
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import (
    MemoryLockAdapter,
    MemoryReadWriteLockAdapter,
)
from grelmicro.coordination.readwritelock import ReadWriteLock
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.errors import Grelmicro047Warning, SettingsValidationError
from grelmicro.health import HealthChecks
from grelmicro.http import (
    CachedResponses,
    ConditionalRequests,
    IdempotentRequests,
    RateLimitedRequests,
)
from grelmicro.idempotency import Idempotency
from grelmicro.log._access import AccessLog
from grelmicro.resilience import (
    Bulkhead,
    CircuitBreaker,
    ConstantBackoff,
    Fallback,
    RateLimiter,
    Retry,
    Shield,
    Timeout,
)
from grelmicro.resilience.fallback import FallbackConfig
from grelmicro.security.bans import ClientBans
from grelmicro.security.jwt import JWTKey, JWTVerifier
from grelmicro.security.oauth import ClientAuth, OAuthClient
from grelmicro.task._tasks import Tasks
from tests._clock import run_passes
from tests._future import NO_ISSUER, POSITIONAL_BACKOFF
from tests._warnings import without_resource_warnings

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path
    from types import TracebackType

    from grelmicro.clock import VirtualClock

pytestmark = [pytest.mark.timeout(5), pytest.mark.filterwarnings(NO_ISSUER)]


@pytest.fixture(autouse=True)
def _fresh_mounted_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forget the mounted keys a test before warned for as JSON."""
    monkeypatch.setattr("grelmicro._config._warned_mounted_json", set())


POLL_INTERVAL = 10.0
"""Poll interval, in virtual seconds."""

_MESSAGE = (
    "The `lease_duration` value passed in code to `Lock` wins over the "
    "`GREL_LOCK_BASKET_LEASE_DURATION` key of an `ExternalConfig` source from "
    "0.47.0. Until then the key replaces the value passed in code. Remove the "
    "`GREL_LOCK_BASKET_LEASE_DURATION` key, or the `lease_duration` value "
    "from the code."
)
"""The warning for `Lock("basket", lease_duration=60)`, word for word."""


class _Source:
    """A ConfigBackend that returns the next queued mapping on each load.

    The last mapping repeats once the queue runs out.
    """

    def __init__(self, *script: Mapping[str, str]) -> None:
        self._script = list(script)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def load(self) -> Mapping[str, str] | None:
        if len(self._script) > 1:
            return self._script.pop(0)
        return self._script[0]


def _lock(
    name: str,
    *,
    lease_duration: int | None = None,
    retry_interval: float | None = None,
) -> Lock:
    """Return a lock on a memory adapter, with only the given keywords."""
    return Lock(
        name,
        backend=MemoryLockAdapter(),
        lease_duration=lease_duration,
        retry_interval=retry_interval,
    )


def _ours(caught: list[warnings.WarningMessage]) -> list[str]:
    """Return the messages of the `Grelmicro047Warning`s in `caught`."""
    return [
        str(warning.message)
        for warning in caught
        if issubclass(warning.category, Grelmicro047Warning)
    ]


def test_message_names_the_field_the_key_and_the_keyword() -> None:
    """The message names all three and the release that switches."""
    entry = keyword_overridden(
        component="Lock",
        field="lease_duration",
        key="GREL_LOCK_BASKET_LEASE_DURATION",
    )

    assert entry.message == _MESSAGE
    assert entry.category is Grelmicro047Warning
    assert KEYWORD_OVERRIDDEN.switch_in == "0.47.0"


async def test_key_over_keyword_warns_once_and_applies_the_key() -> None:
    """The source value applies as before, with one warning at the build line."""
    lock = Lock("basket", backend=MemoryLockAdapter(), lease_duration=60)
    built_at = sys._getframe().f_lineno - 1
    source = _Source({"GREL_LOCK_BASKET_LEASE_DURATION": "30"})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(config=source, reload_interval=999.0):
            assert lock.config.lease_duration == timedelta(seconds=30)

    assert _ours(caught) == [_MESSAGE]
    (warning,) = [
        w
        for w in without_resource_warnings(caught)
        if w.category is Grelmicro047Warning
    ]
    assert (warning.filename, warning.lineno) == (__file__, built_at)


async def test_key_that_applies_in_another_case_warns_too() -> None:
    """A key spelled with a letter whose case maps apart still warns.

    The KELVIN SIGN reads as `k` once lowercased, as a key applies, though
    its uppercase spelling is not `K`.
    """
    retry = Retry.constant("x", when=ValueError)
    source = _Source({"GREL_RETRY_X_BAC\u212aOFF": '{"kind": "exponential"}'})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(config=source, reload_interval=999.0):
            assert retry.config.backoff.kind == "exponential"

    assert len(_ours(caught)) == 1


async def test_field_not_passed_as_keyword_never_warns() -> None:
    """A key for a field left at its default applies with no warning."""
    lock = _lock("plain")
    source = _Source({"GREL_LOCK_PLAIN_LEASE_DURATION": "30"})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(config=source, reload_interval=999.0):
            assert lock.config.lease_duration == timedelta(seconds=30)

    assert _ours(caught) == []


async def test_key_equal_to_the_keyword_never_warns() -> None:
    """A key that holds the keyword value changes nothing, so it warns nothing."""
    lock = _lock("same", lease_duration=60)
    source = _Source({"GREL_LOCK_SAME_LEASE_DURATION": "60"})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(config=source, reload_interval=999.0):
            assert lock.config.lease_duration == timedelta(seconds=60)

    assert _ours(caught) == []


async def test_reload_does_not_warn_again() -> None:
    """A reload that applies the key again, or a new value, does not re-warn."""
    lock = _lock("again", lease_duration=60)
    source = _Source(
        {"GREL_LOCK_AGAIN_LEASE_DURATION": "30"},
        {"GREL_LOCK_AGAIN_LEASE_DURATION": "30"},
        {"GREL_LOCK_AGAIN_LEASE_DURATION": "40"},
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(
            config=source, reload_interval=999.0
        ) as external:
            await external.reload()
            await external.reload()
            assert lock.config.lease_duration == timedelta(seconds=40)

    assert len(_ours(caught)) == 1


async def test_secrets_source_warns_too() -> None:
    """A key in the secrets source warns the same way."""
    lock = _lock("secret", lease_duration=60)
    secrets = _Source({"GREL_LOCK_SECRET_LEASE_DURATION": "30"})

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(secrets=secrets, reload_interval=999.0):
            assert lock.config.lease_duration == timedelta(seconds=30)

    assert _ours(caught) == [
        keyword_overridden(
            component="Lock",
            field="lease_duration",
            key="GREL_LOCK_SECRET_LEASE_DURATION",
        ).message
    ]


async def test_several_components_each_warn_once_per_field() -> None:
    """Each component and field warns once, and the others still apply."""
    first = _lock("first", lease_duration=60, retry_interval=1)
    second = _lock("second", lease_duration=60)
    source = _Source(
        {
            "GREL_LOCK_FIRST_LEASE_DURATION": "30",
            "GREL_LOCK_FIRST_RETRY_INTERVAL": "2",
            "GREL_LOCK_SECOND_LEASE_DURATION": "20",
        }
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        async with ExternalConfig(
            config=source, reload_interval=999.0
        ) as external:
            await external.reload()

    assert sorted(_ours(caught)) == sorted(
        keyword_overridden(component="Lock", field=field, key=key).message
        for field, key in (
            ("lease_duration", "GREL_LOCK_FIRST_LEASE_DURATION"),
            ("retry_interval", "GREL_LOCK_FIRST_RETRY_INTERVAL"),
            ("lease_duration", "GREL_LOCK_SECOND_LEASE_DURATION"),
        )
    )
    assert first.config.lease_duration == timedelta(seconds=30)
    assert first.config.retry_interval == 2.0  # noqa: PLR2004
    assert second.config.lease_duration == timedelta(seconds=20)


async def test_error_filter_raises_at_open_after_every_component_applied() -> (
    None
):
    """Under an error filter, opening raises once every component is applied."""
    first = _lock("strict", lease_duration=60)
    second = _lock("strict2", lease_duration=60)
    source = _Source(
        {
            "GREL_LOCK_STRICT_LEASE_DURATION": "30",
            "GREL_LOCK_STRICT2_LEASE_DURATION": "20",
        }
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(Grelmicro047Warning):
            async with ExternalConfig(config=source, reload_interval=999.0):
                pass  # pragma: no cover

    assert first.config.lease_duration == timedelta(seconds=30)
    assert second.config.lease_duration == timedelta(seconds=20)


async def test_error_filter_keeps_the_reload_loop_running(
    clock: VirtualClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A warning raised by an error filter is logged and the loop polls on."""
    lock = _lock("loop", lease_duration=60)
    source = _Source(
        {},
        {"GREL_LOCK_LOOP_LEASE_DURATION": "30"},
        {"GREL_LOCK_LOOP_LEASE_DURATION": "40"},
    )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        async with ExternalConfig(config=source, reload_interval=POLL_INTERVAL):
            assert lock.config.lease_duration == timedelta(seconds=60)
            with caplog.at_level(logging.WARNING, logger="grelmicro"):
                await run_passes(clock, POLL_INTERVAL)
            assert lock.config.lease_duration == timedelta(seconds=30)
            assert "Grelmicro047Warning" in caplog.text

            await run_passes(clock, POLL_INTERVAL)
            assert lock.config.lease_duration == timedelta(seconds=40)


_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE"
    "ZtR0sYpWFQyKX0f0lHdwq0HJ5wNSp2ZIG8oEgWpI0b2o5wnf9Bf6dKJiA7mR2k9C"
    "pHqf7cJm4vhdC6lH3+H2Bw==\n"
    "-----END PUBLIC KEY-----\n"
)
"""A P-256 public key, only parsed."""


def _jwt_keys(**options: Any) -> JWTVerifier:  # noqa: ANN401
    """Return a verifier holding one key, built with `options`."""
    return JWTVerifier.keys(
        JWTKey.pem(_PEM, algorithm="ES256", kid="k1"),
        name="kwjwt",
        **options,
    )


def _jwt_jwks(**options: Any) -> JWTVerifier:  # noqa: ANN401
    """Return a verifier of a published key set, built with `options`."""
    return JWTVerifier.jwks(
        "https://auth.example/jwks.json", name="kwjwks", **options
    )


def _jwt_discover(**options: Any) -> JWTVerifier:  # noqa: ANN401
    """Return a discovering verifier, built with `options`."""
    return JWTVerifier.discover(
        "https://auth.example/", name="kwdisc", **options
    )


def _oauth(factory: str) -> Callable[..., OAuthClient]:
    """Return a builder of an `OAuthClient` through `factory`."""

    def build(**options: Any) -> OAuthClient:  # noqa: ANN401
        auth = ClientAuth.secret("s3cret")
        if factory == "discover":
            return OAuthClient.discover(
                "https://auth.example/",
                client_auth=auth,
                client_id="kw",
                name="kwdiscover",
                **options,
            )
        return OAuthClient.endpoint(
            "https://auth.example/token",
            client_auth=auth,
            client_id="kw",
            name="kwendpoint",
            **options,
        )

    return build


EVERY_COMPONENT = [
    pytest.param(
        lambda: Lock("kw", backend=MemoryLockAdapter(), lease_duration=60),
        "lease_duration",
        "30",
        id="Lock",
    ),
    pytest.param(
        lambda: ReadWriteLock(
            "kw", backend=MemoryReadWriteLockAdapter(), lease_duration=60
        ),
        "lease_duration",
        "30",
        id="ReadWriteLock",
    ),
    pytest.param(
        lambda: TaskLock("kw", backend=MemoryLockAdapter(), lease_duration=60),
        "lease_duration",
        "30",
        id="TaskLock",
    ),
    pytest.param(
        lambda: LeaderElection("kw", retry_interval=2),
        "retry_interval",
        "3",
        id="LeaderElection",
    ),
    pytest.param(
        lambda: HealthChecks(name="kw", timeout=5),
        "timeout",
        "9",
        id="HealthChecks",
    ),
    pytest.param(
        lambda: RateLimitedRequests(
            RateLimiter.sliding_window("kwhttp", limit=10, window=1),
            name="kw",
            key=lambda _request: "caller",
            max_wait=1,
        ),
        "max_wait",
        "2",
        id="RateLimitedRequests",
    ),
    pytest.param(
        lambda: CachedResponses(name="kw", ttl=30),
        "ttl",
        "60",
        id="CachedResponses",
    ),
    pytest.param(
        lambda: CachedResponses(name="kwq", vary_by_query=None),
        "vary_by_query",
        '["page"]',
        id="CachedResponses-vary_by_query-None",
    ),
    pytest.param(
        lambda: Idempotency("kw", ttl=3600),
        "ttl",
        "60",
        id="Idempotency",
    ),
    pytest.param(
        lambda: AccessLog(name="kw", quiet=("/healthz",)),
        "quiet",
        '["/ready"]',
        id="AccessLog",
    ),
    pytest.param(
        lambda: ClientBans(name="kw", failures=3),
        "failures",
        "9",
        id="ClientBans",
    ),
    pytest.param(
        lambda: Tasks(env_prefix="GREL_TASK_KW_", shutdown_timeout=5),
        "shutdown_timeout",
        "9",
        id="Tasks",
    ),
    pytest.param(
        lambda: Bulkhead("kw", max_concurrent=3),
        "max_concurrent",
        "9",
        id="Bulkhead",
    ),
    pytest.param(
        lambda: Timeout("kw", seconds=5),
        "seconds",
        "9",
        id="Timeout",
    ),
    pytest.param(
        lambda: Retry.exponential("kw", when=ValueError, attempts=3),
        "attempts",
        "9",
        id="Retry",
    ),
    pytest.param(
        lambda: CircuitBreaker.consecutive_count("kw", error_threshold=3),
        "error_threshold",
        "9",
        id="CircuitBreaker",
    ),
    pytest.param(
        lambda: RateLimiter.sliding_window("kw", limit=10, window=1),
        "limit",
        "99",
        id="RateLimiter",
    ),
    pytest.param(
        lambda: Fallback("kw", when=ValueError, default=1),
        "default",
        "plain",
        id="Fallback",
    ),
    pytest.param(
        lambda: Shield("kw", when=TimeoutError, max_rate=2.0),
        "max_rate",
        "9",
        id="Shield",
    ),
    pytest.param(
        lambda: Shield.api("kwapi", when=TimeoutError, max_rate=2.0),
        "max_rate",
        "9",
        id="Shield.api",
    ),
    pytest.param(
        lambda: _jwt_keys(audience="orders", cache_size=5),
        "cache_size",
        "9",
        id="JWTVerifier.keys",
    ),
    pytest.param(
        lambda: _jwt_jwks(audience="orders", ttl=60),
        "ttl",
        "90",
        id="JWTVerifier.jwks",
    ),
    pytest.param(
        lambda: _jwt_discover(audience="orders", ttl=60),
        "ttl",
        "90",
        id="JWTVerifier.discover",
    ),
    pytest.param(
        lambda: _oauth("discover")(timeout=5),
        "timeout",
        "9",
        id="OAuthClient.discover",
    ),
    pytest.param(
        lambda: _oauth("endpoint")(timeout=5),
        "timeout",
        "9",
        id="OAuthClient.endpoint",
    ),
]
"""Every component that registers for reload, with one keyword and a new value."""


@pytest.mark.parametrize(("build", "field", "value"), EVERY_COMPONENT)
async def test_every_component_warns_once_for_a_replaced_keyword(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
    field: str,
    value: str,
) -> None:
    """A key over a keyword argument warns once, on every reloadable component."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    # A component another test built under the same name, held only by a
    # reference cycle, would reload and warn too.
    gc.collect()
    component = build()
    prefix = component._env_prefix
    assert prefix is not None
    key = f"{prefix}{field}".upper()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await reconfigure_all({key: value})
        await reconfigure_all({key: value})

    assert _ours(caught) == [
        keyword_overridden(
            component=type(component).__name__, field=field, key=key
        ).message
    ]


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            lambda: ConditionalRequests(name="kwfixed", max_body_size=1000),
            id="ConditionalRequests",
        ),
        pytest.param(
            lambda: IdempotentRequests(
                name="kwfixed", fingerprint_body=False, max_wait=3
            ),
            id="IdempotentRequests",
        ),
    ],
)
async def test_a_component_no_key_reloads_never_warns(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
) -> None:
    """Every field of these is fixed at startup, so no key replaces a keyword."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    component = build()
    prefix = component._env_prefix
    assert prefix is not None
    field = next(iter(component._keywords or {}))

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await reconfigure_all({f"{prefix}{field}".upper(): "9"})

    assert _ours(caught) == []


@pytest.mark.parametrize(
    ("build", "field"),
    [
        pytest.param(
            lambda: _jwt_keys(audience=None, cache_size=5),
            "audience",
            id="JWTVerifier-audience-None",
        ),
        pytest.param(
            lambda: CachedResponses(name="kwcopy", ttl=30, vary_by_query=None),
            "vary_by_query",
            id="CachedResponses-vary_by_query-None",
        ),
    ],
)
def test_a_none_keyword_put_back_on_a_copy_stays_recorded(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
    field: str,
) -> None:
    """A `None` keyword written onto a copy of the config is still a keyword.

    The copy keeps the other keywords too.
    """
    monkeypatch.setenv("GREL_ENV_LOAD", "0")

    keywords = build()._keywords or {}

    assert field in keywords
    assert keywords[field] is None
    assert len(keywords) > 1


async def _warned_for(mapping: Mapping[str, str]) -> list[str]:
    """Return the `Grelmicro047Warning` messages one reload of `mapping` gives."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await reconfigure_all(mapping)
    return _ours(caught)


def _retry_message(name: str, field: str) -> str:
    """Return the warning for `field` of `Retry(name)`."""
    key = f"GREL_RETRY_{name.upper()}_{field.upper()}"
    return keyword_overridden(component="Retry", field=field, key=key).message


async def test_a_value_a_factory_fills_in_is_not_passed_in_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`attempts` left out of a factory is not recorded, so its key never warns."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    retry = Retry.exponential("kwfill", when=ValueError)

    warned = await _warned_for({"GREL_RETRY_KWFILL_ATTEMPTS": "5"})

    assert warned == []
    assert retry.config.attempts == 5  # noqa: PLR2004


async def test_a_value_written_in_a_factory_call_is_passed_in_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`attempts=` written in a factory call warns, and so does the backoff it names."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    retry = Retry.constant("kwwrite", when=ValueError, attempts=4)

    warned = await _warned_for(
        {
            "GREL_RETRY_KWWRITE_ATTEMPTS": "5",
            "GREL_RETRY_KWWRITE_BACKOFF": '{"kind": "exponential"}',
        }
    )

    assert sorted(warned) == sorted(
        _retry_message("kwwrite", field) for field in ("attempts", "backoff")
    )
    assert retry.config.attempts == 5  # noqa: PLR2004


@pytest.mark.filterwarnings(POSITIONAL_BACKOFF)
async def test_a_positional_argument_is_passed_in_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value passed by position counts as passed in code."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    retry = Retry("kwpos", ConstantBackoff(delay=1.0), when=ValueError)

    warned = await _warned_for(
        {"GREL_RETRY_KWPOS_BACKOFF": '{"kind": "constant", "delay": 2}'}
    )

    assert warned == [_retry_message("kwpos", "backoff")]
    assert retry.config.backoff == ConstantBackoff(delay=2.0)


class _Ambiguous:
    """A value whose comparisons answer neither true nor false, as numpy does."""

    def __eq__(self, other: object) -> Any:  # noqa: ANN401
        return _NoTruth()

    def __ne__(self, other: object) -> Any:  # noqa: ANN401
        return _NoTruth()

    __hash__ = object.__hash__


class _NoTruth:
    """A comparison result that refuses to read as a bool."""

    def __bool__(self) -> bool:
        msg = "the truth value is ambiguous"
        raise ValueError(msg)


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        pytest.param(1, 1, False, id="equal"),
        pytest.param(1, 2, True, id="different"),
        pytest.param(_Ambiguous(), 1, True, id="non-bool"),
    ],
)
def test_differs_reads_an_unclear_comparison_as_changed(
    left: object,
    right: object,
    expected: bool,  # noqa: FBT001
) -> None:
    """A comparison that raises or answers a non-bool counts as a change."""
    assert differs(left, right) is expected


async def test_a_value_that_breaks_a_comparison_reads_as_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value that breaks a comparison is replaced, and the next component still applies."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback("kwodd", when=ValueError, default=_Ambiguous())
    lock = _lock("kwafter", lease_duration=60)

    warned = await _warned_for(
        {
            "GREL_FALLBACK_KWODD_DEFAULT": "plain",
            "GREL_LOCK_KWAFTER_LEASE_DURATION": "30",
        }
    )

    assert lock.config.lease_duration == timedelta(seconds=30)
    assert fallback.config.default == "plain"
    assert sorted(warned) == sorted(
        [
            keyword_overridden(
                component="Lock",
                field="lease_duration",
                key="GREL_LOCK_KWAFTER_LEASE_DURATION",
            ).message,
            keyword_overridden(
                component="Fallback",
                field="default",
                key="GREL_FALLBACK_KWODD_DEFAULT",
            ).message,
        ]
    )


async def test_a_warning_promoted_to_an_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning a filter turns into an error is not swallowed as a bad value."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    lock = _lock("kwpromoted")

    async def warn(_self: Lock, _new_config: object) -> None:
        warnings.warn("promoted", UserWarning, stacklevel=1)

    monkeypatch.setattr(Lock, "_apply_reconfigure", warn)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(UserWarning, match="promoted"):
            await reconfigure_all({"GREL_LOCK_KWPROMOTED_LEASE_DURATION": "30"})
    assert lock.config.lease_duration != timedelta(seconds=30)


async def test_a_bug_in_a_component_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error no source value causes, such as `AttributeError`, is not swallowed."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    lock = _lock("kwbug")

    async def broken(_self: Lock, _new_config: object) -> None:
        msg = "bug"
        raise AttributeError(msg)

    monkeypatch.setattr(Lock, "_apply_reconfigure", broken)

    with pytest.raises(AttributeError, match="bug"):
        await reconfigure_all({"GREL_LOCK_KWBUG_LEASE_DURATION": "30"})
    assert lock.config.lease_duration != timedelta(seconds=30)


@pytest.mark.parametrize(
    ("passed", "mounted", "json"),
    [
        pytest.param(2, "2", True, id="json"),
        pytest.param(2, "plain", False, id="not-json"),
    ],
)
async def test_a_mounted_fallback_default_over_a_keyword_warns_for_both(
    monkeypatch: pytest.MonkeyPatch,
    passed: object,
    mounted: str,
    json: bool,  # noqa: FBT001
) -> None:
    """A mounted `DEFAULT` replaces the keyword as text, and warns for each change."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback("kwdefault", when=ValueError, default=passed)
    key = "GREL_FALLBACK_KWDEFAULT_DEFAULT"

    warned = await _warned_for({key: mounted})

    assert fallback.config.default == mounted
    message = keyword_overridden(
        component="Fallback", field="default", key=key
    ).message
    assert warned == [message, *([_json_message(key)] if json else [])]


async def test_a_mounted_fallback_default_equal_to_the_keyword_never_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Text equal to the keyword and not JSON changes nothing."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback("kwsame", when=ValueError, default="plain")

    assert await _warned_for({"GREL_FALLBACK_KWSAME_DEFAULT": "plain"}) == []
    assert fallback.config.default == "plain"


async def test_an_equal_default_from_reconfigure_replaces_the_kept_keyword() -> (
    None
):
    """The kept keyword value follows an equal object, so the old one is freed."""
    original = bytearray(b"x" * 16)
    fallback = Fallback("kwequal", when=ValueError, default=original)
    fresh = bytearray(b"x" * 16)

    await fallback.reconfigure(
        fallback.config.model_copy(update={"when": KeyError, "default": fresh})
    )

    keywords = fallback._keywords
    assert keywords is not None
    assert keywords["default"] is fresh


@pytest.mark.parametrize(
    "factory",
    [Retry.exponential, Retry.constant],
    ids=["exponential", "constant"],
)
@pytest.mark.parametrize("attempts", [2.5, "abc"], ids=["float", "text"])
def test_a_factory_refuses_attempts_as_before(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[..., Retry],
    attempts: object,
) -> None:
    """A factory validates `attempts` as it did, never cutting or casting it."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")

    with pytest.raises(SettingsValidationError, match="attempts"):
        factory("kwbad", when=ValueError, attempts=attempts)


@pytest.mark.parametrize(
    "factory",
    [Retry.exponential, Retry.constant],
    ids=["exponential", "constant"],
)
def test_a_factory_reads_attempts_none_as_left_out(
    monkeypatch: pytest.MonkeyPatch,
    factory: Callable[..., Retry],
) -> None:
    """`attempts=None` takes the default, as before, and is not passed in code."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")

    retry = factory("kwnone", when=ValueError, attempts=None)

    assert retry.config.attempts == 3  # noqa: PLR2004
    assert "attempts" not in (retry._keywords or {})


_DEEP = "[" * 100_000 + "]" * 100_000
"""A JSON document nested too deep to parse, as a mounted value."""


@pytest.mark.filterwarnings("ignore::grelmicro.errors.Grelmicro047Warning")
async def test_a_deep_mounted_default_applies_as_text_at_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value too deep to parse is kept as text, as the variable is."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback("kwdeep", when=ValueError, default=2)
    source = _Source({"GREL_FALLBACK_KWDEEP_DEFAULT": _DEEP})

    async with ExternalConfig(config=source, reload_interval=999.0):
        assert fallback.config.default == _DEEP


@pytest.mark.filterwarnings("ignore::grelmicro.errors.Grelmicro047Warning")
async def test_a_deep_mounted_container_is_refused_and_the_rest_applies() -> (
    None
):
    """A container field too deep to parse is refused, and the next key applies."""
    access = AccessLog(name="kwdeepq", quiet=("/healthz",))
    lock = _lock("kwdeepafter")

    await reconfigure_all(
        {
            "GREL_ACCESS_LOG_KWDEEPQ_QUIET": _DEEP,
            "GREL_LOCK_KWDEEPAFTER_LEASE_DURATION": "30",
        }
    )

    assert tuple(access.config.quiet) == ("/healthz",)
    assert lock.config.lease_duration == timedelta(seconds=30)


async def test_the_poll_loop_survives_any_error_in_one_pass(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An error raised during one poll is logged, and the next poll applies."""
    lock = _lock("kwsurvive")
    source = _Source(
        {},
        {"GREL_LOCK_KWSURVIVE_LEASE_DURATION": "30"},
        {"GREL_LOCK_KWSURVIVE_LEASE_DURATION": "40"},
    )
    calls = 0
    real = Lock._apply_reconfigure

    async def fails_once(self: Lock, new_config: Any) -> None:  # noqa: ANN401
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RecursionError
        await real(self, new_config)

    monkeypatch.setattr(Lock, "_apply_reconfigure", fails_once)

    async with ExternalConfig(config=source, reload_interval=POLL_INTERVAL):
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            await run_passes(clock, POLL_INTERVAL)
        assert "RecursionError" in caplog.text
        assert lock.config.lease_duration == timedelta(seconds=60)

        await run_passes(clock, POLL_INTERVAL)
        assert lock.config.lease_duration == timedelta(seconds=40)


class _RaisingNe:
    """A value whose `!=` raises what `error` builds, while `==` answers False."""

    def __init__(self, error: Callable[[], None]) -> None:
        self._error = error

    def __eq__(self, other: object) -> bool:
        return self is other

    def __ne__(self, other: object) -> bool:
        self._error()
        return True  # pragma: no cover

    __hash__ = object.__hash__


def _raise_runtime() -> None:
    """Raise a `RuntimeError`."""
    msg = "no comparison"
    raise RuntimeError(msg)


def _warn_deprecated() -> None:
    """Warn a `DeprecationWarning`."""
    warnings.warn("old comparison", DeprecationWarning, stacklevel=2)


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(_raise_runtime, id="runtime-error"),
        pytest.param(_warn_deprecated, id="promoted-deprecation"),
    ],
)
async def test_a_comparison_that_fails_never_stops_the_reload(
    monkeypatch: pytest.MonkeyPatch,
    error: Callable[[], None],
) -> None:
    """The comparison only decides a notice, so any failure reads as a change."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    odd = _RaisingNe(error)
    fallback = Fallback("kwne", when=ValueError, default=odd)
    lock = _lock("kwneafter", lease_duration=60)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("error", DeprecationWarning)
        warnings.simplefilter("always", Grelmicro047Warning)
        await reconfigure_all(
            {
                "GREL_FALLBACK_KWNE_DEFAULT": "plain",
                "GREL_LOCK_KWNEAFTER_LEASE_DURATION": "30",
            }
        )

    assert fallback.config.default == "plain"
    assert lock.config.lease_duration == timedelta(seconds=30)
    assert len(_ours(caught)) == 2  # noqa: PLR2004
    assert differs(odd, 1) is True


async def test_the_poll_loop_never_logs_the_message_of_a_foreign_warning(
    clock: VirtualClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A promoted warning from elsewhere may carry a value: only its class is logged."""
    lock = _lock("kwforeign")
    source = _Source({}, {"GREL_LOCK_KWFOREIGN_LEASE_DURATION": "30"})

    async def leak(_self: Lock, _new_config: object) -> None:
        warnings.warn("value hunter2 is odd", UserWarning, stacklevel=1)

    monkeypatch.setattr(Lock, "_apply_reconfigure", leak)

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        async with ExternalConfig(config=source, reload_interval=POLL_INTERVAL):
            with caplog.at_level(logging.WARNING, logger="grelmicro"):
                await run_passes(clock, POLL_INTERVAL)

    assert "UserWarning" in caplog.text
    assert "hunter2" not in caplog.text
    assert lock.config.lease_duration == timedelta(seconds=60)


_BUILDS = [
    pytest.param(param.values[0], id=param.id) for param in EVERY_COMPONENT
]
"""The builder of every component in `EVERY_COMPONENT`."""

_RECORD = ("_keywords", "_built_at", "_warned_keywords")
"""The attributes that hold the record of values passed in code."""


def _pickles(component: object) -> bool:
    """Return whether `component` pickles."""
    try:
        pickle.dumps(component)
    except Exception:  # noqa: BLE001
        return False
    return True


@pytest.mark.parametrize("build", _BUILDS)
def test_the_record_never_stops_a_component_from_pickling(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
) -> None:
    """A component built with keywords pickles exactly as it does without the record."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    component = build()
    assert component._keywords

    with_record = _pickles(component)
    for name in _RECORD:
        vars(component).pop(name, None)

    assert with_record == _pickles(component)


@pytest.mark.parametrize("build", _BUILDS)
def test_a_component_built_with_keywords_deep_copies(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
) -> None:
    """A deep copy of a component built with keywords is the component itself."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    component = build()

    assert copy.deepcopy(component) is component


async def test_a_pickled_component_keeps_its_record_and_warns() -> None:
    """A restored copy warns at the line that built the original."""
    timeout = Timeout("kwpickle", seconds=5, env_load=False)
    built_at = sys._getframe().f_lineno - 1
    restored = pickle.loads(pickle.dumps(timeout))  # noqa: S301
    original = weakref.ref(timeout)
    del timeout
    gc.collect()
    assert original() is None
    # An unpickled component is not registered for reload on its own.
    restored._track_reconfigure(restored._env_prefix)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        await reconfigure_all({"GREL_TIMEOUT_KWPICKLE_SECONDS": "9"})

    ours = [
        w
        for w in without_resource_warnings(caught)
        if w.category is Grelmicro047Warning
    ]
    assert [(w.filename, w.lineno) for w in ours] == [(__file__, built_at)]
    assert restored.config.seconds == 9  # noqa: PLR2004


class _Large:
    """A value a test can watch being freed."""


async def test_a_replaced_keyword_value_is_not_kept_after_it_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once a key replaced it and it warned, the value passed in code is freed."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    large = _Large()
    fallback = Fallback("kwfree", when=ValueError, default=large)
    freed = weakref.ref(large)
    del large

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Grelmicro047Warning)
        await reconfigure_all({"GREL_FALLBACK_KWFREE_DEFAULT": "2"})
    gc.collect()

    assert not isinstance(fallback.config.default, _Large)
    assert freed() is None


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        pytest.param(1, True, True, id="int-bool"),
        pytest.param(1, 1.0, True, id="int-float"),
        pytest.param([1], [True], True, id="nested"),
        pytest.param({"a": (1,)}, {"a": (1.0,)}, True, id="deep"),
        pytest.param([1, {"a": True}], [1, {"a": True}], False, id="same"),
    ],
)
def test_differs_keeps_bool_int_and_float_apart(
    left: object,
    right: object,
    expected: bool,  # noqa: FBT001
) -> None:
    """A bool, an int and a float of the same value differ, at any depth."""
    assert differs(left, right) is expected


class _RaisingEq:
    """A value whose `==` raises, even against itself."""

    def __eq__(self, other: object) -> bool:
        msg = "no comparison"
        raise RuntimeError(msg)

    __hash__ = object.__hash__


async def test_a_default_whose_comparison_raises_never_stops_another_reload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config left as it is reads as unchanged without comparing its values."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    odd = _RaisingEq()
    fallback = Fallback("kweq", when=ValueError, default=odd)
    lock = _lock("kweqafter")

    await reconfigure_all({"GREL_LOCK_KWEQAFTER_LEASE_DURATION": "30"})

    assert fallback.config.default is odd
    assert lock.config.lease_duration == timedelta(seconds=30)


def _json_message(key: str) -> str:
    """Return the warning for a mounted `key` that 0.47.0 reads as JSON."""
    return mounted_json(key=key).message


@pytest.mark.parametrize(
    ("mounted", "warns"),
    [
        pytest.param("false", True, id="bool"),
        pytest.param("2", True, id="number"),
        pytest.param("[1, 2]", True, id="list"),
        pytest.param('"plain"', True, id="json-text"),
        pytest.param("plain", False, id="not-json"),
    ],
)
async def test_a_mounted_fallback_default_applies_as_text_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    mounted: str,
    warns: bool,  # noqa: FBT001
) -> None:
    """A mounted `DEFAULT` applies as text, as in 0.45, and warns once that 0.47.0 reads JSON."""
    key = "GREL_FALLBACK_KWJSON_DEFAULT"
    monkeypatch.setenv(key, '"start"')
    fallback = Fallback("kwjson", when=ValueError)

    first = await _warned_for({key: mounted})
    again = await _warned_for({key: mounted})

    assert fallback.config.default == mounted
    assert first == ([_json_message(key)] if warns else [])
    assert again == []


async def test_a_mounted_fallback_default_a_later_key_replaces_never_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the key that applies warns, not one a later key of another case replaces."""
    monkeypatch.setenv("GREL_FALLBACK_KWJSONCASE_DEFAULT", '"start"')
    fallback = Fallback("kwjsoncase", when=ValueError)

    warned = await _warned_for(
        {
            "GREL_FALLBACK_KWJSONCASE_DEFAULT": "false",
            "grel_fallback_kwjsoncase_default": "sold out",
        }
    )

    assert fallback.config.default == "sold out"
    assert warned == []


async def test_a_value_reconfigure_replaces_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A code value `reconfigure` replaces is freed, and a later key does not warn for it."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    large = _Large()
    fallback = Fallback("kwreconf", when=ValueError, default=large)
    freed = weakref.ref(large)
    del large

    await fallback.reconfigure(
        fallback.config.model_copy(update={"default": 2})
    )
    gc.collect()

    assert freed() is None
    assert "default" not in (fallback._keywords or {})


async def test_a_reload_still_warns_when_it_replaces_a_kept_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reload finds what it replaces before it reconfigures, so it still warns."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    lock = _lock("kwbefore", lease_duration=60)
    key = "GREL_LOCK_KWBEFORE_LEASE_DURATION"

    warned = await _warned_for({key: "30"})

    assert lock.config.lease_duration == timedelta(seconds=30)
    assert warned == [
        keyword_overridden(
            component="Lock", field="lease_duration", key=key
        ).message
    ]


async def test_the_documented_text_spelling_reaches_the_decoder_as_a_string(
    tmp_path: Path,
) -> None:
    """In a `.env`, `'"[]"'` keeps its JSON quotes, so JSON reads the text `[]`."""
    env = tmp_path / "app.env"
    env.write_text("GREL_FALLBACK_PRICES_DEFAULT='\"[]\"'\n")

    async with FileConfigAdapter(env) as adapter:
        loaded = await adapter.load()

    assert loaded is not None
    value = loaded["GREL_FALLBACK_PRICES_DEFAULT"]
    assert value == '"[]"'
    assert json_loads(value) == "[]"


async def test_a_replaced_keyword_raises_on_every_reload_under_an_error_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each pass raises while a source key still replaces a keyword.

    The source value is applied every time, so a later pass that passed
    silently would hide that the keyword no longer holds.
    """
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    first = _lock("kwerrone", lease_duration=60)
    second = _lock("kwerrtwo", lease_duration=60)
    mapping = {
        "GREL_LOCK_KWERRONE_LEASE_DURATION": "30",
        "GREL_LOCK_KWERRTWO_LEASE_DURATION": "20",
    }
    reported: list[str] = []

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        for _ in range(3):
            with pytest.raises(Grelmicro047Warning) as raised:
                await reconfigure_all(mapping)
            reported.append(str(raised.value))

    assert len(set(reported)) == 1
    assert reported[0] in {
        keyword_overridden(
            component="Lock", field="lease_duration", key=key
        ).message
        for key in mapping
    }
    assert first.config.lease_duration == timedelta(seconds=30)
    assert second.config.lease_duration == timedelta(seconds=20)


class _ListEq:
    """A value whose `==` answers `[False]`, a truthy list."""

    def __eq__(self, other: object) -> Any:  # noqa: ANN401
        return [False]

    __hash__ = object.__hash__


class _TruthyArray:
    """A numpy-like comparison result that reads as true."""

    def __bool__(self) -> bool:
        return True


class _ArrayEq:
    """A value whose `==` answers a numpy-like object that reads as true."""

    def __eq__(self, other: object) -> Any:  # noqa: ANN401
        return _TruthyArray()

    __hash__ = object.__hash__


@pytest.mark.parametrize("kind", [_ListEq, _ArrayEq], ids=["list", "array"])
def test_a_comparison_that_is_not_a_bool_reads_as_a_change(
    kind: type,
) -> None:
    """Only a real `True` from `==` makes two values the same."""
    left, right = kind(), kind()
    config = FallbackConfig(when=ValueError, default=left)

    assert differs(left, right) is True
    assert differs([left], [right]) is True
    assert (
        same_config(config, config.model_copy(update={"default": right}))
        is False
    )
    assert same_config(config, config) is True


@pytest.mark.parametrize("kind", [_ListEq, _ArrayEq], ids=["list", "array"])
async def test_a_reload_applies_over_a_value_whose_comparison_is_not_a_bool(
    monkeypatch: pytest.MonkeyPatch,
    kind: type,
) -> None:
    """The mounted value applies, as `==` cannot say the two are the same."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback("kwnotbool", when=ValueError, default=kind())

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", Grelmicro047Warning)
        await reconfigure_all({"GREL_FALLBACK_KWNOTBOOL_DEFAULT": "plain"})

    assert fallback.config.default == "plain"


async def test_an_unchanged_key_on_a_verifier_never_reapplies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `JWTKeysConfig`, whose field is named `keys`, compares equal to itself."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    verifier = _jwt_keys(audience="orders", cache_size=5)
    applied = 0
    real = JWTVerifier._apply_reconfigure

    async def counting(self: JWTVerifier, new_config: Any) -> None:  # noqa: ANN401
        nonlocal applied
        applied += 1
        await real(self, new_config)

    monkeypatch.setattr(JWTVerifier, "_apply_reconfigure", counting)

    for _ in range(3):
        await reconfigure_all({"GREL_JWTVERIFIER_KWJWT_CACHE_SIZE": "5"})

    assert applied == 0
    assert verifier.config.cache_size == 5  # noqa: PLR2004


def _default_configs() -> list[Any]:
    """Return every grelmicro config class that builds with no argument."""
    for module in pkgutil.walk_packages(grelmicro.__path__, "grelmicro."):
        with contextlib.suppress(Exception):
            importlib.import_module(module.name)

    def subclasses(cls: type) -> Iterator[type]:
        for sub in cls.__subclasses__():
            yield sub
            yield from subclasses(sub)

    built = []
    for cls in dict.fromkeys(subclasses(BaseModel)):
        if not cls.__module__.startswith(
            "grelmicro."
        ) or not cls.__name__.endswith("Config"):
            continue
        with contextlib.suppress(Exception):
            built.append(cls())
    return built


@pytest.mark.parametrize("build", _BUILDS)
def test_every_component_config_compares_equal_to_its_copy(
    monkeypatch: pytest.MonkeyPatch,
    build: Callable[[], Reconfigurable[Any]],
) -> None:
    """A deep copy of a running config is the same config."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    config = build().config

    assert same_config(config, copy.deepcopy(config)) is True


def test_every_default_config_compares_equal_to_its_copy() -> None:
    """Every config class that builds with no argument equals its deep copy."""
    configs = _default_configs()
    assert configs

    unequal = [
        type(config).__name__
        for config in configs
        if not same_config(config, copy.deepcopy(config))
    ]

    assert unequal == []


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        pytest.param(
            OrderedDict(a=1, b=2),
            OrderedDict(b=2, a=1),
            True,
            id="ordered-reversed",
        ),
        pytest.param(
            OrderedDict(a=1, b=2),
            OrderedDict(a=1, b=2),
            False,
            id="ordered-same",
        ),
        pytest.param(
            {"a": 1, "b": 2}, {"b": 2, "a": 1}, False, id="dict-reversed"
        ),
        pytest.param(
            OrderedDict(a=1, b=2), {"b": 2, "a": 1}, False, id="mixed"
        ),
    ],
)
def test_differs_reads_mapping_order_as_the_mapping_does(
    left: Mapping[str, int],
    right: Mapping[str, int],
    expected: bool,  # noqa: FBT001
) -> None:
    """Order counts only between two `OrderedDict`, as their own `==` says."""
    assert (left == right) is not expected
    assert differs(left, right) is expected


async def test_reconfigure_to_a_reordered_ordered_dict_drops_the_kept_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reordered `OrderedDict` is a new value, so the code value is not kept."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    fallback = Fallback(
        "kwordered", when=ValueError, default=OrderedDict(a=1, b=2)
    )

    await fallback.reconfigure(
        fallback.config.model_copy(update={"default": OrderedDict(b=2, a=1)})
    )

    assert list(fallback.config.default) == ["b", "a"]
    assert "default" not in (fallback._keywords or {})


class _Price(NamedTuple):
    """A named tuple default, which `model_dump` turns into a plain tuple."""

    amount: int


async def test_a_reload_that_leaves_a_named_tuple_default_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key for another field never swaps a named tuple for a plain tuple."""
    monkeypatch.setenv("GREL_ENV_LOAD", "0")
    price = _Price(10)
    fallback = Fallback("kwprice", when=ValueError, default=price)

    warned = await _warned_for(
        {"GREL_FALLBACK_KWPRICE_WHEN": "builtins.ValueError"}
    )

    assert warned == []
    assert fallback.config.default is price


def test_a_comparison_that_raises_reads_as_a_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`differs` answers a difference when the comparison itself raises."""

    def refuse(_left: object, _right: object) -> bool:
        msg = "cannot compare"
        raise RuntimeError(msg)

    monkeypatch.setattr("grelmicro._config._same", refuse)

    assert differs(1, 2) is True


async def test_a_warning_raised_as_an_error_on_reload_reaches_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning a filter turned into an error is raised, never logged away."""

    class _Promoted(UserWarning):
        pass

    def promote(*_args: object, **_kwargs: object) -> object:
        msg = "promoted"
        raise _Promoted(msg)

    lock = Lock("promoted", backend=MemoryLockAdapter(), lease_duration=60)
    monkeypatch.setattr(
        "grelmicro._config.resolve_config_from_mapping", promote
    )

    with pytest.raises(_Promoted):
        await reconfigure_all({"GREL_LOCK_PROMOTED_LEASE_DURATION": "30"})

    assert lock.config.lease_duration == timedelta(seconds=60)
