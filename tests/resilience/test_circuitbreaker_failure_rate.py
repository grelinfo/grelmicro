"""Tests for the failure-rate circuit breaker algorithm."""

import logging
import math
import sqlite3
from collections.abc import AsyncGenerator
from datetime import timedelta
from pathlib import Path
from time import time, time_ns
from typing import cast

import pytest
from pydantic import TypeAdapter, ValidationError

from grelmicro import _duration as duration_module
from grelmicro.clock import VirtualClock
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerState,
    ConsecutiveCountConfig,
    FailureRateConfig,
    MemoryCircuitBreakerAdapter,
)
from grelmicro.resilience._protocol import _Admission, _RoundAwareStrategy
from grelmicro.resilience.circuitbreaker import _window
from grelmicro.resilience.circuitbreaker.sqlite import (
    SQLiteCircuitBreakerAdapter,
)
from tests.resilience._failure_rate import (
    SCENARIOS,
    Advance,
    Scenario,
    breaker,
    calls,
)

pytestmark = [pytest.mark.timeout(5)]

SECOND_US = 1_000_000

TABLE = "grelmicro_circuit_breaker"

OLD_ERRORS = 3
"""Consecutive errors a 0.45 row holds before the table is widened."""

_TABLE_0_45 = (
    "CREATE TABLE grelmicro_circuit_breaker ("
    "  name TEXT PRIMARY KEY,"
    "  state TEXT NOT NULL DEFAULT 'CLOSED',"
    "  opened_at REAL NOT NULL DEFAULT 0,"
    "  cool_down REAL NOT NULL DEFAULT 0,"
    "  cerr INTEGER NOT NULL DEFAULT 0,"
    "  csucc INTEGER NOT NULL DEFAULT 0,"
    "  ho_admit INTEGER NOT NULL DEFAULT 0,"
    "  updated_at REAL NOT NULL DEFAULT 0"
    ");"
)
"""The table as 0.45 created it, with no window column."""


# --- The window ---


@pytest.mark.parametrize(
    ("seconds", "buckets", "width_us"),
    [
        pytest.param(1, 1, SECOND_US, id="one second"),
        pytest.param(1.5, 1, 1_500_000, id="a second and a half"),
        pytest.param(10, 10, SECOND_US, id="ten seconds"),
        pytest.param(60, 60, SECOND_US, id="a minute"),
        pytest.param(61, 60, 1_016_667, id="width rounded up"),
        pytest.param(90, 60, 1_500_000, id="ninety seconds"),
        pytest.param(3600, 60, 60 * SECOND_US, id="an hour"),
    ],
)
def test_plan_cuts_the_window_into_at_most_60_buckets(
    seconds: float, buckets: int, width_us: int
) -> None:
    """A window gets one bucket a second, up to 60 wider buckets."""
    assert _window.plan(timedelta(seconds=seconds)) == (buckets, width_us)


def test_plan_buckets_cover_the_whole_window() -> None:
    """The buckets together are never shorter than the window."""
    for seconds in (1, 7, 59, 61, 119, 3601, 86_400):
        buckets, width_us = _window.plan(timedelta(seconds=seconds))
        assert buckets * width_us >= seconds * SECOND_US


def _record(
    stored: list[int] | None, now_s: float, *, failed: bool = False
) -> tuple[list[int], int, int]:
    return _window.record(
        stored,
        now_us=int(now_s * SECOND_US),
        width_us=SECOND_US,
        buckets=3,
        failed=failed,
    )


def test_record_starts_a_window() -> None:
    """The first outcome makes a window of one bucket."""
    assert _record(None, 100.5, failed=True) == ([SECOND_US, 100, 1, 1], 1, 1)


def test_record_adds_to_the_current_bucket() -> None:
    """Outcomes in the same second share a bucket."""
    window, _, _ = _record(None, 100.1, failed=True)

    assert _record(window, 100.9) == ([SECOND_US, 100, 2, 1], 2, 1)


def test_record_opens_a_new_bucket_each_second() -> None:
    """An outcome in a later second gets its own bucket."""
    window, _, _ = _record(None, 100.0, failed=True)

    assert _record(window, 101.0) == (
        [SECOND_US, 100, 1, 1, 101, 1, 0],
        2,
        1,
    )


def test_record_drops_buckets_older_than_the_window() -> None:
    """A bucket leaves once it is a whole window old."""
    window, _, _ = _record(None, 100.0, failed=True)
    window, _, _ = _record(window, 101.0, failed=True)

    assert _record(window, 103.0) == (
        [SECOND_US, 101, 1, 1, 103, 1, 0],
        2,
        1,
    )


