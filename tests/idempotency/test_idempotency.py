"""Test Idempotency."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from time import monotonic_ns
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from pydantic import BaseModel

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from grelmicro.clock import VirtualClock

from grelmicro import Grelmicro
from grelmicro._config import reconfigurable_instances, reconfigure_all
from grelmicro.cache import Cache
from grelmicro.cache.memory import MemoryCacheAdapter
from grelmicro.cache.serializers import JsonSerializer, PickleSerializer
from grelmicro.cache.sqlite import SQLiteCacheAdapter
from grelmicro.cache.ttl import _CACHE_PREFIX, TTLCache
from grelmicro.coordination import Coordination
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.errors import OutOfContextError, SettingsValidationError
from grelmicro.idempotency import (
    Idempotency,
    IdempotencyConfig,
    IdempotencyConflictError,
    IdempotencyStateError,
    IdempotencyWaitTimeoutError,
    idempotent,
)
from grelmicro.idempotency._idempotency import (
    _RECORD_PREFIX,
    _decode_record,
    _lift_deadline,
)
from grelmicro.providers.sqlite import SQLiteProvider

pytestmark = [pytest.mark.timeout(10)]

EXPECTED_CALLS_2 = 2


class _Response(BaseModel):
    id: int
    ok: bool


@pytest.fixture
def backend() -> MemoryCacheAdapter:
    """Provide an isolated in-memory cache backend."""
    return MemoryCacheAdapter()


@pytest.fixture
def cache(backend: MemoryCacheAdapter) -> TTLCache:
    """Provide a TTLCache bound to the in-memory backend with JSON."""
    return TTLCache(ttl=3600, backend=backend, serializer=JsonSerializer())


# ---------------------------------------------------------------------------
# Decorating a function with the instance
# ---------------------------------------------------------------------------


class TestDecoratingWithTheInstance:
    """`@idem` on a function is refused and points at `@idempotent`."""

    def test_a_function_is_refused_when_decorating(
        self, cache: TTLCache
    ) -> None:
        """The first call would fail, so decorating it raises instead."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(TypeError) as caught:

            @idem  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]
            async def charge(amount: int) -> int:
                return amount

        message = str(caught.value)
        assert "Idempotency('charge') takes a key" in message
        assert "charge" in message
        assert "@idempotent(idem, key_template=" in message

    def test_a_callable_object_is_refused(self, cache: TTLCache) -> None:
        """Any callable in place of the key reads as a decorated function."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(TypeError, match="takes a key"):
            idem(len)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    async def test_the_block_form_with_a_key_is_unchanged(
        self, cache: TTLCache
    ) -> None:
        """A key string still opens a block."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1", fingerprint="f", max_wait=1.0) as op:
            op.store(1)

        async with idem("key-1", fingerprint="f") as op:
            assert op.replayed is True


# ---------------------------------------------------------------------------
# First execution and replay
# ---------------------------------------------------------------------------


class TestFirstExecutionAndReplay:
    """Test first execution stores and replay within ttl."""

    async def test_first_execution_stores(self, cache: TTLCache) -> None:
        """The first call runs the work and stores the response."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async with idem("key-1") as op:
            assert op.replayed is False
            with pytest.raises(
                IdempotencyStateError, match="only available on a replay"
            ):
                op.result()
            calls += 1
            op.store({"status": "ok"})

        assert calls == 1

    async def test_replay_within_ttl(self, cache: TTLCache) -> None:
        """A repeated key replays the stored response without executing."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async with idem("key-1") as op:
            calls += 1
            op.store({"status": "ok"})

        async with idem("key-1") as op:
            assert op.replayed is True
            assert op.result() == {"status": "ok"}

        assert calls == 1

    async def test_expiry_after_ttl(self, backend: MemoryCacheAdapter) -> None:
        """After ttl elapses, the same key executes fresh."""
        cache = TTLCache(ttl=5, backend=backend, serializer=JsonSerializer())
        idem = Idempotency("charge", ttl=5, cache=cache)
        now = monotonic_ns()
        calls = 0

        with patch("grelmicro.cache.memory.monotonic_ns", return_value=now):
            async with idem("key-1") as op:
                calls += 1
                op.store({"n": calls})

        with patch(
            "grelmicro.cache.memory.monotonic_ns", return_value=now + 6 * 10**9
        ):
            async with idem("key-1") as op:
                assert op.replayed is False
                calls += 1
                op.store({"n": calls})

        assert calls == EXPECTED_CALLS_2

    async def test_no_store_opt_out(self, cache: TTLCache) -> None:
        """Exiting a first execution without store persists nothing."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1") as op:
            assert op.replayed is False
            # No op.store(...) call.

        async with idem("key-1") as op:
            assert op.replayed is False

    async def test_a_namespace_without_a_colon_keeps_its_storage_key(
        self, cache: TTLCache, backend: MemoryCacheAdapter
    ) -> None:
        """A record stored before is still replayed under the same key."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        await idem.run("k:1", lambda: "first")

        assert await backend.get(
            key=f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:k:1"
        )


# ---------------------------------------------------------------------------
# Failure semantics
# ---------------------------------------------------------------------------


class TestFailure:
    """Test that a failed operation stores nothing and releases the marker."""

    async def test_failure_stores_nothing(self, cache: TTLCache) -> None:
        """An exception in the block stores nothing and a retry runs fresh."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async def first() -> None:
            nonlocal calls
            async with idem("key-1") as op:
                calls += 1
                op.store({"status": "ok"})
                msg = "boom"
                raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="boom"):
            await first()

        async with idem("key-1") as op:
            assert op.replayed is False
            calls += 1
            op.store({"status": "ok"})

        assert calls == EXPECTED_CALLS_2

    async def test_failure_releases_marker(self, cache: TTLCache) -> None:
        """A failed first execution leaves the key free for a fresh retry."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async def first() -> None:
            async with idem("key-1"):
                msg = "bad"
                raise ValueError(msg)

        with pytest.raises(ValueError, match="bad"):
            await first()

        async with idem("key-1") as op:
            calls = 1
            op.store({"n": calls})

        async with idem("key-1") as op:
            assert op.replayed is True
            assert op.result() == {"n": 1}


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------


