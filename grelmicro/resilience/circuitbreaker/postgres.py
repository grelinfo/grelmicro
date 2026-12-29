"""Postgres circuit-breaker adapter."""

from __future__ import annotations

import asyncio
import re
import textwrap
from contextlib import suppress
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self

from typing_extensions import Doc

from grelmicro._duration import microseconds
from grelmicro._unset import call_site
from grelmicro.clock._seam import sleep
from grelmicro.coordination._base import jittered_interval
from grelmicro.errors import SettingsValidationError
from grelmicro.providers.postgres import (
    PostgresProvider,
    _apply_schema,
    _check_long_table_name,
    _longest_table_name,
    _storable_key,
)
from grelmicro.resilience._protocol import (
    CircuitBreakerBackend,
    CircuitBreakerSnapshot,
    CircuitBreakerStrategy,
    _Admission,
    _RoundAwareStrategy,
)
from grelmicro.resilience.circuitbreaker import (
    _ROUND_COUNTER,
    _STATE_TTL,
    _STATE_TTL_RESET_FACTOR,
    CircuitBreakerState,
)

logger = getLogger("grelmicro")

_CLEANUP_LIMIT = 100
"""Rows a single sweep may delete, bounding its cost."""

_CLEANUP_FIRST_DELAY = 30.0
"""Seconds before the first sweep, so short-lived workers reclaim too."""

_CLEANUP_JITTER = 0.2
"""Interval jitter, so replicas do not sweep in lockstep."""

if TYPE_CHECKING:
    from datetime import timedelta
    from types import TracebackType

    from asyncpg import Pool

    from grelmicro.resilience.circuitbreaker.consecutive_count import (
        ConsecutiveCountConfig,
    )
    from grelmicro.resilience.circuitbreaker.failure_rate import (
        FailureRateConfig,
    )
    from grelmicro.types import BackendScope


_CIRCUIT_BREAKER_ADVISORY_NAMESPACE = 0x67726362_2D636972
"""Advisory-lock namespace for the circuit breaker.

`hashtextextended` is Postgres's 64-bit text hash with a configurable
seed. A distinct seed gives breaker names their own 64-bit lock id
space, isolated from the rate limiter and any other advisory lock in
the same database.
"""


def _whole_microseconds(seconds: str) -> str:
    """Return SQL that reads a stored number of seconds in whole microseconds."""
    return f"round({seconds} * 1000000)::bigint"


def _lifetime_end(idle_us: str) -> str:
    """Return SQL for when a row's lifetime ends, in epoch microseconds.

    The lifetime is `idle_us` microseconds, or the row's cool-down times
    the floor factor when that is longer.
    """
    return (
        f"{_whole_microseconds('updated_at')} + GREATEST({idle_us}, "
        f"{_STATE_TTL_RESET_FACTOR} * {_whole_microseconds('cool_down')})"
    )


_IDLE_TTL_US = microseconds(_STATE_TTL)
"""How long a circuit nobody calls is kept, in microseconds."""

_SQL_TIME = {
    "now_us": "(EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint",
    "opened_us": _whole_microseconds("v_opened_at"),
    "cool_down_us": _whole_microseconds("v_cool_down"),
    "lifetime_end": _lifetime_end(str(_IDLE_TTL_US)),
    "sweep_end": _lifetime_end("p_idle_us"),
}
"""The time fragments a function is formatted with, in whole microseconds.

A stored time stays in seconds, and reads back exact to the microsecond.
"""


_TABLE_NAME_MAX = _longest_table_name(
    "_updated_at_idx",
    "_cb_try_acquire_v2",
    "_cb_record_error_v2",
    "_cb_record_success_v2",
    "_cb_transition_v2",
    "_cb_cleanup_v2",
    "_cb_get_state_v2",
    "_cb_try_acquire_v3",
    "_cb_transition_v3",
    "_cb_record_error_v3",
    "_cb_record_success_v3",
    "_cb_fr_record_v1",
)
"""The longest table name that keeps every name built from it whole."""


def _round_function(table_name: str, function: str) -> str:
    """Return the name of the `_v3` function `function` for `table_name`.

    The adapter takes no table name longer than `_TABLE_NAME_MAX`, so
    Postgres never cuts this name.
    """
    return f"{table_name}_cb_{function}_v3"


