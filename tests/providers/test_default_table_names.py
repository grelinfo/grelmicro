"""A default table name takes the `grelmicro_` prefix from 0.46.0."""

import gc
import inspect
import re
import sqlite3
import warnings
from collections.abc import Generator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from grelmicro import Grelmicro
from grelmicro.coordination.postgres import (
    PostgresLockAdapter,
    PostgresScheduleAdapter,
)
from grelmicro.coordination.sqlite import (
    SQLiteLockAdapter,
    SQLiteReadWriteLockAdapter,
    SQLiteScheduleAdapter,
)
from grelmicro.errors import (
    GrelmicroConfigWarning,
    GrelmicroFutureWarning,
    SettingsValidationError,
    SplitTablesWarning,
)
from grelmicro.providers.postgres import PostgresConfig, PostgresProvider
from grelmicro.providers.sqlite import SQLiteConfig, SQLiteProvider
from grelmicro.resilience.circuitbreaker.postgres import (
    PostgresCircuitBreakerAdapter,
)
from grelmicro.resilience.circuitbreaker.sqlite import (
    SQLiteCircuitBreakerAdapter,
)
from grelmicro.resilience.ratelimiter.postgres import (
    PostgresRateLimiterAdapter,
)
from grelmicro.resilience.ratelimiter.sqlite import SQLiteRateLimiterAdapter
from grelmicro.types import TableNames
from tests._postgres import executed_statements, mock_pool
from tests._warnings import without_resource_warnings

_URL = "postgresql://test:test@localhost:5432/test"
"""A Postgres URL the unit tests never connect to."""

_POSTGRES: list[tuple[type, str, str]] = [
    (PostgresLockAdapter, "locks", "grelmicro_locks"),
    (PostgresScheduleAdapter, "schedules", "grelmicro_schedules"),
]
"""Each Postgres adapter, with its default before 0.46.0 and its default now."""

_SQLITE: list[tuple[type, str, str]] = [
    (SQLiteLockAdapter, "locks", "grelmicro_locks"),
    (SQLiteReadWriteLockAdapter, "rwlocks", "grelmicro_rwlocks"),
    (SQLiteScheduleAdapter, "schedules", "grelmicro_schedules"),
]
"""Each SQLite adapter, with its default before 0.46.0 and its default now."""


def _params(
    adapters: list[tuple[type, str, str]],
) -> list[Any]:
    """Return one test case per adapter, named after it."""
    return [
        pytest.param(adapter, old, new, id=adapter.__name__)
        for adapter, old, new in adapters
    ]


_FACTORIES: dict[type, str] = {
    PostgresLockAdapter: "lock_backend",
    PostgresScheduleAdapter: "schedule_backend",
    SQLiteLockAdapter: "lock_backend",
    SQLiteReadWriteLockAdapter: "readwritelock_backend",
    SQLiteScheduleAdapter: "schedule_backend",
}
"""The provider factory that builds each adapter."""


def _provider(adapter: type) -> Any:  # noqa: ANN401
    """Return a provider for `adapter` that never connects."""
    if adapter.__name__.startswith("Postgres"):
        return PostgresProvider(_URL)
    return SQLiteProvider(":memory:")


