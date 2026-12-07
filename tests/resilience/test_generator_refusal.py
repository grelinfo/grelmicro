"""Every resilience pattern answers a generator function the same way.

A generator runs its body while it is iterated, not when it is called,
so a pattern around the call would protect building the generator and
nothing else. The patterns that refuse one share one guard and one
message.
"""

import asyncio
import functools
import inspect
import types
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from grelmicro._wrapping import (
    generator_message,
    is_generator,
    refuse_generator,
)
from grelmicro.metrics._naming import callable_name
from grelmicro.resilience import (
    Bulkhead,
    CircuitBreaker,
    MemoryRateLimiterAdapter,
    RateLimiter,
    Shield,
    Stack,
    Timeout,
    shield,
)
from grelmicro.resilience.circuitbreaker.memory import (
    MemoryCircuitBreakerAdapter,
)

pytestmark = [pytest.mark.timeout(5)]


async def async_gen() -> AsyncIterator[int]:
    """Yield one item, from an async generator function."""
    yield 1


def sync_gen() -> Iterator[int]:
    """Yield one item, from a generator function."""
    yield 1


class AsyncGenClient:
    """A callable object whose call builds an async generator."""

    async def __call__(self) -> AsyncIterator[int]:
        """Yield one item."""
        yield 1


class SyncGenClient:
    """A callable object whose call builds a generator."""

    def __call__(self) -> Iterator[int]:
        """Yield one item."""
        yield 1


def _generators() -> list[tuple[str, Callable[..., Any]]]:
    """Return every spelling of a generator function, with a label."""
    return [
        ("async-function", async_gen),
        ("sync-function", sync_gen),
        ("async-callable-object", AsyncGenClient()),
        ("sync-callable-object", SyncGenClient()),
        ("partial-of-async-function", functools.partial(async_gen)),
        (
            "partial-of-async-callable-object",
            functools.partial(AsyncGenClient()),
        ),
        ("partial-of-sync-callable-object", functools.partial(SyncGenClient())),
    ]


def _limiter() -> RateLimiter:
    """Return a rate limiter on a memory backend."""
    return RateLimiter.token_bucket(
        "rl", capacity=1, refill_rate=1, backend=MemoryRateLimiterAdapter()
    )


_BUILT_SHIELD = "built shield"
"""Stands for the `Shield` a `@shield.*` decorator builds, named after the function."""


def _refusing() -> list[tuple[str, str, Callable[[Any], Any]]]:
    """Return every pattern that refuses a generator function.

    Each entry is a label, the name the message opens with, and a way to
    apply the pattern.
    """
    bulkhead = Bulkhead("b", max_concurrent=1)
    timeout = Timeout("t", seconds=1)
    return [
        ("Stack", "Stack 's'", Stack("s", patterns=[Timeout("t", seconds=1)])),
        ("Bulkhead", "Bulkhead 'b'", bulkhead),
        ("Bulkhead._wrap", "Bulkhead 'b'", bulkhead._wrap),
        ("Timeout", "Timeout 't'", timeout),
        ("Timeout._wrap", "Timeout 't'", timeout._wrap),
        ("RateLimiter", "RateLimiter 'rl'", _limiter()),
        (
            "RateLimiterBinding",
            "RateLimiter 'rl'",
            _limiter()(key_template="k"),
        ),
        ("Shield", "Shield 'sh'", Shield.api("sh", when=TimeoutError)),
        ("@shield.api", _BUILT_SHIELD, shield.api(when=TimeoutError)),
        (
            "@shield.internal",
            _BUILT_SHIELD,
            shield.internal(when=TimeoutError),
        ),
        ("@shield.slow", _BUILT_SHIELD, shield.slow(when=TimeoutError)),
    ]


@pytest.mark.parametrize(
    ("label", "by", "apply"),
    _refusing(),
    ids=[label for label, _, _ in _refusing()],
)
@pytest.mark.parametrize(
    ("kind", "target"),
    _generators(),
    ids=[kind for kind, _ in _generators()],
)
def test_every_refusing_pattern_names_the_generator(
    label: str,
    by: str,
    apply: Callable[[Any], Any],
    kind: str,
    target: Callable[..., Any],
) -> None:
    """The refusal opens with the pattern and explains the generator."""
    if by == _BUILT_SHIELD:
        by = f"Shield {callable_name(target)!r}"

    with pytest.raises(TypeError) as caught:
        apply(target)

    assert str(caught.value) == generator_message(target, by)

    assert label
    assert kind


async def test_stack_run_refuses_with_the_shared_message() -> None:
    """`Stack.run` refuses what the decorator refuses."""
    stack = Stack("s", patterns=[Timeout("t", seconds=1)])

    with pytest.raises(TypeError) as caught:
        await stack.run(async_gen)  # type: ignore[arg-type]  # ty: ignore[invalid-argument-type]

    assert str(caught.value) == generator_message(async_gen, "Stack 's'")


@pytest.mark.parametrize(
    ("kind", "target"),
    _generators(),
    ids=[kind for kind, _ in _generators()],
)
async def test_shield_run_refuses_with_the_shared_message(
    kind: str, target: Callable[..., Any]
) -> None:
    """`Shield.run` refuses a generator rather than calling it."""
    instance = Shield.api("sh", when=TimeoutError)

    with pytest.raises(TypeError) as caught:
        await instance.run(target)

    assert str(caught.value) == generator_message(target, "Shield 'sh'")

    assert kind