class PostgresCircuitBreakerAdapter(CircuitBreakerBackend):
    """Postgres circuit breaker adapter.

    Builds a per-breaker
    [`CircuitBreakerStrategy`][grelmicro.resilience.CircuitBreakerStrategy]
    that stores state in a row of `{table_name}` keyed by breaker name.
    Every admission and counter update runs inside a PL/pgSQL function
    that holds `pg_advisory_xact_lock` for the breaker, so concurrent
    replicas converge to the same state without coordination locks.

    Runs the consecutive-count and the failure-rate algorithms. A
    failure-rate circuit keeps its recent outcomes in the `fr_window`
    column, which a replica of an earlier release leaves alone.

    `last_error` and `last_error_time` stay per-replica.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.postgres import PostgresProvider
    from grelmicro.resilience import CircuitBreakerComponent, CircuitBreaker
    from grelmicro.resilience.circuitbreaker.postgres import (
        PostgresCircuitBreakerAdapter,
    )

    postgres = PostgresProvider("postgresql://localhost:5432/app")
    micro = Grelmicro(
        uses=[
            postgres,
            CircuitBreakerComponent(PostgresCircuitBreakerAdapter(provider=postgres)),
        ]
    )
    payments = CircuitBreaker("payments")
    ```

    Read more in the [Circuit Breaker](../resilience/circuit-breaker.md) docs.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    is_shared: ClassVar[bool] = True

    _SQL_CREATE_TABLE = """
        CREATE TABLE IF NOT EXISTS {table_name} (
            name TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'CLOSED',
            opened_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            cool_down DOUBLE PRECISION NOT NULL DEFAULT 0,
            cerr INT NOT NULL DEFAULT 0,
            csucc INT NOT NULL DEFAULT 0,
            ho_admit INT NOT NULL DEFAULT 0,
            updated_at DOUBLE PRECISION NOT NULL DEFAULT 0,
            ho_round BIGINT NOT NULL DEFAULT 0,
            fr_window BIGINT[]
        );
        ALTER TABLE {table_name}
            ADD COLUMN IF NOT EXISTS updated_at DOUBLE PRECISION
            NOT NULL DEFAULT 0;
        ALTER TABLE {table_name}
            ADD COLUMN IF NOT EXISTS ho_round BIGINT NOT NULL DEFAULT 0;
        ALTER TABLE {table_name}
            ADD COLUMN IF NOT EXISTS fr_window BIGINT[];
        CREATE INDEX IF NOT EXISTS {table_name}_updated_at_idx
            ON {table_name} (updated_at);
    """

    _SQL_CREATE_FN_TRY_ACQUIRE = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_try_acquire_v2(
            p_name TEXT,
            p_capacity INT
        ) RETURNS BOOLEAN AS $$
        DECLARE
            v_now_us BIGINT := {now_us};
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
            v_state TEXT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_ho_admit INT;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            DELETE FROM {table_name}
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND {lifetime_end} <= v_now_us;
            SELECT state, opened_at, cool_down, ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM {table_name} WHERE name = p_name;
            IF v_state IS NULL THEN
                RETURN TRUE;
            END IF;
            IF v_state = 'FORCED_CLOSED' OR v_state = 'CLOSED' THEN
                RETURN TRUE;
            END IF;
            IF v_state = 'FORCED_OPEN' THEN
                RETURN FALSE;
            END IF;
            IF v_state = 'OPEN' THEN
                IF v_now_us >= {opened_us} + {cool_down_us} THEN
                    v_state := 'HALF_OPEN';
                    v_ho_admit := 0;
                    UPDATE {table_name}
                        SET state = 'HALF_OPEN', opened_at = 0, cool_down = 0,
                            cerr = 0, csucc = 0, ho_admit = 0,
                            updated_at = v_now
                        WHERE name = p_name;
                ELSE
                    RETURN FALSE;
                END IF;
            END IF;
            IF v_state = 'HALF_OPEN' THEN
                IF v_ho_admit < p_capacity THEN
                    UPDATE {table_name}
                        SET ho_admit = ho_admit + 1, updated_at = v_now
                        WHERE name = p_name;
                    RETURN TRUE;
                END IF;
                RETURN FALSE;
            END IF;
            RETURN FALSE;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_RECORD_ERROR = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_record_error_v2(
            p_name TEXT,
            p_threshold INT,
            p_reset_timeout_us BIGINT
        ) RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_state TEXT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_ho_admit INT;
            v_cerr INT;
            v_now_us BIGINT := {now_us};
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            DELETE FROM {table_name}
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND {lifetime_end} <= v_now_us;
            SELECT t.state, t.opened_at, t.cool_down, t.ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM {table_name} t WHERE t.name = p_name;
            IF v_state IS NULL THEN
                v_state := 'CLOSED';
                v_opened_at := 0;
                v_cool_down := 0;
                v_ho_admit := 0;
            END IF;
            IF v_state IN ('FORCED_OPEN', 'FORCED_CLOSED', 'OPEN') THEN
                RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                    {remaining};
                RETURN;
            END IF;
            INSERT INTO {table_name} (name, state, cerr, csucc, updated_at)
                VALUES (p_name, v_state, 1, 0, v_now)
                ON CONFLICT (name) DO UPDATE
                    SET cerr = {table_name}.cerr + 1, csucc = 0,
                        updated_at = v_now
                RETURNING cerr INTO v_cerr;
            IF v_state = 'HALF_OPEN' AND v_ho_admit > 0 THEN
                UPDATE {table_name}
                    SET ho_admit = ho_admit - 1, updated_at = v_now
                    WHERE name = p_name;
            END IF;
            IF v_cerr >= p_threshold THEN
                v_cool_down := p_reset_timeout_us / 1000000.0;
                UPDATE {table_name}
                    SET state = 'OPEN', opened_at = v_now,
                        cool_down = v_cool_down,
                        cerr = 0, csucc = 0, ho_admit = 0,
                        updated_at = v_now
                    WHERE name = p_name;
                RETURN QUERY SELECT 'OPEN'::TEXT, 0, 0, v_now, v_cool_down;
                RETURN;
            END IF;
            RETURN QUERY SELECT v_state, v_cerr, 0, v_opened_at,
                0::double precision;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_RECORD_SUCCESS = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_record_success_v2(
            p_name TEXT,
            p_threshold INT
        ) RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_state TEXT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_ho_admit INT;
            v_csucc INT;
            v_now_us BIGINT := {now_us};
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            DELETE FROM {table_name}
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND {lifetime_end} <= v_now_us;
            SELECT t.state, t.opened_at, t.cool_down, t.ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM {table_name} t WHERE t.name = p_name;
            IF v_state IS NULL THEN
                v_state := 'CLOSED';
                v_opened_at := 0;
                v_cool_down := 0;
                v_ho_admit := 0;
            END IF;
            IF v_state IN ('FORCED_OPEN', 'FORCED_CLOSED', 'OPEN') THEN
                RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                    {remaining};
                RETURN;
            END IF;
            INSERT INTO {table_name} (name, state, cerr, csucc, updated_at)
                VALUES (p_name, v_state, 0, 1, v_now)
                ON CONFLICT (name) DO UPDATE
                    SET csucc = LEAST({table_name}.csucc, 2147483646) + 1,
                        cerr = 0,
                        updated_at = v_now
                RETURNING csucc INTO v_csucc;
            IF v_state = 'HALF_OPEN' AND v_ho_admit > 0 THEN
                UPDATE {table_name}
                    SET ho_admit = ho_admit - 1, updated_at = v_now
                    WHERE name = p_name;
            END IF;
            IF v_state = 'HALF_OPEN' AND v_csucc >= p_threshold THEN
                -- A closed circuit with cleared counters is what a
                -- missing row already means, so store nothing.
                DELETE FROM {table_name} WHERE name = p_name;
                RETURN QUERY SELECT 'CLOSED'::TEXT, 0, 0,
                    0::double precision, 0::double precision;
                RETURN;
            END IF;
            RETURN QUERY SELECT v_state, 0, v_csucc, v_opened_at,
                0::double precision;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_TRANSITION = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_transition_v2(
            p_name TEXT,
            p_desired TEXT,
            p_cool_down_us BIGINT
        ) RETURNS VOID AS $$
        DECLARE
            v_now DOUBLE PRECISION := {now_us} / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            IF p_desired = 'CLOSED' THEN
                DELETE FROM {table_name} WHERE name = p_name;
                RETURN;
            END IF;
            IF p_desired = 'OPEN' THEN
                INSERT INTO {table_name}
                    (name, state, opened_at, cool_down, cerr, csucc, ho_admit,
                     updated_at)
                    VALUES (p_name, 'OPEN', v_now,
                            p_cool_down_us / 1000000.0, 0, 0, 0, v_now)
                    ON CONFLICT (name) DO UPDATE
                        SET state = 'OPEN', opened_at = v_now,
                            cool_down = EXCLUDED.cool_down,
                            cerr = 0, csucc = 0, ho_admit = 0,
                            updated_at = v_now;
            ELSE
                INSERT INTO {table_name}
                    (name, state, opened_at, cool_down, cerr, csucc, ho_admit,
                     updated_at)
                    VALUES (p_name, p_desired, 0, 0, 0, 0, 0, v_now)
                    ON CONFLICT (name) DO UPDATE
                        SET state = p_desired, opened_at = 0, cool_down = 0,
                            cerr = 0, csucc = 0, ho_admit = 0,
                            updated_at = v_now;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CREATE_FN_CLEANUP = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_cleanup_v2(
            p_idle_us BIGINT,
            p_limit INT
        ) RETURNS INT AS $$
        DECLARE
            v_now_us BIGINT := {now_us};
            v_name TEXT;
            v_deleted INT := 0;
        BEGIN
            FOR v_name IN
                SELECT name FROM {table_name}
                    WHERE state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                      AND {sweep_end} <= v_now_us
                    LIMIT p_limit
            LOOP
                -- Skip any circuit a call is currently mutating, so the
                -- sweep can never delete a row between another
                -- transaction's read and its write.
                IF pg_try_advisory_xact_lock(
                    hashtextextended(v_name, {lock_namespace})
                ) THEN
                    DELETE FROM {table_name}
                        WHERE name = v_name
                          AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                          AND {sweep_end} <= v_now_us;
                    v_deleted := v_deleted + 1;
                END IF;
            END LOOP;
            RETURN v_deleted;
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_CLEANUP = "SELECT {table_name}_cb_cleanup_v2($1::bigint, $2);"

    _SQL_TAKE_ROUND = (
        "\n"
        "                INSERT INTO {table_name} (name, state, ho_round)\n"
        "                    VALUES ('{round_counter}', 'FORCED_CLOSED', {now_us})\n"
        "                    ON CONFLICT (name) DO UPDATE\n"
        "                        SET ho_round = GREATEST(\n"
        "                            {table_name}.ho_round + 1, EXCLUDED.ho_round\n"
        "                        )\n"
        "                    RETURNING ho_round INTO v_round;\n"
        "                UPDATE {table_name} SET ho_round = v_round\n"
        "                    WHERE name = p_name;\n"
    )
    """Give out the next half-open round number and store it on `p_name`.

    The last number lives in its own row, which a close leaves alone, so a
    number is never given out twice. The clock is read here, after the
    breaker's lock is held.
    """

    _SQL_CREATE_FN_TRY_ACQUIRE_ROUND = """
        CREATE OR REPLACE FUNCTION {try_acquire_round}(
            p_name TEXT,
            p_capacity INT
        ) RETURNS BOOLEAN AS $$
        DECLARE
            v_before TEXT;
            v_admitted BOOLEAN;
            v_round BIGINT;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            SELECT state INTO v_before FROM {table_name} WHERE name = p_name;
            v_admitted := {table_name}_cb_try_acquire_v2(p_name, p_capacity);
            IF v_before = 'OPEN' AND EXISTS (
                SELECT 1 FROM {table_name}
                    WHERE name = p_name AND state = 'HALF_OPEN'
            ) THEN{take_round}            END IF;
            RETURN v_admitted;
        END;
        $$ LANGUAGE plpgsql;
    """
    """Admit as `_cb_try_acquire_v2` does, and number a new half-open round.

    `_v2` stays as it is, so a replica of an earlier release that installs
    it again changes nothing here.
    """

    _SQL_CREATE_FN_TRANSITION_ROUND = """
        CREATE OR REPLACE FUNCTION {transition_round}(
            p_name TEXT,
            p_desired TEXT,
            p_cool_down_us BIGINT
        ) RETURNS VOID AS $$
        DECLARE
            v_round BIGINT;
        BEGIN
            -- Lock first: `_v2` reads the clock when it is called.
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            PERFORM {table_name}_cb_transition_v2(
                p_name, p_desired, p_cool_down_us
            );
            IF p_desired = 'HALF_OPEN' THEN{take_round}            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """
    """Transition as `_cb_transition_v2` does, timed after the lock, and number a round."""

    _SQL_CREATE_FN_RECORD_ERROR_LOCKED = """
        CREATE OR REPLACE FUNCTION {record_error_locked}(
            p_name TEXT,
            p_threshold INT,
            p_reset_timeout_us BIGINT
        ) RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            RETURN QUERY SELECT * FROM {table_name}_cb_record_error_v2(
                p_name, p_threshold, p_reset_timeout_us
            );
        END;
        $$ LANGUAGE plpgsql;
    """
    """Record an error as `_cb_record_error_v2` does, timed after the lock.

    `_v2` reads the clock when it is called. Called once the lock is held,
    a call that waited for the lock opens the circuit from when it got it.
    """

    _SQL_CREATE_FN_RECORD_SUCCESS_LOCKED = """
        CREATE OR REPLACE FUNCTION {record_success_locked}(
            p_name TEXT,
            p_threshold INT
        ) RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            RETURN QUERY SELECT * FROM {table_name}_cb_record_success_v2(
                p_name, p_threshold
            );
        END;
        $$ LANGUAGE plpgsql;
    """
    """Record a success as `_cb_record_success_v2` does, timed after the lock."""

    _SQL_HAS_ROUND = """
        SELECT
            to_regclass($1) IS NOT NULL,
            EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass($1)
                  AND attname = 'ho_round'
                  AND NOT attisdropped
            ),
            to_regprocedure($2) IS NOT NULL
                AND to_regprocedure($3) IS NOT NULL
                AND to_regprocedure($4) IS NOT NULL
                AND to_regprocedure($5) IS NOT NULL;
    """
    """Whether the table exists, has `ho_round`, and has the `_v3` functions."""

    _SQL_ROUND_FUNCTIONS = (
        _SQL_CREATE_FN_TRY_ACQUIRE_ROUND,
        _SQL_CREATE_FN_TRANSITION_ROUND,
        _SQL_CREATE_FN_RECORD_ERROR_LOCKED,
        _SQL_CREATE_FN_RECORD_SUCCESS_LOCKED,
    )
    """The `_v3` functions, after the `ho_round` column exists.

    Each takes the breaker lock, then calls its `_v2` function, which reads
    the clock once the lock is held. The `_v2` functions keep the bodies
    earlier releases install, so a replica of an earlier release that
    installs them again during a rolling deploy changes nothing here.
    """

    _SQL_ADD_HO_ROUND = (
        "ALTER TABLE {table_name} "
        "ADD COLUMN IF NOT EXISTS ho_round BIGINT NOT NULL DEFAULT 0;"
    )

    _SQL_CREATE_FN_FR_RECORD = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_fr_record_v1(
            p_name TEXT,
            p_failed BOOLEAN,
            p_admission INT,
            p_threshold INT,
            p_reset_timeout_us BIGINT,
            p_rate DOUBLE PRECISION,
            p_minimum INT,
            p_width_us BIGINT,
            p_buckets INT
        ) RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_now_us BIGINT;
            v_now DOUBLE PRECISION;
            v_state TEXT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_ho_admit INT;
            v_cerr INT;
            v_csucc INT;
            v_window BIGINT[];
            v_kept BIGINT[] := ARRAY[]::BIGINT[];
            v_bucket BIGINT;
            v_calls BIGINT := 0;
            v_failures BIGINT := 0;
            v_len INT;
            v_at INT;
        BEGIN
            -- Lock first, then read the clock: a call that waited for the
            -- lock is timed from when it got it.
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, {lock_namespace})
            );
            v_now_us := {now_us};
            v_now := v_now_us / 1000000.0;
            v_bucket := v_now_us / p_width_us;
            DELETE FROM {table_name}
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND {lifetime_end} <= v_now_us;
            SELECT t.state, t.opened_at, t.cool_down, t.ho_admit, t.cerr,
                    t.csucc, t.fr_window
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit, v_cerr,
                    v_csucc, v_window
                FROM {table_name} t WHERE t.name = p_name;
            IF v_state IS NULL THEN
                v_state := 'CLOSED';
                v_opened_at := 0;
                v_cool_down := 0;
                v_ho_admit := 0;
                v_cerr := 0;
                v_csucc := 0;
            END IF;
            IF v_state IN ('FORCED_OPEN', 'FORCED_CLOSED', 'OPEN') THEN
                RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                    {remaining};
                RETURN;
            END IF;
            -- A probe belongs to a half-open circuit, any other call to a
            -- circuit that is not. An unknown admission counts anywhere.
            IF p_admission IN ({closed}, {probe})
                AND (p_admission = {probe}) <> (v_state = 'HALF_OPEN') THEN
                RETURN QUERY SELECT v_state, v_cerr, v_csucc, v_opened_at,
                    0::double precision;
                RETURN;
            END IF;
            IF v_state = 'HALF_OPEN' THEN
                IF v_ho_admit > 0 THEN
                    v_ho_admit := v_ho_admit - 1;
                END IF;
                IF NOT p_failed THEN
                    v_csucc := LEAST(v_csucc, 2147483646) + 1;
                    IF v_csucc >= p_threshold THEN
                        -- A closed circuit with cleared counters is what
                        -- a missing row already means, so store nothing.
                        DELETE FROM {table_name} WHERE name = p_name;
                        RETURN QUERY SELECT 'CLOSED'::TEXT, 0, 0,
                            0::double precision, 0::double precision;
                        RETURN;
                    END IF;
                    UPDATE {table_name}
                        SET csucc = v_csucc, cerr = 0, ho_admit = v_ho_admit,
                            updated_at = v_now
                        WHERE name = p_name;
                    RETURN QUERY SELECT v_state, 0, v_csucc, v_opened_at,
                        0::double precision;
                    RETURN;
                END IF;
            ELSE
                v_len := COALESCE(array_length(v_window, 1), 0);
                IF v_len >= 4 AND v_len % 3 = 1
                    AND v_window[1] = p_width_us THEN
                    -- A clock that steps back adds to the newest bucket.
                    v_bucket := GREATEST(v_bucket, v_window[v_len - 2]);
                    FOR v_at IN 2..v_len BY 3 LOOP
                        IF v_window[v_at] > v_bucket - p_buckets THEN
                            v_kept := v_kept || ARRAY[
                                v_window[v_at], v_window[v_at + 1],
                                v_window[v_at + 2]
                            ];
                        END IF;
                    END LOOP;
                END IF;
                v_len := COALESCE(array_length(v_kept, 1), 0);
                IF v_len > 0 AND v_kept[v_len - 2] = v_bucket THEN
                    v_kept[v_len - 1] := v_kept[v_len - 1] + 1;
                    v_kept[v_len] := v_kept[v_len] + p_failed::int;
                ELSE
                    v_kept := v_kept || ARRAY[v_bucket, 1, p_failed::int];
                END IF;
                FOR v_at IN 1..array_length(v_kept, 1) BY 3 LOOP
                    v_calls := v_calls + v_kept[v_at + 1];
                    v_failures := v_failures + v_kept[v_at + 2];
                END LOOP;
                IF v_calls < p_minimum
                    OR v_failures::double precision / v_calls < p_rate THEN
                    INSERT INTO {table_name}
                        (name, state, updated_at, fr_window)
                        VALUES (p_name, v_state, v_now,
                                ARRAY[p_width_us] || v_kept)
                        ON CONFLICT (name) DO UPDATE
                            SET fr_window = EXCLUDED.fr_window,
                                updated_at = v_now;
                    RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                        0::double precision;
                    RETURN;
                END IF;
            END IF;
            -- A failed probe, or a window at the failure rate, opens the
            -- circuit, and its next window starts empty.
            v_cool_down := p_reset_timeout_us / 1000000.0;
            INSERT INTO {table_name}
                (name, state, opened_at, cool_down, cerr, csucc, ho_admit,
                 updated_at, fr_window)
                VALUES (p_name, 'OPEN', v_now, v_cool_down, 0, 0, 0, v_now,
                        NULL)
                ON CONFLICT (name) DO UPDATE
                    SET state = 'OPEN', opened_at = v_now,
                        cool_down = EXCLUDED.cool_down,
                        cerr = 0, csucc = 0, ho_admit = 0,
                        updated_at = v_now, fr_window = NULL;
            RETURN QUERY SELECT 'OPEN'::TEXT, 0, 0, v_now, v_cool_down;
        END;
        $$ LANGUAGE plpgsql;
    """
    """Record one outcome of a failure-rate circuit and apply any transition.

    The window is a flat array: the bucket width in microseconds, then one
    `bucket, calls, failures` triple per bucket, oldest first, counted on
    the Postgres clock. See `_window` for the steps it mirrors.
    """

    _SQL_ADD_FR_WINDOW = (
        "ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS fr_window BIGINT[];"
    )

    _SQL_HAS_WINDOW = """
        SELECT
            EXISTS (
                SELECT 1 FROM pg_attribute
                WHERE attrelid = to_regclass($1)
                  AND attname = 'fr_window'
                  AND NOT attisdropped
            )
            AND to_regprocedure($2) IS NOT NULL;
    """
    """Whether the table has `fr_window` and the failure-rate function exists."""

    _SQL_CREATE_FN_GET_STATE = """
        CREATE OR REPLACE FUNCTION {table_name}_cb_get_state_v2(p_name TEXT)
        RETURNS TABLE(
            r_state TEXT, r_cerr INT, r_csucc INT,
            r_opened_at DOUBLE PRECISION, r_retry_after DOUBLE PRECISION
        ) AS $$
        DECLARE
            v_state TEXT;
            v_cerr INT;
            v_csucc INT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_now_us BIGINT := {now_us};
        BEGIN
            SELECT t.state, t.cerr, t.csucc, t.opened_at, t.cool_down
                INTO v_state, v_cerr, v_csucc, v_opened_at, v_cool_down
                FROM {table_name} t
                WHERE t.name = p_name
                  AND (
                      t.state IN ('FORCED_OPEN', 'FORCED_CLOSED')
                      OR {lifetime_end} > v_now_us
                  );
            IF v_state IS NULL THEN
                RETURN QUERY SELECT 'CLOSED'::TEXT, 0, 0,
                    0::double precision, 0::double precision;
                RETURN;
            END IF;
            RETURN QUERY SELECT v_state, v_cerr, v_csucc, v_opened_at,
                {remaining};
        END;
        $$ LANGUAGE plpgsql;
    """

    _SQL_REMAINING = (
        "(CASE WHEN v_state = 'OPEN' THEN GREATEST("
        "0, {opened_us} + {cool_down_us} - v_now_us"
        ") ELSE 0 END / 1000000.0)::double precision"
    )
    """Seconds an OPEN circuit still has to wait out.

    Evaluated inside the function, on the Postgres clock that stamped
    `opened_at`. The two clocks have no common reference from Python, so
    the subtraction cannot be done there.
    """

    _KEY_PREFIX = "cb:"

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
                """
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `PostgresProvider` when `provider` is not set. Defaults
                to `POSTGRES_`. Use a custom prefix to split pools.
                """
            ),
        ] = "POSTGRES_",
        prefix: Annotated[
            str,
            Doc(
                """
                Prefix prepended to every breaker name the adapter
                writes. Use it to avoid collisions with other consumers
                of the same Postgres table.
                """
            ),
        ] = "",
        table_name: Annotated[
            str,
            Doc(
                """
                Table that stores circuit-breaker state. Auto-created
                on first connect (set `auto_migrate=False` to opt out).
                """
            ),
        ] = "grelmicro_circuit_breaker",
        auto_migrate: Annotated[
            bool,
            Doc(
                """
                When True (the default), the adapter creates the table
                and SQL functions on `__aenter__`. Set to False when
                the schema is managed by your own migration tool.
                """
            ),
        ] = True,
        cleanup_interval: Annotated[
            float | None,
            Doc(
                """
                Period in seconds between sweeps that delete circuits
                nobody has called for a day. Defaults to one hour. Pass
                `None` to disable the sweep, which leaves a dynamic key
                set to grow without bound.

                Each sweep deletes a bounded number of rows and skips
                any circuit a call is currently using, so it stays off
                the admission path.
                """
            ),
        ] = 3600.0,
    ) -> None:
        """Initialize the circuit breaker adapter."""
        if cleanup_interval is not None and cleanup_interval <= 0:
            msg = "cleanup_interval must be positive"
            raise SettingsValidationError(msg)

        if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", table_name):
            msg = f"Table name '{table_name}' is not a valid SQL identifier"
            raise SettingsValidationError(msg)
        _check_long_table_name(
            table_name,
            adapter="PostgresCircuitBreakerAdapter",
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
        self._key_prefix = f"{prefix}{self._KEY_PREFIX}"
        self._table_name = table_name
        self._auto_migrate = auto_migrate
        self._cleanup_interval = cleanup_interval
        self._cleanup_sql = self._SQL_CLEANUP.format(table_name=table_name)
        self._janitor_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._site = call_site()
        self._schema = _Schema()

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

        With `auto_migrate=False`, a table without the `ho_round` column
        warns with `Grelmicro047Warning`. A setup that fails closes the
        provider again when the adapter owns it.
        """
        if self._owns_provider:
            await self._provider.__aenter__()
        self._loop = asyncio.get_running_loop()
        try:
            if self._auto_migrate:
                await self._migrate()
            else:
                await self._check_schema()
        except BaseException as error:
            self._loop = None
            if self._owns_provider:
                await self._provider.__aexit__(
                    type(error), error, error.__traceback__
                )
            raise
        if self._cleanup_interval is not None:
            self._janitor_task = asyncio.create_task(self._janitor_loop())
        return self

    async def _migrate(self) -> None:
        """Install the schema, guarded so replicas do not race.

        `CREATE TABLE IF NOT EXISTS` checks and creates in two steps, so
        two workers starting together can both pass the check and one then
        fails on the row type the table creates. The advisory lock is held
        to the end of the transaction, so the second worker finds the
        table already there.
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
                self._SQL_CREATE_FN_TRY_ACQUIRE,
                self._SQL_CREATE_FN_RECORD_ERROR,
                self._SQL_CREATE_FN_RECORD_SUCCESS,
                self._SQL_CREATE_FN_TRANSITION,
                self._SQL_CREATE_FN_CLEANUP,
                self._SQL_CREATE_FN_GET_STATE,
                *self._SQL_ROUND_FUNCTIONS,
                self._SQL_CREATE_FN_FR_RECORD,
            ):
                await _apply_schema(conn, self._format(sql))
        self._schema.has_round = True
        self._schema.has_window = True

    def _format(self, sql: str) -> str:
        """Return `sql` formatted for this adapter's table."""
        return sql.format(
            table_name=self._table_name,
            lock_namespace=_CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
            remaining=self._SQL_REMAINING.format(**_SQL_TIME),
            try_acquire_round=_round_function(self._table_name, "try_acquire"),
            transition_round=_round_function(self._table_name, "transition"),
            record_error_locked=_round_function(
                self._table_name, "record_error"
            ),
            record_success_locked=_round_function(
                self._table_name, "record_success"
            ),
            closed=_Admission.CLOSED.value,
            probe=_Admission.PROBE.value,
            take_round=self._SQL_TAKE_ROUND.format(
                table_name=self._table_name,
                round_counter=_ROUND_COUNTER,
                **_SQL_TIME,
            ),
            **_SQL_TIME,
        )

    async def _check_schema(self) -> None:
        """Warn once when a schema the app manages misses the round.

        The round needs the `ho_round` column and the `_v3` functions.
        Without both, the adapter calls the `_v2` functions and writes no
        round. A missing table warns nothing.
        """
        table = self._table_name
        (
            exists,
            has_column,
            has_functions,
        ) = await self._provider.client.fetchrow(
            self._SQL_HAS_ROUND,
            table,
            f"{_round_function(table, 'try_acquire')}(text, integer)",
            f"{_round_function(table, 'transition')}(text, text, bigint)",
            f"{_round_function(table, 'record_error')}(text, integer, bigint)",
            f"{_round_function(table, 'record_success')}(text, integer)",
        )
        self._schema.has_round = bool(has_column and has_functions)
        self._schema.has_window = bool(
            await self._provider.client.fetchval(
                self._SQL_HAS_WINDOW,
                table,
                f"{table}_cb_fr_record_v1(text, boolean, integer, integer, "
                "bigint, double precision, integer, bigint, integer)",
            )
        )
        if exists and not self._schema.has_round:
            from grelmicro._deprecation import (  # noqa: PLC0415
                circuit_breaker_round,
            )

            statements = [
                self._SQL_ADD_HO_ROUND.format(table_name=table),
                *(
                    textwrap.dedent(self._format(sql)).strip()
                    for sql in self._SQL_ROUND_FUNCTIONS
                ),
            ]
            circuit_breaker_round(
                adapter=type(self).__name__,
                table=table,
                missing="the `ho_round` column and the `_v3` functions, "
                "which write the round and time a call that waited for the "
                "breaker lock from when it got it",
                sql="\n".join(statements),
            ).warn_at(self._site)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider when owned. External providers are left alone."""
        self._loop = None
        if self._janitor_task is not None:
            self._janitor_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._janitor_task
            self._janitor_task = None
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    async def _janitor_loop(self) -> None:
        """Sweep expired circuits on an interval until the adapter closes.

        The interval is jittered so replicas sharing one database do not
        all sweep at the same instant. The first sweep runs shortly
        after startup, so a short-lived worker still reclaims something.
        """
        interval = self._cleanup_interval or 0.0
        delay = min(_CLEANUP_FIRST_DELAY, interval)
        while True:
            await sleep(jittered_interval(delay, _CLEANUP_JITTER))
            delay = interval
            try:
                await self._provider.client.execute(
                    self._cleanup_sql, _IDLE_TTL_US, _CLEANUP_LIMIT
                )
            except Exception:
                logger.warning(
                    "Circuit breaker cleanup sweep failed", exc_info=True
                )

    def bind(
        self,
        *,
        name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
    ) -> CircuitBreakerStrategy:
        """Build a strategy for the named breaker and config.

        Dispatches on the `config.kind` discriminator.

        Raises:
            SettingsValidationError: If `config` is failure-rate and the
                schema, which the app manages with `auto_migrate=False`,
                has no `fr_window` column or no failure-rate function.
        """
        if config.kind == "consecutive_count":
            return _PostgresConsecutiveCountStrategy(
                pool=self._provider.client,
                name=f"{self._key_prefix}{_storable_key(name)}",
                table_name=self._table_name,
                config=config,
                schema=self._schema,
            )
        if config.kind == "failure_rate":
            if not self._schema.has_window:
                statements = (
                    self._SQL_ADD_FR_WINDOW.format(table_name=self._table_name),
                    textwrap.dedent(
                        self._format(self._SQL_CREATE_FN_FR_RECORD)
                    ).strip(),
                )
                msg = (
                    f"CircuitBreaker({name!r}) runs the failure-rate "
                    f"algorithm, which needs the `fr_window` column and the "
                    f"function {self._table_name}_cb_fr_record_v1. Run this "
                    f"SQL and start again, or set `auto_migrate=True`:\n"
                    + "\n".join(statements)
                )
                raise SettingsValidationError(msg)
            return _PostgresFailureRateStrategy(
                pool=self._provider.client,
                name=f"{self._key_prefix}{_storable_key(name)}",
                table_name=self._table_name,
                config=config,
                schema=self._schema,
            )
        msg = f"Unsupported circuit breaker algorithm: {config.kind!r}"
        raise NotImplementedError(msg)


class _PostgresConsecutiveCountStrategy(_RoundAwareStrategy):
    """Postgres consecutive-count strategy.

    Mirrors the Redis adapter's semantics. Each method calls a PL/pgSQL
    function that holds `pg_advisory_xact_lock` for the breaker name, so
    the read, the counter update, and any state transition apply
    atomically across replicas.

    The lock lasts until the statement's transaction ends. Admission
    reads the state back in the same statement, under that lock, to tell
    a probe from any other call. An outcome takes the lock, reads the
    state, and records only when the call's round is still the current
    one, all in one statement.
    """

    _SQL_ADMIT = """
        SELECT a.admitted, s.r_state
            FROM (
                SELECT {function}($1, $2) AS admitted,
                    $1::text AS name
                OFFSET 0
            ) a
            CROSS JOIN LATERAL {table_name}_cb_get_state_v2(a.name) s;
    """
    _SQL_RECORD_IN_ROUND = """
        WITH current AS MATERIALIZED (
            SELECT l.name, s.*
                FROM (
                    SELECT pg_advisory_xact_lock(
                            hashtextextended($1, {lock_namespace})
                        ) AS held,
                        $1::text AS name
                    OFFSET 0
                ) l
                CROSS JOIN LATERAL {table_name}_cb_get_state_v2(l.name) s
        ), checked AS MATERIALIZED (
            SELECT current.*,
                ($2::int = {probe}) <> (current.r_state = 'HALF_OPEN')
                    AS outside
            FROM current
        )
        SELECT r.* FROM checked
            CROSS JOIN LATERAL {record} r
            WHERE NOT checked.outside
        UNION ALL
        SELECT checked.r_state, checked.r_cerr, checked.r_csucc,
                checked.r_opened_at, checked.r_retry_after
            FROM checked
            WHERE checked.outside;
    """
    """Record an outcome only while the round that admitted the call lasts.

    `$2` is the call's admission. The lock is taken before the state is
    read, and the record function takes it again in the same
    transaction, so no other call changes the state in between.
    """
    _SQL_RECORD_ERROR = (
        "SELECT * FROM {table_name}_cb_record_error_v2($1, $2, $3::bigint);"
    )
    _SQL_RECORD_SUCCESS = (
        "SELECT * FROM {table_name}_cb_record_success_v2($1, $2);"
    )
    _SQL_RECORD_ERROR_LOCKED = "SELECT * FROM {function}($1, $2, $3::bigint);"
    _SQL_RECORD_SUCCESS_LOCKED = "SELECT * FROM {function}($1, $2);"
    _SQL_ABANDON = """
        UPDATE {table_name}
            SET ho_admit = ho_admit - 1,
                updated_at = EXTRACT(EPOCH FROM clock_timestamp())
            WHERE name = $1 AND state = 'HALF_OPEN' AND ho_admit > 0;
    """
    _SQL_TRANSITION = "SELECT {function}($1, $2, $3::bigint);"
    _SQL_GET_STATE = "SELECT * FROM {table_name}_cb_get_state_v2($1);"

    def __init__(
        self,
        *,
        pool: Pool,
        name: str,
        table_name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
        schema: _Schema,
    ) -> None:
        """Bind the strategy to the breaker's name and config.

        The cool-down is passed to the functions in whole microseconds.
        `schema` tells whether the `_v3` functions can run, once the adapter
        opened.
        """
        self._pool = pool
        self._name = name
        if config.kind == "consecutive_count":
            self._error_threshold = config.error_threshold
        self._success_threshold = config.success_threshold
        self._reset_timeout_us = microseconds(config.reset_timeout)
        self._half_open_capacity = config.half_open_capacity
        self._record_error_sql = self._SQL_RECORD_ERROR.format(
            table_name=table_name
        )
        self._record_success_sql = self._SQL_RECORD_SUCCESS.format(
            table_name=table_name
        )
        self._record_error_locked_sql = self._SQL_RECORD_ERROR_LOCKED.format(
            function=_round_function(table_name, "record_error")
        )
        self._record_success_locked_sql = (
            self._SQL_RECORD_SUCCESS_LOCKED.format(
                function=_round_function(table_name, "record_success")
            )
        )
        self._abandon_sql = self._SQL_ABANDON.format(table_name=table_name)
        self._schema = schema
        self._transition_sql, self._transition_round_sql = (
            self._SQL_TRANSITION.format(function=function)
            for function in (
                f"{table_name}_cb_transition_v2",
                _round_function(table_name, "transition"),
            )
        )
        self._get_state_sql = self._SQL_GET_STATE.format(table_name=table_name)
        self._admit_sql, self._admit_round_sql = (
            self._SQL_ADMIT.format(table_name=table_name, function=function)
            for function in (
                f"{table_name}_cb_try_acquire_v2",
                _round_function(table_name, "try_acquire"),
            )
        )
        self._success_in_round_sql, self._error_in_round_sql = (
            self._SQL_RECORD_IN_ROUND.format(
                table_name=table_name,
                lock_namespace=_CIRCUIT_BREAKER_ADVISORY_NAMESPACE,
                probe=_Admission.PROBE.value,
                record=record.format(table_name=table_name),
            )
            for record in (
                "{table_name}_cb_record_success_v2(checked.name, $3)",
                "{table_name}_cb_record_error_v2(checked.name, $3, $4::bigint)",
            )
        )

    async def _admit(self) -> _Admission:
        """Atomic admission via a PL/pgSQL function."""
        row = await self._pool.fetchrow(
            self._admit_round_sql
            if self._schema.has_round
            else self._admit_sql,
            self._name,
            self._half_open_capacity,
        )
        if not row["admitted"]:
            return _Admission.REFUSED
        if row["r_state"] == CircuitBreakerState.HALF_OPEN:
            return _Admission.PROBE
        return _Admission.CLOSED

    async def _give_back(self, admission: _Admission) -> None:
        """Give back a probe slot the call never used."""
        if admission is _Admission.CLOSED:
            return
        await self._pool.execute(self._abandon_sql, self._name)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Atomic outcome record with conditional state transition."""
        if admission is not _Admission.UNKNOWN:
            if success:
                row = await self._pool.fetchrow(
                    self._success_in_round_sql,
                    self._name,
                    admission.value,
                    self._success_threshold,
                )
            else:
                row = await self._pool.fetchrow(
                    self._error_in_round_sql,
                    self._name,
                    admission.value,
                    self._error_threshold,
                    self._reset_timeout_us,
                )
            return self._unpack(row)
        if success:
            row = await self._pool.fetchrow(
                self._record_success_locked_sql
                if self._schema.has_round
                else self._record_success_sql,
                self._name,
                self._success_threshold,
            )
        else:
            row = await self._pool.fetchrow(
                self._record_error_locked_sql
                if self._schema.has_round
                else self._record_error_sql,
                self._name,
                self._error_threshold,
                self._reset_timeout_us,
            )
        return self._unpack(row)

    async def transition(
        self,
        *,
        desired: CircuitBreakerState,
        cool_down: timedelta | None = None,
    ) -> None:
        """Manual transition. Last-write-wins."""
        await self._pool.execute(
            self._transition_round_sql
            if self._schema.has_round
            else self._transition_sql,
            self._name,
            desired.value,
            microseconds(cool_down)
            if cool_down is not None
            else self._reset_timeout_us,
        )

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        """Read the current snapshot."""
        row = await self._pool.fetchrow(self._get_state_sql, self._name)
        return self._unpack(row)

    @staticmethod
    def _unpack(row: Any) -> CircuitBreakerSnapshot:  # noqa: ANN401
        return CircuitBreakerSnapshot(
            state=CircuitBreakerState(row["r_state"]),
            opened_at=float(row["r_opened_at"]),
            consecutive_error_count=int(row["r_cerr"]),
            consecutive_success_count=int(row["r_csucc"]),
            retry_after=float(row["r_retry_after"]),
        )