@contextmanager
def _grelmicro_warnings() -> Generator[list[warnings.WarningMessage]]:
    """Record every future and config warning the body emits, and only those."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", GrelmicroFutureWarning)
        warnings.simplefilter("always", GrelmicroConfigWarning)
        found: list[warnings.WarningMessage] = []
        yield found
    found.extend(
        warning
        for warning in without_resource_warnings(caught)
        if issubclass(
            warning.category, GrelmicroFutureWarning | GrelmicroConfigWarning
        )
    )


def _build_default(adapter: type, **kwargs: object) -> Any:  # noqa: ANN401
    """Build `adapter` with its table name left at its default."""
    return adapter(provider=_provider(adapter), **kwargs)


@pytest.mark.parametrize(
    ("adapter", "old", "new"), _params(_POSTGRES + _SQLITE)
)
def test_the_default_value_is_the_prefixed_name(
    adapter: type, old: str, new: str
) -> None:
    """The signature shows the new default, spelled as a plain name."""
    default = inspect.signature(adapter).parameters["table_name"].default

    assert default == new
    assert default != old
    assert repr(default) == repr(new)


@pytest.mark.parametrize(
    ("adapter", "old", "new"), _params(_POSTGRES + _SQLITE)
)
def test_building_with_the_default_takes_the_prefixed_name(
    adapter: type, old: str, new: str
) -> None:
    """A store and a provider factory both build on the new default, quietly."""
    # Act
    with _grelmicro_warnings() as caught:
        built = adapter(provider=_provider(adapter))
        made = getattr(_provider(adapter), _FACTORIES[adapter])()

    # Assert
    assert caught == []
    assert built._table_name == new
    assert made._table_name == new
    assert old


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_SQLITE))
async def test_sqlite_opening_the_default_creates_the_prefixed_table_quietly(
    tmp_path: Path, adapter: type, old: str, new: str
) -> None:
    """With no table yet, a store creates its new default and warns nothing."""
    # Arrange
    async with SQLiteProvider(tmp_path / "app.db") as provider:
        backend = adapter(provider=provider)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

        # Assert
        assert caught == []
        async with provider.client.execute(
            "SELECT name FROM main.sqlite_master WHERE name IN (?, ?);",
            (old, new),
        ) as cursor:
            assert [row[0] for row in await cursor.fetchall()] == [new]


async def test_a_bare_provider_opens_every_store_quietly(
    tmp_path: Path,
) -> None:
    """`uses=[provider]` no longer warns for the stores it opens."""
    # Arrange
    app = Grelmicro(uses=[SQLiteProvider(tmp_path / "app.db")])

    # Act
    with _grelmicro_warnings() as caught:
        async with app:
            pass

    # Assert
    assert caught == []


async def _create_table(provider: SQLiteProvider, name: str) -> None:
    """Create an empty table `name`, as an earlier release would."""
    await provider.client.execute(f"CREATE TABLE {name} (name TEXT);")


def _old_only_message(adapter: type, old: str, new: str) -> str:
    """Return the start of the error a store opened on its old table alone gives."""
    return (
        f"`{adapter.__name__}` defaults to `{new}` from 0.46.0, "
        f"but only `{old}` exists."
    )


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_SQLITE))
async def test_sqlite_opening_the_default_over_the_old_table_alone_raises(
    tmp_path: Path, adapter: type, old: str, new: str
) -> None:
    """Only the old table exists, so the store refuses to start."""
    # Arrange
    async with SQLiteProvider(tmp_path / "app.db") as provider:
        await _create_table(provider, old)
        backend = adapter(provider=provider)

        # Act
        with pytest.raises(SettingsValidationError) as caught:
            async with backend:
                pass

        # Assert
        message = str(caught.value)
        assert _old_only_message(adapter, old, new) in message
        assert 'table_names="legacy"' in message
        assert f"rename `{old}` to `{new}`" in message
        async with provider.client.execute(
            "SELECT name FROM main.sqlite_master WHERE name = ?;", (new,)
        ) as cursor:
            assert await cursor.fetchall() == []


def test_the_sqlite_read_write_lock_error_names_its_holders_table() -> None:
    """The holders side table moves with the read-write lock table."""
    from grelmicro.providers._table_names import (  # noqa: PLC0415
        old_table_only_message,
    )

    message = old_table_only_message(
        adapter="SQLiteReadWriteLockAdapter",
        old="rwlocks",
        new="grelmicro_rwlocks",
    )

    assert "and `rwlocks_holders` to `grelmicro_rwlocks_holders`" in message


def _both_message(adapter: type, old: str, new: str) -> str:
    """Return the warning a store opened beside its old table gives."""
    return (
        f"`{adapter.__name__}` opens `{new}`, its default from 0.46.0, while "
        f"`{old}` still exists. A replica that uses `{old}` does not share "
        f"its state with this one. Give every replica the same "
        "`table_names=` on its provider, then drop the table none of them "
        "uses. [split-tables] "
        "https://grelmicro.grel.info/diagnostics/#split-tables"
    )


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_SQLITE))
async def test_sqlite_opening_the_default_beside_the_old_table_warns(
    tmp_path: Path, adapter: type, old: str, new: str
) -> None:
    """Both tables exist, so the store uses the new one and names the old."""
    # Arrange
    async with SQLiteProvider(tmp_path / "app.db") as provider:
        await _create_table(provider, old)
        async with adapter(provider=provider, table_name=new):
            pass
        backend = adapter(provider=provider)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

    # Assert
    assert [str(warning.message) for warning in caught] == [
        _both_message(adapter, old, new)
    ]
    assert caught[0].category is SplitTablesWarning
    assert issubclass(SplitTablesWarning, GrelmicroConfigWarning)
    assert caught[0].filename == __file__
    assert backend._table_name == new


@pytest.mark.parametrize("name", ["old", "new"])
@pytest.mark.parametrize(("adapter", "old", "new"), _params(_SQLITE))
async def test_an_explicit_table_name_beside_the_other_table_is_quiet(
    tmp_path: Path, adapter: type, old: str, new: str, name: str
) -> None:
    """A name passed in is the user's choice, so opening checks nothing."""
    # Arrange
    table_name = old if name == "old" else new
    other = new if name == "old" else old
    async with SQLiteProvider(tmp_path / "app.db") as provider:
        await _create_table(provider, other)
        backend = adapter(provider=provider, table_name=table_name)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

    # Assert
    assert caught == []
    assert backend._table_name == table_name


