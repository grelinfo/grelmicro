"""Stored functions as grelmicro 0.45.9 installs them, for the default tables.

A replica on 0.45.9 installs these at start with `CREATE OR REPLACE`,
also during a rolling deploy or a rollback. A release may keep one of
these names only with the same body.
"""

# ruff: noqa: E501 - each statement is kept as 0.45.9 renders it.

RATE_LIMITER = (
    """
        CREATE OR REPLACE FUNCTION grelmicro_rate_limiter_tb_acquire(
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
            v_now TIMESTAMPTZ := clock_timestamp();
            v_tokens DOUBLE PRECISION;
            v_last TIMESTAMPTZ;
            v_new DOUBLE PRECISION;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_key, 7454139572053896301)
            );
            SELECT tokens, updated_at INTO v_tokens, v_last
                FROM grelmicro_rate_limiter WHERE key = p_key;
            IF v_tokens IS NULL THEN
                v_tokens := p_capacity;
                v_last := v_now;
            END IF;
            v_new := LEAST(
                p_capacity,
                v_tokens + EXTRACT(EPOCH FROM (v_now - v_last)) * p_refill_rate
            );
            IF v_new >= p_cost THEN
                INSERT INTO grelmicro_rate_limiter (key, tokens, updated_at)
                VALUES (p_key, v_new - p_cost, v_now)
                ON CONFLICT (key) DO UPDATE
                    SET tokens = EXCLUDED.tokens, updated_at = EXCLUDED.updated_at;
                RETURN QUERY SELECT
                    TRUE,
                    LEAST(FLOOR(v_new - p_cost), 2147483647)::INT,
                    0::double precision,
                    (p_capacity - (v_new - p_cost)) / p_refill_rate;
            ELSE
                INSERT INTO grelmicro_rate_limiter (key, tokens, updated_at)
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
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_rate_limiter_tb_peek(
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
                FROM grelmicro_rate_limiter WHERE key = p_key;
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
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_rate_limiter_gcra_us_acquire(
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
            v_now BIGINT :=
                (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::BIGINT;
            v_tat BIGINT;
            v_gap BIGINT;
            v_reset BIGINT;
            v_diff BIGINT;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_key, 7454139572053896301)
            );
            SELECT tokens::BIGINT INTO v_tat FROM grelmicro_rate_limiter WHERE key = p_key;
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
                INSERT INTO grelmicro_rate_limiter (key, tokens, updated_at)
                VALUES (p_key, v_now + v_reset, clock_timestamp())
                ON CONFLICT (key) DO UPDATE
                    SET tokens = EXCLUDED.tokens, updated_at = EXCLUDED.updated_at;
                RETURN QUERY SELECT
                    TRUE, v_diff / p_emission, 0::BIGINT, v_reset;
            END IF;
        END;
        $$ LANGUAGE plpgsql;
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_rate_limiter_gcra_us_peek(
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
            SELECT tokens::BIGINT INTO v_tat FROM grelmicro_rate_limiter WHERE key = p_key;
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
    """,
)
"""The rate limiter functions of 0.45.9, for `grelmicro_rate_limiter`."""