def test_the_message_tells_what_to_wrap_instead() -> None:
    """The refusal names the function and where the pattern belongs."""
    with pytest.raises(TypeError) as caught:
        refuse_generator(async_gen, "Retry 'db'")

    assert str(caught.value) == (
        "Retry 'db' does not wrap async_gen, because a generator runs its "
        "body while it is iterated and not when it is called, so Retry "
        "'db' would only wrap building the generator. Wrap the function "
        "that consumes it, or the call inside the body."
    )


async def coroutine_function() -> int:
    """Return one item, from a coroutine function."""
    return 1


class AsyncClient:
    """A callable object whose call is a coroutine."""

    async def __call__(self) -> int:
        """Return one item."""
        return 1


@pytest.mark.parametrize(
    "target",
    [coroutine_function, AsyncClient(), len, object()],
    ids=["coroutine-function", "async-callable-object", "builtin", "object"],
)
def test_a_function_that_runs_when_called_is_left_alone(
    target: object,
) -> None:
    """Only a generator is refused."""
    assert not is_generator(target)
    refuse_generator(target, "Retry 'db'")


@pytest.mark.parametrize(
    ("kind", "target"),
    _generators(),
    ids=[kind for kind, _ in _generators()],
)
def test_every_spelling_of_a_generator_is_detected(
    kind: str, target: Callable[..., Any]
) -> None:
    """A plain function and a callable object read the same."""
    assert is_generator(target)
    assert kind


_ASYNC_ONLY = [entry for entry in _refusing() if entry[0] != "Stack"]
"""The patterns that refuse a function only when it is not async.

`Stack` refuses every generator function, marked as a coroutine or not.
"""


@inspect.markcoroutinefunction
@types.coroutine
def marked_coroutine() -> Iterator[Any]:
    """Await once, from a generator marked as a coroutine function."""
    yield from asyncio.sleep(0).__await__()


@pytest.mark.parametrize(
    ("label", "by", "apply"),
    _ASYNC_ONLY,
    ids=[label for label, _, _ in _ASYNC_ONLY],
)
def test_every_pattern_still_takes_a_generator_marked_as_a_coroutine(
    label: str, by: str, apply: Callable[[Any], Any]
) -> None:
    """A generator marked as a coroutine function is async, so it is wrapped."""
    assert callable(apply(marked_coroutine))

    assert label
    assert by


async def test_shield_run_still_takes_a_generator_marked_as_a_coroutine() -> (
    None
):
    """`Shield.run` awaits a generator marked as a coroutine function."""
    sh = Shield.api("sh", when=TimeoutError)

    assert await sh.run(marked_coroutine) is None  # ty: ignore[invalid-argument-type]


def _breaker() -> CircuitBreaker:
    """Return a circuit breaker on a memory backend."""
    return CircuitBreaker("cb", backend=MemoryCircuitBreakerAdapter())


_ASYNC_GENERATORS = [
    entry
    for entry in _generators()
    if entry[0].startswith(("async", "partial-of-async"))
]
"""Every spelling of an async generator function."""


@pytest.mark.parametrize(
    "wrap", ["decorator", "_wrap", "keyed"], ids=["decorator", "_wrap", "keyed"]
)
@pytest.mark.parametrize(
    ("kind", "target"),
    _ASYNC_GENERATORS,
    ids=[kind for kind, _ in _ASYNC_GENERATORS],
)
def test_circuit_breaker_refuses_an_async_generator(
    wrap: str, kind: str, target: Callable[..., Any]
) -> None:
    """Every call would fail, so the breaker refuses it when decorating."""
    breaker = _breaker()
    apply = {
        "decorator": breaker,
        "_wrap": breaker._wrap,
        "keyed": breaker.keyed("tenant"),
    }[wrap]
    by = (
        "CircuitBreaker 'cb:tenant'"
        if wrap == "keyed"
        else "CircuitBreaker 'cb'"
    )

    with pytest.raises(TypeError) as caught:
        apply(target)

    assert str(caught.value) == generator_message(target, by)
    assert kind


async def test_circuit_breaker_still_wraps_a_sync_generator() -> None:
    """A sync generator runs from a worker thread today, so it is still taken."""
    backend = MemoryCircuitBreakerAdapter()
    breaker = CircuitBreaker("cb", backend=backend)
    wrapped = breaker(sync_gen)

    async with backend:
        assert await asyncio.to_thread(lambda: list(wrapped())) == [1]


@pytest.mark.parametrize(
    "target",
    [coroutine_function, AsyncClient(), marked_coroutine],
    ids=["coroutine-function", "async-callable-object", "marked-coroutine"],
)
async def test_circuit_breaker_still_wraps_an_async_function(
    target: Callable[..., Any],
) -> None:
    """A coroutine function, however spelled, runs under the breaker."""
    backend = MemoryCircuitBreakerAdapter()
    breaker = CircuitBreaker("cb", backend=backend)
    wrapped = breaker(target)

    async with backend:
        await wrapped()

    assert breaker.metrics().total_success_count == 1


def test_only_an_async_generator_is_detected_without_sync() -> None:
    """`sync=False` leaves a sync generator alone."""
    assert is_generator(async_gen, sync=False)
    assert is_generator(AsyncGenClient(), sync=False)
    assert is_generator(functools.partial(async_gen), sync=False)
    assert not is_generator(sync_gen, sync=False)
    assert not is_generator(SyncGenClient(), sync=False)
    assert not is_generator(functools.partial(SyncGenClient()), sync=False)
    refuse_generator(sync_gen, "CircuitBreaker 'cb'", sync=False)