def _mocked(
    adapter: type, row: tuple[str | None, str | None], **kwargs: object
) -> tuple[Any, Any]:
    """Return a default `adapter` on a pool whose catalog check returns `row`."""
    provider = PostgresProvider(_URL)
    pool = mock_pool()
    pool.connection.fetchrow = AsyncMock(return_value=row)
    provider._pool = pool
    backend = _build_default(adapter, **kwargs)
    backend._rebind_provider(provider)
    return backend, pool


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_POSTGRES))
async def test_postgres_setup_checks_both_names_before_it_creates(
    adapter: type, old: str, new: str
) -> None:
    """Setup reads the catalog in its transaction, before the table exists."""
    # Arrange
    backend, pool = _mocked(adapter, (None, None))

    # Act
    with _grelmicro_warnings() as caught:
        async with backend:
            pass

    # Assert
    query, *args = pool.connection.fetchrow.await_args.args
    assert "to_regclass($1)" in query
    assert "to_regclass($2)" in query
    assert args == [old, new]
    assert caught == []
    statements = executed_statements(pool)
    assert any(new in sql for sql in statements if "CREATE TABLE" in sql)


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_POSTGRES))
async def test_postgres_opening_the_default_over_the_old_table_alone_raises(
    adapter: type, old: str, new: str
) -> None:
    """Only the old table resolves, so setup refuses and creates nothing."""
    # Arrange
    backend, pool = _mocked(adapter, (f"app.{old}", None))

    # Act
    with pytest.raises(SettingsValidationError) as caught:
        async with backend:
            pass

    # Assert
    assert _old_only_message(adapter, f"app.{old}", new) in str(caught.value)
    assert not any("CREATE TABLE" in sql for sql in executed_statements(pool))


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_POSTGRES))
async def test_postgres_opening_the_default_beside_the_old_table_warns(
    adapter: type, old: str, new: str
) -> None:
    """Both tables resolve, so the warning names each with its schema."""
    # Arrange
    backend, _ = _mocked(adapter, (f"app.{old}", f"app.{new}"))

    # Act
    with _grelmicro_warnings() as caught:
        async with backend:
            pass

    # Assert
    assert [str(warning.message) for warning in caught] == [
        _both_message(adapter, f"app.{old}", f"app.{new}")
    ]
    assert caught[0].filename == __file__


