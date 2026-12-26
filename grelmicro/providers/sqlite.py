"""SQLite Provider."""

from __future__ import annotations

import asyncio
import sqlite3
from logging import getLogger
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, Self

import aiosqlite
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing_extensions import Doc

from grelmicro._config import any_case
from grelmicro._unset import CallSite, DefaultTableName
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.providers._base import Provider
from grelmicro.providers._table_names import (
    check_default_table,
    resolve_table_names,
)
from grelmicro.types import TableNames

if TYPE_CHECKING:
    from pathlib import Path
    from types import TracebackType

    from grelmicro.cache.sqlite import SQLiteCacheAdapter
    from grelmicro.coordination.sqlite import (
        SQLiteLeaderElectionAdapter,
        SQLiteLockAdapter,
        SQLiteReadWriteLockAdapter,
        SQLiteScheduleAdapter,
        SQLiteSemaphoreAdapter,
    )
    from grelmicro.outbox.sqlite import SQLiteOutboxAdapter
    from grelmicro.resilience.circuitbreaker.sqlite import (
        SQLiteCircuitBreakerAdapter,
    )
    from grelmicro.resilience.ratelimiter.sqlite import SQLiteRateLimiterAdapter
    from grelmicro.task.sqlite import SQLiteJobAdapter

__all__ = [
    "SQLiteConfig",
    "SQLiteProvider",
]


logger = getLogger("grelmicro.providers")

_BUSY_TIMEOUT_MS = 5000
"""Milliseconds a write waits for another connection holding the file."""

_WAL_SWITCH_TIMEOUT = 5.0
"""Seconds the provider keeps trying to switch the file to WAL."""

_WAL_RETRY_INTERVAL = 0.05
"""Seconds between two attempts at the WAL switch."""

_BUSY_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
"""Primary result codes that mean another connection holds the file."""


async def _enable_wal(connection: aiosqlite.Connection, path: str) -> None:
    """Switch the file to WAL, retrying while another connection holds it.

    The journal mode is read first, and a file already in WAL is left as
    it is, so opening it never takes the exclusive lock the switch needs.
    SQLite refuses the journal mode switch at once when the file is busy,
    whatever the busy timeout says. The switch is retried every
    `_WAL_RETRY_INTERVAL` until `_WAL_SWITCH_TIMEOUT`. Any other error is
    raised at once. Every PRAGMA cursor is read and closed, so no
    unfinished statement keeps a lock on the file.

    SQLite refuses the switch without an error on some files, such as a
    filesystem without shared memory, and keeps the old mode. A warning
    naming `path` and the mode kept is logged then. An in-memory database
    stays in `memory` mode without a warning.

    Raises:
        sqlite3.OperationalError: When the file stays busy past
            `_WAL_SWITCH_TIMEOUT`, or the switch fails for another reason.
    """
    async with connection.execute("PRAGMA journal_mode;") as cursor:
        row = await cursor.fetchone()
    if row is not None and row[0] == "wal":
        return
    deadline = monotonic() + _WAL_SWITCH_TIMEOUT
    while True:
        try:
            async with connection.execute("PRAGMA journal_mode=WAL;") as cursor:
                row = await cursor.fetchone()
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code not in _BUSY_CODES or monotonic() >= deadline:
                raise
            await asyncio.sleep(_WAL_RETRY_INTERVAL)
        else:
            mode = row[0] if row is not None else None
            if mode not in {"wal", "memory"}:
                logger.warning(
                    "SQLite kept journal mode %r on %r instead of WAL. Locks "
                    "and other state shared through this file need WAL, and "
                    "work only on one host with a local filesystem.",
                    mode,
                    path,
                )
            return


type SQLiteSynchronous = Literal["full", "normal"]
"""SQLite `synchronous` mode, matched in any case."""


