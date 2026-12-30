"""Postgres Provider."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self, cast

from asyncpg import InterfaceError, Pool, create_pool
from asyncpg.exceptions import UndefinedFunctionError
from pydantic import (
    BeforeValidator,
    ConfigDict,
    PostgresDsn,
    SecretStr,
    ValidationError,
)
from pydantic_core import MultiHostUrl
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)
from typing_extensions import Doc

from grelmicro._config import (
    any_case,
    refuse_link_shaped_port,
    settings_sources,
)
from grelmicro._redact import redact_url
from grelmicro._unset import UNSET, CallSite, DefaultTableName, Unset
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.providers._base import Provider
from grelmicro.providers._sqlalchemy import EnginePool, validate_engine
from grelmicro.providers._table_names import (
    check_default_table,
    resolve_table_names,
)
from grelmicro.providers._url import (
    ResolvedUrl,
    composed,
    escape_postgres_commas,
    quote_credential,
    resolve_url,
    resolved,
)
from grelmicro.types import SecretUrl, TableNames, _InputHidingModel

if TYPE_CHECKING:
    from types import TracebackType

    from asyncpg import Connection
    from sqlalchemy.ext.asyncio import AsyncEngine

    from grelmicro.cache.postgres import PostgresCacheAdapter
    from grelmicro.coordination.postgres import (
        PostgresLeaderElectionAdapter,
        PostgresLockAdapter,
        PostgresReadWriteLockAdapter,
        PostgresScheduleAdapter,
        PostgresSemaphoreAdapter,
    )
    from grelmicro.idempotency.postgres import PostgresIdempotencyAdapter
    from grelmicro.outbox.postgres import PostgresOutboxAdapter
    from grelmicro.resilience.circuitbreaker.postgres import (
        PostgresCircuitBreakerAdapter,
    )
    from grelmicro.resilience.ratelimiter.postgres import (
        PostgresRateLimiterAdapter,
    )
    from grelmicro.task.postgres import PostgresJobAdapter


__all__ = [
    "PostgresConfig",
    "PostgresProvider",
]


_PostgresAnyDsn = Annotated[
    PostgresDsn, BeforeValidator(escape_postgres_commas)
]
"""Every Postgres URL the provider understands, a comma in the password kept."""


class PostgresConfig(_InputHidingModel):
    """Postgres connection settings.

    Plain `BaseModel` (env-free). Pass to `PostgresProvider.from_config(cfg)`
    or build a `PostgresProvider` directly from kwargs. The env path lives
    on the provider, not the config.

    A rejected value is never echoed back: a mistyped URL would carry the
    password into the `ValidationError` text.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    url: SecretUrl[_PostgresAnyDsn] | None = None
    host: str | None = None
    port: int = 5432
    database: str | None = None
    user: str | None = None
    password: SecretStr | None = None
    command_timeout: float | None = None
    table_names: Annotated[
        TableNames | None,
        any_case(TableNames),
        Doc(
            "The default table names of the stores the provider builds, "
            "`legacy` or `prefixed`. None takes the `prefixed` names."
        ),
    ] = None