async def test_postgres_names_the_new_table_as_passed_when_unresolved() -> None:
    """A new table the catalog cannot resolve yet is named as the adapter calls it."""
    # Arrange
    backend, _ = _mocked(PostgresLockAdapter, ("public.locks", None))

    # Act
    with pytest.raises(SettingsValidationError) as caught:
        async with backend:
            pass

    # Assert
    assert re.search(
        re.escape(
            "defaults to `grelmicro_locks` from 0.46.0, but only "
            "`public.locks` exists"
        ),
        str(caught.value),
    )


def _provider_with(adapter: type, table_names: Any) -> Any:  # noqa: ANN401
    """Return a provider for `adapter` with `table_names`, never connecting."""
    if adapter.__name__.startswith("Postgres"):
        return PostgresProvider(_URL, table_names=table_names)
    return SQLiteProvider(":memory:", table_names=table_names)


@pytest.mark.parametrize(
    ("adapter", "old", "new"), _params(_POSTGRES + _SQLITE)
)
@pytest.mark.parametrize("table_names", ["legacy", "prefixed", "PREFIXED"])
def test_the_provider_table_names_pick_each_default(
    adapter: type, old: str, new: str, table_names: str
) -> None:
    """`legacy` keeps the current name and `prefixed` adopts the new one."""
    # Act
    provider = _provider_with(adapter, table_names=table_names)
    built = adapter(provider=provider)
    made = getattr(provider, _FACTORIES[adapter])()

    # Assert
    expected = old if table_names == "legacy" else new
    assert built._table_name == expected
    assert made._table_name == expected
    assert provider.table_names == table_names.lower()


@pytest.mark.parametrize(("adapter", "old", "new"), _params(_SQLITE))
@pytest.mark.parametrize("table_names", ["legacy", "prefixed"])
async def test_a_provider_with_table_names_opens_quietly_beside_the_other(
    tmp_path: Path, adapter: type, old: str, new: str, table_names: TableNames
) -> None:
    """Either value is a choice, so opening checks nothing and uses it."""
    # Arrange
    picked, other = (old, new) if table_names == "legacy" else (new, old)
    async with SQLiteProvider(
        tmp_path / "app.db", table_names=table_names
    ) as provider:
        await _create_table(provider, other)
        backend = adapter(provider=provider)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

        # Assert
        assert caught == []
        assert backend._table_name == picked
        assert type(backend._table_name) is str


@pytest.mark.parametrize(
    ("adapter", "old", "new"), _params(_POSTGRES + _SQLITE)
)
def test_a_store_table_name_wins_over_the_provider_table_names(
    adapter: type, old: str, new: str
) -> None:
    """A name passed to the store is kept, whatever the provider picks."""
    # Act
    built = adapter(
        provider=_provider_with(adapter, table_names="prefixed"),
        table_name="mine",
    )

    # Assert
    assert built._table_name == "mine"
    assert old != new


_PREFIXED: list[tuple[type, str, str]] = [
    (
        PostgresRateLimiterAdapter,
        "grelmicro_rate_limiter",
        "ratelimiter_backend",
    ),
    (
        PostgresCircuitBreakerAdapter,
        "grelmicro_circuit_breaker",
        "circuitbreaker_backend",
    ),
    (SQLiteRateLimiterAdapter, "grelmicro_rate_limiter", "ratelimiter_backend"),
    (
        SQLiteCircuitBreakerAdapter,
        "grelmicro_circuit_breaker",
        "circuitbreaker_backend",
    ),
]
"""Each adapter whose default table name already has the `grelmicro_` prefix."""


@pytest.mark.parametrize(
    ("adapter", "default", "factory"),
    [pytest.param(*case, id=case[0].__name__) for case in _PREFIXED],
)
@pytest.mark.parametrize("table_names", [None, "legacy", "prefixed"])
def test_a_prefixed_default_ignores_the_provider_table_names(
    adapter: type, default: str, factory: str, table_names: str | None
) -> None:
    """A default that already has the prefix is a plain name that stays."""
    # Act
    provider = _provider_with(adapter, table_names=table_names)
    built = adapter(provider=provider)
    made = getattr(provider, factory)()
    signature = inspect.signature(adapter).parameters["table_name"].default

    # Assert
    assert built._table_name == default
    assert made._table_name == default
    assert type(signature) is str
    assert signature == default