CIRCUIT_BREAKER = (
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_try_acquire_v2(
            p_name TEXT,
            p_capacity INT
        ) RETURNS BOOLEAN AS $$
        DECLARE
            v_now_us BIGINT := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
            v_state TEXT;
            v_opened_at DOUBLE PRECISION;
            v_cool_down DOUBLE PRECISION;
            v_ho_admit INT;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, 7454129606571026802)
            );
            DELETE FROM grelmicro_circuit_breaker
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND round(updated_at * 1000000)::bigint + GREATEST(86400000000, 10 * round(cool_down * 1000000)::bigint) <= v_now_us;
            SELECT state, opened_at, cool_down, ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM grelmicro_circuit_breaker WHERE name = p_name;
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
                IF v_now_us >= round(v_opened_at * 1000000)::bigint + round(v_cool_down * 1000000)::bigint THEN
                    v_state := 'HALF_OPEN';
                    v_ho_admit := 0;
                    UPDATE grelmicro_circuit_breaker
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
                    UPDATE grelmicro_circuit_breaker
                        SET ho_admit = ho_admit + 1, updated_at = v_now
                        WHERE name = p_name;
                    RETURN TRUE;
                END IF;
                RETURN FALSE;
            END IF;
            RETURN FALSE;
        END;
        $$ LANGUAGE plpgsql;
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_record_error_v2(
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
            v_now_us BIGINT := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, 7454129606571026802)
            );
            DELETE FROM grelmicro_circuit_breaker
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND round(updated_at * 1000000)::bigint + GREATEST(86400000000, 10 * round(cool_down * 1000000)::bigint) <= v_now_us;
            SELECT t.state, t.opened_at, t.cool_down, t.ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM grelmicro_circuit_breaker t WHERE t.name = p_name;
            IF v_state IS NULL THEN
                v_state := 'CLOSED';
                v_opened_at := 0;
                v_cool_down := 0;
                v_ho_admit := 0;
            END IF;
            IF v_state IN ('FORCED_OPEN', 'FORCED_CLOSED', 'OPEN') THEN
                RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                    (CASE WHEN v_state = 'OPEN' THEN GREATEST(0, round(v_opened_at * 1000000)::bigint + round(v_cool_down * 1000000)::bigint - v_now_us) ELSE 0 END / 1000000.0)::double precision;
                RETURN;
            END IF;
            INSERT INTO grelmicro_circuit_breaker (name, state, cerr, csucc, updated_at)
                VALUES (p_name, v_state, 1, 0, v_now)
                ON CONFLICT (name) DO UPDATE
                    SET cerr = grelmicro_circuit_breaker.cerr + 1, csucc = 0,
                        updated_at = v_now
                RETURNING cerr INTO v_cerr;
            IF v_state = 'HALF_OPEN' AND v_ho_admit > 0 THEN
                UPDATE grelmicro_circuit_breaker
                    SET ho_admit = ho_admit - 1, updated_at = v_now
                    WHERE name = p_name;
            END IF;
            IF v_cerr >= p_threshold THEN
                v_cool_down := p_reset_timeout_us / 1000000.0;
                UPDATE grelmicro_circuit_breaker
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
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_record_success_v2(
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
            v_now_us BIGINT := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
            v_now DOUBLE PRECISION := v_now_us / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, 7454129606571026802)
            );
            DELETE FROM grelmicro_circuit_breaker
                WHERE name = p_name
                  AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                  AND round(updated_at * 1000000)::bigint + GREATEST(86400000000, 10 * round(cool_down * 1000000)::bigint) <= v_now_us;
            SELECT t.state, t.opened_at, t.cool_down, t.ho_admit
                INTO v_state, v_opened_at, v_cool_down, v_ho_admit
                FROM grelmicro_circuit_breaker t WHERE t.name = p_name;
            IF v_state IS NULL THEN
                v_state := 'CLOSED';
                v_opened_at := 0;
                v_cool_down := 0;
                v_ho_admit := 0;
            END IF;
            IF v_state IN ('FORCED_OPEN', 'FORCED_CLOSED', 'OPEN') THEN
                RETURN QUERY SELECT v_state, 0, 0, v_opened_at,
                    (CASE WHEN v_state = 'OPEN' THEN GREATEST(0, round(v_opened_at * 1000000)::bigint + round(v_cool_down * 1000000)::bigint - v_now_us) ELSE 0 END / 1000000.0)::double precision;
                RETURN;
            END IF;
            INSERT INTO grelmicro_circuit_breaker (name, state, cerr, csucc, updated_at)
                VALUES (p_name, v_state, 0, 1, v_now)
                ON CONFLICT (name) DO UPDATE
                    SET csucc = LEAST(grelmicro_circuit_breaker.csucc, 2147483646) + 1,
                        cerr = 0,
                        updated_at = v_now
                RETURNING csucc INTO v_csucc;
            IF v_state = 'HALF_OPEN' AND v_ho_admit > 0 THEN
                UPDATE grelmicro_circuit_breaker
                    SET ho_admit = ho_admit - 1, updated_at = v_now
                    WHERE name = p_name;
            END IF;
            IF v_state = 'HALF_OPEN' AND v_csucc >= p_threshold THEN
                -- A closed circuit with cleared counters is what a
                -- missing row already means, so store nothing.
                DELETE FROM grelmicro_circuit_breaker WHERE name = p_name;
                RETURN QUERY SELECT 'CLOSED'::TEXT, 0, 0,
                    0::double precision, 0::double precision;
                RETURN;
            END IF;
            RETURN QUERY SELECT v_state, 0, v_csucc, v_opened_at,
                0::double precision;
        END;
        $$ LANGUAGE plpgsql;
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_transition_v2(
            p_name TEXT,
            p_desired TEXT,
            p_cool_down_us BIGINT
        ) RETURNS VOID AS $$
        DECLARE
            v_now DOUBLE PRECISION := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint / 1000000.0;
        BEGIN
            PERFORM pg_advisory_xact_lock(
                hashtextextended(p_name, 7454129606571026802)
            );
            IF p_desired = 'CLOSED' THEN
                DELETE FROM grelmicro_circuit_breaker WHERE name = p_name;
                RETURN;
            END IF;
            IF p_desired = 'OPEN' THEN
                INSERT INTO grelmicro_circuit_breaker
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
                INSERT INTO grelmicro_circuit_breaker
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
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_cleanup_v2(
            p_idle_us BIGINT,
            p_limit INT
        ) RETURNS INT AS $$
        DECLARE
            v_now_us BIGINT := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
            v_name TEXT;
            v_deleted INT := 0;
        BEGIN
            FOR v_name IN
                SELECT name FROM grelmicro_circuit_breaker
                    WHERE state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                      AND round(updated_at * 1000000)::bigint + GREATEST(p_idle_us, 10 * round(cool_down * 1000000)::bigint) <= v_now_us
                    LIMIT p_limit
            LOOP
                -- Skip any circuit a call is currently mutating, so the
                -- sweep can never delete a row between another
                -- transaction's read and its write.
                IF pg_try_advisory_xact_lock(
                    hashtextextended(v_name, 7454129606571026802)
                ) THEN
                    DELETE FROM grelmicro_circuit_breaker
                        WHERE name = v_name
                          AND state NOT IN ('FORCED_OPEN', 'FORCED_CLOSED')
                          AND round(updated_at * 1000000)::bigint + GREATEST(p_idle_us, 10 * round(cool_down * 1000000)::bigint) <= v_now_us;
                    v_deleted := v_deleted + 1;
                END IF;
            END LOOP;
            RETURN v_deleted;
        END;
        $$ LANGUAGE plpgsql;
    """,
    """
        CREATE OR REPLACE FUNCTION grelmicro_circuit_breaker_cb_get_state_v2(p_name TEXT)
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
            v_now_us BIGINT := (EXTRACT(EPOCH FROM clock_timestamp()) * 1000000)::bigint;
        BEGIN
            SELECT t.state, t.cerr, t.csucc, t.opened_at, t.cool_down
                INTO v_state, v_cerr, v_csucc, v_opened_at, v_cool_down
                FROM grelmicro_circuit_breaker t
                WHERE t.name = p_name
                  AND (
                      t.state IN ('FORCED_OPEN', 'FORCED_CLOSED')
                      OR round(updated_at * 1000000)::bigint + GREATEST(86400000000, 10 * round(cool_down * 1000000)::bigint) > v_now_us
                  );
            IF v_state IS NULL THEN
                RETURN QUERY SELECT 'CLOSED'::TEXT, 0, 0,
                    0::double precision, 0::double precision;
                RETURN;
            END IF;
            RETURN QUERY SELECT v_state, v_cerr, v_csucc, v_opened_at,
                (CASE WHEN v_state = 'OPEN' THEN GREATEST(0, round(v_opened_at * 1000000)::bigint + round(v_cool_down * 1000000)::bigint - v_now_us) ELSE 0 END / 1000000.0)::double precision;
        END;
        $$ LANGUAGE plpgsql;
    """,
)
"""The circuit breaker functions of 0.45.9, for `grelmicro_circuit_breaker`."""
