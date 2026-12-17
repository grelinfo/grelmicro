"""Every resilience pattern answers a generator function the same way.

A generator runs its body while it is iterated, not when it is called,
so a pattern around the call would protect building the generator and
nothing else. The patterns that refuse one share one guard and one
message. `Retry`, `Fallback` and `CircuitBreaker` on a sync generator warn
until 0.47.0, then refuse.
"""

import asyncio
import functools
import inspect
import types
import warnings
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest

from grelmicro._deprecation import (
    GENERATOR_FUNCTION,
    PENDING,
    generator_function,
)
from grelmicro._wrapping import (
    generator_message,
    is_generator,
    named,
    refuse_generator,
)
from grelmicro.errors import Grelmicro047Warning, GrelmicroFutureWarning
from grelmicro.metrics._naming import callable_name
from grelmicro.resilience import (
    Bulkhead,
    CircuitBreaker,
    Fallback,
    MemoryRateLimiterAdapter,
    RateLimiter,
    Retry,
    Shield,
    Stack,
    Timeout,
    fallback,
    retry,
    shield,
)
from grelmicro.resilience.circuitbreaker.memory import (
    MemoryCircuitBreakerAdapter,
)
from tests._future import assert_future_warning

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
    """A sync generator runs from a worker thread until 0.47.0, so it is still taken."""
    backend = MemoryCircuitBreakerAdapter()
    breaker = CircuitBreaker("cb", backend=backend)
    with pytest.warns(Grelmicro047Warning):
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


def sync_function() -> int:
    """Return one item, from a plain function."""
    return 1


_SYNC_GENERATORS = [
    entry
    for entry in _generators()
    if not entry[0].startswith(("async", "partial-of-async"))
]
"""Every spelling of a sync generator function."""


def _warning() -> list[tuple[str, str, str, Callable[[Any], Any]]]:
    """Return every pattern that warns on a generator function until 0.47.0.

    Each entry is a label, the name the message opens with, what the
    pattern misses today, and a way to apply the pattern.
    """
    return [
        ("Retry", "Retry 'r'", "retry", Retry("r", when=Exception)),
        ("@retry", "@retry", "retry", retry(when=Exception)),
        ("@retry.constant", "@retry", "retry", retry.constant(when=Exception)),
        (
            "@retry.exponential",
            "@retry",
            "retry",
            retry.exponential(when=Exception),
        ),
        (
            "Fallback",
            "Fallback 'f'",
            "fallback",
            Fallback("f", when=Exception, default=0),
        ),
        (
            "@fallback",
            "@fallback",
            "fallback",
            fallback(when=Exception, default=0),
        ),
    ]


def _breakers() -> list[tuple[str, str, str, Callable[[Any], Any]]]:
    """Return a circuit breaker and one of its keyed circuits, as `_warning` does."""
    breaker = _breaker()
    return [
        ("CircuitBreaker", "CircuitBreaker 'cb'", "circuit", breaker),
        (
            "CircuitBreaker.keyed",
            "CircuitBreaker 'cb:tenant'",
            "circuit",
            breaker.keyed("tenant"),
        ),
    ]


def _every_warning() -> list[tuple[str, str, str, Callable[[Any], Any]]]:
    """Return every pattern that warns, the circuit breaker included."""
    return [*_warning(), *_breakers()]


@pytest.mark.parametrize(
    ("label", "by", "pattern", "apply"),
    _warning(),
    ids=[entry[0] for entry in _warning()],
)
@pytest.mark.parametrize(
    ("kind", "target"),
    _generators(),
    ids=[kind for kind, _ in _generators()],
)
def test_retry_and_fallback_warn_on_a_generator_until_0_47(
    label: str,
    by: str,
    pattern: Any,  # noqa: ANN401
    apply: Callable[[Any], Any],
    kind: str,
    target: Callable[..., Any],
) -> None:
    """A sync or async generator is still wrapped, and the decorator warns."""
    assert_future_warning(
        generator_function(function=named(target), by=by, pattern=pattern),
        default=lambda: apply(target),
        explicit=lambda: (apply(coroutine_function), apply(sync_function)),
    )
    assert label
    assert kind


@pytest.mark.parametrize(
    ("label", "by", "pattern", "apply"),
    _breakers(),
    ids=[entry[0] for entry in _breakers()],
)
@pytest.mark.parametrize(
    ("kind", "target"),
    _SYNC_GENERATORS,
    ids=[kind for kind, _ in _SYNC_GENERATORS],
)
def test_circuit_breaker_warns_on_a_sync_generator_until_0_47(
    label: str,
    by: str,
    pattern: Any,  # noqa: ANN401
    apply: Callable[[Any], Any],
    kind: str,
    target: Callable[..., Any],
) -> None:
    """A sync generator is still wrapped, and the decorator warns."""
    assert_future_warning(
        generator_function(function=named(target), by=by, pattern=pattern),
        default=lambda: apply(target),
        explicit=lambda: (apply(coroutine_function), apply(sync_function)),
    )
    assert label
    assert kind