def test_record_adds_to_the_newest_bucket_when_the_clock_steps_back() -> None:
    """A clock that steps back never rewinds the window."""
    window, _, _ = _record(None, 100.0)

    assert _record(window, 90.0, failed=True) == ([SECOND_US, 100, 2, 1], 2, 1)


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param([2 * SECOND_US, 50, 4, 4], id="another width"),
        pytest.param([SECOND_US, 100, 4], id="a cut triple"),
        pytest.param([SECOND_US], id="no triple"),
        pytest.param([], id="empty"),
    ],
)
def test_record_starts_again_on_a_window_it_cannot_read(
    stored: list[int],
) -> None:
    """A window of another width or shape is dropped."""
    assert _record(stored, 100.0) == ([SECOND_US, 100, 1, 0], 1, 0)


def test_record_keeps_the_stored_window_bounded() -> None:
    """However long the traffic runs, a window holds `buckets` triples."""
    window: list[int] | None = None
    for tenth in range(1000):
        window, _, _ = _record(window, tenth / 10)

    assert window is not None
    assert len(window) == 1 + 3 * 3


@pytest.mark.parametrize(
    ("calls", "failures", "rate", "minimum", "expected"),
    [
        pytest.param(20, 10, 0.5, 20, True, id="exactly at the rate"),
        pytest.param(30, 3, 0.1, 1, True, id="exactly a tenth"),
        pytest.param(20, 9, 0.5, 20, False, id="under the rate"),
        pytest.param(19, 19, 0.5, 20, False, id="under the minimum"),
        pytest.param(1, 1, 1.0, 1, True, id="every call failed"),
    ],
)
def test_trips_compares_the_rate_as_a_division(
    calls: int, failures: int, rate: float, minimum: int, *, expected: bool
) -> None:
    """The circuit opens at the rate, once the minimum is reached."""
    assert (
        _window.trips(calls, failures, failure_rate=rate, minimum_calls=minimum)
        is expected
    )


# --- The configuration ---


def test_config_defaults() -> None:
    """The defaults open at half the calls of a minute, from 20 calls."""
    # Act
    config = FailureRateConfig()

    # Assert
    assert config.model_dump(exclude={"when"}) == {
        "kind": "failure_rate",
        "failure_rate": 0.5,
        "window": timedelta(seconds=60),
        "minimum_calls": 20,
        "success_threshold": 2,
        "reset_timeout": timedelta(seconds=30),
        "half_open_capacity": 1,
        "log_level": "WARNING",
    }


@pytest.mark.parametrize(
    "fields",
    [
        pytest.param({"failure_rate": 0}, id="rate zero"),
        pytest.param({"failure_rate": 1.5}, id="rate over one"),
        pytest.param({"failure_rate": math.nan}, id="rate nan"),
        pytest.param({"minimum_calls": 0}, id="no minimum"),
        pytest.param(
            {"window": timedelta(milliseconds=500)}, id="window under a second"
        ),
        pytest.param(
            {"window": timedelta(days=1, seconds=1)}, id="window over a day"
        ),
        pytest.param({"window": 1.5}, id="window as a float"),
        pytest.param({"error_threshold": 5}, id="a consecutive-count field"),
    ],
)
def test_config_refuses(fields: dict[str, object]) -> None:
    """A value out of range, or a field of another algorithm, is refused."""
    with pytest.raises(ValidationError):
        FailureRateConfig.model_validate(fields)


def test_config_takes_a_window_of_exactly_a_day() -> None:
    """One day is the longest window."""
    assert FailureRateConfig(window=86_400).window == timedelta(days=1)


def test_union_reads_either_algorithm_by_kind() -> None:
    """`CircuitBreakerConfig` reads a stored config of either kind."""
    # Arrange
    union: TypeAdapter[CircuitBreakerConfig] = TypeAdapter(CircuitBreakerConfig)

    # Act
    rate = union.validate_python({"kind": "failure_rate", "window": 30})
    count = union.validate_python({"kind": "consecutive_count"})

    # Assert
    assert rate == FailureRateConfig(window=30)
    assert count == ConsecutiveCountConfig()


def test_config_round_trips_through_json() -> None:
    """A dumped failure-rate config reads back the same."""
    config = FailureRateConfig(failure_rate=0.25, window=90, minimum_calls=5)

    assert (
        FailureRateConfig.model_validate_json(config.model_dump_json())
        == config
    )


