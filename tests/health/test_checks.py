"""Tests for the HealthChecks component."""

import asyncio
import logging
import threading
import time
from datetime import timedelta

import pytest
from pydantic import BaseModel

from grelmicro import (
    ComponentAlreadyRegisteredError,
    ComponentNotRegisteredError,
    Grelmicro,
)
from grelmicro.errors import SettingsValidationError
from grelmicro.health._checks import HealthChecks, _retrieve
from grelmicro.health._models import HealthStatus
from grelmicro.health._types import HealthDetails

from .conftest import (
    Counting,
    SlowCounting,
    healthy,
    healthy_with_details,
    slow,
    unhealthy,
    unhealthy_with_health_error,
)

pytestmark = [pytest.mark.timeout(10)]

TWICE = 2


async def test_user_timeout_error_is_not_classified_as_component_timeout() -> (
    None
):
    """A TimeoutError raised by the check itself stays a generic failure."""
    health = HealthChecks(timeout=10)

    async def check_raises_timeout() -> HealthDetails | None:
        msg = "downstream call timed out"
        raise TimeoutError(msg)

    health.add("downstream", check_raises_timeout)

    report = await health.run()

    result = report["checks"]["downstream"]
    assert result["status"] == HealthStatus.ERROR
    assert result["error"] == "TimeoutError: downstream call timed out"


async def test_empty_checks_is_ok() -> None:
    """A component with no checks reports ok."""
    health = HealthChecks()

    report = await health.run()

    assert report["status"] == HealthStatus.OK
    assert report["checks"] == {}


async def test_add_and_run_single_healthy() -> None:
    """add() + run() reports ok for a healthy check."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", healthy())

    report = await health.run()

    assert report["status"] == HealthStatus.OK
    assert list(report["checks"]) == ["db"]
    db = report["checks"]["db"]
    assert db["status"] == HealthStatus.OK
    assert db["critical"] is True
    assert db["error"] is None
    assert db["details"] is None


async def test_decorator_registers_check() -> None:
    """@health.check(name) registers the decorated function."""
    health = HealthChecks(cache_ttl=0)

    @health.check("database")
    async def _check_db() -> HealthDetails | None:
        return None

    report = await health.run()

    assert list(report["checks"]) == ["database"]
    assert report["status"] == HealthStatus.OK


async def test_sync_check_runs_in_thread() -> None:
    """A sync check function is executed via ``asyncio.to_thread``."""
    health = HealthChecks(cache_ttl=0)

    def sync_check() -> HealthDetails | None:
        return {"ran": "sync"}

    health.add("db", sync_check)

    report = await health.run()

    assert report["status"] == HealthStatus.OK
    assert report["checks"]["db"]["details"] == {"ran": "sync"}


async def test_decorator_returns_function_unchanged() -> None:
    """The decorator returns the wrapped function as-is."""
    health = HealthChecks()

    async def _fn() -> HealthDetails | None:
        return {"ok": True}

    wrapped = health.check("x")(_fn)

    assert wrapped is _fn


async def test_decorator_with_options() -> None:
    """Decorator accepts critical and timeout kwargs."""
    health = HealthChecks(cache_ttl=0, timeout=5.0)

    @health.check("analytics", critical=False, timeout=0.1)
    async def _check() -> HealthDetails | None:
        await asyncio.sleep(1.0)
        return None

    started = time.monotonic()
    report = await health.run()
    elapsed = time.monotonic() - started

    assert report["status"] == HealthStatus.OK  # non-critical fail ignored
    assert report["checks"]["analytics"]["status"] == HealthStatus.ERROR
    assert report["checks"]["analytics"]["critical"] is False
    assert elapsed < 1.0  # per-check timeout honored


async def test_critical_failure_produces_error() -> None:
    """Critical failure produces aggregate error."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", unhealthy())

    report = await health.run()

    assert report["status"] == HealthStatus.ERROR
    redis = report["checks"]["redis"]
    assert redis["status"] == HealthStatus.ERROR
    assert redis["error"] == "ConnectionError: Connection refused"
    assert redis["details"] is None


async def test_non_critical_failure_keeps_aggregate_ok() -> None:
    """Non-critical failures do not flip the aggregate."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", healthy())
    health.add("external-api", unhealthy(), critical=False)

    report = await health.run()

    assert report["status"] == HealthStatus.OK
    assert report["checks"]["db"]["status"] == HealthStatus.OK
    assert report["checks"]["external-api"]["status"] == HealthStatus.ERROR
    assert report["checks"]["external-api"]["critical"] is False


async def test_critical_failure_trumps_non_critical() -> None:
    """Any critical failure produces aggregate error."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", unhealthy(), critical=True)
    health.add("analytics", unhealthy(), critical=False)

    report = await health.run()

    assert report["status"] == HealthStatus.ERROR