class TestSingleFlight:
    """Test concurrent duplicates fold to a single execution."""

    async def test_concurrent_duplicates_in_process(
        self, cache: TTLCache
    ) -> None:
        """In-process duplicates wait and replay the stored response."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0
        barrier = asyncio.Event()

        async def run() -> dict:
            async with idem("key-1") as op:
                if op.replayed:
                    return op.result()
                nonlocal calls
                calls += 1
                await barrier.wait()
                op.store({"n": calls})
                return {"n": calls}

        async with asyncio.TaskGroup() as tg:
            task_a = tg.create_task(run())
            await asyncio.sleep(0.02)
            task_b = tg.create_task(run())
            await asyncio.sleep(0.02)
            barrier.set()

        assert calls == 1
        assert task_a.result() == {"n": 1}
        assert task_b.result() == {"n": 1}

    async def test_concurrent_duplicates_distributed(self) -> None:
        """Duplicates fold across replicas through the lock backend."""
        loop = asyncio.get_running_loop()
        backend = MemoryCacheAdapter()
        backend._loop = loop
        cache = TTLCache(ttl=3600, backend=backend, serializer=JsonSerializer())
        micro = Grelmicro(uses=[Coordination(lock=MemoryLockAdapter())])
        calls = 0
        barrier = asyncio.Event()

        idem_a = Idempotency("charge", ttl=3600, cache=cache)
        idem_b = Idempotency("charge", ttl=3600, cache=cache)

        async def run(idem: Idempotency) -> dict:
            async with idem("key-1") as op:
                if op.replayed:
                    return op.result()
                nonlocal calls
                calls += 1
                await barrier.wait()
                op.store({"n": calls})
                return {"n": calls}

        async with micro, asyncio.TaskGroup() as tg:
            task_a = tg.create_task(run(idem_a))
            await asyncio.sleep(0.02)
            task_b = tg.create_task(run(idem_b))
            await asyncio.sleep(0.02)
            barrier.set()

        assert calls == 1
        assert task_a.result() == {"n": 1}
        assert task_b.result() == {"n": 1}


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


class TestFingerprint:
    """Test payload fingerprint match and conflict."""

    async def test_fingerprint_write_failure_stores_no_response(
        self,
    ) -> None:
        """A failed fingerprint write must not leave a replayable response."""

        class FailingFingerprintBackend(MemoryCacheAdapter):
            fail_fingerprint_writes = True

            async def set(
                self,
                *,
                key: str,
                value: bytes,
                ttl: timedelta,
                tags: Sequence[str] = (),
            ) -> None:
                if self.fail_fingerprint_writes and key.startswith(
                    f"{_CACHE_PREFIX}:fp\x1f"
                ):
                    msg = "fingerprint write failed before storage"
                    raise RuntimeError(msg)
                await super().set(key=key, value=value, ttl=ttl, tags=tags)

        backend = FailingFingerprintBackend()
        cache = TTLCache(ttl=3600, backend=backend, serializer=JsonSerializer())
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(RuntimeError, match="fingerprint write failed"):
            async with idem("key-1", fingerprint="abc") as op:
                op.store({"status": "old"})

        backend.fail_fingerprint_writes = False
        async with idem("key-1", fingerprint="xyz") as op:
            assert op.replayed is False
            op.store({"status": "fresh"})

        async with idem("key-1", fingerprint="xyz") as op:
            assert op.replayed is True
            assert op.result() == {"status": "fresh"}

    async def test_fingerprint_match_replays(self, cache: TTLCache) -> None:
        """A replay with the same fingerprint returns the stored response."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1", fingerprint="abc") as op:
            op.store({"status": "ok"})

        async with idem("key-1", fingerprint="abc") as op:
            assert op.replayed is True
            assert op.result() == {"status": "ok"}

    async def test_fingerprint_conflict_raises(self, cache: TTLCache) -> None:
        """A replay with a different fingerprint raises a conflict."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1", fingerprint="abc") as op:
            op.store({"status": "ok"})

        with pytest.raises(IdempotencyConflictError):
            async with idem("key-1", fingerprint="xyz"):
                pass

    @pytest.mark.parametrize("sent", ["abc", "xyz"])
    async def test_fingerprint_stored_by_0_45_1_is_checked(
        self, cache: TTLCache, sent: str
    ) -> None:
        """A record of 0.45.1 replays only the payload it was stored for."""
        idem = Idempotency("charge", cache=cache)
        await cache.set("idempotency:charge:key-1", "stored")
        await cache._get_backend().set(
            key=f"{_CACHE_PREFIX}:idempotency:charge:key-1\x1ffp",
            value=b"abc",
            ttl=timedelta(seconds=60),
        )

        if sent == "abc":
            assert (
                await idem.run("key-1", lambda: "again", fingerprint=sent)
                == "stored"
            )
        else:
            with pytest.raises(IdempotencyConflictError):
                await idem.run("key-1", lambda: "again", fingerprint=sent)

    async def test_no_fingerprint_no_check(self, cache: TTLCache) -> None:
        """Without a fingerprint, no conflict check runs."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1") as op:
            op.store({"status": "ok"})

        async with idem("key-1") as op:
            assert op.replayed is True

    async def test_instance_level_fingerprint(self, cache: TTLCache) -> None:
        """An instance-level fingerprint applies to every call."""
        idem = Idempotency("charge", ttl=3600, cache=cache, fingerprint="abc")

        async with idem("key-1") as op:
            op.store({"status": "ok"})

        with pytest.raises(IdempotencyConflictError):
            async with idem("key-1", fingerprint="xyz"):
                pass


# ---------------------------------------------------------------------------
# run helper
# ---------------------------------------------------------------------------