class _PostgresFailureRateStrategy(_PostgresConsecutiveCountStrategy):
    """Postgres failure-rate strategy.

    Admits, gives back, transitions and reads through the same functions
    as the consecutive-count strategy, on the same row. An outcome calls
    `_cb_fr_record_v1`, which holds the breaker's advisory lock, checks
    the call's round, and updates the row and its `fr_window` in one
    statement. Every close deletes the row, so the window starts empty
    again.
    """

    _SQL_RECORD = (
        "SELECT * FROM {table_name}_cb_fr_record_v1("
        "$1, $2, $3, $4, $5::bigint, $6::double precision, $7, "
        "$8::bigint, $9);"
    )

    def __init__(
        self,
        *,
        pool: Pool,
        name: str,
        table_name: str,
        config: FailureRateConfig,
        schema: _Schema,
    ) -> None:
        """Bind the strategy and plan the window's buckets once."""
        super().__init__(
            pool=pool,
            name=name,
            table_name=table_name,
            config=config,
            schema=schema,
        )
        self._failure_rate = config.failure_rate
        self._minimum_calls = config.minimum_calls
        from grelmicro.resilience.circuitbreaker import (  # noqa: PLC0415 - only a failure-rate breaker needs it
            _window,
        )

        self._buckets, self._width_us = _window.plan(config.window)
        self._record_sql = self._SQL_RECORD.format(table_name=table_name)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Atomic outcome record with conditional state transition."""
        row = await self._pool.fetchrow(
            self._record_sql,
            self._name,
            not success,
            admission.value,
            self._success_threshold,
            self._reset_timeout_us,
            self._failure_rate,
            self._minimum_calls,
            self._width_us,
            self._buckets,
        )
        return self._unpack(row)


class _Schema:
    """What an adapter found in its database when it opened."""

    __slots__ = ("has_round", "has_window")

    def __init__(self) -> None:
        self.has_round = False
        """Whether the table has `ho_round` and the `_v3` functions exist."""
        self.has_window = False
        """Whether the table has `fr_window` and the failure-rate function exists."""