class _PostgresEnvSettings(BaseSettings):
    """Read Postgres settings from the environment (env_prefix-driven).

    The database name reads from `{env_prefix}DB` (the `postgres` Docker
    image and libpq convention) or `{env_prefix}DATABASE` (the field name
    used elsewhere in the public API). `DB` wins when both are set.
    """

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    url: SecretUrl[_PostgresAnyDsn] | None = None
    host: str | None = None
    port: int = 5432
    db: str | None = None
    database: str | None = None
    user: str | None = None
    password: SecretStr | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Read a Kubernetes service link in `{env_prefix}PORT` as unset."""
        return settings_sources(
            cls,
            settings_cls,
            init_settings,
            env_settings,
            dotenv_settings,
            file_secret_settings,
        )


class _PostgresTimeoutEnvSettings(BaseSettings):
    """Read only the command timeout from the environment.

    Kept separate from `_PostgresEnvSettings` so resolving the timeout never
    validates the connection fields. An explicit-URL provider must not fail
    because an unrelated `{env_prefix}URL` is set in the environment.
    """

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    command_timeout: float | None = None


class PostgresProvider(Provider):
    """Postgres connection provider.

    Holds the resolved URL and an asyncpg connection pool. Adapters
    (`PostgresLockAdapter`, ...) borrow the pool from a provider
    instead of opening their own, so multiple components against the
    same Postgres share one pool.

    Construction forms (FastStream-style):

    ```python
    PostgresProvider("postgresql://localhost:5432/app")  # positional URL
    PostgresProvider(url="postgresql://...")             # keyword URL
    PostgresProvider(                                    # decomposed kwargs
        host="db", port=5432, database="app",
        user="u", password="pw",
    )
    PostgresProvider()                                   # env-driven (POSTGRES_*)
    PostgresProvider(env_prefix="WRITE_POSTGRES_")       # custom env prefix
    PostgresProvider.from_config(PostgresConfig(...))    # from a config object
    PostgresProvider.from_client(pool)                   # bring-your-own pool
    PostgresProvider.from_engine(engine)                 # share a SQLAlchemy engine
    ```

    The provider is an async context manager: enter it to open the
    asyncpg pool, exit to close it. Adapters delegate their lifecycle
    to the provider when one is supplied.

    Read more in the [Providers](../providers/index.md) docs.
    """

    _from_client = False
    """Whether the pool came from `from_client`."""

    short_name: ClassVar[str] = "postgres"
    _asyncpg_instrumented: ClassVar[bool] = False

    def __init__(
        self,
        url: Annotated[
            PostgresDsn | str | None,
            Doc(
                """
                The Postgres URL. Mutually exclusive with `host`.
                """,
            ),
        ] = None,
        *,
        host: Annotated[
            str | None,
            Doc("Postgres host. Mutually exclusive with `url`."),
        ] = None,
        port: Annotated[int | None, Doc("Postgres port.")] = None,
        database: Annotated[str | None, Doc("Postgres database name.")] = None,
        user: Annotated[str | None, Doc("Postgres user.")] = None,
        password: Annotated[str | None, Doc("Postgres password.")] = None,
        command_timeout: Annotated[
            float | Unset | None,
            Doc(
                """
                Per-operation timeout in seconds for pooled connections. A
                query that runs longer, or that hangs on an unresponsive
                server, raises `TimeoutError` instead of blocking until the
                OS TCP timeout. Reads `{env_prefix}COMMAND_TIMEOUT` when
                left out and `env_load` is True. Left out everywhere, there
                is no timeout and the provider warns that 0.47 sets one.
                `None` keeps no timeout without the warning.
                """,
            ),
        ] = UNSET,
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
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix. Defaults to `POSTGRES_` so
                `POSTGRES_URL`, `POSTGRES_HOST`, ... are read out of the box.
                Override to split pools: `WRITE_POSTGRES_`, `READ_POSTGRES_`.
                """,
            ),
        ] = "POSTGRES_",
        env_load: Annotated[
            bool,
            Doc(
                """
                When True (default), missing kwargs fall back to
                environment variables under `env_prefix`. Set to False
                to use kwargs only and never touch the environment.
                """,
            ),
        ] = True,
    ) -> None:
        """Initialize the provider and resolve the connection URL."""
        self._env_prefix = env_prefix
        self._url, self._safe_url = _resolve_url(
            url=url,
            host=host,
            port=port,
            database=database,
            user=user,
            password=password,
            env_prefix=env_prefix,
            env_load=env_load,
        )
        self._command_timeout = _resolve_command_timeout(
            command_timeout, env_prefix=env_prefix, env_load=env_load
        )
        self._table_names = resolve_table_names(table_names)
        self._pool: Pool | None = None
        self._engine: AsyncEngine | None = None
        self._own = True

    @classmethod
    def from_config(
        cls,
        config: Annotated[
            PostgresConfig,
            Doc("Pre-built `PostgresConfig` carrying the connection settings."),
        ],
        *,
        env_prefix: str = "POSTGRES_",
    ) -> Self:
        """Build a provider from a `PostgresConfig` instance.

        The config is treated as authoritative: no environment reads.
        """
        return cls(
            # Passed whole, so the provider shows the URL as it was written.
            url=cast("str | None", config.url),
            host=config.host,
            port=config.port,
            database=config.database,
            user=config.user,
            password=(
                config.password.get_secret_value() if config.password else None
            ),
            command_timeout=(
                config.command_timeout
                if "command_timeout" in config.model_fields_set
                else UNSET
            ),
            table_names=config.table_names,
            env_prefix=env_prefix,
            env_load=False,
        )

    @classmethod
    def from_client(
        cls,
        client: Annotated[
            Pool,
            Doc("A pre-built `asyncpg.Pool`."),
        ],
        *,
        own: Annotated[
            bool,
            Doc(
                """
                When True, the provider closes the pool on `__aexit__`.
                When False (default), the caller keeps ownership and
                must close the pool themselves.
                """,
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
        """Build a provider that wraps an existing asyncpg pool.

        Use this when you already own a Postgres pool (custom retry,
        ssl context, testcontainers fixture, ...) and want grelmicro
        components to use it.
        """
        self = cls.__new__(cls)
        self._env_prefix = "POSTGRES_"
        self._url = self._safe_url = ""
        self._command_timeout = None
        self._table_names = resolve_table_names(table_names)
        self._pool = client
        self._engine = None
        self._own = own
        self._from_client = True
        return self

    @classmethod
    def from_engine(
        cls,
        engine: Annotated[
            AsyncEngine,
            Doc(
                "A SQLAlchemy `AsyncEngine` on the `postgresql+asyncpg` dialect."
            ),
        ],
        *,
        own: Annotated[
            bool,
            Doc(
                """
                When True, the provider disposes the engine on `__aexit__`.
                When False (default), the caller keeps ownership and
                must dispose the engine themselves.
                """,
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
        """Build a provider that borrows a SQLAlchemy engine's pool.

        Every operation takes a connection from the engine, unwraps it to
        the asyncpg connection underneath, and gives it back, so the
        database sees one pool instead of two.

        The engine must use the `postgresql+asyncpg` dialect. Pass an
        `AsyncEngine`, never an `AsyncSession` or an `AsyncConnection`:
        those carry a transaction the caller has open, and a statement
        grelmicro runs inside it disappears when that transaction rolls
        back.

        `client` then serves the part of the `asyncpg.Pool` surface the
        adapters use: `acquire`, `release`, `execute`, `executemany`,
        `fetch`, `fetchrow`, `fetchval`, and `close`. The pool-management
        calls (`terminate`, `get_size`, `expire_connections`,
        `copy_records_to_table`, and `acquire(timeout=...)`) belong to a
        pool grelmicro opened, so they are absent here. Reach for the
        engine for anything beyond running a statement.

        Raises:
            SettingsValidationError: When the argument is not an
                `AsyncEngine`, or its dialect is not `postgresql+asyncpg`.
        """
        validated = validate_engine(engine)
        self = cls.__new__(cls)
        self._env_prefix = "POSTGRES_"
        # The password stays with the engine. This provider never opens a
        # connection of its own here, so holding the application's
        # credential would add a place for it to leak from and nothing else.
        self._url = _normalize_scheme(validated.url.render_as_string())
        self._safe_url = redact_url(self._url)
        self._command_timeout = None
        self._table_names = resolve_table_names(table_names)
        self._pool = cast("Pool", EnginePool(validated))
        self._engine = validated
        self._own = own
        return self

    @property
    def url(self) -> str:
        """Resolved Postgres URL (empty for `from_client` providers).

        A `from_engine` provider reports the engine's URL with the
        userinfo password masked, so it reads as an address and does not
        connect. A credential the engine carries as a query parameter is
        rendered as it is, so treat this as a credential and use
        `safe_url`, which redacts both.

        !!! warning
            The string may contain the password in the userinfo section
            (`postgresql://user:secret@host`). Treat the result as a
            credential. Do not log it. Use `safe_url` for any
            operator-facing output.
        """
        return self._url

    @property
    def safe_url(self) -> str:
        """Resolved Postgres URL with the password redacted.

        Safe to log or include in operator-facing diagnostics. The
        password is replaced with `***` whenever present.
        """
        return self._safe_url

    def __repr__(self) -> str:
        """Return a safe representation that never exposes the password."""
        cls = type(self).__name__
        return f"{cls}(url={self.safe_url!r})"

    @property
    def env_prefix(self) -> str:
        """Environment variable prefix used to resolve missing kwargs."""
        return self._env_prefix

    @property
    def command_timeout(self) -> float | None:
        """Per-operation timeout in seconds for pooled connections.

        Always None for a `from_client` or `from_engine` provider: the
        caller's pool carries its own timeout, which this provider does
        not read.
        """
        return self._command_timeout

    @property
    def table_names(self) -> TableNames | None:
        """The default table names of the stores this provider builds.

        None while it is left unset, so each store takes its `prefixed`
        default table name and checks for its `legacy` table when it opens.
        """
        return self._table_names

    @property
    def client(self) -> Pool:
        """The underlying `asyncpg.Pool`.

        Raises:
            OutOfContextError: When accessed before `__aenter__`, or while
                `micro.fake()` leaves this Provider closed.
        """
        if self._pool is None:
            self._refuse_if_left_closed()
            raise OutOfContextError(self, "client")
        return self._pool

    def lock_backend(self, **kwargs: Any) -> PostgresLockAdapter:  # noqa: ANN401
        """Build a `PostgresLockAdapter` bound to this provider."""
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresLockAdapter,
        )

        return PostgresLockAdapter(provider=self, **kwargs)

    def readwritelock_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> PostgresReadWriteLockAdapter:
        """Build a `PostgresReadWriteLockAdapter` bound to this provider."""
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresReadWriteLockAdapter,
        )

        return PostgresReadWriteLockAdapter(provider=self, **kwargs)

    def leaderelection_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> PostgresLeaderElectionAdapter:
        """Build a `PostgresLeaderElectionAdapter` bound to this provider."""
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresLeaderElectionAdapter,
        )

        return PostgresLeaderElectionAdapter(provider=self, **kwargs)

    def schedule_backend(self, **kwargs: Any) -> PostgresScheduleAdapter:  # noqa: ANN401
        """Build a `PostgresScheduleAdapter` bound to this provider."""
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresScheduleAdapter,
        )

        return PostgresScheduleAdapter(provider=self, **kwargs)

    def job_backend(self, **kwargs: Any) -> PostgresJobAdapter:  # noqa: ANN401
        """Build a `PostgresJobAdapter` bound to this provider."""
        from grelmicro.task.postgres import PostgresJobAdapter  # noqa: PLC0415

        return PostgresJobAdapter(provider=self, **kwargs)

    def semaphore_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> PostgresSemaphoreAdapter:
        """Build a `PostgresSemaphoreAdapter` bound to this provider."""
        from grelmicro.coordination.postgres import (  # noqa: PLC0415
            PostgresSemaphoreAdapter,
        )

        return PostgresSemaphoreAdapter(provider=self, **kwargs)

    def cache_backend(self, **kwargs: Any) -> PostgresCacheAdapter:  # noqa: ANN401
        """Build a `PostgresCacheAdapter` bound to this provider."""
        from grelmicro.cache.postgres import (  # noqa: PLC0415
            PostgresCacheAdapter,
        )

        return PostgresCacheAdapter(provider=self, **kwargs)

    def outbox_backend(self, **kwargs: Any) -> PostgresOutboxAdapter:  # noqa: ANN401
        """Build a `PostgresOutboxAdapter` bound to this provider."""
        from grelmicro.outbox.postgres import (  # noqa: PLC0415
            PostgresOutboxAdapter,
        )

        return PostgresOutboxAdapter(provider=self, **kwargs)

    def idempotency_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> PostgresIdempotencyAdapter:
        """Build a `PostgresIdempotencyAdapter` bound to this provider."""
        from grelmicro.idempotency.postgres import (  # noqa: PLC0415
            PostgresIdempotencyAdapter,
        )

        return PostgresIdempotencyAdapter(provider=self, **kwargs)

    def ratelimiter_backend(self, **kwargs: Any) -> PostgresRateLimiterAdapter:  # noqa: ANN401
        """Build a `PostgresRateLimiterAdapter` bound to this provider."""
        from grelmicro.resilience.ratelimiter.postgres import (  # noqa: PLC0415
            PostgresRateLimiterAdapter,
        )

        return PostgresRateLimiterAdapter(provider=self, **kwargs)

    def circuitbreaker_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> PostgresCircuitBreakerAdapter:
        """Build a `PostgresCircuitBreakerAdapter` bound to this provider."""
        from grelmicro.resilience.circuitbreaker.postgres import (  # noqa: PLC0415
            PostgresCircuitBreakerAdapter,
        )

        return PostgresCircuitBreakerAdapter(provider=self, **kwargs)

    def _is_open(self) -> bool:
        """Return whether the provider holds an open connection."""
        return self._pool is not None

    async def check(self) -> None:
        """Run `SELECT 1` to prove the pool can serve a connection."""
        await self.client.fetchval("SELECT 1")

    def instrument(self, tracer_provider: Any) -> bool:  # noqa: ANN401
        """Attach the asyncpg OpenTelemetry instrumentor.

        asyncpg has no per-pool API, so this patches `asyncpg.Connection` once
        per process. The class-level guard keeps a second Postgres provider
        from double-instrumenting. Returns `False` when
        `opentelemetry-instrumentation-asyncpg` is not installed.
        """
        if PostgresProvider._asyncpg_instrumented:
            return True
        try:
            from opentelemetry.instrumentation.asyncpg import (  # noqa: PLC0415
                AsyncPGInstrumentor,
            )
        except ImportError:  # pragma: no cover
            return False
        AsyncPGInstrumentor().instrument(tracer_provider=tracer_provider)
        PostgresProvider._asyncpg_instrumented = True
        return True

    def uninstrument(self) -> None:
        """Reverse the process-wide asyncpg patch."""
        if not PostgresProvider._asyncpg_instrumented:
            return
        from opentelemetry.instrumentation.asyncpg import (  # noqa: PLC0415
            AsyncPGInstrumentor,
        )

        AsyncPGInstrumentor().uninstrument()
        PostgresProvider._asyncpg_instrumented = False

    async def __aenter__(self) -> Self:
        """Open the asyncpg pool when the provider owns it.

        A provider built from an engine rebuilds its facade over that
        same engine, so re-entering it never opens the private pool
        `from_engine` exists to avoid.
        """
        if self._pool is not None:
            return self
        if self._engine is not None:
            self._pool = cast("Pool", EnginePool(self._engine))
            return self
        if self._from_client:
            msg = (
                "PostgresProvider: the client given to from_client() was closed when "
                "the provider exited, so it cannot be opened again. Build a "
                "new provider from a new client."
            )
            raise OutOfContextError(msg)
        try:
            self._pool = await create_pool(
                self._url, command_timeout=self._command_timeout
            )
        except ValueError as error:
            # An `@` in the query can be the end of an unescaped password.
            hidden = "@" in self._url.partition("?")[2]
            if isinstance(error, InterfaceError) and not hidden:
                raise
            # Its message quotes the part of the URL it could not read.
            refused = (
                "asyncpg cannot read the query or the hosts of the URL. Check "
                "both, and percent-encode the password."
            )
        else:
            return self
        raise SettingsValidationError(refused)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the pool when the provider owns it.

        A borrowed engine is left open, and anything still checked out of
        it is handed back so the application can dispose it cleanly.
        """
        if self._own and self._pool is not None:
            try:
                await self._pool.close()
            finally:
                self._pool = None
        elif isinstance(self._pool, EnginePool):
            try:
                await self._pool.shutdown(dispose=False)
            finally:
                # A closed facade never serves again, so the next
                # `__aenter__` has to build a fresh one over the same engine
                # rather than find this one and hand back a pool that
                # refuses everything.
                if self._engine is not None:
                    self._pool = None


def _resolve_command_timeout(
    command_timeout: float | Unset | None,
    *,
    env_prefix: str,
    env_load: bool,
) -> float | None:
    """Resolve the command timeout from the kwarg or the environment.

    The kwarg wins, `None` included. When it is left out and `env_load` is
    True, read `{env_prefix}COMMAND_TIMEOUT`. Returns None, and warns that
    0.47 sets a default, when neither is set.
    """
    if not isinstance(command_timeout, Unset):
        return command_timeout
    if env_load:
        try:
            settings = _PostgresTimeoutEnvSettings(_env_prefix=env_prefix)
        except ValidationError as error:
            raise SettingsValidationError(error) from None
        if "command_timeout" in settings.model_fields_set:
            return settings.command_timeout
    # Imported here: a provider that sets its timeouts never loads it.
    from grelmicro._deprecation import no_command_timeout  # noqa: PLC0415

    no_command_timeout("PostgresProvider").warn(outside=True)
    return None


def _resolve_url(
    *,
    url: PostgresDsn | str | None,
    host: str | None,
    port: int | None,
    database: str | None,
    user: str | None,
    password: str | None,
    env_prefix: str,
    env_load: bool,
) -> ResolvedUrl:
    """Resolve the connection URL from kwargs and (optionally) the environment.

    A URL passed here is validated against `_PostgresEnvSettings.url`, the same
    type the environment path uses, so both accept the same URLs and fail the
    same way.
    """
    if url is not None and host is not None:
        msg = "pass either `url` or `host`, not both"
        raise SettingsValidationError(msg)

    if url is not None:
        try:
            given = resolve_url(url, settings_cls=_PostgresEnvSettings)
        except ValidationError as error:
            raise SettingsValidationError(error) from None
        return _normalize(given)

    if host is not None:
        return _compose_url(
            host=host,
            port=port or 5432,
            database=database,
            user=user,
            password=password,
        )

    if not env_load:
        msg = "no `url` or `host` provided and env_load is False"
        raise SettingsValidationError(msg)

    try:
        # `_env_prefix` is a pydantic-settings runtime kwarg that overrides
        # `model_config["env_prefix"]` per call. The stubs do not expose it,
        # so static checkers reject it even though the runtime accepts it.
        settings = _PostgresEnvSettings(_env_prefix=env_prefix)
    except ValidationError as error:
        refuse_link_shaped_port(error, {"port": (f"{env_prefix}PORT",)})
        raise SettingsValidationError(error) from None

    if settings.url is not None and settings.host is not None:
        msg = f"set either {env_prefix}URL or {env_prefix}HOST, not both"
        raise SettingsValidationError(msg)
    if settings.url is not None:
        return _normalize(resolved(settings.url))
    if settings.host is not None:
        # A kwarg passed beside the env host wins over its env variable.
        return _compose_url(
            host=settings.host,
            port=port if port is not None else settings.port,
            database=(
                database
                if database is not None
                else settings.db or settings.database
            ),
            user=user if user is not None else settings.user,
            password=(
                password
                if password is not None
                else (
                    settings.password.get_secret_value()
                    if settings.password
                    else None
                )
            ),
        )
    msg = f"either {env_prefix}URL or {env_prefix}HOST must be set"
    raise SettingsValidationError(msg)


_POSTGRESQL_SCHEME = "postgresql"
"""Scheme every driver-qualified Postgres URL normalises to."""

_DRIVER_PREFIX = f"{_POSTGRESQL_SCHEME}+"
"""Prefix marking a SQLAlchemy driver-qualified scheme."""


def _normalize(resolved: ResolvedUrl) -> ResolvedUrl:
    """Drop a SQLAlchemy driver suffix from the URL and from its shown text."""
    return ResolvedUrl(
        _normalize_scheme(resolved.url), _normalize_scheme(resolved.shown)
    )


def _normalize_scheme(url: str) -> str:
    """Drop a SQLAlchemy driver suffix from the URL scheme.

    `PostgresDsn` accepts nine schemes, seven of them driver-qualified,
    so a `postgresql+asyncpg://` URL from a SQLAlchemy app validates and
    then fails at connect time. The suffix names that app's client
    library, not the wire protocol, and this provider always connects
    with asyncpg, so it is dropped rather than rejected.

    Only a `postgresql+` prefix is rewritten, so a string that is not a
    Postgres URL is returned untouched rather than truncated at some
    unrelated `+`.
    """
    scheme, separator, rest = url.partition("://")
    # A URL scheme is case-insensitive, so match on the folded form and
    # emit the lowercase spelling asyncpg expects.
    if not separator or not scheme.lower().startswith(_DRIVER_PREFIX):
        return url
    return f"{_POSTGRESQL_SCHEME}{separator}{rest}"


def _compose_url(
    *,
    host: str,
    port: int,
    database: str | None,
    user: str | None,
    password: str | None,
) -> ResolvedUrl:
    """Compose a `postgresql://` URL from decomposed parts."""
    return composed(
        lambda: MultiHostUrl.build(
            scheme="postgresql",
            username=quote_credential(user),
            password=quote_credential(password),
            host=host,
            port=port,
            path=database,
        )
    )


_STORED_FORM_MARK = "\x1f\x1d"
"""Leads the stored form of a key that Postgres text cannot hold."""


def _storable_key(key: str) -> str:
    """Return the form of `key` that a Postgres `TEXT` column stores.

    Postgres refuses the NUL character in text, which the other backends
    take. A key with a NUL is stored as two control characters and the
    key's SHA-256, so it keeps a row of its own. Every other key is stored
    as it is. A key that already starts with those two characters warns,
    and takes a stored form of its own from 0.47.0.
    """
    if "\x00" in key:
        import hashlib  # noqa: PLC0415 - only a key with a NUL needs it

        digest = hashlib.sha256(key.encode("utf-8", "surrogatepass"))
        return f"{_STORED_FORM_MARK}{digest.hexdigest()}"
    if key.startswith(_STORED_FORM_MARK):
        from grelmicro._deprecation import (  # noqa: PLC0415 - rare path
            POSTGRES_RESERVED_KEY,
        )

        POSTGRES_RESERVED_KEY.warn(outside=True)
    return key


class _CurrentOrEarlierCall:
    """A statement that calls a stored function of this release.

    A schema that `auto_migrate=False` left without the function, because
    an earlier release installed it, gets the statement that calls the
    function of that release instead, with a warning. From 0.47.0 the call
    raises.
    """

    __slots__ = ("_earlier", "_sql")

    def __init__(self, sql: str, earlier: str) -> None:
        self._sql = sql
        self._earlier = earlier

    async def fetchrow(self, pool: Pool, *args: Any) -> Any:  # noqa: ANN401
        """Run the statement and return its first row."""
        try:
            return await pool.fetchrow(self._sql, *args)
        except UndefinedFunctionError:
            if self._sql == self._earlier:
                raise
            self._fall_back()
            return await pool.fetchrow(self._sql, *args)

    async def execute(self, pool: Pool, *args: Any) -> None:  # noqa: ANN401
        """Run the statement."""
        try:
            await pool.execute(self._sql, *args)
        except UndefinedFunctionError:
            if self._sql == self._earlier:
                raise
            self._fall_back()
            await pool.execute(self._sql, *args)

    def _fall_back(self) -> None:
        """Call the earlier release's function from now on, and warn."""
        from grelmicro._deprecation import (  # noqa: PLC0415 - rare path
            POSTGRES_EARLIER_FUNCTIONS,
        )

        POSTGRES_EARLIER_FUNCTIONS.warn(outside=True)
        self._sql = self._earlier


_IDENTIFIER_MAX = 63
"""The longest identifier Postgres keeps, in bytes. It cuts a longer one."""


def _longest_table_name(*suffixes: str) -> int:
    """Return the longest table name that keeps every `table + suffix` whole.

    A table name is a SQL identifier, so each of its characters is one byte.
    """
    return _IDENTIFIER_MAX - max(len(suffix.encode()) for suffix in suffixes)


def _check_long_table_name(
    value: str, *, adapter: str, argument: str, longest: int
) -> None:
    """Raise `SettingsValidationError` when `value` is longer than `longest`.

    `adapter` is the call that took `value` as `argument`.
    """
    if len(value) <= longest:
        return
    msg = (
        f"`{adapter}({argument}={value!r})` is longer than the {longest} "
        "characters it takes. Postgres cuts the names the adapter builds "
        "from it, such as its indexes and functions, at 63 bytes. "
        f"Pass a `{argument}` of {longest} characters or fewer."
    )
    raise SettingsValidationError(msg)


_SQL_QUALIFIED_TABLE = """
    (SELECT format('%I.%I', n.nspname, c.relname)
     FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.oid = to_regclass(${index}))
"""
"""The schema-qualified name of the table `$index` resolves to, or NULL."""

_SQL_SPLIT_TABLES = (
    f"SELECT {_SQL_QUALIFIED_TABLE.format(index=1)}, "
    f"{_SQL_QUALIFIED_TABLE.format(index=2)};"
)
"""The schema-qualified names of the old and the new default table, or NULL."""


async def _check_default_table(
    conn: Connection, table_name: str, *, adapter: str, at: CallSite | None
) -> None:
    """Refuse or warn when `table_name` is a default and its old table exists.

    Run it on the connection of the setup transaction, before the table is
    created. `adapter` is the class that took `table_name`. The messages
    name each table with its schema, and a warning reports the line `at`,
    kept when the adapter was built. A name passed in checks nothing.

    Raises:
        SettingsValidationError: When only the old table exists.
    """
    if not isinstance(table_name, DefaultTableName) or at is None:
        return
    row = await conn.fetchrow(
        _SQL_SPLIT_TABLES, table_name.was, str(table_name)
    )
    if row is None or row[0] is None:
        return
    check_default_table(
        table_name, adapter=adapter, old=row[0], new=row[1], at=at
    )


_INSUFFICIENT_PRIVILEGE = "42501"
"""SQLSTATE Postgres raises when the role lacks a right."""

_DOLLAR_QUOTE = re.compile(r"\$(\w*)\$")

_CREATE_TABLE = re.compile(
    r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([\w.]+)", re.IGNORECASE
)
_CREATE_INDEX = re.compile(
    r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([\w.]+)",
    re.IGNORECASE,
)
_CREATE_FUNCTION = re.compile(
    r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([\w.]+)\s*\(", re.IGNORECASE
)
_ADD_COLUMN = re.compile(
    r"ALTER\s+TABLE\s+([\w.]+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)"
    r"[^,]*$",
    re.IGNORECASE,
)

_SQL_RELATION_EXISTS = "SELECT to_regclass($1) IS NOT NULL;"
_SQL_COLUMN_EXISTS = """
    SELECT EXISTS (
        SELECT 1 FROM pg_attribute
        WHERE attrelid = to_regclass($1) AND attname = $2 AND NOT attisdropped
    );
"""
_SQL_FUNCTION_CURRENT = """
    SELECT EXISTS (
        SELECT 1 FROM pg_proc
        WHERE oid = to_regprocedure($1) AND prosrc = $2
    );
"""


def _split_statements(sql: str) -> list[str]:
    """Split schema SQL into its statements, keeping quoted bodies whole.

    A `;` inside a dollar-quoted body or a string literal ends nothing.
    """
    statements: list[str] = []
    start = index = 0
    while index < len(sql):
        char = sql[index]
        if char == "'":
            end = sql.find("'", index + 1)
            while end != -1 and sql.startswith("''", end):
                end = sql.find("'", end + 2)
            index = len(sql) if end == -1 else end + 1
            continue
        if char == "$":
            match = _DOLLAR_QUOTE.match(sql, index)
            if match:
                end = sql.find(match.group(0), match.end())
                index = len(sql) if end == -1 else end + len(match.group(0))
                continue
        if char == ";":
            statements.append(sql[start : index + 1].strip())
            start = index + 1
        index += 1
    tail = sql[start:].strip()
    if tail:
        statements.append(tail)
    return [statement for statement in statements if statement != ";"]


def _function_signature(statement: str, start: int) -> str | None:
    """Return the argument types of a `CREATE FUNCTION`, from its `(`.

    Each argument is a name, then its type, as every store writes them.
    """
    depth = 0
    for index in range(start, len(statement)):
        depth += {"(": 1, ")": -1}.get(statement[index], 0)
        if depth == 0:
            arguments = statement[start + 1 : index]
            break
    else:
        return None
    types = []
    for argument in re.split(r",(?![^(]*\))", arguments):
        words = argument.split()
        if words:
            types.append(" ".join(words[1:] or words))
    return ", ".join(types)


def _function_body(statement: str) -> str | None:
    """Return the dollar-quoted body of a `CREATE FUNCTION`, as Postgres keeps it."""
    match = _DOLLAR_QUOTE.search(statement)
    if match is None:
        return None
    end = statement.find(match.group(0), match.end())
    return None if end == -1 else statement[match.end() : end]


async def _in_place(conn: Any, statement: str) -> bool:  # noqa: ANN401
    """Tell whether the database already holds what `statement` would make.

    Only a table, an index or a column that exists, or a function with the
    same name, argument types and body text, counts. It is read only after
    Postgres refused the statement for a missing right.
    """
    if match := _CREATE_TABLE.match(statement) or _CREATE_INDEX.match(
        statement
    ):
        return bool(await conn.fetchval(_SQL_RELATION_EXISTS, match.group(1)))
    if match := _ADD_COLUMN.match(statement.rstrip(";")):
        return bool(
            await conn.fetchval(
                _SQL_COLUMN_EXISTS, match.group(1), match.group(2)
            )
        )
    if match := _CREATE_FUNCTION.match(statement):
        body = _function_body(statement)
        types = _function_signature(statement, match.end() - 1)
        if body is None or types is None:
            return False
        return bool(
            await conn.fetchval(
                _SQL_FUNCTION_CURRENT, f"{match.group(1)}({types})", body
            )
        )
    return False


async def _apply_schema(conn: Any, sql: str) -> None:  # noqa: ANN401
    """Run schema SQL one statement at a time, each in a savepoint.

    Every statement runs, so a role that owns the schema installs exactly
    what it did before. A role that does not own the schema may not run
    `CREATE` or `CREATE OR REPLACE` on objects its owner created, even when
    they exist. When Postgres refuses a statement for a missing right, the
    savepoint rolls back, and the statement is skipped if its object is
    already in place, so such a role starts once the owner created the
    schema.

    Otherwise the error Postgres gives is raised. When that is a missing
    right, a note on the error names the SQL the schema owner has to run.
    """
    for statement in _split_statements(sql):
        try:
            async with conn.transaction():
                await conn.execute(statement)
        except Exception as error:
            if getattr(error, "sqlstate", None) != _INSUFFICIENT_PRIVILEGE:
                raise
            if await _in_place(conn, statement):
                continue
            error.add_note(
                "The schema is missing or outdated, and this role may "
                "not change it. Run this SQL as the schema owner, or "
                "start once with the owner role:\n" + sql.strip()
            )
            raise
