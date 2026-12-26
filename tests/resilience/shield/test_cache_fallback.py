"""Cache and fallback chain tests on Shield give-up."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from pydantic import SecretStr

from grelmicro.resilience import Shield


async def _flush_pending_tasks() -> None:
    """Yield enough times for fire-and-forget tasks to complete."""
    # `asyncio.sleep` is patched to a no-op in conftest, so we drain
    # the loop by polling outstanding tasks directly.
    for _ in range(20):
        pending = [
            t
            for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and not t.done()
        ]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


class _SignalError(Exception):
    """Test-only retryable error."""


class _SpyCache:
    """In-memory cache exposing `get(key)` and `set(key, value)`."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.set_calls: list[tuple[str, Any]] = []
        self.get_calls: list[str] = []

    async def get(self, key: str) -> Any:  # noqa: ANN401
        self.get_calls.append(key)
        return self.data.get(key)

    async def set(self, key: str, value: Any) -> None:  # noqa: ANN401
        self.set_calls.append((key, value))
        self.data[key] = value


def _shield(**overrides: Any) -> Shield:  # noqa: ANN401
    return Shield.api("cached", when=_SignalError, **overrides)


async def test_cache_set_fires_on_success() -> None:
    """A successful call writes the return value to the cache."""
    cache = _SpyCache()
    s = _shield(cache=cache)

    async def fn(x: int) -> int:
        return x * 2

    assert await s.run(fn, 3) == 6  # noqa: PLR2004
    # The cache write is fire-and-forget; give the loop a tick to run it.
    await _flush_pending_tasks()
    assert len(cache.set_calls) == 1
    key, value = cache.set_calls[0]
    assert key.startswith("cached:")
    assert value == 6  # noqa: PLR2004


async def test_give_up_returns_cached_value_on_hit() -> None:
    """A give-up with a cache hit returns the cached value, no exception."""
    cache = _SpyCache()
    s = _shield(cache=cache)

    async def always_fails() -> None:
        raise _SignalError

    # Pre-populate the cache with the key the next call will compute.
    key = s._compute_key(s._state, always_fails, (), {})
    cache.data[key] = "from-cache"

    assert await s.run(always_fails) == "from-cache"


async def test_give_up_falls_through_on_cache_miss() -> None:
    """A miss continues to the fallback or re-raises."""
    cache = _SpyCache()
    s = _shield(cache=cache)

    async def always_fails() -> None:
        raise _SignalError

    with pytest.raises(_SignalError):
        await s.run(always_fails)


async def test_fallback_only_returns_synthesized_value() -> None:
    """With no cache, the fallback callable supplies the give-up value."""

    async def synth(exc: BaseException) -> str:
        assert isinstance(exc, _SignalError)
        return "default"

    s = _shield(fallback=synth)

    async def always_fails() -> None:
        raise _SignalError

    assert await s.run(always_fails) == "default"


async def test_sync_fallback_is_supported() -> None:
    """A plain `def` fallback works without `await`."""

    def synth(_exc: BaseException) -> int:
        return 42

    s = _shield(fallback=synth)

    async def always_fails() -> None:
        raise _SignalError

    assert await s.run(always_fails) == 42  # noqa: PLR2004


async def test_cache_then_fallback_order() -> None:
    """Cache hit wins over fallback. Cache miss falls to fallback."""
    cache = _SpyCache()

    async def synth(_exc: BaseException) -> str:
        return "synthesized"

    s = _shield(cache=cache, fallback=synth)

    # Cache miss -> fallback used.
    async def always_fails() -> None:
        raise _SignalError

    assert await s.run(always_fails) == "synthesized"

    # Pre-populate cache, retry: cache hit beats fallback.
    key = s._compute_key(s._state, always_fails, (), {})
    cache.data[key] = "cached-wins"
    assert await s.run(always_fails) == "cached-wins"


async def test_cache_key_callable_override() -> None:
    """A user `cache_key` callable controls the lookup key."""
    cache = _SpyCache()

    def key_fn(*args: Any, **_kwargs: Any) -> str:  # noqa: ANN401
        return f"static:{args[0]}"

    s = _shield(cache=cache, cache_key=key_fn)

    async def fn(symbol: str) -> str:
        return f"value-{symbol}"

    await s.run(fn, "AAPL")
    await _flush_pending_tasks()
    keys = [call[0] for call in cache.set_calls]
    assert "static:AAPL" in keys


async def test_cache_set_failure_is_swallowed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing cache write does not propagate, but it is reported.

    The written copy is what the shield serves when the primary fails, so
    a store that silently stops accepting writes must not look healthy.
    """

    class _BadCache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            return None

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            msg = "nope"
            raise RuntimeError(msg)

    s = _shield(cache=_BadCache())

    async def fn() -> str:
        return "ok"

    with caplog.at_level(
        logging.WARNING, logger="grelmicro.resilience.shield._shield"
    ):
        assert await s.run(fn) == "ok"
        await _flush_pending_tasks()

    failures = [r for r in caplog.records if "cache write failed" in r.message]
    assert failures
    assert failures[0].levelno == logging.WARNING


async def test_unbuildable_cache_key_keeps_the_result(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cache key that cannot be built fails the write, never the call.

    The call already ran, so raising here would hand the caller an error
    for work that was done.
    """
    # Arrange
    cache = _SpyCache()
    s = _shield(cache=cache, cache_key=lambda user: f"user:{user.id}")
    calls: list[object] = []

    async def charge(user: object) -> str:
        calls.append(user)
        return "charged"

    # Act
    with caplog.at_level(
        logging.WARNING, logger="grelmicro.resilience.shield._shield"
    ):
        result = await s.run(charge, None)
        await _flush_pending_tasks()

    # Assert
    assert result == "charged"
    assert calls == [None]
    assert cache.set_calls == []
    assert any("cache write failed" in r.message for r in caplog.records)


