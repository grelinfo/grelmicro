"""Tests for the SQLite-specific cache adapter paths."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import timedelta
from time import time
from typing import TYPE_CHECKING

import pytest

from grelmicro.cache.sqlite import SQLiteCacheAdapter
from grelmicro.clock import VirtualClock
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.sqlite import SQLiteProvider
from tests._clock import run_passes

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path

pytestmark = [pytest.mark.timeout(5)]

JANITOR_SWEEP = 3
"""Rows a bounded sweep is allowed to delete in tests."""

JANITOR_OVERFLOW = 8
"""Expired rows queued up, more than one sweep can take."""

INTERVAL = 60.0
"""Janitor interval, in virtual seconds."""

PASSES = 2
"""Janitor passes a test lets run."""


# --- Construction and wiring ---


def test_invalid_table_name_raises() -> None:
    """An invalid SQL identifier for the table name raises."""
    with pytest.raises(ValueError, match="not a valid SQL identifier"):
        SQLiteCacheAdapter(table_name="bad name;")


@pytest.mark.parametrize("interval", [0, -1.0])
def test_non_positive_cleanup_interval_raises(interval: float) -> None:
    """A non-positive `cleanup_interval` is rejected."""
    with pytest.raises(
        SettingsValidationError, match="cleanup_interval must be positive"
    ):
        SQLiteCacheAdapter(cleanup_interval=interval)


def test_no_provider_builds_implicit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `provider=`, the adapter builds its own from env vars."""
    monkeypatch.setenv("SQLITE_PATH", "/tmp/cache.db")  # noqa: S108

    adapter = SQLiteCacheAdapter()

    assert adapter.provider.path == "/tmp/cache.db"  # noqa: S108
    assert adapter._owns_provider is True


def test_explicit_provider_is_borrowed() -> None:
    """An explicit `provider=` is exposed and not owned."""
    provider = SQLiteProvider("x.db")

    adapter = SQLiteCacheAdapter(provider=provider)

    assert adapter.provider is provider
    assert adapter._owns_provider is False


def test_rebind_provider_borrows_it() -> None:
    """`_rebind_provider` swaps the provider and marks it as not owned."""
    adapter = SQLiteCacheAdapter(provider=SQLiteProvider("a.db"))
    other = SQLiteProvider("b.db")

    adapter._rebind_provider(other)

    assert adapter.provider is other
    assert adapter._owns_provider is False


# --- Lifecycle ---


async def test_owned_provider_is_opened_and_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When owned, the adapter opens and closes its provider itself."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    cache = SQLiteCacheAdapter()
    assert cache._owns_provider is True

    async with cache:
        await cache.set(key="k", value=b"v", ttl=timedelta(seconds=60))
        assert await cache.get(key="k") == b"v"

    with pytest.raises(Exception, match="SQLiteProvider is not open"):
        _ = cache.provider.client


async def test_aenter_closes_an_owned_provider_when_schema_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing schema setup closes the provider the adapter opened."""
    monkeypatch.setenv("SQLITE_PATH", str(tmp_path / "owned.db"))
    cache = SQLiteCacheAdapter()
    monkeypatch.setattr(cache, "_SQL_CREATE_TABLE", "NOT VALID SQL;")

    with pytest.raises(Exception, match="syntax error"):
        await cache.__aenter__()

    with pytest.raises(Exception, match="SQLiteProvider is not open"):
        _ = cache.provider.client


async def test_aenter_leaves_a_given_provider_open_when_schema_setup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing schema setup leaves open a provider the caller passed in."""
    async with SQLiteProvider(str(tmp_path / "given.db")) as provider:
        cache = SQLiteCacheAdapter(provider=provider)
        monkeypatch.setattr(cache, "_SQL_CREATE_TABLE", "NOT VALID SQL;")

        with pytest.raises(Exception, match="syntax error"):
            await cache.__aenter__()

        assert provider.client is not None


async def test_auto_migrate_false_skips_schema(tmp_path: Path) -> None:
    """`auto_migrate=False` leaves the schema to the caller."""
    path = tmp_path / "no_migrate.db"
    async with (
        SQLiteProvider(str(path)) as provider,
        SQLiteCacheAdapter(provider=provider, auto_migrate=False) as cache,
    ):
        with pytest.raises(Exception, match="no such table"):
            await cache.get(key="k")