@pytest.mark.parametrize(
    ("label", "by", "pattern", "apply"),
    _every_warning(),
    ids=[entry[0] for entry in _every_warning()],
)
def test_one_decoration_warns_once_at_the_decorated_line(
    label: str,
    by: str,
    pattern: str,
    apply: Callable[[Any], Any],
) -> None:
    """The warning reports the line that applied the decorator, once."""
    frame = inspect.currentframe()
    assert frame is not None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        decorated_at = frame.f_lineno + 1
        apply(sync_gen)

    assert [type(w.message) for w in caught] == [Grelmicro047Warning]
    assert caught[0].filename == __file__
    assert caught[0].lineno == decorated_at
    assert str(caught[0].message).startswith(f"{by} refuses")
    assert label
    assert pattern


@pytest.mark.parametrize(
    ("label", "by", "pattern", "apply"),
    _warning(),
    ids=[entry[0] for entry in _warning()],
)
def test_calling_the_wrapped_generator_warns_nothing_more(
    label: str,
    by: str,
    pattern: str,
    apply: Callable[[Any], Any],
) -> None:
    """Only the decoration warns, and each call runs as before."""
    with pytest.warns(Grelmicro047Warning):
        wrapped = apply(sync_gen)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert list(wrapped()) == [1]
        assert list(wrapped()) == [1]

    assert caught == []
    assert label
    assert by
    assert pattern


def test_the_retry_warning_says_the_error_escapes_with_no_retry() -> None:
    """The message names the pattern, the function, the release and the fix."""
    entry = generator_function(
        function="rows", by="Retry 'db'", pattern="retry"
    )

    assert entry.message == (
        "Retry 'db' refuses the generator function rows with `TypeError` "
        "from 0.47.0. Until then Retry 'db' wraps only the call that builds "
        "the generator, and the body runs later, while the generator is "
        "iterated. An error raised there escapes with no retry. Wrap the "
        "function that consumes the generator, or the call inside its body."
    )


def test_the_fallback_warning_says_the_error_escapes_with_no_value() -> None:
    """A fallback never answers an error raised while iterating."""
    entry = generator_function(
        function="rows", by="@fallback", pattern="fallback"
    )

    assert "An error raised there escapes with no fallback value." in (
        entry.message
    )


def test_the_circuit_warning_says_a_failed_stream_counts_as_a_success() -> None:
    """The breaker records the call that built the stream, which succeeded."""
    entry = generator_function(
        function="rows", by="CircuitBreaker 'cb'", pattern="circuit"
    )

    assert "A stream that fails there is counted as a success." in (
        entry.message
    )


def test_the_change_is_pending_for_0_47() -> None:
    """The warning is listed, and its category is the 0.47.0 one."""
    assert GENERATOR_FUNCTION in PENDING
    assert GENERATOR_FUNCTION.switch_in == "0.47.0"
    assert GENERATOR_FUNCTION.category is Grelmicro047Warning
    assert Grelmicro047Warning.switch_in == "0.47.0"


def test_retry_on_a_generator_lets_the_error_escape_with_no_retry() -> None:
    """What the warning says: the body fails once, and nothing retries it."""
    runs: list[int] = []

    def rows() -> Iterator[int]:
        runs.append(1)
        yield 1
        raise ConnectionError

    with pytest.warns(Grelmicro047Warning):
        wrapped = retry.constant(when=ConnectionError, attempts=3)(rows)

    with pytest.raises(ConnectionError):
        list(wrapped())
    assert runs == [1]


async def test_a_circuit_breaker_counts_a_failed_stream_as_a_success() -> None:
    """What the warning says: the breaker sees the build, not the failure."""
    backend = MemoryCircuitBreakerAdapter()
    breaker = CircuitBreaker("cb", backend=backend)

    def rows() -> Iterator[int]:
        yield 1
        raise ConnectionError

    with pytest.warns(Grelmicro047Warning):
        wrapped = breaker(rows)

    def consume() -> None:
        with pytest.raises(ConnectionError):
            list(wrapped())

    async with backend:
        await asyncio.to_thread(consume)

    assert breaker.metrics().total_success_count == 1
    assert breaker.metrics().total_error_count == 0


@pytest.mark.parametrize(
    ("label", "by", "pattern", "apply"),
    _every_warning(),
    ids=[entry[0] for entry in _every_warning()],
)
@pytest.mark.parametrize(
    "target",
    [coroutine_function, AsyncClient(), sync_function, marked_coroutine],
    ids=[
        "coroutine-function",
        "async-callable-object",
        "sync-function",
        "marked-coroutine",
    ],
)
def test_a_function_that_runs_when_called_warns_nothing(
    label: str,
    by: str,
    pattern: str,
    apply: Callable[[Any], Any],
    target: Callable[..., Any],
) -> None:
    """A plain function, and a generator marked as a coroutine, wrap silently."""
    with warnings.catch_warnings():
        warnings.simplefilter("error", GrelmicroFutureWarning)
        assert callable(apply(target))

    assert label
    assert by
    assert pattern


def test_a_stack_with_retry_refuses_rather_than_warns() -> None:
    """A Stack refuses a generator, whatever patterns it holds."""
    stack = Stack("s", patterns=[Retry("r", when=Exception)])

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(TypeError) as caught:
            stack(sync_gen)

    assert str(caught.value) == generator_message(sync_gen, "Stack 's'")
