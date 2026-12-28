"""Tests for SQLite Circuit Breaker Adapter."""

import asyncio
import inspect
import logging
import sqlite3
import warnings
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import closing, suppress
from datetime import timedelta
from pathlib import Path
from time import time, time_ns
from typing import Any

import anyio
import pytest

from grelmicro import _duration as duration_module
from grelmicro._duration import microseconds, seconds_to_microseconds
from grelmicro.clock import VirtualClock
from grelmicro.errors import (
    Grelmicro047Warning,
    OutOfContextError,
    SettingsValidationError,
)
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.resilience import (
    CircuitBreaker,
    CircuitBreakerState,
    CircuitBreakerStrategy,
    ConsecutiveCountConfig,
)
from grelmicro.resilience.circuitbreaker import sqlite as sqlite_module
from grelmicro.resilience.circuitbreaker.sqlite import (
    SQLiteCircuitBreakerAdapter,
)
from grelmicro.resilience.errors import CircuitBreakerError
from tests._clock import run_passes
from tests._warnings import without_resource_warnings
from tests.resilience._rounds import (
    ROUND_SCENARIOS,
    Scenario,
    each_half_open_round_stores_a_larger_number,
    rounds_never_repeat_across_a_close,
    transitions_keep_the_round,
)

pytestmark = [pytest.mark.timeout(5)]

PATH = "/tmp/test.db"  # noqa: S108

RESET_TIMEOUT = timedelta(seconds=5)
"""Cool-down the end-to-end breakers are built with."""

INTERVAL = 60.0
"""Janitor interval, in virtual seconds."""

PASSES = 2
"""Janitor passes a test lets run."""


# --- Construction and wiring unit tests ---


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = SQLiteProvider(PATH)

    backend = SQLiteCircuitBreakerAdapter(
        provider=provider, table_name="grelmicro_circuit_breaker"
    )

    assert backend.provider is provider
    assert backend._owns_provider is False


def test_no_provider_builds_implicit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the backend builds its own from env vars."""
    monkeypatch.setenv("SQLITE_PATH", PATH)

    backend = SQLiteCircuitBreakerAdapter(
        table_name="grelmicro_circuit_breaker"
    )

    assert backend.provider.path == PATH
    assert backend._owns_provider is True


def test_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """`prefix=` is stored on the backend."""
    monkeypatch.setenv("SQLITE_PATH", PATH)

    backend = SQLiteCircuitBreakerAdapter(
        prefix="myapp:", table_name="grelmicro_circuit_breaker"
    )

    assert backend._prefix == "myapp:"
    assert backend._key_prefix == "myapp:cb:"


def test_invalid_table_name_raises() -> None:
    """An invalid SQL identifier is rejected."""
    with pytest.raises(ValueError, match="not a valid SQL identifier"):
        SQLiteCircuitBreakerAdapter(table_name="bad name;")


def test_is_shared() -> None:
    """`SQLiteCircuitBreakerAdapter.is_shared` is True."""
    assert SQLiteCircuitBreakerAdapter.is_shared is True


def test_rebind_provider_borrows_it() -> None:
    """`_rebind_provider` swaps the provider and marks it as not owned."""
    backend = SQLiteCircuitBreakerAdapter(
        provider=SQLiteProvider("a.db"), table_name="grelmicro_circuit_breaker"
    )
    other = SQLiteProvider("b.db")

    backend._rebind_provider(other)

    assert backend.provider is other
    assert backend._owns_provider is False


async def test_owned_provider_is_opened_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When owned, the adapter opens and closes its provider itself."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    backend = SQLiteCircuitBreakerAdapter(
        table_name="grelmicro_circuit_breaker"
    )
    assert backend._owns_provider is True

    async with backend:
        strategy = backend.bind(
            name="api",
            config=ConsecutiveCountConfig(
                error_threshold=1,
                success_threshold=1,
                reset_timeout=timedelta(seconds=1),
                half_open_capacity=1,
            ),
        )
        assert await strategy.try_acquire() is True

    with pytest.raises(Exception, match="SQLiteProvider is not open"):
        _ = backend.provider.client


def test_bind_rejects_unknown_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """`bind` raises NotImplementedError on an unknown algorithm kind."""
    monkeypatch.setenv("SQLITE_PATH", PATH)
    backend = SQLiteCircuitBreakerAdapter(
        table_name="grelmicro_circuit_breaker"
    )

    class Fake:
        kind = "failure_rate"

    with pytest.raises(NotImplementedError, match="failure_rate"):
        backend.bind(name="x", config=Fake())  # ty: ignore[invalid-argument-type]


# --- Behavior tests against a temp file (no server required) ---


@pytest.fixture
async def backend(
    tmp_path: Path,
) -> AsyncGenerator[SQLiteCircuitBreakerAdapter]:
    """SQLite circuit breaker adapter bound to a clean temp file per test."""
    path = tmp_path / "cb.db"
    provider = SQLiteProvider(str(path))
    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider, table_name="grelmicro_circuit_breaker"
        ) as adapter,
    ):
        yield adapter


def _bind(
    backend: SQLiteCircuitBreakerAdapter,
    *,
    name: str = "api",
    error_threshold: int = 3,
    success_threshold: int = 2,
    reset_timeout: int | timedelta = 5,
    half_open_capacity: int = 1,
) -> CircuitBreakerStrategy:
    return backend.bind(
        name=name,
        config=ConsecutiveCountConfig(
            error_threshold=error_threshold,
            success_threshold=success_threshold,
            reset_timeout=reset_timeout,
            half_open_capacity=half_open_capacity,
        ),
    )


async def test_try_acquire_closed_admits(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A fresh breaker admits calls."""
    strategy = _bind(backend)
    assert await strategy.try_acquire() is True


