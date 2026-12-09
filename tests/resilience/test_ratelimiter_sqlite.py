"""Tests for the SQLite rate-limiter adapter specifics."""

import asyncio
import sqlite3
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from grelmicro.errors import OutOfContextError
from grelmicro.providers.sqlite import SQLiteProvider
from grelmicro.resilience.ratelimiter import (
    RateLimiterConfig,
    SlidingWindowConfig,
    TokenBucketConfig,
)
from grelmicro.resilience.ratelimiter.sqlite import (
    SQLiteRateLimiterAdapter,
    _SQLiteTokenBucket,
)


@pytest.fixture
async def provider(tmp_path: Path) -> AsyncGenerator[SQLiteProvider]:
    """Open a SQLite provider on a temp file."""
    async with SQLiteProvider(tmp_path / "rate_limit.db") as backend:
        yield backend


@pytest.fixture
async def adapter(
    provider: SQLiteProvider,
) -> AsyncGenerator[SQLiteRateLimiterAdapter]:
    """Rate limiter adapter bound to the provider."""
    async with provider.ratelimiter_backend(
        table_name="grelmicro_rate_limiter"
    ) as backend:
        yield backend


def test_refill_clamps_clock_step_back() -> None:
    """A backwards wall-clock step never removes tokens from the bucket.

    `now < last` after an NTP step-back must not produce negative refill,
    which would transiently over-restrict the limiter.
    """
    # Arrange
    bucket = _SQLiteTokenBucket(
        conn=None,  # ty: ignore[invalid-argument-type]
        lock=None,  # ty: ignore[invalid-argument-type]
        prefix="grel:ratelimiter:test:",
        table_name="rate_limit",
        config=TokenBucketConfig(capacity=10, refill_rate=1.0),
    )

    # Act: last is in the future relative to now (clock stepped back 5s).
    refilled = bucket._refill(tokens=8.0, last=1005.0, now=1000.0)

    # Assert: tokens are unchanged, not reduced by negative elapsed.
    assert refilled == 8.0  # noqa: PLR2004


def test_invalid_table_name_raises() -> None:
    """Test an invalid SQL identifier is rejected."""
    with pytest.raises(ValueError, match="not a valid SQL identifier"):
        SQLiteRateLimiterAdapter(
            provider=SQLiteProvider("x.db"), table_name="bad name;"
        )


def test_no_provider_builds_implicit_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without `provider=`, the adapter builds one from `SQLITE_PATH`."""
    db_path = tmp_path / "from_env.db"
    monkeypatch.setenv("SQLITE_PATH", str(db_path))

    adapter = SQLiteRateLimiterAdapter(table_name="grelmicro_rate_limiter")

    assert adapter.provider.path == str(db_path)
    assert adapter._owns_provider is True


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is borrowed, not owned."""
    provider = SQLiteProvider("x.db")

    adapter = SQLiteRateLimiterAdapter(
        provider=provider, table_name="grelmicro_rate_limiter"
    )

    assert adapter.provider is provider
    assert adapter._owns_provider is False


def test_bind_before_open_raises() -> None:
    """Binding before the provider is open raises `OutOfContextError`."""
    adapter = SQLiteRateLimiterAdapter(
        provider=SQLiteProvider("x.db"), table_name="grelmicro_rate_limiter"
    )
    with pytest.raises(OutOfContextError):
        adapter.bind(TokenBucketConfig(capacity=5, refill_rate=1))


async def test_owned_provider_opens_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An implicit (owned) provider is opened on enter and closed on exit."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    adapter = SQLiteRateLimiterAdapter(
        table_name="grelmicro_rate_limiter"
    )  # builds and owns the provider
    async with adapter:
        strategy = adapter.bind(TokenBucketConfig(capacity=5, refill_rate=1))
        result = await strategy.acquire(key="k", cost=1)
    assert result.allowed is True
    # The owned provider is closed on exit.
    with pytest.raises(OutOfContextError):
        _ = adapter.provider.client


def test_rebind_provider_borrows() -> None:
    """`_rebind_provider` swaps the provider and marks it borrowed."""
    adapter = SQLiteRateLimiterAdapter(
        provider=SQLiteProvider("a.db"), table_name="grelmicro_rate_limiter"
    )
    shared = SQLiteProvider("shared.db")

    adapter._rebind_provider(shared)

    assert adapter.provider is shared
    assert adapter._owns_provider is False


@pytest.mark.parametrize(
    "config",
    [
        TokenBucketConfig(capacity=5, refill_rate=1),
        SlidingWindowConfig(limit=5, window=60),
    ],
)
async def test_acquire_rolls_back_on_error(
    adapter: SQLiteRateLimiterAdapter,
    config: RateLimiterConfig,
) -> None:
    """Test a failure inside the write transaction rolls back cleanly."""
    strategy = adapter.bind(config)
    conn = adapter.provider.client
    original_execute = conn.execute

    def fail_on_insert(sql: str, *args: object, **kwargs: object) -> object:
        if sql.lstrip().upper().startswith("INSERT"):
            msg = "boom"
            raise RuntimeError(msg)
        return original_execute(sql, *args, **kwargs)

    conn.execute = fail_on_insert  # ty: ignore[invalid-assignment]
    try:
        with pytest.raises(RuntimeError, match="boom"):
            await strategy.acquire(key="rollback", cost=1)
    finally:
        conn.execute = original_execute

    # The connection is usable again: the failed transaction rolled back.
    result = await strategy.acquire(key="rollback", cost=1)
    assert result.allowed is True