# --- Janitor ---


async def test_janitor_reclaims_expired_rows(
    tmp_path: Path, clock: VirtualClock
) -> None:
    """The janitor deletes rows expired for more than one hour."""
    path = tmp_path / "janitor.db"
    async with (
        SQLiteProvider(str(path)) as provider,
        SQLiteCacheAdapter(
            provider=provider, cleanup_interval=INTERVAL
        ) as cache,
    ):
        await cache.set(key="stale", value=b"v", ttl=timedelta(seconds=-7200))

        await run_passes(clock, INTERVAL)

        async with provider.client.execute(
            "SELECT COUNT(*) FROM grelmicro_cache;"
        ) as cursor:
            row = await cursor.fetchone()
        assert row is not None
        assert row[0] == 0


async def test_janitor_stops_on_exit(tmp_path: Path) -> None:
    """The janitor task is cancelled and cleared on exit."""
    path = tmp_path / "janitor_exit.db"
    async with SQLiteProvider(str(path)) as provider:
        cache = SQLiteCacheAdapter(provider=provider, cleanup_interval=0.01)
        async with cache:
            assert cache._janitor_task is not None
        assert cache._janitor_task is None


# --- Rollback paths ---


@pytest.fixture
async def cache(tmp_path: Path) -> AsyncGenerator[SQLiteCacheAdapter]:
    """Open a SQLite cache adapter on a temp file."""
    async with (
        SQLiteProvider(str(tmp_path / "cache.db")) as provider,
        SQLiteCacheAdapter(provider=provider) as adapter,
    ):
        yield adapter


async def test_set_rolls_back_on_error(cache: SQLiteCacheAdapter) -> None:
    """A failing `set` rolls back the open transaction and re-raises."""
    conn = cache.provider.client
    await conn.execute("DROP TABLE grelmicro_cache;")

    with pytest.raises(Exception, match="no such table"):
        await cache.set(key="k", value=b"v", ttl=timedelta(seconds=60))

    assert conn.in_transaction is False


async def test_set_many_rolls_back_on_error(cache: SQLiteCacheAdapter) -> None:
    """A failing `set_many` rolls back the open transaction and re-raises."""
    conn = cache.provider.client
    await conn.execute("DROP TABLE grelmicro_cache;")

    with pytest.raises(Exception, match="no such table"):
        await cache.set_many(items={"k": b"v"}, ttl=timedelta(seconds=60))

    assert conn.in_transaction is False


async def test_delete_tags_empty_is_no_op(cache: SQLiteCacheAdapter) -> None:
    """`delete_tags` with no tags does nothing."""
    await cache.delete_tags(tags=[])


async def test_delete_tags_rolls_back_on_error(
    cache: SQLiteCacheAdapter,
) -> None:
    """A failing `delete_tags` rolls back and re-raises."""
    conn = cache.provider.client
    await conn.execute("DROP TABLE grelmicro_cache;")

    with pytest.raises(Exception, match="no such table"):
        await cache.delete_tags(tags=["g"])

    assert conn.in_transaction is False


@pytest.mark.parametrize("ticks", [1, 2, 3])
async def test_a_write_cancelled_while_it_begins_leaves_the_connection_usable(
    cache: SQLiteCacheAdapter, ticks: int
) -> None:
    """A write cancelled while its transaction begins leaves none open."""
    writes = [
        lambda: cache.set(key="k", value=b"v", ttl=timedelta(seconds=60)),
        lambda: cache.set_many(items={"k": b"v"}, ttl=timedelta(seconds=60)),
        lambda: cache.delete_tags(tags=["g"]),
    ]
    for write in writes:
        task = asyncio.ensure_future(write())
        for _ in range(ticks):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        await cache.set(key="after", value=b"ok", ttl=timedelta(seconds=60))

        assert await cache.get(key="after") == b"ok"
        assert cache.provider.client.in_transaction is False