# --- The front door ---


def test_factory_passes_its_fields() -> None:
    """`CircuitBreaker.failure_rate` builds the failure-rate config."""
    # Act
    cb = CircuitBreaker.failure_rate(
        "pay",
        failure_rate=0.25,
        window=timedelta(minutes=2),
        minimum_calls=5,
        success_threshold=3,
        reset_timeout=10,
        half_open_capacity=2,
        log_level="ERROR",
        env_load=False,
    )

    # Assert
    assert cb.config == FailureRateConfig(
        failure_rate=0.25,
        window=120,
        minimum_calls=5,
        success_threshold=3,
        reset_timeout=10,
        half_open_capacity=2,
        log_level="ERROR",
    )


def test_factory_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fields not passed come from `GREL_CIRCUITBREAKER_{NAME}_*`."""
    # Arrange
    monkeypatch.setenv("GREL_CIRCUITBREAKER_PAY_FAILURE_RATE", "0.2")
    monkeypatch.setenv("GREL_CIRCUITBREAKER_PAY_WINDOW", "PT2M")
    monkeypatch.setenv("GREL_CIRCUITBREAKER_PAY_MINIMUM_CALLS", "7")

    # Act
    cb = CircuitBreaker.failure_rate("pay", minimum_calls=9, env_load=True)

    # Assert
    assert (
        cb.config.model_dump()
        == FailureRateConfig(
            failure_rate=0.2, window=120, minimum_calls=9
        ).model_dump()
    ), "a passed field wins over the environment"


def test_factory_refuses_a_bad_value() -> None:
    """A value out of range raises at construction."""
    with pytest.raises((SettingsValidationError, ValidationError)):
        CircuitBreaker.failure_rate("pay", failure_rate=2.0, env_load=False)


def test_bare_constructor_still_runs_consecutive_count() -> None:
    """No default changes: `CircuitBreaker(name)` is consecutive-count."""
    assert (
        CircuitBreaker("pay", env_load=False).config == ConsecutiveCountConfig()
    )


async def test_from_config_runs_the_failure_rate(clock: VirtualClock) -> None:  # noqa: ARG001
    """A `FailureRateConfig` passed to `from_config` runs the algorithm."""
    # Arrange
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = CircuitBreaker.from_config(
            "pay", FailureRateConfig(minimum_calls=2), backend=backend
        )

        # Act
        await calls(cb, "SF")

        # Assert
        assert cb.state is CircuitBreakerState.OPEN


async def test_opening_logs_the_failure_rate_as_its_cause(
    clock: VirtualClock,  # noqa: ARG001
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The state-change line names the failure rate, not a threshold."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = breaker(backend, name="logged")
        with caplog.at_level(logging.ERROR, logger="grelmicro.circuitbreaker"):
            await calls(cb, "FFFF")

    assert (
        "Circuit breaker 'logged' state changed to OPEN [cause: failure_rate]"
        in caplog.messages
    )


async def test_keyed_circuits_keep_their_own_window(
    clock: VirtualClock,  # noqa: ARG001
) -> None:
    """One failing key opens alone."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = breaker(backend)

        await calls(cb.keyed("a"), "FFFF")
        await calls(cb.keyed("b"), "SSSS")

        assert cb.keyed("a").state is CircuitBreakerState.OPEN
        assert cb.keyed("b").state is CircuitBreakerState.CLOSED