class TestRun:
    """Test the one-call `run(key, factory)` helper."""

    async def test_first_call_executes_and_returns(
        self, cache: TTLCache
    ) -> None:
        """The first call runs the factory and returns its result."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async def factory() -> dict:
            nonlocal calls
            calls += 1
            return {"status": "ok"}

        result = await idem.run("key-1", factory)

        assert result == {"status": "ok"}
        assert calls == 1

    async def test_second_call_replays_without_executing(
        self, cache: TTLCache
    ) -> None:
        """A repeated key replays the stored response without re-running."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async def factory() -> dict:
            nonlocal calls
            calls += 1
            return {"n": calls}

        first = await idem.run("key-1", factory)
        second = await idem.run("key-1", factory)

        assert first == {"n": 1}
        assert second == {"n": 1}
        assert calls == 1

    async def test_sync_factory(self, cache: TTLCache) -> None:
        """A plain sync factory runs and its result is stored."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        result = await idem.run("key-1", lambda: {"status": "ok"})

        assert result == {"status": "ok"}
        replay = await idem.run("key-1", lambda: {"status": "other"})
        assert replay == {"status": "ok"}

    async def test_failing_factory_stores_nothing(
        self, cache: TTLCache
    ) -> None:
        """A failing factory stores nothing and a retry runs fresh."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        async def factory() -> dict:
            nonlocal calls
            calls += 1
            if calls == 1:
                msg = "boom"
                raise RuntimeError(msg)
            return {"ok": True}

        with pytest.raises(RuntimeError, match="boom"):
            await idem.run("key-1", factory)

        assert await idem.run("key-1", factory) == {"ok": True}
        assert calls == EXPECTED_CALLS_2

    async def test_fingerprint_conflict_raises(self, cache: TTLCache) -> None:
        """A replay with a different fingerprint raises a conflict."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        await idem.run("key-1", lambda: {"status": "ok"}, fingerprint="abc")

        with pytest.raises(IdempotencyConflictError):
            await idem.run("key-1", lambda: {"status": "ok"}, fingerprint="xyz")


# ---------------------------------------------------------------------------
# Decorator
# ---------------------------------------------------------------------------


class TestDecorator:
    """Test the @idempotent decorator form."""

    async def test_decorator_replays(self, cache: TTLCache) -> None:
        """The decorator runs once and replays on a repeated key."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        @idempotent(idem, key=lambda **kw: kw["idempotency_key"])
        async def charge(amount: int, *, idempotency_key: str) -> dict:  # noqa: ARG001
            nonlocal calls
            calls += 1
            return {"amount": amount}

        first = await charge(amount=100, idempotency_key="k1")
        second = await charge(amount=100, idempotency_key="k1")

        assert first == {"amount": 100}
        assert second == {"amount": 100}
        assert calls == 1

    async def test_decorator_failure_stores_nothing(
        self, cache: TTLCache
    ) -> None:
        """A failing decorated call stores nothing and retries fresh."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        @idempotent(idem, key=lambda **kw: kw["idempotency_key"])
        async def charge(*, idempotency_key: str) -> dict:  # noqa: ARG001
            nonlocal calls
            calls += 1
            if calls == 1:
                msg = "boom"
                raise RuntimeError(msg)
            return {"ok": True}

        with pytest.raises(RuntimeError, match="boom"):
            await charge(idempotency_key="k1")
        assert await charge(idempotency_key="k1") == {"ok": True}
        assert calls == EXPECTED_CALLS_2

    async def test_decorator_fingerprint_conflict(
        self, cache: TTLCache
    ) -> None:
        """A decorator fingerprint mismatch raises a conflict."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        @idempotent(
            idem,
            key=lambda **kw: kw["idempotency_key"],
            fingerprint=lambda **kw: str(kw["amount"]),
        )
        async def charge(*, amount: int, idempotency_key: str) -> dict:  # noqa: ARG001
            return {"amount": amount}

        await charge(amount=100, idempotency_key="k1")
        with pytest.raises(IdempotencyConflictError):
            await charge(amount=200, idempotency_key="k1")


class TestDecoratorKeyTemplate:
    """Test `key_template=` on the @idempotent decorator."""

    async def test_key_template_renders_the_key(self, cache: TTLCache) -> None:
        """The template renders the key from the call's arguments."""
        # Arrange
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        @idempotent(idem, key_template="charge:{idempotency_key}")
        async def charge(amount: int, *, idempotency_key: str) -> dict:  # noqa: ARG001
            nonlocal calls
            calls += 1
            return {"amount": amount}

        # Act
        first = await charge(100, idempotency_key="k1")
        second = await charge(100, idempotency_key="k1")
        stored = await idem.run("charge:k1", lambda: {"amount": 0})

        # Assert
        assert first == second == stored == {"amount": 100}
        assert calls == 1

    async def test_key_template_tells_keys_apart(self, cache: TTLCache) -> None:
        """Two calls whose rendered keys differ both run."""
        # Arrange
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        @idempotent(idem, key_template="{order_id}")
        async def charge(order_id: str) -> str:
            nonlocal calls
            calls += 1
            return order_id

        # Act
        results = [await charge("a"), await charge("b"), await charge("a")]

        # Assert
        assert results == ["a", "b", "a"]
        assert calls == EXPECTED_CALLS_2

    async def test_key_template_reads_a_default_argument(
        self, cache: TTLCache
    ) -> None:
        """A parameter the call leaves out renders with its default."""
        # Arrange
        idem = Idempotency("charge", ttl=3600, cache=cache)

        @idempotent(idem, key_template="{order_id}:{currency}")
        async def charge(order_id: str, currency: str = "chf") -> str:
            return f"{order_id}-{currency}"

        # Act
        await charge("a")
        stored = await idem.run("a:chf", lambda: "other")

        # Assert
        assert stored == "a-chf"

    async def test_a_literal_key_template_is_the_key(
        self, cache: TTLCache
    ) -> None:
        """A template with no placeholder keys every call the same."""
        # Arrange
        idem = Idempotency("charge", ttl=3600, cache=cache)
        calls = 0

        @idempotent(idem, key_template="daily-report}")
        async def report(day: str) -> str:
            nonlocal calls
            calls += 1
            return day

        # Act
        results = [await report("mon"), await report("tue")]

        # Assert
        assert results == ["mon", "mon"]
        assert calls == 1

    async def test_key_template_keeps_the_fingerprint(
        self, cache: TTLCache
    ) -> None:
        """A fingerprint still receives the call's own arguments."""
        # Arrange
        idem = Idempotency("charge", ttl=3600, cache=cache)

        @idempotent(
            idem,
            key_template="{idempotency_key}",
            fingerprint=lambda **kw: str(kw["amount"]),
        )
        async def charge(*, amount: int, idempotency_key: str) -> dict:  # noqa: ARG001
            return {"amount": amount}

        # Act
        await charge(amount=100, idempotency_key="k1")

        # Assert
        with pytest.raises(IdempotencyConflictError):
            await charge(amount=200, idempotency_key="k1")

    def test_key_and_key_template_together_are_refused(
        self, cache: TTLCache
    ) -> None:
        """Passing both is refused, as on `@cached`."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(TypeError, match="not both"):
            idempotent(
                idem,
                key=lambda **kw: kw["idempotency_key"],
                key_template="{idempotency_key}",
            )

    def test_a_key_string_is_refused_with_a_template_hint(
        self, cache: TTLCache
    ) -> None:
        """A string `key=` points at `key_template=`."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(TypeError, match="use key_template="):
            idempotent(idem, key="{idempotency_key}")  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    def test_no_key_is_refused(self, cache: TTLCache) -> None:
        """A call with no key at all names both ways to pass one."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(TypeError, match=r"key= or key_template="):
            idempotent(idem)

    @pytest.mark.parametrize("template", ["{}", "{0}"], ids=["auto", "index"])
    def test_a_positional_template_field_is_refused(
        self, cache: TTLCache, template: str
    ) -> None:
        """A positional field names no parameter, so every call would fail."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(ValueError, match="positional field"):
            idempotent(idem, key_template=template)

    def test_a_template_that_cannot_be_read_is_refused(
        self, cache: TTLCache
    ) -> None:
        """An unclosed brace fails every render, so it is refused early."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        with pytest.raises(ValueError, match="cannot be read"):
            idempotent(idem, key_template="{idempotency_key")

    def test_a_template_naming_an_unknown_parameter_is_refused(
        self, cache: TTLCache
    ) -> None:
        """The template is checked against the function it decorates."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        decorate = idempotent(idem, key_template="{nope}")

        async def charge(idempotency_key: str) -> str:
            return idempotency_key

        with pytest.raises(
            ValueError,
            match=r"@idempotent key template '\{nope\}' names nope, "
            r"which .*charge does not take",
        ):
            decorate(charge)