async def test_all_non_critical_fail_aggregate_ok() -> None:
    """All non-critical failures keep the aggregate ok."""
    health = HealthChecks(cache_ttl=0)
    health.add("a", unhealthy(), critical=False)
    health.add("b", unhealthy(), critical=False)

    report = await health.run()

    assert report["status"] == HealthStatus.OK


async def test_check_with_details() -> None:
    """Checker details are captured in the result."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", healthy_with_details({"latency_ms": 1.5}))

    report = await health.run()

    assert report["checks"]["redis"]["details"] == {"latency_ms": 1.5}


async def test_checks_sorted_by_name() -> None:
    """Checks are returned in alphabetical order."""
    health = HealthChecks(cache_ttl=0)
    health.add("zeta", healthy())
    health.add("alpha", healthy())
    health.add("mu", healthy())

    report = await health.run()

    assert list(report["checks"]) == ["alpha", "mu", "zeta"]


async def test_critical_only_filter() -> None:
    """critical_only=True skips non-critical checks entirely."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", healthy())
    health.add("analytics", unhealthy(), critical=False)

    report = await health.run(critical_only=True)

    assert list(report["checks"]) == ["db"]
    assert report["status"] == HealthStatus.OK


async def test_exclude_filter() -> None:
    """Exclude skips the named checks."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", healthy())
    health.add("redis", unhealthy())

    report = await health.run(exclude=["redis"])

    assert list(report["checks"]) == ["db"]
    assert report["status"] == HealthStatus.OK


async def test_global_timeout_applies() -> None:
    """Global timeout applies when no per-check timeout is set."""
    health = HealthChecks(timeout=0.1, cache_ttl=0)
    health.add("slow", slow(delay=1.0))

    report = await health.run()

    assert report["status"] == HealthStatus.ERROR
    slow_result = report["checks"]["slow"]
    assert slow_result["status"] == HealthStatus.ERROR
    error = slow_result["error"]
    assert error is not None
    assert "timed out" in error
    assert "0.1" in error


async def test_per_check_timeout_override_via_add() -> None:
    """Per-check timeout overrides the component default via add()."""
    health = HealthChecks(timeout=5.0, cache_ttl=0)
    health.add("slow", slow(delay=1.0), timeout=0.1, critical=False)

    started = time.monotonic()
    report = await health.run()
    elapsed = time.monotonic() - started

    assert report["status"] == HealthStatus.OK
    assert report["checks"]["slow"]["status"] == HealthStatus.ERROR
    assert elapsed < 1.0


async def test_concurrent_execution() -> None:
    """Checks run in parallel, not sequentially."""
    count = 3
    delay = 0.1
    health = HealthChecks(timeout=2.0, cache_ttl=0)
    for i in range(count):
        health.add(f"c{i}", slow(delay=delay))

    started = time.monotonic()
    report = await health.run()
    elapsed = time.monotonic() - started

    assert report["status"] == HealthStatus.OK
    assert elapsed < count * delay


async def test_cache_hit_returns_same_result() -> None:
    """Within TTL, repeated calls return the cached result."""
    health = HealthChecks(cache_ttl=10)
    check = Counting()
    health.add("db", check)

    await health.run()
    await health.run()
    await health.run()

    assert check.calls == 1


async def test_cache_expires() -> None:
    """After TTL expires, the check runs again."""
    health = HealthChecks(cache_ttl=timedelta(milliseconds=50))
    check = Counting()
    health.add("db", check)

    await health.run()
    await asyncio.sleep(0.1)
    await health.run()

    expected_calls = 2
    assert check.calls == expected_calls


async def test_cache_disabled_with_zero_ttl() -> None:
    """cache_ttl=0 disables the cache entirely."""
    health = HealthChecks(cache_ttl=0)
    check = Counting()
    health.add("db", check)

    await health.run()
    await health.run()

    expected_calls = 2
    assert check.calls == expected_calls


async def test_single_flight_coalesces_concurrent_calls() -> None:
    """Concurrent cache-fill requests share a single execution."""
    health = HealthChecks(cache_ttl=1)
    check = SlowCounting(delay=0.1)
    health.add("db", check)

    async with asyncio.TaskGroup() as tg:
        for _ in range(5):
            tg.create_task(health.run())

    assert check.calls == 1


async def test_single_flight_coalesces_without_a_cache() -> None:
    """With `cache_ttl=0`, callers that waited take the result they waited on."""
    health = HealthChecks(cache_ttl=0)
    check = SlowCounting(delay=0.1)
    health.add("db", check)

    async with asyncio.TaskGroup() as tg:
        for _ in range(5):
            tg.create_task(health.run())

    assert check.calls == 1


async def test_a_waiter_runs_the_check_when_the_shared_run_is_cancelled() -> (
    None
):
    """A caller waiting on a run that was cancelled runs the check itself.

    Each step waits on the event it needs, the leader's check started and
    the waiter waiting on the leader's flight, so no step depends on how
    fast the machine is.
    """
    health = HealthChecks(cache_ttl=0)
    started = asyncio.Event()
    calls = 0

    async def check() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.Event().wait()

    health.add("db", check)

    leader = asyncio.create_task(health.run())
    await started.wait()
    waiter = asyncio.create_task(health.run())
    flight = health._entries["db"].inflight
    assert flight is not None
    while not flight.done._waiters:  # noqa: ASYNC110
        await asyncio.sleep(0)
    leader.cancel()

    report = await waiter

    assert leader.cancelled()
    assert report["status"] == HealthStatus.OK
    assert calls == TWICE


def test_a_cancelled_sync_call_is_marked_read() -> None:
    """Reading the outcome of a cancelled sync call raises nothing."""

    async def scenario() -> None:
        task = asyncio.create_task(asyncio.sleep(1))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _retrieve(task)

    asyncio.run(scenario())


async def test_shared_cache_between_readyz_and_healthz_paths() -> None:
    """critical_only=True and full run share per-check cache."""
    health = HealthChecks(cache_ttl=10)
    critical = Counting()
    non_critical = Counting()
    health.add("db", critical)
    health.add("analytics", non_critical, critical=False)

    await health.run(critical_only=True)
    await health.run()

    assert critical.calls == 1
    assert non_critical.calls == 1


@pytest.mark.parametrize(
    "name",
    [
        "",
        "DB",
        "db redis",
        "db.redis",
        "db/redis",
        "-db",
        "_db",
        ":db",
        "database\n",
    ],
)
async def test_invalid_name_rejected(name: str) -> None:
    """Names must match ^[a-z0-9][a-z0-9:_-]*$."""
    health = HealthChecks()
    with pytest.raises(ValueError, match="Valid examples:") as exc:
        health.add(name, healthy())
    assert "Invalid health check name" in str(exc.value)


async def test_namespaced_name_accepted() -> None:
    """Colon-separated names are allowed for namespacing."""
    health = HealthChecks(cache_ttl=0)
    health.add("weather:circuitbreaker", healthy())
    report = await health.run()
    assert "weather:circuitbreaker" in report["checks"]


async def test_digit_leading_name_accepted() -> None:
    """Digits are valid as the leading character."""
    health = HealthChecks(cache_ttl=0)
    health.add("0-primary", healthy())
    assert "0-primary" in (await health.run())["checks"]


async def test_name_too_long_rejected() -> None:
    """Names longer than 64 chars are rejected."""
    health = HealthChecks()
    with pytest.raises(ValueError, match="Invalid health check name"):
        health.add("a" * 65, healthy())


async def test_name_at_max_len_accepted() -> None:
    """A name of exactly 64 chars is accepted."""
    health = HealthChecks(cache_ttl=0)
    health.add("a" * 64, healthy())
    report = await health.run()
    assert "a" * 64 in report["checks"]


async def test_duplicate_name_raises_for_add() -> None:
    """Registering two checks with the same name via add() raises."""
    health = HealthChecks()
    health.add("db", healthy())

    with pytest.raises(ValueError, match="already registered"):
        health.add("db", healthy())


async def test_duplicate_name_raises_for_decorator() -> None:
    """The decorator form also rejects duplicates."""
    health = HealthChecks()

    @health.check("db")
    async def _first() -> HealthDetails | None:
        return None

    with pytest.raises(ValueError, match="already registered"):

        @health.check("db")
        async def _second() -> HealthDetails | None:
            return None


async def test_health_error_exposes_message() -> None:
    """HealthError subclasses expose their message in the error field."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", unhealthy_with_health_error())

    report = await health.run()

    assert (
        report["checks"]["db"]["error"] == "Database connection pool exhausted"
    )