async def test_reconfigure_keeps_the_window(clock: VirtualClock) -> None:  # noqa: ARG001
    """A new rate applies to the calls already in the window."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = breaker(backend, failure_rate=0.9)
        await calls(cb, "FSFS")
        assert cb.state is CircuitBreakerState.CLOSED

        await cb.reconfigure(cb.config.model_copy(update={"failure_rate": 0.5}))
        await calls(cb, "F")

        assert cb.state is CircuitBreakerState.OPEN, "3 failures in 5 calls"


async def test_a_reconfigured_window_width_starts_counting_again(
    clock: VirtualClock,  # noqa: ARG001
) -> None:
    """A window of another bucket width drops the calls counted so far."""
    async with MemoryCircuitBreakerAdapter() as backend:
        cb = breaker(backend, window=10)
        await calls(cb, "FFF")

        await cb.reconfigure(
            cb.config.model_copy(update={"window": timedelta(minutes=5)})
        )
        await calls(cb, "F")

        assert cb.state is CircuitBreakerState.CLOSED, (
            "1 call in the new window"
        )


# --- Every scenario on the memory and SQLite backends ---


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_memory_scenario(scenario: Scenario, clock: VirtualClock) -> None:
    """The memory adapter runs every failure-rate scenario."""

    async def advance(seconds: float) -> None:
        await clock.advance(seconds)

    async with MemoryCircuitBreakerAdapter() as backend:
        await scenario(backend, advance)


def _skipping_wall_clock(monkeypatch: pytest.MonkeyPatch) -> Advance:
    """Return an `advance` that jumps the wall clock SQLite reads."""
    skipped = 0
    monkeypatch.setattr(duration_module, "time_ns", lambda: time_ns() + skipped)

    async def advance(seconds: float) -> None:
        nonlocal skipped
        skipped += int(seconds * 1_000_000_000)

    return advance


@pytest.fixture
async def sqlite_backend(
    tmp_path: Path,
) -> AsyncGenerator[SQLiteCircuitBreakerAdapter]:
    """SQLite circuit breaker adapter on a clean temp file."""
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider, table_name=TABLE, cleanup_interval=None
        ) as adapter,
    ):
        yield adapter


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_sqlite_scenario(
    scenario: Scenario,
    sqlite_backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The SQLite adapter runs every failure-rate scenario."""
    await scenario(sqlite_backend, _skipping_wall_clock(monkeypatch))


# --- Outcomes the strategies leave alone ---


async def test_memory_outcome_of_an_ended_round_is_ignored(
    clock: VirtualClock,
) -> None:
    """A call admitted closed that ends in a half-open round counts nowhere."""
    async with MemoryCircuitBreakerAdapter() as backend:
        strategy = cast(
            "_RoundAwareStrategy",
            backend.bind(
                name="round",
                config=FailureRateConfig(minimum_calls=1, reset_timeout=1),
            ),
        )
        await strategy.record_outcome(success=False)
        await clock.advance(2)
        assert await strategy._admit() is _Admission.PROBE

        snapshot = await strategy._record(
            success=False, admission=_Admission.CLOSED
        )

        assert snapshot.state is CircuitBreakerState.HALF_OPEN


async def test_sqlite_outcome_of_an_ended_round_is_ignored(
    sqlite_backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call admitted closed that ends in a half-open round counts nowhere."""
    advance = _skipping_wall_clock(monkeypatch)
    strategy = cast(
        "_RoundAwareStrategy",
        sqlite_backend.bind(
            name="round",
            config=FailureRateConfig(minimum_calls=1, reset_timeout=1),
        ),
    )
    await strategy.record_outcome(success=False)
    await advance(2)
    assert await strategy._admit() is _Admission.PROBE

    snapshot = await strategy._record(
        success=False, admission=_Admission.CLOSED
    )

    assert snapshot.state is CircuitBreakerState.HALF_OPEN


@pytest.mark.parametrize(
    "state",
    [
        CircuitBreakerState.FORCED_CLOSED,
        CircuitBreakerState.FORCED_OPEN,
        CircuitBreakerState.OPEN,
    ],
)
async def test_held_states_ignore_outcomes(
    state: CircuitBreakerState,
    sqlite_backend: SQLiteCircuitBreakerAdapter,
    clock: VirtualClock,  # noqa: ARG001
) -> None:
    """An operator hold, or an open circuit, records nothing."""
    async with MemoryCircuitBreakerAdapter() as memory:
        for backend in (memory, sqlite_backend):
            strategy = backend.bind(
                name="held", config=FailureRateConfig(minimum_calls=1)
            )
            await strategy.transition(desired=state)

            snapshot = await strategy.record_outcome(success=False)

            assert snapshot.state is state


# --- SQLite storage ---


async def _stored_window(provider: SQLiteProvider, name: str) -> str | None:
    async with provider.client.execute(
        "SELECT fr_window FROM grelmicro_circuit_breaker WHERE name = ?;",
        (f"cb:{name}",),
    ) as cursor:
        row = await cursor.fetchone()
    return None if row is None else row[0]


async def test_sqlite_stored_window_stays_bounded(
    sqlite_backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A busy circuit stores one triple per bucket, never more."""
    # Arrange
    advance = _skipping_wall_clock(monkeypatch)
    cb = breaker(sqlite_backend, name="busy", window=3, minimum_calls=1000)

    # Act
    for _ in range(20):
        await calls(cb, "SF")
        await advance(0.5)

    # Assert
    stored = await _stored_window(sqlite_backend.provider, "busy")
    assert stored is not None
    assert len(stored.split(",")) <= 1 + 3 * 3


async def test_sqlite_consecutive_count_leaves_the_window_empty(
    sqlite_backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A consecutive-count row stores what it stored before."""
    cb = CircuitBreaker.consecutive_count(
        "count", error_threshold=5, backend=sqlite_backend, env_load=False
    )

    await calls(cb, "FF")

    assert await _stored_window(sqlite_backend.provider, "count") is None


async def test_sqlite_unreadable_window_starts_again(
    sqlite_backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A window that is not a list of integers is dropped."""
    # Arrange
    cb = breaker(sqlite_backend, name="garbled")
    await calls(cb, "F")
    await sqlite_backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET fr_window = 'not,a,window' WHERE name = 'cb:garbled';"
    )

    # Act
    await calls(cb, "FFF")

    # Assert
    assert cb.state is CircuitBreakerState.CLOSED, (
        "3 calls since the window was dropped"
    )


async def test_sqlite_auto_migrate_adds_the_window_to_a_0_45_table(
    tmp_path: Path,
) -> None:
    """A 0.45 table gains `fr_window`, and keeps its consecutive-count rows."""
    # Arrange
    with sqlite3.connect(tmp_path / "cb.db") as legacy:
        legacy.execute(_TABLE_0_45)
        legacy.execute(
            "INSERT INTO grelmicro_circuit_breaker"
            " (name, state, cerr, updated_at) VALUES ('cb:old', 'CLOSED', ?, ?);",
            (OLD_ERRORS, time()),
        )
    provider = SQLiteProvider(str(tmp_path / "cb.db"))

    # Act
    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider, table_name=TABLE, cleanup_interval=None
        ) as adapter,
    ):
        rate = breaker(adapter)
        await calls(rate, "FFFF")
        old = await adapter.bind(
            name="old", config=ConsecutiveCountConfig()
        ).get_snapshot()

    # Assert
    assert rate.state is CircuitBreakerState.OPEN
    assert old.consecutive_error_count == OLD_ERRORS