@pytest.mark.parametrize(
    "config",
    [
        TokenBucketConfig(capacity=5, refill_rate=1),
        SlidingWindowConfig(limit=5, window=60),
    ],
)
async def test_acquire_cancelled_while_waiting_for_the_write_lock_leaves_no_transaction(
    adapter: SQLiteRateLimiterAdapter,
    config: RateLimiterConfig,
) -> None:
    """An acquire cancelled while it waits for the write lock leaves no transaction."""
    # Arrange
    strategy = adapter.bind(config)
    other = sqlite3.connect(adapter.provider.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE;")
    waiting = asyncio.create_task(strategy.acquire(key="cancelled", cost=1))
    await asyncio.sleep(0.1)

    # Act
    waiting.cancel()
    await asyncio.sleep(0.05)
    other.execute("ROLLBACK;")
    other.close()
    with pytest.raises(asyncio.CancelledError):
        await waiting

    # Assert
    result = await strategy.acquire(key="cancelled", cost=1)
    assert result.allowed is True
    assert adapter.provider.client.in_transaction is False


async def test_acquire_that_cannot_take_the_write_lock_raises_its_own_error(
    adapter: SQLiteRateLimiterAdapter,
) -> None:
    """An acquire whose `BEGIN IMMEDIATE` fails raises that error."""
    # Arrange
    strategy = adapter.bind(TokenBucketConfig(capacity=5, refill_rate=1))
    await adapter.provider.client.execute("PRAGMA busy_timeout=0;")
    other = sqlite3.connect(adapter.provider.path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE;")

    # Act
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await strategy.acquire(key="busy", cost=1)
    finally:
        other.execute("ROLLBACK;")
        other.close()

    # Assert
    assert adapter.provider.client.in_transaction is False


async def test_failed_setup_closes_the_owned_provider(
    tmp_path: Path,
) -> None:
    """A table setup that fails after the owned provider opened closes it again."""
    # Arrange
    provider = SQLiteProvider(str(tmp_path / "rate.db"))
    adapter = SQLiteRateLimiterAdapter(
        provider=provider, table_name="grelmicro_rate_limiter"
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
    provider = SQLiteProvider(str(tmp_path / "rate.db"))
    adapter = SQLiteRateLimiterAdapter(
        provider=provider,
        table_name="grelmicro_rate_limiter",
    )
    adapter._SQL_CREATE_TABLE = "CREATE TABLE {table_name} (;"

    async with provider:
        # Act
        with pytest.raises(sqlite3.OperationalError):
            await adapter.__aenter__()

        # Assert
        async with provider.client.execute("SELECT 1;") as cursor:
            assert await cursor.fetchone() == (1,)


async def test_gcra_acquire_reads_the_clock_inside_the_write_lock(
    adapter: SQLiteRateLimiterAdapter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A GCRA acquire that waits on the write lock decides on the clock inside it.

    Reading the clock before taking the lock lets a waiter decide on a stale
    time and store an earlier theoretical arrival time, so later callers are
    over-admitted — the sliding-window half of the clock-under-lock defects.
    """
    # Arrange: a window of 2s at 10 requests, so one request costs 0.2s.
    strategy = adapter.bind(SlidingWindowConfig(limit=10, window=2))
    lock = adapter.provider.connection_lock

    class FakeClock:
        """Wall clock the test advances by hand."""

        now = 1000.0

        def __call__(self) -> float:
            return FakeClock.now

    monkeypatch.setattr(
        "grelmicro.resilience.ratelimiter.sqlite.time", FakeClock()
    )

    # Spend the whole burst: the stored arrival time is now + 2s.
    first = await strategy.acquire(key="stale", cost=10)
    assert first.allowed is True
    assert first.remaining == 0

    # A waiter starts while the write lock is held by someone else.
    await lock.acquire()
    FakeClock.now = 1001.0  # the burst is still spent at this time
    waiting = asyncio.create_task(strategy.acquire(key="stale", cost=1))
    await asyncio.sleep(0.01)  # the waiter runs up to the lock

    # While it waits, the window refills completely.
    FakeClock.now = 1003.0
    lock.release()
    admitted = await waiting

    # Assert: the waiter decided on the clock inside the lock, so right
    # after it a full-burst acquire is denied. A stale reading taken before
    # the lock would have stored an earlier arrival time and allowed it.
    assert admitted.allowed is True
    assert admitted.remaining == 9  # noqa: PLR2004
    burst = await strategy.acquire(key="stale", cost=10)
    assert burst.allowed is False
