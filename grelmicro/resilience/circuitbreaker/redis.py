"""Redis circuit-breaker adapter."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self

from typing_extensions import Doc

from grelmicro._duration import SECOND, microseconds, round_up
from grelmicro.providers.redis import RedisProvider, store_prefix
from grelmicro.resilience._protocol import (
    CircuitBreakerBackend,
    CircuitBreakerSnapshot,
    CircuitBreakerStrategy,
    _Admission,
    _RoundAwareStrategy,
)
from grelmicro.resilience.circuitbreaker import (
    CircuitBreakerState,
    _resolve_state_ttl,
)

if TYPE_CHECKING:
    from datetime import timedelta
    from types import TracebackType

    from redis.asyncio import Redis

    from grelmicro.resilience.circuitbreaker.consecutive_count import (
        ConsecutiveCountConfig,
    )
    from grelmicro.resilience.circuitbreaker.failure_rate import (
        FailureRateConfig,
    )
    from grelmicro.types import BackendScope


class RedisCircuitBreakerAdapter(CircuitBreakerBackend):
    """Redis circuit breaker adapter.

    Builds a per-breaker
    [`CircuitBreakerStrategy`][grelmicro.resilience.CircuitBreakerStrategy]
    that stores state in a Redis hash keyed `{prefix}cb:{name}`. All
    admission and counter updates run as atomic Lua scripts so
    concurrent replicas converge to the same state without
    coordination locks.

    Runs the consecutive-count and the failure-rate algorithms. Both keep
    the same hash, so a replica of an earlier release reads a failure-rate
    circuit's state and ignores its window.

    `last_error` and `last_error_time` stay per-replica.

    Example:
    ```python
    from grelmicro import Grelmicro
    from grelmicro.providers.redis import RedisProvider
    from grelmicro.resilience import CircuitBreakerComponent, CircuitBreaker

    redis = RedisProvider("redis://localhost:6379/0")
    micro = Grelmicro(uses=[redis, CircuitBreakerComponent(redis)])
    payments = CircuitBreaker("payments")
    ```

    Read more in the [Circuit Breaker](../resilience/circuit-breaker.md) docs.
    """

    scope: ClassVar[BackendScope] = "cluster"
    """State is shared by every process that connects to it."""

    is_shared: ClassVar[bool] = True

    _KEY_PREFIX = "cb:"

    def __init__(
        self,
        *,
        provider: Annotated[
            RedisProvider | None,
            Doc(
                """
                A pre-built `RedisProvider`. When set, the adapter
                borrows the provider's client and does not manage
                its lifecycle.
                """
            ),
        ] = None,
        env_prefix: Annotated[
            str,
            Doc(
                """
                Environment variable prefix used by the implicit
                `RedisProvider` when `provider` is not set. Defaults
                to `REDIS_`.
                """
            ),
        ] = "REDIS_",
        prefix: Annotated[
            str,
            Doc(
                """
                Prefix for every Redis key the adapter writes, after
                the provider's `prefix`. Use it to avoid collisions with
                other consumers of the same Redis database.
                """
            ),
        ] = "",
    ) -> None:
        """Initialize the circuit breaker adapter."""
        if provider is None:
            self._provider = RedisProvider(env_prefix=env_prefix)
            self._owns_provider = True
        else:
            self._provider = provider
            self._owns_provider = False
        self._env_prefix = env_prefix
        self._prefix = prefix
        self._bound_prefix: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def provider(self) -> RedisProvider:
        """The bound `RedisProvider`."""
        return self._provider

    def _rebind_provider(self, provider: RedisProvider) -> None:
        """Swap the underlying provider (used by `Grelmicro` for sharing)."""
        self._provider = provider
        self._owns_provider = False
        self._bound_prefix = None

    @property
    def _key_prefix(self) -> str:
        """Return the prefix of every breaker key on the current provider.

        Computed on first use and kept until the provider changes, so
        building the adapter never reads the provider.
        """
        if self._bound_prefix is None:
            self._bound_prefix = f"{store_prefix(self._provider, self._prefix)}{self._KEY_PREFIX}"
        return self._bound_prefix

    async def __aenter__(self) -> Self:
        """Open the circuit breaker adapter."""
        if self._owns_provider:
            await self._provider.__aenter__()
        self._loop = asyncio.get_running_loop()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the circuit breaker adapter."""
        self._loop = None
        if self._owns_provider:
            await self._provider.__aexit__(exc_type, exc_value, traceback)

    def bind(
        self,
        *,
        name: str,
        config: ConsecutiveCountConfig | FailureRateConfig,
    ) -> CircuitBreakerStrategy:
        """Build a strategy for the named breaker and config.

        Dispatches on the `config.kind` discriminator.
        """
        if config.kind == "consecutive_count":
            return _RedisConsecutiveCountStrategy(
                client=self._provider.client,
                key=f"{self._key_prefix}{name}",
                config=config,
            )
        if config.kind == "failure_rate":
            return _RedisFailureRateStrategy(
                client=self._provider.client,
                key=f"{self._key_prefix}{name}",
                config=config,
            )
        msg = f"Unsupported circuit breaker algorithm: {config.kind!r}"
        raise NotImplementedError(msg)