class SQLiteConfig(BaseModel):
    """SQLite connection settings.

    Plain `BaseModel` (env-free). Pass to `SQLiteProvider.from_config(cfg)`
    or build a `SQLiteProvider` directly from kwargs. The env path lives
    on the provider, not the config.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    path: str | None = None
    synchronous: Annotated[
        SQLiteSynchronous | None,
        any_case(SQLiteSynchronous),
        Doc(
            "SQLite `synchronous` mode set on each opened connection. None "
            "keeps SQLite's default, `full`."
        ),
    ] = None
    table_names: Annotated[
        TableNames | None,
        any_case(TableNames),
        Doc(
            "The default table names of the stores the provider builds, "
            "`legacy` or `prefixed`. None takes the `prefixed` names."
        ),
    ] = None


class _SQLiteEnvSettings(BaseSettings):
    """Read the SQLite path from the environment (env_prefix-driven)."""

    model_config = SettingsConfigDict(extra="ignore")

    path: str | None = None


class _SQLiteSynchronousEnvSettings(BaseSettings):
    """Read only the synchronous mode from the environment.

    Kept separate from `_SQLiteEnvSettings` so an explicit path still reads
    `{env_prefix}SYNCHRONOUS`.
    """

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    synchronous: Annotated[
        SQLiteSynchronous | None, any_case(SQLiteSynchronous)
    ] = None


def _resolve_path(
    path: str | Path | None,
    env_prefix: str,
    *,
    env_load: bool,
) -> str:
    """Resolve the database path from a kwarg or `{env_prefix}PATH`."""
    if path is not None:
        return str(path)
    if env_load:
        # `_env_prefix` is a pydantic-settings runtime kwarg that overrides
        # `model_config["env_prefix"]` per call. The stubs do not expose it,
        # so static checkers reject it even though the runtime accepts it.
        settings = _SQLiteEnvSettings(_env_prefix=env_prefix)
        if settings.path:
            return settings.path
    msg = f"SQLite path is not set. Pass path=... or set {env_prefix}PATH."
    raise SettingsValidationError(msg)


def _resolve_synchronous(
    synchronous: SQLiteSynchronous | None,
    env_prefix: str,
    *,
    env_load: bool,
) -> SQLiteSynchronous | None:
    """Resolve the synchronous mode from a kwarg or `{env_prefix}SYNCHRONOUS`.

    The kwarg wins. When it is None and `env_load` is True, the environment
    is read. Returns None when neither is set.

    Raises:
        SettingsValidationError: When the mode is not `full` or `normal`.
            The rejected value is not echoed.
    """
    try:
        if synchronous is not None:
            return SQLiteConfig(synchronous=synchronous).synchronous
        if not env_load:
            return None
        return _SQLiteSynchronousEnvSettings(_env_prefix=env_prefix).synchronous
    except ValidationError as error:
        raise SettingsValidationError(error) from None


class SQLiteProvider(Provider):
    """SQLite connection provider.

    Holds the database path and an `aiosqlite` connection opened in
    autocommit mode with WAL journaling. Adapters
    (`SQLiteRateLimiterAdapter`, ...) borrow the connection and a shared
    lock from the provider instead of opening their own, so multiple
    components against the same file share one connection.

    This is the front door for SQLite. Pass it to a Component:

    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.sqlite import SQLiteProvider
    from grelmicro.resilience import RateLimiterComponent

    sqlite = SQLiteProvider("app.db")
    micro = Grelmicro(uses=[sqlite, RateLimiterComponent(sqlite)])
    ```

    The path can also come from the `SQLITE_PATH` environment variable,
    and the synchronous mode from `SQLITE_SYNCHRONOUS`.
    """

    _from_client = False
    """Whether the connection came from `from_client`."""

    short_name: ClassVar[str] = "sqlite"

    def __init__(
        self,
        path: Annotated[
            str | Path | None,
            Doc(
                """
                The SQLite database path. When omitted, the path is read
                from `{env_prefix}PATH` (`SQLITE_PATH` by default).
                """
            ),
        ] = None,
        *,
        synchronous: Annotated[
            SQLiteSynchronous | None,
            Doc(
                """
                SQLite `synchronous` mode, `full` or `normal`, matched in any
                case. It is set with `PRAGMA synchronous` each time the
                provider opens its connection. When omitted, the mode is
                read from `{env_prefix}SYNCHRONOUS`, and if that is unset
                no PRAGMA runs and SQLite keeps its default, `full`, which
                keeps every commit through a power cut. `normal` commits
                faster and keeps commits through an app crash, but a power
                cut or OS crash can roll back the last commits.
                """
            ),
        ] = None,
        table_names: Annotated[
            TableNames | None,
            Doc(
                """
                The default table names of the stores this provider builds.
                `legacy` keeps the names from before 0.46.0, such as
                `locks`. `prefixed` gives each the `grelmicro_` prefix, such
                as `grelmicro_locks`. When omitted, stores take the
                `prefixed` names, and a store whose database holds only its
                `legacy` table refuses to open. A `table_name=` passed to a
                store wins. It is never read from the environment.
                """
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used to resolve the path and
                the synchronous mode.
                `SQLITE_PATH` is read out of the box. Override to split
                databases: `CACHE_SQLITE_`, `LOCK_SQLITE_`.
                """
            ),
        ] = "SQLITE_",
        env_load: Annotated[
            bool,
            Doc(
                """
                When True (default), a missing `path` falls back to the
                environment. Set to False to use kwargs only.
                """
            ),
        ] = True,
    ) -> None:
        """Initialize the provider and resolve the database path."""
        self._env_prefix = env_prefix
        self._path = _resolve_path(path, env_prefix, env_load=env_load)
        self._synchronous = _resolve_synchronous(
            synchronous, env_prefix, env_load=env_load
        )
        self._table_names = resolve_table_names(table_names)
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._own = True

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            SQLiteConfig,
            Doc("Pre-built `SQLiteConfig` carrying the database path."),
        ],
        *,
        env_prefix: str = "SQLITE_",
    ) -> Self:
        """Build a provider from a `SQLiteConfig` instance (no env reads)."""
        return cls(
            path=config.path,
            synchronous=config.synchronous,
            table_names=config.table_names,
            env_prefix=env_prefix,
            env_load=False,
        )

    @classmethod
    def from_client(
        cls,
        client: Annotated[
            aiosqlite.Connection,
            Doc("A pre-built `aiosqlite.Connection` in autocommit mode."),
        ],
        *,
        own: Annotated[
            bool,
            Doc(
                """
                When True, the provider closes the connection on
                `__aexit__`. When False (default), the caller keeps
                ownership.
                """
            ),
        ] = False,
        table_names: Annotated[
            TableNames | None,
            Doc(
                """
                The default table names of the stores this provider builds,
                `legacy` or `prefixed`. None keeps the current names and
                warns. Never read from the environment.
                """
            ),
        ] = None,
    ) -> Self:
        """Build a provider that wraps an existing `aiosqlite` connection.

        The connection is used as it is: no PRAGMA runs on it, so it keeps
        the busy timeout, journal mode and synchronous mode its owner set.
        """
        self = cls.__new__(cls)
        self._env_prefix = "SQLITE_"
        self._path = ""
        self._synchronous = None
        self._table_names = resolve_table_names(table_names)
        self._conn = client
        self._lock = asyncio.Lock()
        self._own = own
        self._from_client = True
        return self

    @property
    def path(self) -> str:
        """Resolved database path (empty for `from_client` providers)."""
        return self._path

    @property
    def table_names(self) -> TableNames | None:
        """The default table names of the stores this provider builds.

        None while it is left unset, so each store takes its `prefixed`
        default table name and checks for its `legacy` table when it opens.
        """
        return self._table_names

    @property
    def synchronous(self) -> SQLiteSynchronous | None:
        """SQLite `synchronous` mode set on open, or None for SQLite's default.

        Always None for `from_client` providers.
        """
        return self._synchronous

    @property
    def env_prefix(self) -> str:
        """Environment variable prefix used to resolve the path."""
        return self._env_prefix

    def __repr__(self) -> str:
        """Return a representation carrying the path."""
        return f"{type(self).__name__}(path={self._path!r})"

    @property
    def client(self) -> aiosqlite.Connection:
        """The underlying `aiosqlite.Connection`.

        Raises:
            OutOfContextError: When accessed before `__aenter__`, or while
                `micro.fake()` leaves this Provider closed.
        """
        if self._conn is None:
            self._refuse_if_left_closed()
            raise OutOfContextError(self, "client")
        return self._conn

    @property
    def connection_lock(self) -> asyncio.Lock:
        """Shared lock serializing access to the single connection."""
        return self._lock

    def ratelimiter_backend(self, **kwargs: Any) -> SQLiteRateLimiterAdapter:  # noqa: ANN401
        """Build a `SQLiteRateLimiterAdapter` bound to this provider."""
        from grelmicro.resilience.ratelimiter.sqlite import (  # noqa: PLC0415
            SQLiteRateLimiterAdapter,
        )

        return SQLiteRateLimiterAdapter(provider=self, **kwargs)

    def lock_backend(self, **kwargs: Any) -> SQLiteLockAdapter:  # noqa: ANN401
        """Build a `SQLiteLockAdapter` bound to this provider."""
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteLockAdapter,
        )

        return SQLiteLockAdapter(provider=self, **kwargs)

    def readwritelock_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> SQLiteReadWriteLockAdapter:
        """Build a `SQLiteReadWriteLockAdapter` bound to this provider."""
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteReadWriteLockAdapter,
        )

        return SQLiteReadWriteLockAdapter(provider=self, **kwargs)

    def leaderelection_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> SQLiteLeaderElectionAdapter:
        """Build a `SQLiteLeaderElectionAdapter` bound to this provider."""
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteLeaderElectionAdapter,
        )

        return SQLiteLeaderElectionAdapter(provider=self, **kwargs)

    def schedule_backend(self, **kwargs: Any) -> SQLiteScheduleAdapter:  # noqa: ANN401
        """Build a `SQLiteScheduleAdapter` bound to this provider."""
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteScheduleAdapter,
        )

        return SQLiteScheduleAdapter(provider=self, **kwargs)

    def job_backend(self, **kwargs: Any) -> SQLiteJobAdapter:  # noqa: ANN401
        """Build a `SQLiteJobAdapter` bound to this provider."""
        from grelmicro.task.sqlite import SQLiteJobAdapter  # noqa: PLC0415

        return SQLiteJobAdapter(provider=self, **kwargs)

    def semaphore_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> SQLiteSemaphoreAdapter:
        """Build a `SQLiteSemaphoreAdapter` bound to this provider."""
        from grelmicro.coordination.sqlite import (  # noqa: PLC0415
            SQLiteSemaphoreAdapter,
        )

        return SQLiteSemaphoreAdapter(provider=self, **kwargs)

    def cache_backend(self, **kwargs: Any) -> SQLiteCacheAdapter:  # noqa: ANN401
        """Build a `SQLiteCacheAdapter` bound to this provider."""
        from grelmicro.cache.sqlite import (  # noqa: PLC0415
            SQLiteCacheAdapter,
        )

        return SQLiteCacheAdapter(provider=self, **kwargs)

    def circuitbreaker_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> SQLiteCircuitBreakerAdapter:
        """Build a `SQLiteCircuitBreakerAdapter` bound to this provider."""
        from grelmicro.resilience.circuitbreaker.sqlite import (  # noqa: PLC0415
            SQLiteCircuitBreakerAdapter,
        )

        return SQLiteCircuitBreakerAdapter(provider=self, **kwargs)

    def outbox_backend(self, **kwargs: Any) -> SQLiteOutboxAdapter:  # noqa: ANN401
        """Build a `SQLiteOutboxAdapter` bound to this provider.

        `notify` is accepted and ignored: SQLite cannot signal a commit to
        another connection, so the relay wakes on its poll interval only.
        """
        from grelmicro.outbox.sqlite import (  # noqa: PLC0415
            SQLiteOutboxAdapter,
        )

        kwargs.pop("notify", None)
        return SQLiteOutboxAdapter(provider=self, **kwargs)

    def _is_open(self) -> bool:
        """Return whether the provider holds an open connection."""
        return self._conn is not None

    async def check(self) -> None:
        """Run `SELECT 1` to prove the connection is open."""
        async with self._lock, self.client.execute("SELECT 1"):
            pass

    async def __aenter__(self) -> Self:
        """Open the connection when the provider owns it."""
        if self._conn is None:
            if self._from_client:
                msg = (
                    "SQLiteProvider: the client given to from_client() was closed when "
                    "the provider exited, so it cannot be opened again. Build a "
                    "new provider from a new client."
                )
                raise OutOfContextError(msg)
            conn = await aiosqlite.connect(self._path, isolation_level=None)
            try:
                # The busy timeout comes first, so every later write waits for
                # another process instead of failing at once.
                async with conn.execute(
                    f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS};"
                ) as cursor:
                    await cursor.fetchall()
                await _enable_wal(conn, self._path)
                if self._synchronous is not None:
                    async with conn.execute(
                        f"PRAGMA synchronous={self._synchronous.upper()};"
                    ) as cursor:
                        await cursor.fetchall()
            except BaseException:
                await conn.close()
                raise
            self._conn = conn
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the connection when the provider owns it."""
        if self._own and self._conn is not None:
            await self._conn.close()
            self._conn = None


_SQL_TABLE_EXISTS = (
    "SELECT 1 FROM main.sqlite_master WHERE type = 'table' AND name = ?;"
)
"""One row when the main database holds a table of that name."""


async def _table_exists(conn: aiosqlite.Connection, name: str) -> bool:
    """Return whether the main database holds a table `name`."""
    async with conn.execute(_SQL_TABLE_EXISTS, (name,)) as cursor:
        return await cursor.fetchone() is not None


async def _check_default_table(
    conn: aiosqlite.Connection,
    table_name: str,
    *,
    adapter: str,
    at: CallSite | None,
) -> None:
    """Refuse or warn when `table_name` is a default and its old table exists.

    Run it while holding the provider's connection lock, before the table is
    created. `adapter` is the class that took `table_name`. A warning
    reports the line `at`, kept when the adapter was built. A name passed in
    checks nothing.

    Raises:
        SettingsValidationError: When only the old table exists.
    """
    if not isinstance(table_name, DefaultTableName) or at is None:
        return
    if not await _table_exists(conn, table_name.was):
        return
    new = str(table_name) if await _table_exists(conn, table_name) else None
    check_default_table(
        table_name, adapter=adapter, old=table_name.was, new=new, at=at
    )