@pytest.mark.parametrize(
    ("adapter", "default", "factory"),
    [
        pytest.param(*case, id=case[0].__name__)
        for case in _PREFIXED
        if case[0].__name__.startswith("SQLite")
    ],
)
async def test_a_prefixed_default_opens_quietly(
    tmp_path: Path, adapter: type, default: str, factory: str
) -> None:
    """Opening a store whose default keeps its name warns nothing."""
    # Arrange
    async with SQLiteProvider(tmp_path / "app.db") as provider:
        backend = getattr(provider, factory)()
        assert isinstance(backend, adapter)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

    # Assert
    assert caught == []
    assert backend._table_name == default


@pytest.mark.parametrize(
    ("provider_type", "prefix"),
    [(PostgresProvider, "POSTGRES_"), (SQLiteProvider, "SQLITE_")],
)
def test_table_names_ignores_the_environment(
    monkeypatch: pytest.MonkeyPatch, provider_type: type, prefix: str
) -> None:
    """`{env_prefix}TABLE_NAMES` is never read, whatever its value."""
    # Arrange
    monkeypatch.setenv(f"{prefix}TABLE_NAMES", "legacy")
    monkeypatch.setenv("SQLITE_PATH", ":memory:")
    target = _URL if provider_type is PostgresProvider else ":memory:"

    # Act
    provider = provider_type(target)
    built = SQLiteLockAdapter()

    # Assert
    assert provider.table_names is None
    assert built._table_name == "grelmicro_locks"
    assert built._provider.table_names is None


@pytest.mark.parametrize("provider_type", [PostgresProvider, SQLiteProvider])
def test_an_unknown_table_names_is_refused_without_echo(
    provider_type: type,
) -> None:
    """A value other than `legacy` or `prefixed` is refused, never echoed."""
    # Arrange
    target = _URL if provider_type is PostgresProvider else ":memory:"

    # Act / Assert
    with pytest.raises(SettingsValidationError) as passed:
        provider_type(target, table_names="secret-kwarg-value")

    assert "secret-kwarg-value" not in str(passed.value)


def test_table_names_carries_through_config_and_client() -> None:
    """`from_config`, `from_client` and `from_engine` keep `table_names`."""
    # Arrange
    pool = mock_pool()
    engine = create_async_engine("postgresql+asyncpg://u@localhost/db")

    # Act
    providers: list[PostgresProvider | SQLiteProvider] = [
        PostgresProvider.from_config(
            PostgresConfig(url=_URL, table_names="legacy")
        ),
        PostgresProvider.from_client(pool, table_names="legacy"),
        PostgresProvider.from_engine(engine, table_names="legacy"),
        SQLiteProvider.from_config(
            SQLiteConfig(path=":memory:", table_names="legacy")
        ),
        SQLiteProvider.from_client(AsyncMock(), table_names="legacy"),
    ]

    # Assert
    assert [provider.table_names for provider in providers] == ["legacy"] * 5
    assert PostgresProvider.from_client(pool).table_names is None


@pytest.fixture(scope="module")
def postgres_url() -> Generator[str]:
    """Start a Postgres container and yield its URL."""
    from testcontainers.community.postgres import (  # noqa: PLC0415
        PostgresContainer,
    )

    with PostgresContainer() as container:
        port = container.get_exposed_port(5432)
        yield f"postgresql://test:test@localhost:{port}/test"


async def _reset(url: str, *tables: str) -> None:
    """Drop `tables`, then create each table in `tables[1:]` empty."""
    conn = await asyncpg.connect(url)
    try:
        for table in tables:
            await conn.execute(f"DROP TABLE IF EXISTS {table} CASCADE;")
        for table in tables[1:]:
            await conn.execute(f"CREATE TABLE {table} (name TEXT);")
    finally:
        await conn.close()