class _RedisConsecutiveCountStrategy(_RoundAwareStrategy):
    """Redis consecutive-count strategy.

    Stores state in a Redis hash:

    - `state` - one of `CLOSED`, `OPEN`, `HALF_OPEN`, `FORCED_OPEN`,
      `FORCED_CLOSED`.
    - `opened_at` - Redis-server epoch seconds when the breaker
      entered OPEN, to the microsecond. Absent or `0` otherwise.
    - `cool_down` - seconds the breaker should stay OPEN before
      transitioning to HALF_OPEN, to the microsecond.
    - `cerr` - consecutive error count.
    - `csucc` - consecutive success count.
    - `ho_admit` - probes admitted while in HALF_OPEN. Reset on every
      state transition.
    - `ho_round` - number of the last half-open round, larger for each
      new round, and never below the Redis server clock in microseconds.
      A close keeps it, alone in the hash, which reads as `CLOSED`.

    The scripts read both times back in whole microseconds and compare
    them with the Redis server clock in whole microseconds.

    Admission answers 0 when refused, 1 outside a probe round and 2 for
    a probe. The outcome scripts take that answer as an optional fourth
    argument and leave the hash alone once the call's round has ended.
    """

    _LUA_TIME = """
        local function now_us()
            local now_pair = redis.call("TIME")
            return tonumber(now_pair[1]) * 1000000 + tonumber(now_pair[2])
        end

        local function to_us(seconds, default_us)
            local value = tonumber(seconds)
            if value == nil then return default_us end
            return math.floor(value * 1000000 + 0.5)
        end

        local function to_seconds(us)
            return string.format("%.6f", us / 1000000)
        end

        local function next_round(key)
            -- Past the stored round, which a close keeps, and never below
            -- the clock.
            local previous = tonumber(redis.call("HGET", key, "ho_round")) or 0
            return string.format("%d", math.max(previous + 1, now_us()))
        end

        local function close(key, ttl)
            -- A closed circuit with cleared counters is what a missing key
            -- already means. Only the round is kept, so the next round is
            -- past it, and a hash with no state reads as CLOSED.
            local round = redis.call("HGET", key, "ho_round")
            redis.call("DEL", key)
            if round then
                redis.call("HSET", key, "ho_round", round)
                redis.call("EXPIRE", key, ttl)
            end
        end

        local function outside_its_round(admission, state)
            -- A probe belongs to a half-open circuit, any other call to
            -- a circuit that is not. Without an admission, it counts.
            if admission == 2 then return state ~= "HALF_OPEN" end
            if admission == 1 then return state == "HALF_OPEN" end
            return false
        end

        local function counters(key, state, opened_us)
            local stored = redis.call("HMGET", key, "cerr", "csucc")
            return {
                state, tonumber(stored[1]) or 0, tonumber(stored[2]) or 0,
                to_seconds(opened_us), "0"
            }
        end

        local function remaining(state, opened_us, cool_us)
            -- Seconds an OPEN circuit still has to wait out, on the Redis
            -- server clock that stamped `opened_at`.
            if state ~= "OPEN" then return "0" end
            local left = opened_us + cool_us - now_us()
            if left < 0 then return "0" end
            return to_seconds(left)
        end
    """
    """Lua helpers that read and write every time in whole microseconds."""

    _LUA_ABANDON = """
        local key = KEYS[1]
        local state = redis.call("HGET", key, "state")
        if state ~= "HALF_OPEN" then
            return 0
        end
        local ho_admit = tonumber(redis.call("HGET", key, "ho_admit")) or 0
        if ho_admit > 0 then
            redis.call("HINCRBY", key, "ho_admit", -1)
        end
        return 1
    """

    _LUA_TRY_ACQUIRE = (
        _LUA_TIME
        + """
        local key = KEYS[1]
        local capacity = tonumber(ARGV[1])
        local reset_us = tonumber(ARGV[2])
        local ttl = tonumber(ARGV[3])

        local stored = redis.call(
            "HMGET", key, "state", "opened_at", "ho_admit", "cool_down"
        )
        local state = stored[1]
        if state == false then state = "CLOSED" end
        local ho_admit = tonumber(stored[3]) or 0

        if state == "FORCED_CLOSED" or state == "CLOSED" then
            return 1
        end

        if state == "FORCED_OPEN" then
            return 0
        end

        if state == "OPEN" then
            local opened_us = to_us(stored[2], 0)
            local cool_us = to_us(stored[4], reset_us)
            if now_us() >= opened_us + cool_us then
                state = "HALF_OPEN"
                ho_admit = 0
                redis.call(
                    "HSET", key,
                    "state", state, "cerr", 0, "csucc", 0, "ho_admit", 0,
                    "ho_round", next_round(key)
                )
                redis.call("HDEL", key, "opened_at", "cool_down")
                redis.call("EXPIRE", key, ttl)
            else
                return 0
            end
        end

        if state == "HALF_OPEN" then
            if ho_admit < capacity then
                redis.call("HINCRBY", key, "ho_admit", 1)
                redis.call("EXPIRE", key, ttl)
                return 2
            end
            return 0
        end

        return 0
    """
    )

    _LUA_RECORD_ERROR = (
        _LUA_TIME
        + """
        local key = KEYS[1]
        local threshold = tonumber(ARGV[1])
        local reset_us = tonumber(ARGV[2])
        local ttl = tonumber(ARGV[3])
        local admission = tonumber(ARGV[4])

        local stored = redis.call("HMGET", key, "state", "opened_at", "cool_down")
        local state = stored[1]
        if state == false then state = "CLOSED" end
        local opened_us = to_us(stored[2], 0)
        local cool_us = to_us(stored[3], reset_us)

        if state == "FORCED_OPEN" or state == "FORCED_CLOSED" or state == "OPEN" then
            return {
                state, 0, 0, to_seconds(opened_us),
                remaining(state, opened_us, cool_us)
            }
        end

        if outside_its_round(admission, state) then
            return counters(key, state, opened_us)
        end

        local cerr = redis.call("HINCRBY", key, "cerr", 1)
        redis.call("HSET", key, "csucc", 0)

        if state == "HALF_OPEN" then
            local ho_admit = tonumber(redis.call("HGET", key, "ho_admit")) or 0
            if ho_admit > 0 then
                redis.call("HINCRBY", key, "ho_admit", -1)
            end
        end

        if cerr >= threshold then
            local opened_at = to_seconds(now_us())
            local cool_down = to_seconds(reset_us)
            redis.call(
                "HSET", key,
                "state", "OPEN", "opened_at", opened_at,
                "cool_down", cool_down,
                "cerr", 0, "csucc", 0, "ho_admit", 0
            )
            redis.call("EXPIRE", key, ttl)
            return {"OPEN", 0, 0, opened_at, cool_down}
        end

        redis.call("EXPIRE", key, ttl)
        return {state, cerr, 0, to_seconds(opened_us), "0"}
    """
    )

    _LUA_RECORD_SUCCESS = (
        _LUA_TIME
        + """
        local key = KEYS[1]
        local threshold = tonumber(ARGV[1])
        local reset_us = tonumber(ARGV[2])
        local ttl = tonumber(ARGV[3])
        local admission = tonumber(ARGV[4])

        local stored = redis.call("HMGET", key, "state", "opened_at", "cool_down")
        local state = stored[1]
        if state == false then state = "CLOSED" end
        local opened_us = to_us(stored[2], 0)
        local cool_us = to_us(stored[3], reset_us)

        if state == "FORCED_OPEN" or state == "FORCED_CLOSED" or state == "OPEN" then
            return {
                state, 0, 0, to_seconds(opened_us),
                remaining(state, opened_us, cool_us)
            }
        end

        if outside_its_round(admission, state) then
            return counters(key, state, opened_us)
        end

        local csucc = redis.call("HINCRBY", key, "csucc", 1)
        redis.call("HSET", key, "cerr", 0)

        if state == "HALF_OPEN" then
            local ho_admit = tonumber(redis.call("HGET", key, "ho_admit")) or 0
            if ho_admit > 0 then
                redis.call("HINCRBY", key, "ho_admit", -1)
            end
        end

        if state == "HALF_OPEN" and csucc >= threshold then
            close(key, ttl)
            return {"CLOSED", 0, 0, "0", "0"}
        end

        redis.call("EXPIRE", key, ttl)
        return {state, 0, csucc, to_seconds(opened_us), "0"}
    """
    )

    _LUA_TRANSITION = (
        _LUA_TIME
        + """
        local key = KEYS[1]
        local desired = ARGV[1]
        local cool_us = tonumber(ARGV[2])
        local ttl = tonumber(ARGV[3])

        if desired == "CLOSED" then
            close(key, ttl)
            return
        end

        if desired == "OPEN" then
            redis.call(
                "HSET", key,
                "state", desired, "opened_at", to_seconds(now_us()),
                "cool_down", to_seconds(cool_us),
                "cerr", 0, "csucc", 0, "ho_admit", 0
            )
        else
            if desired == "HALF_OPEN" then
                redis.call("HSET", key, "ho_round", next_round(key))
            end
            redis.call(
                "HSET", key,
                "state", desired, "cerr", 0, "csucc", 0, "ho_admit", 0
            )
            redis.call("HDEL", key, "opened_at", "cool_down")
        end

        if desired == "FORCED_OPEN" or desired == "FORCED_CLOSED" then
            -- An operator holds a forced state until an explicit reset,
            -- so no lifetime may release it.
            redis.call("PERSIST", key)
        else
            redis.call("EXPIRE", key, ttl)
        end
    """
    )

    _LUA_GET_STATE = (
        _LUA_TIME
        + """
        local key = KEYS[1]
        local reset_us = tonumber(ARGV[1])
        local stored = redis.call(
            "HMGET", key, "state", "cerr", "csucc", "opened_at", "cool_down"
        )
        local state = stored[1]
        if state == false then state = "CLOSED" end
        local cerr = tonumber(stored[2]) or 0
        local csucc = tonumber(stored[3]) or 0
        local opened_us = to_us(stored[4], 0)
        local cool_us = to_us(stored[5], reset_us)
        return {
            state, cerr, csucc, to_seconds(opened_us),
            remaining(state, opened_us, cool_us)
        }
    """
    )

    def __init__(
        self,
        *,
        client: Redis,
        key: str,
        config: ConsecutiveCountConfig,
    ) -> None:
        """Bind the strategy to the breaker's key and config.

        The cool-down is passed to the scripts in whole microseconds, and
        its lifetime in whole seconds, rounded up.
        """
        self._client = client
        self._key = key
        self._error_threshold = config.error_threshold
        self._success_threshold = config.success_threshold
        self._reset_timeout_us = microseconds(config.reset_timeout)
        self._half_open_capacity = config.half_open_capacity
        self._ttl_seconds = _lifetime_seconds(config.reset_timeout)
        self._lua_try_acquire = client.register_script(self._LUA_TRY_ACQUIRE)
        self._lua_record_error = client.register_script(self._LUA_RECORD_ERROR)
        self._lua_record_success = client.register_script(
            self._LUA_RECORD_SUCCESS
        )
        self._lua_transition = client.register_script(self._LUA_TRANSITION)
        self._lua_get_state = client.register_script(self._LUA_GET_STATE)
        self._lua_abandon = client.register_script(self._LUA_ABANDON)

    async def _admit(self) -> _Admission:
        """Atomic admission via Lua."""
        result = await self._lua_try_acquire(
            keys=[self._key],
            args=[
                self._half_open_capacity,
                self._reset_timeout_us,
                self._ttl_seconds,
            ],
            client=self._client,
        )
        return _Admission(int(result))

    async def _give_back(self, admission: _Admission) -> None:
        """Give back a probe slot the call never used."""
        if admission is _Admission.CLOSED:
            return
        await self._lua_abandon(keys=[self._key], client=self._client)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Atomic outcome record with conditional state transition."""
        if success:
            result: list[Any] = await self._lua_record_success(
                keys=[self._key],
                args=[
                    self._success_threshold,
                    self._reset_timeout_us,
                    self._ttl_seconds,
                    admission.value,
                ],
                client=self._client,
            )
        else:
            result = await self._lua_record_error(
                keys=[self._key],
                args=[
                    self._error_threshold,
                    self._reset_timeout_us,
                    self._ttl_seconds,
                    admission.value,
                ],
                client=self._client,
            )
        return self._unpack(result)

    async def transition(
        self,
        *,
        desired: CircuitBreakerState,
        cool_down: timedelta | None = None,
    ) -> None:
        """Manual transition. Last-write-wins.

        A custom `cool_down` gets the lifetime that cool-down needs, so
        the key outlives it.
        """
        if cool_down is None:
            cool_down_us, ttl_seconds = (
                self._reset_timeout_us,
                self._ttl_seconds,
            )
        else:
            cool_down_us = microseconds(cool_down)
            ttl_seconds = _lifetime_seconds(cool_down)
        await self._lua_transition(
            keys=[self._key],
            args=[desired.value, cool_down_us, ttl_seconds],
            client=self._client,
        )

    async def get_snapshot(self) -> CircuitBreakerSnapshot:
        """Read the current snapshot."""
        result: list[Any] = await self._lua_get_state(
            keys=[self._key],
            args=[self._reset_timeout_us],
            client=self._client,
        )
        return self._unpack(result)

    @staticmethod
    def _unpack(result: list[Any]) -> CircuitBreakerSnapshot:
        state_raw = result[0]
        if isinstance(state_raw, bytes):  # pragma: no branch
            state_raw = state_raw.decode()
        return CircuitBreakerSnapshot(
            state=CircuitBreakerState(state_raw),
            opened_at=float(result[3]),
            consecutive_error_count=int(result[1]),
            consecutive_success_count=int(result[2]),
            retry_after=float(result[4]),
        )


class _RedisFailureRateStrategy(_RedisConsecutiveCountStrategy):
    """Redis failure-rate strategy.

    Admits, gives back, transitions and reads as the consecutive-count
    strategy does, on the same hash. An outcome runs its own script,
    which adds one field:

    - `fr_window` - the recent outcomes of a closed circuit, as integers
      joined by commas: the bucket width in microseconds, then one
      `bucket,calls,failures` triple per bucket, oldest first. Every
      close deletes the hash, so the window starts empty again.

    Buckets are counted on the Redis server clock.
    """

    _LUA_RECORD = (
        _RedisConsecutiveCountStrategy._LUA_TIME  # noqa: SLF001
        + """
        local key = KEYS[1]
        local failed = tonumber(ARGV[1]) == 1
        local threshold = tonumber(ARGV[2])
        local reset_us = tonumber(ARGV[3])
        local ttl = tonumber(ARGV[4])
        local admission = tonumber(ARGV[5])
        local rate = tonumber(ARGV[6])
        local minimum = tonumber(ARGV[7])
        local width_us = tonumber(ARGV[8])
        local buckets = tonumber(ARGV[9])

        local stored = redis.call(
            "HMGET", key, "state", "opened_at", "cool_down", "ho_admit",
            "fr_window"
        )
        local state = stored[1]
        if state == false then state = "CLOSED" end
        local opened_us = to_us(stored[2], 0)
        local cool_us = to_us(stored[3], reset_us)

        if state == "FORCED_OPEN" or state == "FORCED_CLOSED" or state == "OPEN" then
            return {
                state, 0, 0, to_seconds(opened_us),
                remaining(state, opened_us, cool_us)
            }
        end

        if outside_its_round(admission, state) then
            return counters(key, state, opened_us)
        end

        local function open_circuit()
            local opened_at = to_seconds(now_us())
            local cool_down = to_seconds(reset_us)
            redis.call(
                "HSET", key,
                "state", "OPEN", "opened_at", opened_at,
                "cool_down", cool_down,
                "cerr", 0, "csucc", 0, "ho_admit", 0
            )
            redis.call("HDEL", key, "fr_window")
            redis.call("EXPIRE", key, ttl)
            return {"OPEN", 0, 0, opened_at, cool_down}
        end

        if state == "HALF_OPEN" then
            if (tonumber(stored[4]) or 0) > 0 then
                redis.call("HINCRBY", key, "ho_admit", -1)
            end
            if failed then
                return open_circuit()
            end
            local csucc = redis.call("HINCRBY", key, "csucc", 1)
            redis.call("HSET", key, "cerr", 0)
            if csucc >= threshold then
                close(key, ttl)
                return {"CLOSED", 0, 0, "0", "0"}
            end
            redis.call("EXPIRE", key, ttl)
            return {state, 0, csucc, to_seconds(opened_us), "0"}
        end

        local bucket = math.floor(now_us() / width_us)
        local values = {}
        if stored[5] then
            for value in string.gmatch(stored[5], "[^,]+") do
                values[#values + 1] = tonumber(value)
            end
        end
        local kept = {}
        if #values >= 4 and #values % 3 == 1 and values[1] == width_us then
            -- A clock that steps back adds to the newest bucket.
            bucket = math.max(bucket, values[#values - 2])
            for at = 2, #values, 3 do
                if values[at] > bucket - buckets then
                    kept[#kept + 1] = values[at]
                    kept[#kept + 1] = values[at + 1]
                    kept[#kept + 1] = values[at + 2]
                end
            end
        end
        local failure = 0
        if failed then failure = 1 end
        if #kept > 0 and kept[#kept - 2] == bucket then
            kept[#kept - 1] = kept[#kept - 1] + 1
            kept[#kept] = kept[#kept] + failure
        else
            kept[#kept + 1] = bucket
            kept[#kept + 1] = 1
            kept[#kept + 1] = failure
        end

        local calls, failures = 0, 0
        local out = {string.format("%d", width_us)}
        for at = 1, #kept, 3 do
            calls = calls + kept[at + 1]
            failures = failures + kept[at + 2]
            out[#out + 1] = string.format(
                "%d,%d,%d", kept[at], kept[at + 1], kept[at + 2]
            )
        end
        if calls >= minimum and failures / calls >= rate then
            return open_circuit()
        end
        redis.call("HSET", key, "fr_window", table.concat(out, ","))
        redis.call("EXPIRE", key, ttl)
        return {state, 0, 0, to_seconds(opened_us), "0"}
    """
    )
    """Record one outcome of a failure-rate circuit and apply any transition."""

    def __init__(
        self,
        *,
        client: Redis,
        key: str,
        config: FailureRateConfig,
    ) -> None:
        """Bind the strategy to the breaker's key and config.

        Times reach the scripts in whole microseconds, and the lifetime
        in whole seconds, rounded up, as for consecutive-count.
        """
        self._client = client
        self._key = key
        self._success_threshold = config.success_threshold
        self._reset_timeout_us = microseconds(config.reset_timeout)
        self._half_open_capacity = config.half_open_capacity
        self._ttl_seconds = _lifetime_seconds(config.reset_timeout)
        self._failure_rate = config.failure_rate
        self._minimum_calls = config.minimum_calls
        from grelmicro.resilience.circuitbreaker import (  # noqa: PLC0415 - only a failure-rate breaker needs it
            _window,
        )

        self._buckets, self._width_us = _window.plan(config.window)
        self._lua_try_acquire = client.register_script(self._LUA_TRY_ACQUIRE)
        self._lua_record = client.register_script(self._LUA_RECORD)
        self._lua_transition = client.register_script(self._LUA_TRANSITION)
        self._lua_get_state = client.register_script(self._LUA_GET_STATE)
        self._lua_abandon = client.register_script(self._LUA_ABANDON)

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Atomic outcome record with conditional state transition."""
        result: list[Any] = await self._lua_record(
            keys=[self._key],
            args=[
                0 if success else 1,
                self._success_threshold,
                self._reset_timeout_us,
                self._ttl_seconds,
                admission.value,
                repr(self._failure_rate),
                self._minimum_calls,
                self._width_us,
                self._buckets,
            ],
            client=self._client,
        )
        return self._unpack(result)


def _lifetime_seconds(cool_down: timedelta) -> int:
    """Return the key lifetime for `cool_down` in whole seconds, rounded up."""
    return round_up(_resolve_state_ttl(cool_down), SECOND)