async def test_unreadable_argument_keeps_the_result() -> None:
    """An argument whose repr() raises fails the default key, never the call."""

    # Arrange
    class _Opaque:
        def __repr__(self) -> str:
            msg = "no repr"
            raise RuntimeError(msg)

    cache = _SpyCache()
    s = _shield(cache=cache)

    async def send(_item: object) -> str:
        return "sent"

    # Act
    result = await s.run(send, _Opaque())
    await _flush_pending_tasks()

    # Assert
    assert result == "sent"
    assert cache.set_calls == []


async def test_unbuildable_cache_key_on_give_up_reaches_the_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cache key that cannot be built on give-up is a read that failed.

    The fallback still answers, as it does for a cache that cannot be read.
    """

    # Arrange
    async def synth(_exc: BaseException) -> str:
        return "fallback"

    s = _shield(
        cache=_SpyCache(),
        cache_key=lambda user: f"user:{user.id}",
        fallback=synth,
    )

    async def always_fails(_user: object) -> None:
        raise _SignalError

    # Act
    with caplog.at_level(
        logging.WARNING, logger="grelmicro.resilience.shield._shield"
    ):
        result = await s.run(always_fails, None)

    # Assert
    assert result == "fallback"
    assert any("cache read failed" in r.message for r in caplog.records)


async def test_cache_get_failure_falls_through() -> None:
    """A failing cache read is logged and falls through to the next path."""

    class _BadCache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            msg = "boom"
            raise RuntimeError(msg)

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            return None

    async def synth(_exc: BaseException) -> str:
        return "fallback"

    s = _shield(cache=_BadCache(), fallback=synth)

    async def always_fails() -> None:
        raise _SignalError

    assert await s.run(always_fails) == "fallback"


async def test_cache_get_failure_is_reported_as_a_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing cache read is logged as a read, not as a write."""

    class _BadCache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            msg = "boom"
            raise RuntimeError(msg)

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            return None

    s = _shield(cache=_BadCache())

    async def always_fails() -> None:
        raise _SignalError

    with (
        caplog.at_level(
            logging.WARNING, logger="grelmicro.resilience.shield._shield"
        ),
        pytest.raises(_SignalError),
    ):
        await s.run(always_fails)

    messages = [r.message for r in caplog.records]
    assert any("cache read failed" in m for m in messages), messages
    assert not any("write" in m for m in messages), messages
    assert not any(f"{s.name}:" in m for m in messages), messages


async def test_repeated_cache_failures_log_once_per_interval(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A down cache must not log once per request for as long as it is down."""

    class _BadCache:
        async def get(self, _key: str) -> Any:  # noqa: ANN401
            return None

        async def set(self, _key: str, _value: Any) -> None:  # noqa: ANN401
            msg = "nope"
            raise RuntimeError(msg)

    s = _shield(cache=_BadCache())

    async def fn() -> str:
        return "ok"

    with caplog.at_level(
        logging.WARNING, logger="grelmicro.resilience.shield._shield"
    ):
        for _ in range(25):
            assert await s.run(fn) == "ok"
        await _flush_pending_tasks()

    failures = [r for r in caplog.records if "cache write failed" in r.message]
    assert len(failures) == 1, (
        f"25 failing writes logged {len(failures)} warnings, expected 1"
    )


async def test_give_up_never_serves_another_function_cached_value() -> None:
    """Two functions on one Shield keep their cached values apart.

    With equal arguments, the second function giving up re-raises rather
    than returning what the first function cached.
    """
    cache = _SpyCache()
    s = _shield(cache=cache)

    @s
    async def list_repos() -> list[str]:
        return ["a", "b"]

    @s
    async def get_repo() -> str:
        raise _SignalError

    assert await list_repos() == ["a", "b"]
    await _flush_pending_tasks()
    with pytest.raises(_SignalError):
        await get_repo()


async def test_give_up_never_serves_another_caller_secret_keyed_value() -> None:
    """Calls that differ only by a `SecretStr` argument use different keys."""
    cache = _SpyCache()
    s = _shield(cache=cache)
    fail = False

    async def profile(token: SecretStr) -> str:
        if fail:
            raise _SignalError
        return f"profile-of-{token.get_secret_value()}"

    assert await s.run(profile, SecretStr("alice-token")) == (
        "profile-of-alice-token"
    )
    await _flush_pending_tasks()
    fail = True
    with pytest.raises(_SignalError):
        await s.run(profile, SecretStr("bob-token"))