@pytest.mark.integration
@pytest.mark.timeout(60)
@pytest.mark.parametrize(("adapter", "old", "new"), _params(_POSTGRES))
async def test_postgres_opening_the_default_beside_the_old_table_names_both(
    postgres_url: str, adapter: type, old: str, new: str
) -> None:
    """A store left on 0.45 tables beside the new one says so, with schemas."""
    # Arrange
    await _reset(postgres_url, new, old)
    async with PostgresProvider(postgres_url) as provider:
        async with adapter(provider=provider, table_name=new):
            pass
        backend = adapter(provider=provider)

        # Act
        with _grelmicro_warnings() as caught:
            async with backend:
                pass

    # Assert
    assert [str(warning.message) for warning in caught] == [
        _both_message(adapter, f"public.{old}", f"public.{new}")
    ]
    assert {warning.filename for warning in caught} == {__file__}


@pytest.mark.integration
@pytest.mark.timeout(60)
@pytest.mark.parametrize(("adapter", "old", "new"), _params(_POSTGRES))
async def test_postgres_opening_the_default_over_the_old_table_alone_refuses(
    postgres_url: str, adapter: type, old: str, new: str
) -> None:
    """Only the old table exists, so the store refuses and creates nothing."""
    # Arrange
    await _reset(postgres_url, new, old)
    async with PostgresProvider(postgres_url) as provider:
        backend = adapter(provider=provider)

        # Act
        with pytest.raises(SettingsValidationError) as caught:
            async with backend:
                pass

        # Assert
        assert _old_only_message(adapter, f"public.{old}", new) in str(
            caught.value
        )
        assert not await provider.client.fetchval(
            "SELECT to_regclass($1) IS NOT NULL", new
        )
    await _reset(postgres_url, old)


async def test_a_provider_filled_store_over_its_old_table_refuses_to_start(
    tmp_path: Path,
) -> None:
    """A store a bare provider builds refuses the app, with no warning first."""
    # Arrange
    database = tmp_path / "app.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE locks (name TEXT)")
    micro = Grelmicro(uses=[SQLiteProvider(database)])

    # Act
    with (
        _grelmicro_warnings() as caught,
        pytest.raises(SettingsValidationError, match="only `locks`"),
    ):
        async with micro:
            pass

    # Assert
    assert caught == []


async def test_a_provider_filled_store_beside_its_old_table_warns_at_the_listing(
    tmp_path: Path,
) -> None:
    """The both-tables warning reports the line that listed the provider."""
    # Arrange
    database = tmp_path / "app.db"
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("CREATE TABLE locks (name TEXT)")
    async with (
        SQLiteProvider(database, table_names="prefixed") as prefixed,
        SQLiteLockAdapter(provider=prefixed),
    ):
        pass
    provider = SQLiteProvider(database)
    micro = Grelmicro(uses=[provider])
    frame = inspect.currentframe()
    assert frame is not None
    listed = frame.f_lineno - 3

    # Act
    with _grelmicro_warnings() as caught:
        async with micro:
            pass

    # Assert
    assert [str(warning.message) for warning in caught] == [
        _both_message(SQLiteLockAdapter, "locks", "grelmicro_locks")
    ]
    assert {(warning.filename, warning.lineno) for warning in caught} == {
        (__file__, listed)
    }


def test_a_store_keeps_no_reference_to_the_namespace_that_built_it(
    tmp_path: Path,
) -> None:
    """The kept line holds the module's warning registry, not its globals."""
    # Arrange
    namespace: dict[str, Any] = {
        "__name__": "built_in_a_namespace",
        "SQLiteLockAdapter": SQLiteLockAdapter,
        "provider": SQLiteProvider(tmp_path / "app.db"),
    }

    # Act
    exec("store = SQLiteLockAdapter(provider=provider)", namespace)  # noqa: S102
    site = namespace["store"]._default_site

    # Assert
    assert site.module == "built_in_a_namespace"
    assert site.registry is namespace["__warningregistry__"]
    assert all(referent is not namespace for referent in gc.get_referents(site))
