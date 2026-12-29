"""Postgres rate-limiter adapter."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, ClassVar, Self

from typing_extensions import Doc

from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import (
    PostgresProvider,
    _apply_schema,
    _check_long_table_name,
    _CurrentOrEarlierCall,
    _longest_table_name,
    _storable_key,
)
from grelmicro.resilience._protocol import (
    RateLimiterBackend,
    RateLimiterStrategy,
    RateLimitResult,
    unsupported_algorithm,
)
from grelmicro.resilience.ratelimiter import _gcra
from grelmicro.resilience.ratelimiter.sliding_window import SlidingWindowConfig
from grelmicro.resilience.ratelimiter.token_bucket import TokenBucketConfig

if TYPE_CHECKING:
    from types import TracebackType

    from asyncpg import Pool, Record

    from grelmicro.types import BackendScope


_RATE_LIMITER_ADVISORY_NAMESPACE = 0x67726C72_72746C6D
"""Advisory-lock namespace for the rate limiter.

`hashtextextended` is Postgres's 64-bit text hash with a configurable
seed. A distinct seed gives rate-limiter keys their own 64-bit lock id
space, isolated from any other advisory lock in the same database.
"""


_TABLE_NAME_MAX = _longest_table_name(
    "_updated_at_idx",
    "_tb_acquire_v2",
    "_tb_peek",
    "_gcra_acquire_v2",
    "_gcra_us_peek",
)
"""The longest table name that keeps every name built from it whole."""


class PostgresRateLimiterAdapter(RateLimiterBackend):
    """Postgres rate limiter adapter.

    Wraps a `PostgresProvider` and supports both
    [`TokenBucketConfig`][grelmicro.resilience.TokenBucketConfig]
    and [`SlidingWindowConfig`][grelmicro.resilience.SlidingWindowConfig]
    algorithm configs via PL/pgSQL functions. Concurrent writes for
    the same key are serialized with `pg_advisory_xact_lock`. Safe
    across processes and machines.

    Example:
    ```python
    from grelmicro.providers.postgres import PostgresProvider
    from grelmicro.resilience import RateLimiter
    from grelmicro.resilience.ratelimiter.postgres import (
        PostgresRateLimiterAdapter,
    )


    async def main() -> None:
        provider = PostgresProvider("postgresql://localhost:5432/app")
        async with provider, PostgresRateLimiterAdapter(provider=provider):
            rl = RateLimiter.token_bucket("api", capacity=10, refill_rate=1)
            await rl.acquire(key="u1")
    ```

    Read more in the [Rate Limiter](../resilience/rate-limiter.md) docs.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            key TEXT PRIMARY KEY,
            tokens DOUBLE PRECISION NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS {table_name}_updated_at_idx
            ON {table_name} (updated_at);
    """

    _SQL_CREATE_FN_TB_ACQUIRE = """
        CREATE OR REPLACE FUNCTION {table_name}_tb_acquire_v2(
            p_key TEXT,
            p_capacity DOUBLE PRECISION,
            p_refill_rate DOUBLE PRECISION,
            p_cost DOUBLE PRECISION
        ) RETURNS TABLE(
            allowed BOOLEAN,
            remaining INT,
            retry_after DOUBLE PRECISION,
            reset_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_now TIMESTAMPTZ;
            v_tokens DOUBLE PRECISION;
            v_last TIMESTAMPTZ;
            v_new DOUBLE PRECISION;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_key, {lock_namespace})
            );
            -- Read after the lock: an acquire that waited for it arrives now.
            v_now := clock_timestamp();
            SELECT tokens, updated_at INTO v_tokens, v_last
                FROM {table_name} WHERE key = p_key;
            IF v_tokens IS NULL THEN
                v_tokens := p_capacity;
                v_last := v_now;
            END IF;
            v_new := LEAST(
                p_capacity,
                v_tokens + EXTRACT(EPOCH FROM (v_now - v_last)) * p_refill_rate
            );
            IF v_new >= p_cost THEN
                INSERT INTO {table_name} (key, tokens, updated_at)
                VALUES (p_key, v_new - p_cost, v_now)
                ON CONFLICT (key) DO UPDATE
                    SET tokens = EXCLUDED.tokens, updated_at = EXCLUDED.updated_at;
                RETURN QUERY SELECT
                    TRUE,
                    LEAST(FLOOR(v_new - p_cost), 2147483647)::INT,
                    0::double precision,
                    (p_capacity - (v_new - p_cost)) / p_refill_rate;
            ELSE
                INSERT INTO {table_name} (key, tokens, updated_at)
                VALUES (p_key, v_new, v_now)
                ON CONFLICT (key) DO UPDATE
                    SET tokens = EXCLUDED.tokens, updated_at = EXCLUDED.updated_at;
                RETURN QUERY SELECT
                    FALSE,
                    LEAST(FLOOR(v_new), 2147483647)::INT,
                    (p_cost - v_new) / p_refill_rate,
                    (p_capacity - v_new) / p_refill_rate;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_TB_PEEK = """
        CREATE OR REPLACE FUNCTION {table_name}_tb_peek(
            p_key TEXT,
            p_capacity DOUBLE PRECISION,
            p_refill_rate DOUBLE PRECISION
        ) RETURNS TABLE(
            allowed BOOLEAN,
            remaining INT,
            retry_after DOUBLE PRECISION,
            reset_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_now TIMESTAMPTZ := clock_timestamp();
            v_tokens DOUBLE PRECISION;
            v_last TIMESTAMPTZ;
            v_new DOUBLE PRECISION;
        BEGIN
            SELECT tokens, updated_at INTO v_tokens, v_last
                FROM {table_name} WHERE key = p_key;
            IF v_tokens IS NULL THEN
                v_tokens := p_capacity;
                v_last := v_now;
            END IF;
            v_new := LEAST(
                p_capacity,
                v_tokens + EXTRACT(EPOCH FROM (v_now - v_last)) * p_refill_rate
            );
            IF v_new >= 1 THEN
                RETURN QUERY SELECT
                    TRUE,
                    LEAST(FLOOR(v_new), 2147483647)::INT,
                    0::double precision,
                    (p_capacity - v_new) / p_refill_rate;
            ELSE
                RETURN QUERY SELECT
                    FALSE,
                    LEAST(FLOOR(v_new), 2147483647)::INT,
                    (1 - v_new) / p_refill_rate,
                    (p_capacity - v_new) / p_refill_rate;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_GCRA_ACQUIRE = """
        CREATE OR REPLACE FUNCTION {table_name}_gcra_acquire_v2(
            p_key TEXT,
            p_limit BIGINT,
            p_emission BIGINT,
            p_cost BIGINT
        ) RETURNS TABLE(
            allowed BOOLEAN,
            remaining BIGINT,
            retry_after BIGINT,
            reset_after BIGINT
        ) AS $$
        DECLARE
            v_now BIGINT;
            v_tat BIGINT;
            v_gap BIGINT;
            v_reset BIGINT;
            v_diff BIGINT;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_key, {lock_namespace})
            );
            -- Read after the lock: an acquire that waited for it arrives now.
            v_now := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::BIGINT;
            SELECT tokens::BIGINT INTO v_tat FROM {table_name} WHERE key = p_key;
            v_gap := GREATEST(0, COALESCE(v_tat, v_now) - v_now);
            v_reset := v_gap + p_emission * p_cost;
            v_diff := p_emission * p_limit - v_reset;
            IF v_diff < 0 THEN
                RETURN QUERY SELECT
                    FALSE,
                    GREATEST(0, (p_emission * p_limit - v_gap) / p_emission),
                    -v_diff,
                    v_gap;
            ELSE
                INSERT INTO {table_name} (key, tokens, updated_at)
                VALUES (p_key, v_now + v_reset, clock_timestamp())
                ON CONFLICT (key) DO UPDATE
                    SET tokens = EXCLUDED.tokens, updated_at = EXCLUDED.updated_at;
                RETURN QUERY SELECT
                    TRUE, v_diff / p_emission, 0::BIGINT, v_reset;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_GCRA_PEEK = """
        CREATE OR REPLACE FUNCTION {table_name}_gcra_us_peek(
            p_key TEXT,
            p_limit BIGINT,
            p_emission BIGINT
        ) RETURNS TABLE(
            allowed BOOLEAN,
            remaining BIGINT,
            retry_after BIGINT,
            reset_after BIGINT
        ) AS $$
        DECLARE
            v_now BIGINT :=
                (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::BIGINT;
            v_tat BIGINT;
            v_gap BIGINT;
            v_diff BIGINT;
        BEGIN
            SELECT tokens::BIGINT INTO v_tat FROM {table_name} WHERE key = p_key;
            v_gap := GREATEST(0, COALESCE(v_tat, v_now) - v_now);
            v_diff := p_emission * p_limit - v_gap;
            IF v_diff < p_emission THEN
                RETURN QUERY SELECT FALSE, 0::BIGINT, p_emission - v_diff, v_gap;
            ELSE
                RETURN QUERY SELECT
                    TRUE, v_diff / p_emission, 0::BIGINT, v_gap;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """

    def __init__(
        self,
        *,
        provider: Annotated[
            PostgresProvider | None,
            Doc(
                """
                A pre-built `PostgresProvider`. When set, the adapter
                borrows the provider's pool and does not manage its
                lifecycle.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `PostgresProvider` when `provider` is not set. Defaults
                to `POSTGRES_`. Use a custom prefix to split pools.
                """,
            ),
        ] = "POSTGRES_",
        prefix: Annotated[
            str,
            Doc(
                """
                Prefix prepended to every key the adapter writes. Use
                it to avoid collisions with other consumers of the
                same Postgres table.
                """,
            ),
        ] = "",
        table_name: Annotated[
            str,
            Doc(
                """
                Table that stores rate-limit state. Auto-created on
                first connect (set `auto_migrate=False` to opt out).
                """,
            ),
        ] = "grelmicro_rate_limiter",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                and SQL functions on `__aenter__`. Set to False when
                the schema is managed by your own migration tool.
                """,
            ),
        ] = True,
    ) -> None:
        """Initialize the rate limiter adapter."""
        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)
        _check_long_table_name(
            table_name,
            adapter="PostgresRateLimiterAdapter",
            argument="table_name",
            longest=_TABLE_NAME_MAX,
        )

        if provider is None:
            self._provider = PostgresProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._prefix = prefix
        self._table_name = table_name
        self._auto_migrate = auto_migrate

    @property
    def provider(self) -> PostgresProvider:
        """The bound `PostgresProvider`."""
        return self._provider

    def _rebind_provider(self, provider: PostgresProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False

    async def __aenter__(self) -> Self:
        """Open the adapter and install the schema when `auto_migrate=True`.

        A setup that fails closes the provider again when the adapter owns
        it.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        try:
            if self._auto_migrate:  # pragma: no branch
                await self._migrate()
        except BaseException as error:
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        return self

    async def _migrate(self) -> None:
        """Install the schema, guarded so replicas do not race.

        `CREATE TABLE IF NOT EXISTS` checks and creates in two steps, so
        two workers starting together can both pass the check and one then
        fails on the row type the table creates.
        """
        async with (
            self._provider.client.acquire() as conn,
            conn.transaction(),
        ):
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))", self._table_name
            )
            for sql in (
                self._SQL_CREATE_TABLE,
                self._SQL_CREATE_FN_TB_ACQUIRE,
                self._SQL_CREATE_FN_TB_PEEK,
                self._SQL_CREATE_FN_GCRA_ACQUIRE,
                self._SQL_CREATE_FN_GCRA_PEEK,
            ):
                await _apply_schema(
                    conn,
                    sql.format(
                        table_name=self._table_name,
                        lock_namespace=_RATE_LIMITER_ADVISORY_NAMESPACE,
                    ),
                )

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    def bind(
        self,
        config: TokenBucketConfig | SlidingWindowConfig,
    ) -> RateLimiterStrategy:
        """Build a strategy for the given algorithm config.

        Each strategy targets a pair of PL/pgSQL functions installed
        on `__aenter__`. Functions read and write a single row of
        `{table_name}` per key.
        """
        match config:
            case TokenBucketConfig():
                return _PostgresTokenBucket(
                    self._provider.client,
                    self._prefix,
                    self._table_name,
                    config,
                )
            case SlidingWindowConfig():
                return _PostgresGCRA(
                    self._provider.client,
                    self._prefix,
                    self._table_name,
                    config,
                )
        raise unsupported_algorithm(config)