async def test_sqlite_without_auto_migrate_refuses_a_failure_rate_breaker(
    tmp_path: Path,
) -> None:
    """A table the app manages without `fr_window` raises with the SQL."""
    # Arrange
    with sqlite3.connect(tmp_path / "cb.db") as legacy:
        legacy.execute(_TABLE_0_45)
        legacy.execute(
            "ALTER TABLE grelmicro_circuit_breaker ADD COLUMN ho_round INTEGER NOT NULL DEFAULT 0;"
        )
    provider = SQLiteProvider(str(tmp_path / "cb.db"))

    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider,
            table_name=TABLE,
            cleanup_interval=None,
            auto_migrate=False,
        ) as adapter,
    ):
        # Act
        with pytest.raises(SettingsValidationError) as raised:
            adapter.bind(name="pay", config=FailureRateConfig())
        count = adapter.bind(name="count", config=ConsecutiveCountConfig())

        # Assert
        assert (
            "ALTER TABLE grelmicro_circuit_breaker ADD COLUMN fr_window TEXT;"
            in str(raised.value)
        )
        assert (
            await count.record_outcome(success=False)
        ).consecutive_error_count == 1


async def test_sqlite_without_auto_migrate_runs_once_the_column_exists(
    tmp_path: Path,
) -> None:
    """A table with the column added by hand runs failure-rate breakers."""
    # Arrange
    with sqlite3.connect(tmp_path / "cb.db") as legacy:
        legacy.execute(_TABLE_0_45)
        legacy.execute(
            "ALTER TABLE grelmicro_circuit_breaker ADD COLUMN ho_round INTEGER NOT NULL DEFAULT 0;"
        )
        legacy.execute(
            "ALTER TABLE grelmicro_circuit_breaker ADD COLUMN fr_window TEXT;"
        )
    provider = SQLiteProvider(str(tmp_path / "cb.db"))

    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider,
            table_name=TABLE,
            cleanup_interval=None,
            auto_migrate=False,
        ) as adapter,
    ):
        cb = breaker(adapter)

        # Act
        await calls(cb, "FFFF")

        # Assert
        assert cb.state is CircuitBreakerState.OPEN


def test_memory_bind_refuses_an_unknown_kind() -> None:
    """`bind` raises `NotImplementedError` naming a kind it does not run."""

    class Fake:
        kind = "slow_call"

    with pytest.raises(NotImplementedError, match="slow_call"):
        MemoryCircuitBreakerAdapter().bind(name="x", config=Fake())  # ty: ignore[invalid-argument-type]