async def test_generic_exception_hides_message() -> None:
    """Non-HealthError exceptions surface the type and message."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", unhealthy())

    report = await health.run()

    assert (
        report["checks"]["redis"]["error"]
        == "ConnectionError: Connection refused"
    )


async def test_health_error_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HealthError failures log at WARNING with exc_info."""
    health = HealthChecks(cache_ttl=0)
    health.add("db", unhealthy_with_health_error())

    with caplog.at_level(logging.WARNING, logger="grelmicro.health"):
        await health.run()

    records = [r for r in caplog.records if r.name == "grelmicro.health"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert "db" in record.getMessage()
    assert record.exc_info is not None


async def test_generic_exception_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected exceptions log at ERROR with a traceback."""
    health = HealthChecks(cache_ttl=0)
    health.add("redis", unhealthy())

    with caplog.at_level(logging.WARNING, logger="grelmicro.health"):
        await health.run()

    records = [r for r in caplog.records if r.name == "grelmicro.health"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR


async def test_timeout_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Timed-out checks log at WARNING with the per-check timeout."""
    health = HealthChecks(timeout=0.05, cache_ttl=0)
    health.add("slow", slow(delay=1.0))

    with caplog.at_level(logging.WARNING, logger="grelmicro.health"):
        await health.run()

    records = [r for r in caplog.records if r.name == "grelmicro.health"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    assert record.args == ("slow", 0.05)
    assert record.exc_info is None


def test_timeout_zero_raises() -> None:
    """timeout=0 is rejected."""
    with pytest.raises(
        SettingsValidationError, match="timeout must be greater than zero"
    ):
        HealthChecks(timeout=0)


def test_timeout_negative_raises() -> None:
    """Negative timeout is rejected."""
    with pytest.raises(
        SettingsValidationError, match="timeout must be greater than zero"
    ):
        HealthChecks(timeout=-1.0)


async def test_resolves_via_active_app() -> None:
    """`Grelmicro.current().get('health', 'default')` returns the registered instance."""
    health = HealthChecks()
    async with Grelmicro(uses=[health]) as micro:
        assert micro.get("health", "default") is health


async def test_two_default_health_components_clash() -> None:
    """Two `HealthChecks` instances under the same name collide on registration."""
    with pytest.raises(ComponentAlreadyRegisteredError):
        Grelmicro(uses=[HealthChecks(), HealthChecks()])


async def test_resolve_missing_raises() -> None:
    """`get('health', 'missing')` raises when no entry matches."""
    async with Grelmicro() as micro:
        with pytest.raises(ComponentNotRegisteredError):
            micro.get("health", "default")


# --- reconfigure ---


async def test_reconfigure_swaps_config() -> None:
    """Reconfigure publishes the new config."""
    health = HealthChecks(timeout=1.0, cache_ttl=1)
    new_config = health.config.model_copy(
        update={"cache_ttl": timedelta(seconds=5)}
    )

    await health.reconfigure(new_config)

    assert health.config == new_config


async def test_reconfigure_same_config_is_noop() -> None:
    """Equal configs short-circuit."""
    health = HealthChecks(timeout=1.0, cache_ttl=1)
    same = health.config.model_copy()

    await health.reconfigure(same)

    assert health.config == same


async def test_reconfigure_rejects_different_config_type() -> None:
    """The mixin rejects config types different from the current one."""

    class Other(BaseModel):
        pass

    health = HealthChecks()
    with pytest.raises(TypeError, match="HealthChecksConfig"):
        await health.reconfigure(Other())  # ty: ignore[invalid-argument-type]


async def test_reconfigure_changes_cache_ttl_for_next_run() -> None:
    """A swap to cache_ttl=0 disables caching on the next run."""
    call_count = 0

    async def check() -> None:
        nonlocal call_count
        call_count += 1

    health = HealthChecks(cache_ttl=60)
    health.add("c", check)

    await health.run()
    await health.run()
    cached_calls = call_count

    await health.reconfigure(
        health.config.model_copy(update={"cache_ttl": timedelta(0)})
    )

    await health.run()
    await health.run()

    # First two runs share cache, last two each call the check fresh.
    assert cached_calls == 1
    assert call_count == 3  # noqa: PLR2004


async def test_reconfigure_during_inflight_run_uses_admission_snapshot() -> (
    None
):
    """All tasks in one run() share one admission snapshot.

    A round starts with `cache_ttl=60`. A concurrent reconfigure
    swaps to `cache_ttl=0` while one check is still running. The
    in-flight round keeps its admission `cache_ttl=60`, so the
    cached result is reused for a second `run()` call started after
    the reconfigure but still within the cache window. A third
    `run()` after the cache window expires runs fresh.
    """
    call_count = 0
    in_check = asyncio.Event()
    can_finish = asyncio.Event()

    async def slow_check() -> None:
        nonlocal call_count
        call_count += 1
        in_check.set()
        await can_finish.wait()

    health = HealthChecks(cache_ttl=60)
    health.add("c", slow_check)

    async with asyncio.TaskGroup() as tg:
        tg.create_task(health.run())
        await in_check.wait()
        await health.reconfigure(
            health.config.model_copy(update={"cache_ttl": timedelta(0)})
        )
        can_finish.set()

    assert call_count == 1
    # The next run() admits at cache_ttl=0 and runs the check again.
    await health.run()
    assert call_count == 2  # noqa: PLR2004


async def test_reconfigure_round_is_consistent_across_checks() -> None:
    """All checks scheduled in one run() share the same admission cache_ttl.

    Two checks are registered. A reconfigure to `cache_ttl=0`
    happens while the first check is in flight. The second check
    started in the same round still admits at `cache_ttl=60` and
    is allowed to use cached results from the same round. The
    round is internally consistent.
    """
    fast_calls = 0
    slow_calls = 0
    slow_started = asyncio.Event()
    slow_can_finish = asyncio.Event()

    async def fast_check() -> None:
        nonlocal fast_calls
        fast_calls += 1

    async def slow_check() -> None:
        nonlocal slow_calls
        slow_calls += 1
        slow_started.set()
        await slow_can_finish.wait()

    health = HealthChecks(cache_ttl=60)
    health.add("fast", fast_check)
    health.add("slow", slow_check)

    async with asyncio.TaskGroup() as tg:
        tg.create_task(health.run())
        await slow_started.wait()
        # Reconfigure to disable cache while the round is in flight.
        await health.reconfigure(
            health.config.model_copy(update={"cache_ttl": timedelta(0)})
        )
        slow_can_finish.set()

    # Round 1 ran each check exactly once.
    assert fast_calls == 1
    assert slow_calls == 1

    # The next round admits at cache_ttl=0 and runs both checks again.
    await health.run()
    assert fast_calls == 2  # noqa: PLR2004
    assert slow_calls == 2  # noqa: PLR2004


async def test_check_raising_cancelled_error_reports_an_error() -> None:
    """A CancelledError the check raises on its own is a failed check."""
    health = HealthChecks(cache_ttl=0)

    async def check() -> HealthDetails | None:
        future: asyncio.Future[None] = (
            asyncio.get_running_loop().create_future()
        )
        future.cancel()
        await future
        return None

    health.add("bad", check)

    report = await health.run()

    assert report["checks"]["bad"]["status"] == HealthStatus.ERROR
    assert report["checks"]["bad"]["error"] == "CancelledError: "


async def test_cancelling_a_run_still_cancels_its_checks() -> None:
    """A run that is cancelled stays cancelled."""
    health = HealthChecks(cache_ttl=0)
    started = asyncio.Event()

    async def check() -> HealthDetails | None:
        started.set()
        await asyncio.sleep(60)
        return None

    health.add("slow", check)
    task = asyncio.create_task(health.run())
    await started.wait()

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_a_hung_sync_check_runs_in_one_thread_at_a_time() -> None:
    """Runs after a sync check timed out wait on the call still running."""
    health = HealthChecks(timeout=0.01, cache_ttl=0)
    release = threading.Event()
    calls = 0

    def hung() -> HealthDetails | None:
        nonlocal calls
        calls += 1
        release.wait(5)
        return None

    health.add("hung", hung)

    try:
        reports = [await health.run() for _ in range(5)]
    finally:
        release.set()

    assert calls == 1
    assert all(
        report["checks"]["hung"]["status"] == HealthStatus.ERROR
        for report in reports
    )


async def test_a_sync_check_that_ended_after_its_timeout_runs_again() -> None:
    """Once the late call returns, the next run calls the check again.

    The test waits on the late call itself instead of a fixed sleep. The
    first call blocks until released, so it times out whatever the timeout
    is, and half a second leaves the second call room to start its thread
    on a busy machine.
    """
    health = HealthChecks(timeout=0.5, cache_ttl=0)
    release = threading.Event()
    calls = 0

    def late() -> HealthDetails | None:
        nonlocal calls
        calls += 1
        release.wait(5)
        return None

    health.add("late", late)
    before = asyncio.all_tasks()
    first = await health.run()
    late_call = asyncio.all_tasks() - before
    release.set()
    await asyncio.wait(late_call, timeout=5)

    report = await health.run()

    assert first["checks"]["late"]["status"] == HealthStatus.ERROR
    assert calls == TWICE
    assert report["checks"]["late"]["status"] == HealthStatus.OK