async def test_delete_tags_spares_the_same_tag_under_another_prefix(
    tmp_path: Path,
) -> None:
    """`delete_tags` on one prefix leaves another prefix's tagged entry."""
    async with (
        SQLiteProvider(str(tmp_path / "tags.db")) as provider,
        SQLiteCacheAdapter(provider=provider, prefix="tenant-a:") as alpha,
        SQLiteCacheAdapter(provider=provider, prefix="tenant-b:") as beta,
    ):
        ttl = timedelta(seconds=60)
        await alpha.set(key="k", value=b"a", ttl=ttl, tags=["users"])
        await beta.set(key="k", value=b"b", ttl=ttl, tags=["users"])

        await alpha.delete_tags(tags=["users"])

        assert await alpha.get(key="k") is None
        assert await beta.get(key="k") == b"b"


async def test_clear_spares_a_prefix_that_differs_only_in_case(
    tmp_path: Path,
) -> None:
    """`clear` on `Tenant:` leaves the entries of `tenant:` alone."""
    async with (
        SQLiteProvider(str(tmp_path / "case.db")) as provider,
        SQLiteCacheAdapter(provider=provider, prefix="Tenant:") as upper,
        SQLiteCacheAdapter(provider=provider, prefix="tenant:") as lower,
    ):
        ttl = timedelta(seconds=60)
        await upper.set(key="k", value=b"U", ttl=ttl)
        await lower.set(key="k", value=b"l", ttl=ttl)

        await upper.clear()

        assert await upper.get(key="k") is None
        assert await lower.get(key="k") == b"l"


async def test_clear_matches_like_wildcards_in_the_prefix_literally(
    tmp_path: Path,
) -> None:
    """`clear` on `a_%:` leaves the entries of `ab%:` alone."""
    async with (
        SQLiteProvider(str(tmp_path / "wild.db")) as provider,
        SQLiteCacheAdapter(provider=provider, prefix="a_%:") as wild,
        SQLiteCacheAdapter(provider=provider, prefix="ab%:") as plain,
    ):
        ttl = timedelta(seconds=60)
        await wild.set(key="k", value=b"w", ttl=ttl)
        await plain.set(key="k", value=b"p", ttl=ttl)

        await wild.clear()

        assert await wild.get(key="k") is None
        assert await plain.get(key="k") == b"p"


async def test_clear_without_prefix_drops_everything(
    tmp_path: Path,
) -> None:
    """With no prefix, `clear` removes every row via the full-table delete."""
    path = tmp_path / "clear_all.db"
    async with (
        SQLiteProvider(str(path)) as provider,
        SQLiteCacheAdapter(provider=provider) as cache,
    ):
        await cache.set(key="a", value=b"a", ttl=timedelta(seconds=60))
        await cache.set(key="b", value=b"b", ttl=timedelta(seconds=60))

        await cache.clear()

        assert await cache.get(key="a") is None
        assert await cache.get(key="b") is None


async def test_janitor_sweep_is_bounded(tmp_path: Path) -> None:
    """One sweep deletes at most the row limit, leaving the rest for later."""
    path = tmp_path / "bounded.db"
    async with (
        SQLiteProvider(str(path)) as provider,
        SQLiteCacheAdapter(provider=provider, cleanup_interval=None) as cache,
    ):
        for index in range(JANITOR_OVERFLOW):
            await cache.set(
                key=f"stale-{index}", value=b"v", ttl=timedelta(seconds=-7200)
            )

        await provider.client.execute(
            cache._janitor_sql, (time() - 3600, JANITOR_SWEEP)
        )

        async with provider.client.execute(
            "SELECT COUNT(*) FROM grelmicro_cache;"
        ) as cursor:
            row = await cursor.fetchone()

        assert row is not None
        assert row[0] == JANITOR_OVERFLOW - JANITOR_SWEEP


async def test_janitor_survives_a_failing_sweep(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, clock: VirtualClock
) -> None:
    """A sweep error is logged and the loop keeps running."""
    path = tmp_path / "broken.db"
    async with (
        SQLiteProvider(str(path)) as provider,
        SQLiteCacheAdapter(
            provider=provider, cleanup_interval=INTERVAL
        ) as cache,
    ):
        cache._janitor_sql = "DELETE FROM nope WHERE expires_at < ? LIMIT ?;"
        with caplog.at_level(logging.WARNING, logger="grelmicro"):
            await run_passes(clock, INTERVAL, PASSES)

        assert cache._janitor_task is not None
        assert not cache._janitor_task.done()
        assert caplog.text.count("Cache cleanup sweep failed") == PASSES