_SQL_LOCK_KEY = (
    "SELECT pg_advisory_xact_lock(hashtextextended($1, "
    f"{_RATE_LIMITER_ADVISORY_NAMESPACE}))"
)
"""Take the advisory lock an acquire of the same key takes."""


async def _reset(pool: Pool, delete_sql: str, key: str) -> None:
    """Delete the state of `key` while holding the lock its acquires take.

    The delete waits for an acquire in flight on `key`, so the state that
    acquire writes is deleted too.
    """
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(_SQL_LOCK_KEY, key)
        await conn.execute(delete_sql, key)


class _PostgresGCRA(RateLimiterStrategy):
    """Postgres GCRA strategy. Private.

    Prepends a per-algorithm discriminator to every key so a GCRA
    limiter and a token-bucket limiter sharing the same name cannot
    collide on the shared `{table_name}` table.
    """

    _ALGO_PREFIX = "gcra_us:"

    _SQL_ACQUIRE = "SELECT * FROM {table_name}_gcra_acquire_v2($1, $2, $3, $4);"
    _SQL_EARLIER_ACQUIRE = (
        "SELECT * FROM {table_name}_gcra_us_acquire($1, $2, $3, $4);"
    )
    _SQL_PEEK = "SELECT * FROM {table_name}_gcra_us_peek($1, $2, $3);"
    _SQL_DELETE = "DELETE FROM {table_name} WHERE key = $1;"

    def __init__(
        self,
        pool: Pool,
        prefix: str,
        table_name: str,
        config: SlidingWindowConfig,
    ) -> None:
        self._pool = pool
        self._key_prefix = f"{prefix}{self._ALGO_PREFIX}"
        self._acquire = _CurrentOrEarlierCall(
            self._SQL_ACQUIRE.format(table_name=table_name),
            self._SQL_EARLIER_ACQUIRE.format(table_name=table_name),
        )
        self._peek_sql = self._SQL_PEEK.format(table_name=table_name)
        self._delete_sql = self._SQL_DELETE.format(table_name=table_name)
        self._limit = config.limit
        self._emission = _gcra.emission_interval(config.window, config.limit)

    async def acquire(self, *, key: str, cost: int) -> RateLimitResult:
        """Async acquire (GCRA)."""
        row = await self._acquire.fetchrow(
            self._pool,
            f"{self._key_prefix}{_storable_key(key)}",
            self._limit,
            self._emission,
            cost,
        )
        return self._result(row)

    async def peek(self, *, key: str) -> RateLimitResult:
        """Async peek (GCRA)."""
        row = await self._pool.fetchrow(
            self._peek_sql,
            f"{self._key_prefix}{_storable_key(key)}",
            self._limit,
            self._emission,
        )
        return self._result(row)

    def _result(self, row: Record) -> RateLimitResult:
        """Return the result a function returned, its times in microseconds."""
        return RateLimitResult(
            allowed=bool(row["allowed"]),
            limit=self._limit,
            remaining=int(row["remaining"]),
            retry_after=row["retry_after"] / _gcra.MICROSECONDS,
            reset_after=row["reset_after"] / _gcra.MICROSECONDS,
        )

    async def reset(self, *, key: str) -> None:
        """Async reset (GCRA), under the key's lock."""
        await _reset(
            self._pool,
            self._delete_sql,
            f"{self._key_prefix}{_storable_key(key)}",
        )