async def test_record_error_opens_at_threshold(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """Reaching the error threshold transitions to OPEN with `opened_at` set."""
    strategy = _bind(backend, error_threshold=3)
    for _ in range(2):
        snapshot = await strategy.record_outcome(success=False)
        assert snapshot.state is CircuitBreakerState.CLOSED

    snapshot = await strategy.record_outcome(success=False)
    assert snapshot.state is CircuitBreakerState.OPEN
    assert snapshot.opened_at > 0
    assert snapshot.consecutive_error_count == 0


async def test_open_rejects_until_reset_timeout_elapses(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """OPEN rejects calls until `reset_timeout`, then enters HALF_OPEN."""
    strategy = _bind(backend, reset_timeout=timedelta(milliseconds=500))

    # A long cool-down makes the rejection assert independent of scheduling:
    # a stalled runner cannot let the window elapse between the two calls.
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(seconds=60)
    )
    assert await strategy.try_acquire() is False

    # Re-open with a short cool-down and wait several times past it, so the
    # elapse assert has margin instead of racing a 0.1s gap.
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(milliseconds=100)
    )
    await asyncio.sleep(0.5)

    assert await strategy.try_acquire() is True
    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.HALF_OPEN


async def test_half_open_admission_cap_enforced_globally(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """N concurrent acquires in HALF_OPEN never exceed `half_open_capacity`."""
    cap = 2
    strategy = _bind(
        backend,
        half_open_capacity=cap,
        reset_timeout=timedelta(milliseconds=100),
    )
    await strategy.transition(desired=CircuitBreakerState.OPEN)
    await asyncio.sleep(0.5)  # 5x the 0.1s cool-down, not a 0.05s race

    results = await asyncio.gather(*(strategy.try_acquire() for _ in range(10)))

    assert sum(results) == cap


async def test_record_success_closes_half_open_at_threshold(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """HALF_OPEN transitions to CLOSED after `success_threshold` successes."""
    strategy = _bind(backend, success_threshold=2)
    await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)

    snapshot = await strategy.record_outcome(success=True)
    assert snapshot.state is CircuitBreakerState.HALF_OPEN

    snapshot = await strategy.record_outcome(success=True)
    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.opened_at == 0
    assert snapshot.consecutive_success_count == 0


async def test_half_open_failure_reopens(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A failure in HALF_OPEN with error_threshold=1 reopens the breaker."""
    strategy = _bind(backend, error_threshold=1)
    await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)

    snapshot = await strategy.record_outcome(success=False)

    assert snapshot.state is CircuitBreakerState.OPEN
    assert snapshot.opened_at > 0


async def test_transition_to_open_honors_custom_cool_down(
    backend: SQLiteCircuitBreakerAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`transition(OPEN, cool_down=X)` cools down for X, ignoring reset_timeout.

    The clock the open is stamped with moves on 45 s instead of the test
    waiting: past the 30 s cool-down and short of the 60 s reset timeout,
    on any machine.
    """
    skipped = 0
    monkeypatch.setattr(duration_module, "time_ns", lambda: time_ns() + skipped)
    strategy = _bind(backend, reset_timeout=timedelta(seconds=60))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=timedelta(seconds=30)
    )

    assert await strategy.try_acquire() is False

    skipped = 45 * 1_000_000_000

    assert await strategy.try_acquire() is True


async def test_forced_open_rejects(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """FORCED_OPEN rejects calls and ignores recorded outcomes."""
    strategy = _bind(backend)
    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)

    assert await strategy.try_acquire() is False

    snapshot = await strategy.record_outcome(success=True)
    assert snapshot.state is CircuitBreakerState.FORCED_OPEN


async def test_forced_closed_admits(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """FORCED_CLOSED admits calls and ignores recorded errors."""
    strategy = _bind(backend, error_threshold=1)
    await strategy.transition(desired=CircuitBreakerState.FORCED_CLOSED)

    assert await strategy.try_acquire() is True

    snapshot = await strategy.record_outcome(success=False)
    assert snapshot.state is CircuitBreakerState.FORCED_CLOSED


async def test_manual_transition_visible_via_get_snapshot(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """`transition` is immediately visible to subsequent `get_snapshot` calls."""
    strategy = _bind(backend)
    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)

    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.FORCED_OPEN

    assert await strategy.try_acquire() is False


async def test_circuit_breaker_end_to_end(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """`CircuitBreaker` wired to a shared backend opens after threshold errors."""

    class BoomError(Exception):
        pass

    cb = CircuitBreaker.consecutive_count(
        "payments",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )

    for _ in range(2):
        with pytest.raises(BoomError):
            async with cb:
                raise BoomError

    with pytest.raises(CircuitBreakerError) as refused:
        async with cb:
            pass

    assert cb.state is CircuitBreakerState.OPEN
    # The refusal says when the breaker next admits a probe, so an HTTP
    # edge can put it in a Retry-After header.
    assert 0 < refused.value.retry_after <= RESET_TIMEOUT.total_seconds()


async def test_closed_success_stays_closed(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A success in CLOSED resets the error count and stays closed."""
    strategy = _bind(backend)

    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.consecutive_error_count == 0


async def test_half_open_success_below_threshold_stays_half_open(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A HALF_OPEN success short of the threshold releases its admit slot."""
    strategy = _bind(
        backend,
        success_threshold=2,
        half_open_capacity=2,
        reset_timeout=timedelta(milliseconds=100),
    )
    await strategy.transition(desired=CircuitBreakerState.OPEN)
    await asyncio.sleep(0.5)  # 5x the 0.1s cool-down, not a 0.05s race
    assert await strategy.try_acquire() is True  # consumes one admit slot

    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.HALF_OPEN
    assert snapshot.consecutive_success_count == 1


async def test_half_open_failure_releases_admit_slot(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A HALF_OPEN failure short of the threshold releases its admit slot."""
    strategy = _bind(
        backend,
        error_threshold=2,
        half_open_capacity=2,
        reset_timeout=timedelta(milliseconds=100),
    )
    await strategy.transition(desired=CircuitBreakerState.OPEN)
    await asyncio.sleep(0.5)  # 5x the 0.1s cool-down, not a 0.05s race
    assert await strategy.try_acquire() is True  # consumes one admit slot

    snapshot = await strategy.record_outcome(success=False)

    assert snapshot.state is CircuitBreakerState.HALF_OPEN
    assert snapshot.consecutive_error_count == 1


async def test_try_acquire_rolls_back_on_error(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A failing `try_acquire` rolls back and re-raises."""
    strategy = _bind(backend)
    conn = backend.provider.client
    await conn.execute("DROP TABLE grelmicro_circuit_breaker;")

    with pytest.raises(Exception, match="no such table"):
        await strategy.try_acquire()

    assert conn.in_transaction is False


async def test_record_outcome_rolls_back_on_error(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A failing `record_outcome` rolls back and re-raises."""
    strategy = _bind(backend)
    conn = backend.provider.client
    await conn.execute("DROP TABLE grelmicro_circuit_breaker;")

    with pytest.raises(Exception, match="no such table"):
        await strategy.record_outcome(success=False)

    assert conn.in_transaction is False


async def test_transition_rolls_back_on_error(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A failing `transition` rolls back and re-raises."""
    strategy = _bind(backend)
    conn = backend.provider.client
    await conn.execute("DROP TABLE grelmicro_circuit_breaker;")

    with pytest.raises(Exception, match="no such table"):
        await strategy.transition(desired=CircuitBreakerState.OPEN)

    assert conn.in_transaction is False


async def test_two_breakers_share_state(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """Two `CircuitBreaker` instances with the same name see the same state."""

    class BoomError(Exception):
        pass

    cb_a = CircuitBreaker.consecutive_count(
        "shared",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )
    cb_b = CircuitBreaker.consecutive_count(
        "shared",
        error_threshold=2,
        success_threshold=1,
        reset_timeout=RESET_TIMEOUT,
        backend=backend,
    )

    for _ in range(2):
        with pytest.raises(BoomError):
            async with cb_a:
                raise BoomError

    with pytest.raises(CircuitBreakerError):
        async with cb_b:
            pass

    assert cb_b.state is CircuitBreakerState.OPEN


SWEEP_LIMIT = 4
"""Rows a bounded sweep is allowed to delete in tests."""

DAY = 86400
"""The flat stored-state lifetime, in seconds."""

DAY_US = DAY * 1_000_000
"""The flat stored-state lifetime, in microseconds."""

MINUTE_US = 60 * 1_000_000
"""A short sweep lifetime, in microseconds."""

SWEEP_FACTOR = 10
"""Multiple of a cool-down that floors a row's lifetime."""

LONG_COOL_DOWN = timedelta(seconds=40000)
"""A cool-down whose floor exceeds the flat lifetime."""

SWEEP_SURVIVORS = 6
"""Rows left behind once the bounded sweep hits its limit."""


async def _row_names(backend: SQLiteCircuitBreakerAdapter) -> list[str]:
    """Name the breaker rows, leaving out the half-open round counter."""
    async with backend.provider.client.execute(
        "SELECT name FROM grelmicro_circuit_breaker"
        " WHERE name <> 'grelmicro:round' ORDER BY name;"
    ) as cursor:
        return [row[0] for row in await cursor.fetchall()]


async def test_recovered_circuit_stores_nothing(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """Closing on recovery deletes the row, since absence means CLOSED."""
    strategy = _bind(
        backend,
        name="recover",
        error_threshold=1,
        success_threshold=1,
        reset_timeout=timedelta(milliseconds=10),
    )
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)
    assert await _row_names(backend) == ["cb:recover"]

    await asyncio.sleep(0.05)
    await strategy.try_acquire()
    snapshot = await strategy.record_outcome(success=True)

    assert snapshot.state is CircuitBreakerState.CLOSED
    assert await _row_names(backend) == []


async def test_reset_stores_nothing(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A manual reset deletes the row rather than storing a CLOSED one."""
    strategy = _bind(backend, name="reset", error_threshold=1)
    await strategy.try_acquire()
    await strategy.record_outcome(success=False)

    await strategy.transition(desired=CircuitBreakerState.CLOSED)

    assert await _row_names(backend) == []
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.CLOSED


async def test_stale_circuit_reads_as_closed(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A circuit nobody has touched for its lifetime starts clean."""
    strategy = _bind(backend, name="stale", error_threshold=2)
    await strategy.record_outcome(success=False)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    snapshot = await strategy.record_outcome(success=False)

    assert snapshot.state is CircuitBreakerState.CLOSED
    assert snapshot.consecutive_error_count == 1


async def test_forced_state_never_expires(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """An operator hold outlives any lifetime."""
    strategy = _bind(backend, name="forced")
    await strategy.transition(desired=CircuitBreakerState.FORCED_OPEN)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    snapshot = await strategy.get_snapshot()

    assert snapshot.state is CircuitBreakerState.FORCED_OPEN


async def test_cleanup_spares_forced_and_fresh_rows(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """The sweep reclaims stale circuits and never an operator hold."""
    await _bind(backend, name="stale", error_threshold=5).record_outcome(
        success=False
    )
    await _bind(backend, name="forced").transition(
        desired=CircuitBreakerState.FORCED_OPEN
    )
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )
    await _bind(backend, name="fresh", error_threshold=5).record_outcome(
        success=False
    )

    await backend.provider.client.execute(
        backend._cleanup_sql, (MINUTE_US, 0, time_ns() // 1_000, 100)
    )

    assert await _row_names(backend) == ["cb:forced", "cb:fresh"]


async def test_cleanup_is_bounded(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A sweep deletes at most the row limit it is given."""
    for index in range(10):
        await _bind(backend, name=f"t{index}").record_outcome(success=False)
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
    )

    await backend.provider.client.execute(
        backend._cleanup_sql, (MINUTE_US, 0, time_ns() // 1_000, SWEEP_LIMIT)
    )

    assert len(await _row_names(backend)) == SWEEP_SURVIVORS


def test_cleanup_interval_must_be_positive() -> None:
    """A non-positive sweep interval is rejected at construction."""
    with pytest.raises(
        SettingsValidationError, match="cleanup_interval must be positive"
    ):
        SQLiteCircuitBreakerAdapter(
            provider=SQLiteProvider("x.db"),
            cleanup_interval=0,
            table_name="grelmicro_circuit_breaker",
        )


async def test_janitor_sweeps_on_its_interval(
    tmp_path: Path, clock: VirtualClock
) -> None:
    """The background sweep reclaims stale rows without being called."""
    provider = SQLiteProvider(str(tmp_path / "janitor.db"))
    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=INTERVAL,
            table_name="grelmicro_circuit_breaker",
        ) as adapter,
    ):
        await _bind(adapter, name="stale").record_outcome(success=False)
        await provider.client.execute(
            "UPDATE grelmicro_circuit_breaker SET updated_at = 0;"
        )
        await provider.client.commit()

        await run_passes(clock, INTERVAL)

        assert await _row_names(adapter) == []


async def test_janitor_survives_a_failing_sweep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, clock: VirtualClock
) -> None:
    """A sweep error is logged and the loop keeps running."""
    provider = SQLiteProvider(str(tmp_path / "broken.db"))
    async with (
        provider,
        SQLiteCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=INTERVAL,
            table_name="grelmicro_circuit_breaker",
        ) as adapter,
    ):
        adapter._cleanup_sql = "DELETE FROM nope WHERE 1;"
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            await run_passes(clock, INTERVAL, PASSES)

        assert adapter._janitor_task is not None
        assert not adapter._janitor_task.done()
        assert caplog.text.count("cleanup sweep failed") == PASSES


async def test_migrates_a_table_created_before_updated_at(
    tmp_path: Path,
) -> None:
    """An existing table gains the column instead of erroring."""
    path = tmp_path / "legacy.db"
    provider = SQLiteProvider(str(path))
    async with provider:
        # The pre-lifetime schema, exactly as older versions created it.
        await provider.client.execute(
            "CREATE TABLE grelmicro_circuit_breaker ("
            "  name TEXT PRIMARY KEY,"
            "  state TEXT NOT NULL DEFAULT 'CLOSED',"
            "  opened_at REAL NOT NULL DEFAULT 0,"
            "  cool_down REAL NOT NULL DEFAULT 0,"
            "  cerr INTEGER NOT NULL DEFAULT 0,"
            "  csucc INTEGER NOT NULL DEFAULT 0,"
            "  ho_admit INTEGER NOT NULL DEFAULT 0"
            ");"
        )
        await provider.client.commit()

        async with SQLiteCircuitBreakerAdapter(
            provider=provider,
            cleanup_interval=None,
            table_name="grelmicro_circuit_breaker",
        ) as adapter:
            strategy = _bind(adapter, name="legacy", error_threshold=1)
            await strategy.record_outcome(success=False)

            assert (
                await strategy.get_snapshot()
            ).state is CircuitBreakerState.OPEN

        async with provider.client.execute(
            "SELECT count(*) FROM pragma_table_info('grelmicro_circuit_breaker')"
            " WHERE name = 'updated_at';"
        ) as cursor:
            row = await cursor.fetchone()

        assert row is not None
        assert row[0] == 1


async def test_two_processes_widen_an_old_table_once(tmp_path: Path) -> None:
    """Two adapters that start together on an old table add its column once."""
    # Arrange
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.execute(
            "CREATE TABLE grelmicro_circuit_breaker ("
            "  name TEXT PRIMARY KEY,"
            "  state TEXT NOT NULL DEFAULT 'CLOSED',"
            "  opened_at REAL NOT NULL DEFAULT 0,"
            "  cool_down REAL NOT NULL DEFAULT 0,"
            "  cerr INTEGER NOT NULL DEFAULT 0,"
            "  csucc INTEGER NOT NULL DEFAULT 0,"
            "  ho_admit INTEGER NOT NULL DEFAULT 0"
            ");"
        )
    first = SQLiteProvider(str(path))
    second = SQLiteProvider(str(path))
    first_done = asyncio.Event()
    second_widening = asyncio.Event()

    async with first, second:
        execute = second.client.execute

        def widen_late(sql: str, *args: object) -> object:
            if "ADD COLUMN" not in sql:
                return execute(sql, *args)

            async def late() -> object:
                second_widening.set()
                with suppress(TimeoutError):
                    async with asyncio.timeout(0.3):
                        await first_done.wait()
                return await execute(sql, *args)

            return late()

        second.client.execute = widen_late  # type: ignore[method-assign]  # ty: ignore[invalid-assignment]

        async def enter(provider: SQLiteProvider) -> None:
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
            ):
                pass

        # Act
        late_one = asyncio.create_task(enter(second))
        await second_widening.wait()
        try:
            await enter(first)
        finally:
            first_done.set()
        await late_one


async def test_sweep_spares_an_open_circuit_still_cooling_down(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A long cool-down floors the row's lifetime, sweep included."""
    strategy = _bind(
        backend, name="slow", error_threshold=1, reset_timeout=LONG_COOL_DOWN
    )
    await strategy.record_outcome(success=False)
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.OPEN

    # A whole day of quiet, still well inside 10x the cool-down.
    await backend.provider.client.execute(
        "UPDATE grelmicro_circuit_breaker SET updated_at = ?;",
        (time() - DAY,),
    )
    await backend.provider.client.execute(
        backend._cleanup_sql, (DAY_US, SWEEP_FACTOR, time_ns() // 1_000, 100)
    )

    assert await _row_names(backend) == ["cb:slow"]
    assert (await strategy.get_snapshot()).state is CircuitBreakerState.OPEN


async def test_abandon_returns_the_half_open_slot(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A probe that produced no outcome must not hold its slot."""
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=timedelta(milliseconds=10)
    )
    await strategy.record_outcome(success=False)
    await asyncio.sleep(0.02)

    assert await strategy.try_acquire() is True
    assert await strategy.try_acquire() is False

    await strategy.abandon()

    assert await strategy.try_acquire() is True


async def test_abandon_outside_half_open_changes_nothing(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A closed circuit holds no slot to give back."""
    strategy = _bind(backend)

    await strategy.abandon()

    snapshot = await strategy.get_snapshot()
    assert snapshot.state is CircuitBreakerState.CLOSED


async def test_abandon_rolls_back_when_the_write_fails(
    backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed give-back leaves no half-open transaction behind."""
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=timedelta(milliseconds=10)
    )
    await strategy.record_outcome(success=False)
    await asyncio.sleep(0.02)
    assert await strategy.try_acquire() is True

    async def refuse(_row: object) -> None:
        msg = "disk gone"
        raise OSError(msg)

    monkeypatch.setattr(strategy, "_write", refuse)

    with pytest.raises(OSError, match="disk gone"):
        await strategy.abandon()

    monkeypatch.undo()
    assert await strategy.try_acquire() is False


@pytest.mark.parametrize("cancelled_in", ["enter", "body"])
async def test_a_probe_cancelled_by_a_cancel_scope_gives_its_slot_back(
    backend: SQLiteCircuitBreakerAdapter, cancelled_in: str
) -> None:
    """A probe cancelled by a scope that cancels every await gives its slot back."""
    # Arrange
    cb = CircuitBreaker.consecutive_count(
        "probe-scope",
        error_threshold=1,
        half_open_capacity=1,
        backend=backend,
        reset_timeout=timedelta(milliseconds=10),
    )
    with pytest.raises(RuntimeError):
        async with cb:
            raise RuntimeError
    await asyncio.sleep(0.05)

    # Act
    with anyio.CancelScope() as scope:
        if cancelled_in == "enter":
            scope.cancel()
        async with cb:
            scope.cancel()
            await asyncio.sleep(0)
    # The slot is given back in the background, after the scope ends.
    await asyncio.sleep(0.5)

    # Assert: every later probe is admitted, none refused.
    for _ in range(5):
        async with cb:
            pass
    assert cb.state is CircuitBreakerState.CLOSED


UNDER_A_SECOND = timedelta(milliseconds=300)
"""A cool-down under a second, which rounding to a whole second would break."""

PAST_UNDER_A_SECOND = 0.6
"""Seconds to wait past `UNDER_A_SECOND`, well inside a whole second."""

NOT_WHOLE_MILLISECONDS = timedelta(seconds=1, microseconds=500_001)
"""A reset timeout that is not a whole number of milliseconds."""


async def test_sqlite_circuit_breaker_reset_timeout_under_a_second_refuses_a_probe_before_it_ends(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """An open circuit refuses a probe before its reset timeout ends."""
    # Arrange
    strategy = _bind(backend, error_threshold=1, reset_timeout=UNDER_A_SECOND)
    await strategy.record_outcome(success=False)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is False


async def test_sqlite_circuit_breaker_reset_timeout_under_a_second_admits_a_probe_once_it_ends(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A reset timeout under a second is kept, not rounded to a second."""
    # Arrange
    strategy = _bind(backend, error_threshold=1, reset_timeout=UNDER_A_SECOND)
    await strategy.record_outcome(success=False)
    await asyncio.sleep(PAST_UNDER_A_SECOND)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is True


async def test_sqlite_circuit_breaker_cool_down_under_a_second_refuses_a_probe_before_it_ends(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A manual cool-down refuses a probe before it ends."""
    # Arrange
    strategy = _bind(backend, reset_timeout=timedelta(minutes=1))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=UNDER_A_SECOND
    )

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is False


async def test_sqlite_circuit_breaker_cool_down_under_a_second_admits_a_probe_once_it_ends(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A manual cool-down under a second is kept, whatever the config says."""
    # Arrange
    strategy = _bind(backend, reset_timeout=timedelta(minutes=1))
    await strategy.transition(
        desired=CircuitBreakerState.OPEN, cool_down=UNDER_A_SECOND
    )
    await asyncio.sleep(PAST_UNDER_A_SECOND)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is True


OPENED_NS = 1_700_000_000_000_000_500
"""A wall clock reading in nanoseconds that is not a whole microsecond."""

ONE_MICROSECOND_NS = 1_000
"""One microsecond, in nanoseconds."""


async def _open_at(
    backend: SQLiteCircuitBreakerAdapter, monkeypatch: pytest.MonkeyPatch
) -> CircuitBreakerStrategy:
    """Open a circuit with a one microsecond reset timeout at `OPENED_NS`."""
    monkeypatch.setattr(duration_module, "time_ns", lambda: OPENED_NS)
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=timedelta(microseconds=1)
    )
    await strategy.record_outcome(success=False)
    return strategy


async def test_sqlite_circuit_breaker_one_microsecond_reset_timeout_is_never_shorter(
    backend: SQLiteCircuitBreakerAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe is refused a nanosecond before the reset timeout ends."""
    # Arrange
    strategy = await _open_at(backend, monkeypatch)
    ends = OPENED_NS + ONE_MICROSECOND_NS
    monkeypatch.setattr(duration_module, "time_ns", lambda: ends - 1)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is False


async def test_sqlite_circuit_breaker_one_microsecond_reset_timeout_admits_a_microsecond_later(
    backend: SQLiteCircuitBreakerAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe is admitted at most a microsecond after the timeout ends."""
    # Arrange
    strategy = await _open_at(backend, monkeypatch)
    later = OPENED_NS + 2 * ONE_MICROSECOND_NS
    monkeypatch.setattr(duration_module, "time_ns", lambda: later)

    # Act
    admitted = await strategy.try_acquire()

    # Assert
    assert admitted is True


async def test_sqlite_circuit_breaker_stores_reset_timeout_to_the_microsecond(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """The stored cool-down reads back as the exact microseconds asked."""
    # Arrange
    strategy = _bind(
        backend, error_threshold=1, reset_timeout=NOT_WHOLE_MILLISECONDS
    )

    # Act
    await strategy.record_outcome(success=False)

    # Assert
    async with backend.provider.client.execute(
        "SELECT cool_down FROM grelmicro_circuit_breaker;"
    ) as cursor:
        row = await cursor.fetchone()
    assert row is not None
    assert seconds_to_microseconds(row[0]) == microseconds(
        NOT_WHOLE_MILLISECONDS
    )


@pytest.mark.parametrize(
    "operation",
    ["try_acquire", "abandon", "record_outcome", "transition"],
)
async def test_cancel_while_waiting_for_the_write_lock_leaves_no_transaction(
    backend: SQLiteCircuitBreakerAdapter, operation: str
) -> None:
    """A call cancelled while it waits for the write lock leaves no transaction."""
    # Arrange
    strategy = _bind(backend)
    calls = {
        "try_acquire": strategy.try_acquire,
        "abandon": strategy.abandon,
        "record_outcome": lambda: strategy.record_outcome(success=False),
        "transition": lambda: strategy.transition(
            desired=CircuitBreakerState.FORCED_OPEN
        ),
    }
    other = sqlite3.connect(backend.provider.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE;")
    waiting = asyncio.create_task(calls[operation]())
    await asyncio.sleep(0.1)

    # Act
    waiting.cancel()
    await asyncio.sleep(0.05)
    other.execute("ROLLBACK;")
    other.close()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    # Assert
    assert await strategy.try_acquire() is True
    assert backend.provider.client.in_transaction is False


async def test_failed_setup_closes_the_owned_provider(tmp_path: Path) -> None:
    """A schema setup that fails after the owned provider opened closes it again."""
    # Arrange
    provider = SQLiteProvider(str(tmp_path / "breaker.db"))
    adapter = SQLiteCircuitBreakerAdapter(
        provider=provider,
        cleanup_interval=None,
        table_name="grelmicro_circuit_breaker",
    )
    adapter._owns_provider = True
    adapter._SQL_CREATE_TABLE = "CREATE TABLE {table_name} (;"

    # Act
    with pytest.raises(sqlite3.OperationalError):
        await adapter.__aenter__()

    # Assert
    with pytest.raises(OutOfContextError):
        _ = provider.client


async def test_failed_setup_leaves_a_borrowed_provider_open(
    tmp_path: Path,
) -> None:
    """A schema setup that fails leaves a provider the adapter borrows open."""
    # Arrange
    provider = SQLiteProvider(str(tmp_path / "breaker.db"))
    adapter = SQLiteCircuitBreakerAdapter(
        provider=provider,
        cleanup_interval=None,
        table_name="grelmicro_circuit_breaker",
    )
    adapter._SQL_CREATE_TABLE = "CREATE TABLE {table_name} (;"

    async with provider:
        # Act
        with pytest.raises(sqlite3.OperationalError):
            await adapter.__aenter__()

        # Assert
        async with provider.client.execute("SELECT 1;") as cursor:
            assert await cursor.fetchone() == (1,)


@pytest.mark.parametrize("scenario", ROUND_SCENARIOS)
async def test_an_outcome_counts_only_in_the_round_that_admitted_it(
    backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
    scenario: Scenario,
) -> None:
    """A call that ends after its circuit moved on changes no other round."""
    reset_timeout = timedelta(seconds=30)
    skipped = 0
    monkeypatch.setattr(duration_module, "time_ns", lambda: time_ns() + skipped)

    async def wait_out() -> None:
        # The wall clock the stored times are stamped with jumps ahead.
        nonlocal skipped
        skipped += microseconds(reset_timeout) * 1_000

    await scenario(backend, reset_timeout, wait_out)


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
"""The table as 0.45 created it, before the half-open round column."""

_ADD_ROUND = (
    "ALTER TABLE grelmicro_circuit_breaker "
    "ADD COLUMN ho_round INTEGER NOT NULL DEFAULT 0;"
)
"""The statement the warning and the migration guide give."""


def _skipping_clock(
    monkeypatch: pytest.MonkeyPatch, reset_timeout: timedelta
) -> Callable[[], Awaitable[None]]:
    """Return a `wait_out` that jumps the wall clock past `reset_timeout`."""
    skipped = 0
    monkeypatch.setattr(duration_module, "time_ns", lambda: time_ns() + skipped)

    async def wait_out() -> None:
        nonlocal skipped
        skipped += microseconds(reset_timeout) * 1_000

    return wait_out


async def _stored_round(provider: SQLiteProvider, name: str) -> int:
    async with provider.client.execute(
        "SELECT ho_round FROM grelmicro_circuit_breaker WHERE name = ?;",
        (f"cb:{name}",),
    ) as cursor:
        row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def _has_round_column(provider: SQLiteProvider) -> bool:
    async with provider.client.execute(
        "SELECT count(*) FROM pragma_table_info('grelmicro_circuit_breaker')"
        " WHERE name = 'ho_round';"
    ) as cursor:
        row = await cursor.fetchone()
    assert row is not None
    return bool(row[0])


async def test_each_half_open_round_stores_a_larger_number(
    backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every half-open round of a SQLite circuit stores a larger number."""
    reset_timeout = timedelta(seconds=30)

    async def read_round(name: str) -> int:
        return await _stored_round(backend.provider, name)

    await each_half_open_round_stores_a_larger_number(
        backend,
        reset_timeout,
        _skipping_clock(monkeypatch, reset_timeout),
        read_round,
    )


async def test_auto_migrate_adds_the_round_column_to_a_0_45_table(
    tmp_path: Path,
) -> None:
    """A 0.45 table gains the round column on start, once."""
    # Arrange
    with closing(sqlite3.connect(tmp_path / "cb.db")) as legacy, legacy:
        legacy.execute(_TABLE_0_45)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))

    # Act
    async with provider:
        for _ in range(2):
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
            ):
                pass

        # Assert
        assert await _has_round_column(provider)


async def test_a_0_45_table_without_auto_migrate_warns_once_and_still_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.45 table runs as before, and its start warns once with the SQL."""
    # Arrange
    with closing(sqlite3.connect(tmp_path / "cb.db")) as legacy, legacy:
        legacy.execute(_TABLE_0_45)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    reset_timeout = timedelta(seconds=30)
    wait_out = _skipping_clock(monkeypatch, reset_timeout)

    # Act
    async with provider:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
                auto_migrate=False,
            ) as adapter:
                for scenario in ROUND_SCENARIOS:
                    await scenario(adapter, reset_timeout, wait_out)

        # Assert
        assert not await _has_round_column(provider)
    future = [
        w
        for w in without_resource_warnings(caught)
        if issubclass(w.category, Grelmicro047Warning)
    ]
    assert len(future) == 1
    message = str(future[0].message)
    assert "0.47.0" in message
    assert _ADD_ROUND in message


async def test_a_table_with_the_round_column_warns_nothing_without_auto_migrate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A table that has the round column gets it written, with no warning."""
    # Arrange
    with closing(sqlite3.connect(tmp_path / "cb.db")) as legacy, legacy:
        legacy.execute(_TABLE_0_45)
        legacy.execute(_ADD_ROUND)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    reset_timeout = timedelta(seconds=30)

    # Act
    async with provider:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Grelmicro047Warning)
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
                auto_migrate=False,
            ) as adapter:

                async def read_round(name: str) -> int:
                    return await _stored_round(provider, name)

                # Assert
                await each_half_open_round_stores_a_larger_number(
                    adapter,
                    reset_timeout,
                    _skipping_clock(monkeypatch, reset_timeout),
                    read_round,
                )


async def test_a_table_created_after_start_never_warns_in_a_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 0.45 table that appears after start fails no call under `-W error`.

    The table is read again during calls, so the start after it warns.
    """
    # Arrange
    monkeypatch.setattr(sqlite_module, "_SCHEMA_RECHECK", 0.0)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    reset_timeout = timedelta(seconds=30)
    wait_out = _skipping_clock(monkeypatch, reset_timeout)

    async with provider:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
                auto_migrate=False,
            ) as adapter:
                await provider.client.execute(_TABLE_0_45)
                await provider.client.commit()

                # Act and assert
                for scenario in ROUND_SCENARIOS:
                    await scenario(adapter, reset_timeout, wait_out)
                    await adapter.bind(
                        name="snapshot",
                        config=ConsecutiveCountConfig(),
                    ).get_snapshot()

                assert not await _has_round_column(provider)


async def test_a_round_column_added_after_start_is_written(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A column added while the adapter runs gets the round written."""
    # Arrange
    monkeypatch.setattr(sqlite_module, "_SCHEMA_RECHECK", 0.0)
    with closing(sqlite3.connect(tmp_path / "cb.db")) as legacy, legacy:
        legacy.execute(_TABLE_0_45)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    reset_timeout = timedelta(seconds=30)

    async with provider:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Grelmicro047Warning)
            async with SQLiteCircuitBreakerAdapter(
                provider=provider,
                cleanup_interval=None,
                table_name="grelmicro_circuit_breaker",
                auto_migrate=False,
            ) as adapter:
                await provider.client.execute(_ADD_ROUND)
                await provider.client.commit()

                async def read_round(name: str) -> int:
                    return await _stored_round(provider, name)

                # Act and assert
                await each_half_open_round_stores_a_larger_number(
                    adapter,
                    reset_timeout,
                    _skipping_clock(monkeypatch, reset_timeout),
                    read_round,
                )


@pytest.mark.parametrize(
    "step", [0, -3_600_000_000_000], ids=["frozen", "back"]
)
async def test_rounds_never_repeat_across_a_close(
    backend: SQLiteCircuitBreakerAdapter,
    monkeypatch: pytest.MonkeyPatch,
    step: int,
) -> None:
    """A SQLite circuit never repeats a round, with a frozen or a backward clock."""
    now = time_ns()
    monkeypatch.setattr(duration_module, "time_ns", lambda: now)

    async def step_clock() -> None:
        nonlocal now
        now += step

    async def read_round(name: str) -> int:
        return await _stored_round(backend.provider, name)

    await rounds_never_repeat_across_a_close(backend, read_round, step_clock)


async def test_transitions_keep_the_round(
    backend: SQLiteCircuitBreakerAdapter,
) -> None:
    """A SQLite circuit keeps its round through every other transition."""

    async def read_round(name: str) -> int:
        return await _stored_round(backend.provider, name)

    await transitions_keep_the_round(backend, read_round)


async def test_the_round_warning_names_the_line_that_built_the_store(
    tmp_path: Path,
) -> None:
    """The warning points at the line that built the store, not at its start."""
    # Arrange
    with closing(sqlite3.connect(tmp_path / "cb.db")) as legacy, legacy:
        legacy.execute(_TABLE_0_45)
    provider = SQLiteProvider(str(tmp_path / "cb.db"))
    manual: dict[str, Any] = {
        "provider": provider,
        "cleanup_interval": None,
        "table_name": "grelmicro_circuit_breaker",
        "auto_migrate": False,
    }
    frame = inspect.currentframe()
    assert frame is not None
    built_at = frame.f_lineno + 1
    adapter = SQLiteCircuitBreakerAdapter(**manual)

    # Act
    async with provider:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            async with adapter:
                pass

    # Assert
    future = [
        w
        for w in without_resource_warnings(caught)
        if issubclass(w.category, Grelmicro047Warning)
    ]
    assert len(future) == 1
    assert (future[0].filename, future[0].lineno) == (__file__, built_at)
    assert "SettingsValidationError" in str(future[0].message)