# ---------------------------------------------------------------------------
# Backend resolution
# ---------------------------------------------------------------------------


class TestBackendResolution:
    """Test cache backend resolution rules."""

    async def test_out_of_context_without_cache_or_component(self) -> None:
        """No explicit cache and no active app raises out of context."""
        idem = Idempotency("charge", ttl=3600)

        with pytest.raises(OutOfContextError, match=r"micro\.install"):
            async with idem("key-1"):
                pass

    async def test_open_app_without_a_cache_names_registering_it(self) -> None:
        """An open app with no Cache is told to register one."""
        # Arrange
        idem = Idempotency("charge", ttl=3600)

        # Act
        async with Grelmicro():
            with pytest.raises(OutOfContextError) as error:
                async with idem("key-1"):
                    pass  # pragma: no cover

        # Assert
        msg = str(error.value)
        assert "Register a Cache component in Grelmicro(uses=[...])" in msg
        assert "async with micro:" not in msg

    async def test_closed_explicit_cache_keeps_its_own_error(self) -> None:
        """A cache backend that is not open reports itself, not a miss."""
        # Arrange
        provider = SQLiteProvider(":memory:")
        cache = TTLCache(backend=SQLiteCacheAdapter(provider=provider))
        idem = Idempotency("charge", ttl=3600, cache=cache)

        # Act
        with pytest.raises(OutOfContextError) as error:
            async with idem("key-1"):
                pass  # pragma: no cover

        # Assert
        msg = str(error.value)
        assert "SQLiteProvider is not open" in msg
        assert "Pass cache=" not in msg


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------


class TestConfig:
    """Test env config, from_config, and live reconfigure."""

    def test_env_config_resolution(
        self, monkeypatch: pytest.MonkeyPatch, cache: TTLCache
    ) -> None:
        """Env vars under GREL_IDEMPOTENCY_{NAME}_ populate unset fields."""
        monkeypatch.setenv("GREL_IDEMPOTENCY_CHARGE_TTL", "120")
        idem = Idempotency("charge", cache=cache)
        expected_ttl = timedelta(seconds=120)
        assert idem.config.ttl == expected_ttl

    def test_env_prefix_override(
        self, monkeypatch: pytest.MonkeyPatch, cache: TTLCache
    ) -> None:
        """env_prefix replaces the auto-derived prefix."""
        monkeypatch.setenv("MYAPP_IDEM_TTL", "200")
        idem = Idempotency("charge", cache=cache, env_prefix="MYAPP_IDEM_")
        expected_ttl = timedelta(seconds=200)
        assert idem.config.ttl == expected_ttl

    def test_env_load_false_ignores_env(
        self, monkeypatch: pytest.MonkeyPatch, cache: TTLCache
    ) -> None:
        """env_load=False skips env reads entirely."""
        monkeypatch.setenv("GREL_IDEMPOTENCY_CHARGE_TTL", "120")
        idem = Idempotency("charge", cache=cache, env_load=False)
        expected_ttl = timedelta(seconds=86400)
        assert idem.config.ttl == expected_ttl

    def test_from_config_static(
        self, monkeypatch: pytest.MonkeyPatch, cache: TTLCache
    ) -> None:
        """from_config uses the config as-is and bypasses env."""
        monkeypatch.setenv("GREL_IDEMPOTENCY_CHARGE_TTL", "120")
        config = IdempotencyConfig(ttl=30)
        idem = Idempotency.from_config("charge", config, cache=cache)
        expected_ttl = timedelta(seconds=30)
        assert idem.config.ttl == expected_ttl

    def test_from_config_not_tracked(self, cache: TTLCache) -> None:
        """The from_config instances opt out of live reload."""
        config = IdempotencyConfig(ttl=30)
        idem = Idempotency.from_config("charge-static", config, cache=cache)
        assert idem not in reconfigurable_instances()

    async def test_live_reconfigure_ttl(self, cache: TTLCache) -> None:
        """Reconfigure swaps the ttl for later operations."""
        idem = Idempotency("charge", ttl=3600, cache=cache)
        await idem.reconfigure(
            idem.config.model_copy(update={"ttl": timedelta(seconds=10)})
        )
        expected_ttl = timedelta(seconds=10)
        assert idem.config.ttl == expected_ttl

    # A source key still replaces a keyword argument until 0.47.0, and warns.
    @pytest.mark.filterwarnings("ignore::grelmicro.errors.Grelmicro047Warning")
    async def test_reconfigure_via_mapping(self, cache: TTLCache) -> None:
        """A ConfigMap-style mapping reconfigures the tracked instance."""
        idem = Idempotency("charge-reload", ttl=3600, cache=cache)
        await reconfigure_all({"GREL_IDEMPOTENCY_CHARGE_RELOAD_TTL": "42"})
        expected_ttl = timedelta(seconds=42)
        assert idem.config.ttl == expected_ttl