class _PostgresTokenBucket(RateLimiterStrategy):
    """Postgres token-bucket strategy. Private.

    Continuous refill by `refill_rate` (tokens/sec). `acquire` runs
    a PL/pgSQL function that holds `pg_advisory_xact_lock(
    hashtextextended(key, ns))` while it reads, refills, decrements,
    and writes the new state. The 64-bit hash and grelmicro-specific
    seed isolate rate limiter locks from any other advisory lock in
    the database.
    `peek` reads the same state without locking. Prepends a
    per-algorithm discriminator to every key so a token-bucket
    limiter and a GCRA limiter sharing the same name cannot collide
    on the shared `{table_name}` table.
    """

    _ALGO_PREFIX = "tb:"

    _SQL_ACQUIRE = "SELECT * FROM {table_name}_tb_acquire_v2($1, $2, $3, $4);"
    _SQL_EARLIER_ACQUIRE = (
        "SELECT * FROM {table_name}_tb_acquire($1, $2, $3, $4);"
    )
    _SQL_PEEK = "SELECT * FROM {table_name}_tb_peek($1, $2, $3);"
    _SQL_DELETE = "DELETE FROM {table_name} WHERE key = $1;"

    def __init__(
        self,
        pool: Pool,
        prefix: str,
        table_name: str,
        config: TokenBucketConfig,
    ) -> None:
        self._pool = pool
        self._key_prefix = f"{prefix}{self._ALGO_PREFIX}"
        self._acquire = _CurrentOrEarlierCall(
            self._SQL_ACQUIRE.format(table_name=table_name),
            self._SQL_EARLIER_ACQUIRE.format(table_name=table_name),
        )
        self._peek_sql = self._SQL_PEEK.format(table_name=table_name)
        self._delete_sql = self._SQL_DELETE.format(table_name=table_name)
        self._capacity = config.capacity
        self._refill_rate = config.refill_rate

    async def acquire(self, *, key: str, cost: int) -> RateLimitResult:
        """Async acquire (token bucket)."""
        row = await self._acquire.fetchrow(
            self._pool,
            f"{self._key_prefix}{_storable_key(key)}",
            float(self._capacity),
            float(self._refill_rate),
            float(cost),
        )
        return RateLimitResult(
            allowed=bool(row["allowed"]),
            limit=self._capacity,
            remaining=int(row["remaining"]),
            retry_after=float(row["retry_after"]),
            reset_after=float(row["reset_after"]),
        )

    async def peek(self, *, key: str) -> RateLimitResult:
        """Async peek (token bucket)."""
        row = await self._pool.fetchrow(
            self._peek_sql,
            f"{self._key_prefix}{_storable_key(key)}",
            float(self._capacity),
            float(self._refill_rate),
        )
        return RateLimitResult(
            allowed=bool(row["allowed"]),
            limit=self._capacity,
            remaining=int(row["remaining"]),
            retry_after=float(row["retry_after"]),
            reset_after=float(row["reset_after"]),
        )

    async def reset(self, *, key: str) -> None:
        """Async reset (token bucket), under the key's lock."""
        await _reset(
            self._pool,
            self._delete_sql,
            f"{self._key_prefix}{_storable_key(key)}",
        )