# ---------------------------------------------------------------------------
# Coverage gap tests
# ---------------------------------------------------------------------------


class TestCoverageGaps:
    """Tests that exercise previously uncovered lines."""

    def test_name_property(self, cache: TTLCache) -> None:
        """The `name` property returns the idempotency namespace."""
        idem = Idempotency("billing", ttl=3600, cache=cache)
        assert idem.name == "billing"

    async def test_store_on_replay_is_noop(self, cache: TTLCache) -> None:
        """Calling `op.store()` during a replay is silently ignored."""
        idem = Idempotency("charge", ttl=3600, cache=cache)

        async with idem("key-1") as op:
            op.store({"status": "ok"})

        async with idem("key-1") as op:
            assert op.replayed is True
            op.store({"status": "overwrite"})  # must be a no-op

        async with idem("key-1") as op:
            assert op.replayed is True
            assert op.result() == {"status": "ok"}

    async def test_exception_inside_try_releases_locks(self) -> None:
        """An exception inside the try block releases both the in-process and distributed locks."""
        loop = asyncio.get_running_loop()
        backend = MemoryCacheAdapter()
        backend._loop = loop
        idem_cache = TTLCache(
            ttl=3600, backend=backend, serializer=JsonSerializer()
        )
        micro = Grelmicro(uses=[Coordination(lock=MemoryLockAdapter())])
        idem = Idempotency("charge", ttl=3600, cache=idem_cache)

        # Patch _replay to raise on the third call. First two return _SENTINEL,
        # the third happens after the distributed lock is acquired).
        # Three calls: before try, inside try before distributed lock, after lock.
        _RAISE_AFTER = 3  # noqa: N806
        call_count = 0
        original_replay = idem._replay

        async def patched_replay(key: str, fp: str | None) -> object:
            nonlocal call_count
            call_count += 1
            if call_count >= _RAISE_AFTER:
                msg = "cache error after lock"
                raise RuntimeError(msg)
            return await original_replay(key, fp)

        idem._replay = patched_replay  # ty: ignore[invalid-assignment]

        async with micro:
            with pytest.raises(RuntimeError, match="cache error after lock"):
                async with idem("key-err"):
                    pass  # never reached because enter raises

    async def test_reconfigure_all_type_error_is_logged_not_raised(
        self, cache: TTLCache, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A TypeError from reconfigure is logged and swallowed by reconfigure_all."""
        idem = Idempotency("charge-bad", ttl=3600, cache=cache)

        async def bad_reconfigure(new_config: object) -> None:  # noqa: ARG001
            msg = "cannot change worker at runtime"
            raise TypeError(msg)

        with (
            patch.object(idem, "reconfigure", bad_reconfigure),
            caplog.at_level(logging.WARNING, logger="grelmicro"),
        ):
            await reconfigure_all({"GREL_IDEMPOTENCY_CHARGE_BAD_TTL": "42"})

        assert any("rejected" in record.message for record in caplog.records)


def test_invalid_config_raises_settings_error() -> None:
    """Invalid kwargs raise a catchable `SettingsValidationError`."""
    with pytest.raises(SettingsValidationError) as exc_info:
        Idempotency("charge", ttl=-1)
    assert isinstance(exc_info.value, SettingsValidationError)


async def test_idempotency_block_waits_out_the_timeout() -> None:
    """A duplicate past `max_wait` raises the wait error."""
    # Arrange
    max_wait = 0.05
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idem: Idempotency = Idempotency("charge", ttl=60)
    started = asyncio.Event()
    release = asyncio.Event()

    async def first() -> None:
        async with idem("key-1") as operation:
            started.set()
            await release.wait()
            operation.store({"ok": True})

    # Act
    async with micro:
        task = asyncio.create_task(first())
        await started.wait()
        with pytest.raises(IdempotencyWaitTimeoutError) as exc_info:
            async with idem("key-1", max_wait=max_wait):
                pass  # pragma: no cover
        release.set()
        await task

    # Assert
    assert exc_info.value.timeout == max_wait
    assert isinstance(exc_info.value, TimeoutError)


async def test_idempotency_block_propagates_a_backend_timeout() -> None:
    """A `TimeoutError` from inside the block is not a wait timeout."""
    # Arrange
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idem: Idempotency = Idempotency("charge", ttl=60)
    calls = 0
    original = idem._replay

    async def flaky(key: str, fingerprint: str | None) -> object:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise TimeoutError
        return await original(key, fingerprint)

    # Act
    async with micro:
        with (
            patch.object(idem, "_replay", flaky),
            pytest.raises(TimeoutError) as exc_info,
        ):
            async with idem("key-1", max_wait=5):
                pass  # pragma: no cover

    # Assert
    assert not isinstance(exc_info.value, IdempotencyWaitTimeoutError)


async def test_idempotency_run_waits_out_the_timeout() -> None:
    """`run` bounds the wait the same way the block does."""
    # Arrange
    max_wait = 0.05
    micro = Grelmicro(uses=[Cache(MemoryCacheAdapter())])
    idem: Idempotency = Idempotency("charge", ttl=60)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow() -> dict[str, bool]:
        started.set()
        await release.wait()
        return {"ok": True}

    # Act
    async with micro:
        task = asyncio.create_task(idem.run("key-1", slow))
        await started.wait()
        with pytest.raises(IdempotencyWaitTimeoutError):
            await idem.run("key-1", slow, max_wait=max_wait)
        release.set()
        result = await task

    # Assert
    assert result == {"ok": True}


async def test_idempotency_run_max_wait_leaves_out_a_slow_store_read() -> None:
    """`max_wait` bounds the wait for the lock, not the reads of the store."""

    # Arrange
    class SlowBackend(MemoryCacheAdapter):
        async def get(self, *, key: str) -> bytes | None:
            await asyncio.sleep(0.02)
            return await super().get(key=key)

    cache = TTLCache(ttl=60, backend=SlowBackend(), serializer=JsonSerializer())
    idem: Idempotency = Idempotency("charge", ttl=60, cache=cache)

    # Act
    result = await idem.run("key-1", lambda: {"ok": True}, max_wait=0.005)

    # Assert
    assert result == {"ok": True}


async def test_idempotency_run_stores_with_the_ttl_it_started_with() -> None:
    """A reconfigure during a call leaves the TTL of its stored response alone."""

    # Arrange
    class RecordingBackend(MemoryCacheAdapter):
        ttls: list[timedelta]

        async def set(
            self,
            *,
            key: str,
            value: bytes,
            ttl: timedelta,
            tags: Sequence[str] = (),
        ) -> None:
            self.ttls.append(ttl)
            await super().set(key=key, value=value, ttl=ttl, tags=tags)

    backend = RecordingBackend()
    backend.ttls = []
    cache = TTLCache(ttl=3600, backend=backend, serializer=JsonSerializer())
    idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow() -> dict[str, bool]:
        started.set()
        await release.wait()
        return {"ok": True}

    # Act
    task = asyncio.create_task(idem.run("key-1", slow))
    await started.wait()
    await idem.reconfigure(
        idem.config.model_copy(update={"ttl": timedelta(seconds=60)})
    )
    release.set()
    await task

    # Assert
    assert backend.ttls == [timedelta(seconds=3600)] * 2


async def test_idempotency_fingerprint_never_overwrites_another_keys_response(
    cache: TTLCache,
) -> None:
    """Each key keeps its own response, whatever characters it holds."""
    # Arrange
    idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
    await idem.run("k\x1ffp", lambda: 7)

    # Act
    await idem.run("k", lambda: 1, fingerprint="123")
    replayed = await idem.run("k\x1ffp", lambda: 0)

    # Assert
    assert replayed == 7  # noqa: PLR2004


class TestSerializerInference:
    """Test the serializer the internal store is composed with."""

    async def test_type_parameter_infers_pydantic_serializer(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """Test that `Idempotency[Model]` replays the model itself."""
        # Arrange
        micro = Grelmicro(uses=[Cache(backend)])
        idem = Idempotency[_Response]("http", ttl=60)

        # Act
        async with micro:
            first = await idem.run("k", lambda: _Response(id=1, ok=True))
            replay = await idem.run("k", lambda: _Response(id=2, ok=False))

        # Assert
        assert first == replay == _Response(id=1, ok=True)

    async def test_model_as_serializer(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """Test that a type passed as `serializer` builds the serializer."""
        # Arrange
        micro = Grelmicro(uses=[Cache(backend)])
        idem = Idempotency("http", ttl=60, serializer=_Response)

        # Act
        async with micro:
            await idem.run("k", lambda: _Response(id=1, ok=True))
            replay = await idem.run("k", lambda: _Response(id=2, ok=False))

        # Assert
        assert replay == _Response(id=1, ok=True)

    async def test_subclass_parameter_infers_pydantic_serializer(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """Test that `class Sub(Idempotency[Model])` infers the same serializer."""

        # Arrange
        class ResponseIdempotency(Idempotency[_Response]):
            pass

        micro = Grelmicro(uses=[Cache(backend)])
        idem = ResponseIdempotency("http", ttl=60)

        # Act
        async with micro:
            replay = await idem.run("k", lambda: _Response(id=1, ok=True))

        # Assert
        assert replay == _Response(id=1, ok=True)

    async def test_unparameterized_stores_json(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """Test that `Idempotency(...)` keeps storing JSON."""
        # Arrange
        micro = Grelmicro(uses=[Cache(backend)])
        idem: Idempotency = Idempotency("http", ttl=60)

        # Act
        async with micro:
            await idem.run("k", lambda: {"ok": True})
            replay = await idem.run("k", lambda: {"ok": False})

        # Assert
        assert replay == {"ok": True}

    async def test_explicit_cache_wins_over_type_parameter(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """Test that an explicit cache is used as given."""
        # Arrange
        micro = Grelmicro(uses=[Cache(backend)])
        store = TTLCache[_Response](
            ttl=60, backend=backend, serializer=PickleSerializer()
        )
        idem = Idempotency[_Response]("http", ttl=60, cache=store)

        # Act
        async with micro:
            replay = await idem.run("k", lambda: _Response(id=1, ok=True))
            record = _decode_record(
                await backend.get(
                    key=f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:http:k"
                )
            )

        # Assert: the given cache pickled the response, JSON was never used
        assert replay == _Response(id=1, ok=True)
        assert record is not None
        assert not record[1].startswith(b"{")

    def test_serializer_class_raises_at_construction(self) -> None:
        """Test that a serializer class is refused where it is passed."""
        # Act / Assert
        with pytest.raises(TypeError, match=r"pass an instance"):
            Idempotency("http", ttl=60, serializer=PickleSerializer)


async def test_lift_deadline_leaves_an_expired_deadline_alone() -> None:
    """A deadline that already expired keeps its time, so the wait error still raises."""
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0) as scope:
            await asyncio.sleep(1)

    when = scope.when()
    _lift_deadline(scope)

    assert scope.when() == when


# ---------------------------------------------------------------------------
# One record per key
# ---------------------------------------------------------------------------

_TTL = timedelta(seconds=3600)
_MARGIN_0_45_3 = timedelta(seconds=1)


class _ClockedBackend(MemoryCacheAdapter):
    """A memory backend that runs a step once after a chosen read or write."""

    after_read: Callable[[], Awaitable[None]] | None = None
    after_write: Callable[[], Awaitable[None]] | None = None
    fail_on: str | None = None

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []

    async def get(self, *, key: str) -> bytes | None:
        value = await super().get(key=key)
        await self._after_read()
        return value

    async def get_many(self, *, keys: Sequence[str]) -> dict[str, bytes]:
        found = await super().get_many(keys=keys)
        await self._after_read()
        return found

    async def set(
        self,
        *,
        key: str,
        value: bytes,
        ttl: timedelta,
        tags: Sequence[str] = (),
    ) -> None:
        if key == self.fail_on:
            msg = "write failed"
            raise RuntimeError(msg)
        self.writes.append(key)
        await super().set(key=key, value=value, ttl=ttl, tags=tags)
        step, self.after_write = self.after_write, None
        if step is not None:
            await step()

    async def _after_read(self) -> None:
        step, self.after_read = self.after_read, None
        if step is not None:
            await step()


@pytest.fixture
def clocked(
    clock: VirtualClock, monkeypatch: pytest.MonkeyPatch
) -> _ClockedBackend:
    """Provide a memory backend whose entries expire on the virtual clock."""
    monkeypatch.setattr(
        "grelmicro.cache.memory.monotonic_ns",
        lambda: round(clock.monotonic() * 10**9),
    )
    return _ClockedBackend()


async def _store_as_0_45_3(
    backend: MemoryCacheAdapter,
    key: str,
    response: dict[str, int],
    fingerprint: str | None,
) -> None:
    """Store a response of `Idempotency("charge")` the way 0.45.3 stores it."""
    scoped = f"idempotency:charge:{key}"
    if fingerprint is not None:
        await backend.set(
            key=f"{_CACHE_PREFIX}:fp\x1f{scoped}",
            value=fingerprint.encode(),
            ttl=_TTL + _MARGIN_0_45_3,
        )
    await backend.set(
        key=f"{_CACHE_PREFIX}:{scoped}",
        value=JsonSerializer().dumps(response),
        ttl=_TTL,
    )


_MISS = object()


async def _replay_as_0_45_3(
    backend: MemoryCacheAdapter, key: str, fingerprint: str | None
) -> object:
    """Read a key of `Idempotency("charge")` the way 0.45.3 reads it."""
    scoped = f"idempotency:charge:{key}"
    raw = await backend.get(key=f"{_CACHE_PREFIX}:{scoped}")
    if raw is None:
        return _MISS
    stored = JsonSerializer().loads(raw)
    if fingerprint is not None:
        saved = await backend.get(key=f"{_CACHE_PREFIX}:fp\x1f{scoped}")
        if saved is None:
            saved = await backend.get(key=f"{_CACHE_PREFIX}:{scoped}\x1ffp")
        if saved is not None and saved.decode() != fingerprint:
            raise IdempotencyConflictError(name="charge", key=key)
    return stored


class TestOneRecord:
    """A response and its fingerprint are stored and read as one record."""

    async def test_a_store_writes_the_record_and_the_0_45_3_pair(
        self, clocked: _ClockedBackend
    ) -> None:
        """One store writes the record, and the pair 0.45.3 reads, with the started TTL."""
        cache = TTLCache(ttl=60, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)

        await idem.run("key-1", lambda: "stored", fingerprint="abc")

        expiries = {key: at for key, (_, at) in clocked._data.items()}
        assert expiries == {
            f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:key-1": 3600
            * 10**9,
            f"{_CACHE_PREFIX}:fp\x1fidempotency:charge:key-1": 3601 * 10**9,
            f"{_CACHE_PREFIX}:idempotency:charge:key-1": 3600 * 10**9,
        }

    async def test_a_replay_never_pairs_a_response_with_a_later_fingerprint(
        self, clock: VirtualClock, clocked: _ClockedBackend
    ) -> None:
        """A response expiring and replaced mid-replay gives a conflict."""
        cache = TTLCache(ttl=3600, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("key-1", lambda: "for abc", fingerprint="abc")

        async def replace() -> None:
            await clock.advance(3602)
            await idem.run("key-1", lambda: "for xyz", fingerprint="xyz")

        clocked.after_read = replace

        with pytest.raises(IdempotencyConflictError):
            await idem.run("key-1", lambda: "again", fingerprint="xyz")

    async def test_a_write_gap_never_leaves_a_response_without_its_fingerprint(
        self, clock: VirtualClock, clocked: _ClockedBackend
    ) -> None:
        """A slow write never lets a response outlive its fingerprint, so the replay conflicts."""
        cache = TTLCache(ttl=3600, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)

        async def stall() -> None:
            await clock.advance(2)

        clocked.after_write = stall
        await idem.run("key-1", lambda: "for abc", fingerprint="abc")
        await clock.advance(3600 - 0.5)

        with pytest.raises(IdempotencyConflictError):
            await idem.run("key-1", lambda: "for xyz", fingerprint="xyz")

    @pytest.mark.parametrize("sent", ["abc", "xyz"])
    async def test_a_call_without_a_fingerprint_stores_none(
        self, clock: VirtualClock, clocked: _ClockedBackend, sent: str
    ) -> None:
        """A response stored without a fingerprint is never checked against an older one."""
        cache = TTLCache(ttl=3600, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("key-1", lambda: "for abc", fingerprint="abc")
        await clock.advance(3600 + 0.5)
        await idem.run("key-1", lambda: "unchecked")

        result = await idem.run("key-1", lambda: "again", fingerprint=sent)

        assert result == "unchecked"

    async def test_a_record_shaped_cache_key_never_reaches_a_record(
        self, cache: TTLCache
    ) -> None:
        """A cache key spelled like an idempotency record stays its own entry."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("k", lambda: "stored", fingerprint="abc")
        for key in (
            "idempotency:charge:k",
            "fp\x1fidempotency:charge:k",
            "idempotency:charge:k\x1ffp",
            "fp\x1frec\x1fidempotency:charge:k",
        ):
            await cache.set(key, "other")
        await idem.run(
            "fp\x1frec\x1fidempotency:charge:k",
            lambda: "other",
            fingerprint="x",
        )

        assert await idem.run("k", lambda: "again", fingerprint="abc") == (
            "stored"
        )

    async def test_eviction_reaches_the_record(
        self, backend: MemoryCacheAdapter
    ) -> None:
        """A cache with `maxsize` evicts the record of its oldest key."""
        cache = TTLCache(
            ttl=3600, maxsize=1, backend=backend, serializer=JsonSerializer()
        )
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("k1", lambda: 1, fingerprint="abc")
        await idem.run("k2", lambda: 2, fingerprint="abc")

        assert await idem.run("k1", lambda: 3, fingerprint="abc") == 3  # noqa: PLR2004
        assert cache.cache_info().currsize == 1
        assert not [key for key in backend._data if "k2" in key]

    async def test_a_replay_counts_one_hit(self, cache: TTLCache) -> None:
        """A first execution counts its reads as misses and a replay as one hit."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("k", lambda: 1, fingerprint="abc")
        first = cache.cache_info()

        await idem.run("k", lambda: 2, fingerprint="abc")

        assert (first.hits, first.misses) == (0, 2)
        assert (cache.cache_info().hits, cache.cache_info().misses) == (1, 2)

    @pytest.mark.parametrize(
        ("stored", "sent", "replays"),
        [
            ("abc", "abc", True),
            ("abc", "xyz", False),
            ("abc", None, True),
            (None, "xyz", True),
        ],
    )
    async def test_a_record_stored_by_0_45_3_is_read(
        self,
        cache: TTLCache,
        backend: MemoryCacheAdapter,
        stored: str | None,
        sent: str | None,
        replays: bool,  # noqa: FBT001
    ) -> None:
        """A record of 0.45.3 replays only to the payload it was stored for."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await _store_as_0_45_3(backend, "key-1", {"n": 1}, stored)

        if replays:
            result = await idem.run("key-1", lambda: {"n": 2}, fingerprint=sent)
            assert result == {"n": 1}
        else:
            with pytest.raises(IdempotencyConflictError):
                await idem.run("key-1", lambda: {"n": 2}, fingerprint=sent)

    @pytest.mark.parametrize("sent", ["abc", None])
    async def test_0_45_3_replays_a_response_stored_now(
        self, cache: TTLCache, backend: MemoryCacheAdapter, sent: str | None
    ) -> None:
        """A replica on 0.45.3 replays a response this version stored."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("key-1", lambda: {"n": 1}, fingerprint="abc")

        assert await _replay_as_0_45_3(backend, "key-1", sent) == {"n": 1}

    async def test_0_45_3_conflicts_on_a_response_stored_now(
        self, cache: TTLCache, backend: MemoryCacheAdapter
    ) -> None:
        """A replica on 0.45.3 refuses another payload for a response stored now."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("key-1", lambda: {"n": 1}, fingerprint="abc")

        with pytest.raises(IdempotencyConflictError):
            await _replay_as_0_45_3(backend, "key-1", "xyz")

    async def test_a_record_stored_now_wins_over_one_of_0_45_3(
        self, cache: TTLCache, backend: MemoryCacheAdapter
    ) -> None:
        """A key stored by both versions replays the record of this one."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("key-1", lambda: {"n": 1}, fingerprint="abc")
        await _store_as_0_45_3(backend, "key-1", {"n": 2}, "xyz")

        result = await idem.run("key-1", lambda: {"n": 3}, fingerprint="abc")

        assert result == {"n": 1}

    async def test_a_record_of_another_version_is_a_miss(
        self, cache: TTLCache, backend: MemoryCacheAdapter
    ) -> None:
        """A record whose layout this version does not know runs the work."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await backend.set(
            key=f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:key-1",
            value=b'\x02\x00"unknown"',
            ttl=_TTL,
        )

        result = await idem.run("key-1", lambda: "ran", fingerprint="abc")

        assert result == "ran"

    async def test_a_record_stored_again_evicts_nothing(
        self, clock: VirtualClock, clocked: _ClockedBackend
    ) -> None:
        """A key run again after its record expired keeps its one entry."""
        cache = TTLCache(
            ttl=3600, maxsize=1, backend=clocked, serializer=JsonSerializer()
        )
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await idem.run("k", lambda: 1)
        await clock.advance(3601)

        assert await idem.run("k", lambda: 2) == 2  # noqa: PLR2004
        assert cache.cache_info().evictions == 0

    async def test_the_record_is_written_after_the_0_45_3_pair(
        self, clocked: _ClockedBackend
    ) -> None:
        """The fingerprint and the response of 0.45.3 are written first, the record last."""
        cache = TTLCache(ttl=60, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)

        await idem.run("key-1", lambda: "stored", fingerprint="abc")

        assert clocked.writes == [
            f"{_CACHE_PREFIX}:fp\x1fidempotency:charge:key-1",
            f"{_CACHE_PREFIX}:idempotency:charge:key-1",
            f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:key-1",
        ]

    @pytest.mark.parametrize(
        ("sent", "replays"), [("abc", True), (None, True), ("xyz", False)]
    )
    async def test_a_failed_record_write_reads_the_same_on_both_versions(
        self,
        clocked: _ClockedBackend,
        sent: str | None,
        replays: bool,  # noqa: FBT001
    ) -> None:
        """When the record write fails, 0.45.3 and this version read the same pair."""
        cache = TTLCache(ttl=60, backend=clocked, serializer=JsonSerializer())
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        clocked.fail_on = (
            f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:key-1"
        )
        with pytest.raises(RuntimeError, match="write failed"):
            await idem.run("key-1", lambda: {"n": 1}, fingerprint="abc")

        if replays:
            old = await _replay_as_0_45_3(clocked, "key-1", sent)
            new = await idem.run("key-1", lambda: {"n": 2}, fingerprint=sent)
            assert old == new == {"n": 1}
        else:
            with pytest.raises(IdempotencyConflictError):
                await _replay_as_0_45_3(clocked, "key-1", sent)
            with pytest.raises(IdempotencyConflictError):
                await idem.run("key-1", lambda: {"n": 2}, fingerprint=sent)

    @pytest.mark.parametrize(
        "raw",
        [
            pytest.param(b"\x01", id="no-flag"),
            pytest.param(b'\x01\x02"x"', id="bad-flag"),
            pytest.param(b"\x01\x01\x00\x00", id="short-length"),
            pytest.param(b"\x01\x01\x00\x00\x00\x09abc", id="length-past-end"),
            pytest.param(b'\x01\x01\x00\x00\x00\x02\xff\xfe"x"', id="bad-utf8"),
            pytest.param(b'\x01\x00"x"garbage', id="trailing-garbage"),
            pytest.param(b"\x01\x00{", id="undecodable-response"),
        ],
    )
    async def test_a_damaged_record_is_a_miss(
        self, cache: TTLCache, backend: MemoryCacheAdapter, raw: bytes
    ) -> None:
        """A record that does not decode cleanly runs the work."""
        idem: Idempotency = Idempotency("charge", ttl=3600, cache=cache)
        await backend.set(
            key=f"{_CACHE_PREFIX}:{_RECORD_PREFIX}idempotency:charge:key-1",
            value=raw,
            ttl=_TTL,
        )

        result = await idem.run("key-1", lambda: "ran", fingerprint="abc")

        assert result == "ran"
