"""Calls that end after their circuit has moved on to another round.

Each scenario holds calls inside a `CircuitBreaker` while the circuit
opens, turns half-open or closes, then ends them. A call's outcome must
count only in the round that admitted it. The scenarios take the backend
under test, so every adapter runs the same sequence.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from itertools import count
from typing import Any, Self

from grelmicro.resilience import CircuitBreaker, CircuitBreakerState
from grelmicro.resilience._protocol import CircuitBreakerBackend, _Admission

type WaitOut = Callable[[], Awaitable[None]]
"""Let the reset timeout of a just opened circuit elapse."""

type Scenario = Callable[
    [CircuitBreakerBackend, timedelta, WaitOut], Awaitable[None]
]
"""A round sequence run against one backend."""

type ReadRound = Callable[[str], Awaitable[int]]
"""Read the half-open round a backend stores for a breaker, by its name."""

_names = count()


class _BoomError(Exception):
    """The error a failing call raises."""


class _Call:
    """A call held inside the breaker until the test ends it."""

    def __init__(self, cb: CircuitBreaker) -> None:
        self._cb = cb
        self._entered = asyncio.Event()
        self._release = asyncio.Event()
        self._fail = False
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        async with self._cb:
            self._entered.set()
            await self._release.wait()
            if self._fail:
                raise _BoomError

    @classmethod
    async def start(cls, cb: CircuitBreaker) -> Self:
        """Start a call and return once the breaker admitted or refused it."""
        call = cls(cb)
        entered = asyncio.create_task(call._entered.wait())
        await asyncio.wait(
            {call._task, entered}, return_when=asyncio.FIRST_COMPLETED
        )
        entered.cancel()
        with suppress(asyncio.CancelledError):
            await entered
        return call

    @property
    def admitted(self) -> bool:
        """Whether the breaker let the call in."""
        return self._entered.is_set()

    async def finish(self, *, fail: bool = False) -> None:
        """End the call with a success, or with an error when `fail`."""
        self._fail = fail
        self._release.set()
        with suppress(_BoomError):
            await self._task

    async def cancel(self) -> None:
        """Cancel the call before it produces an outcome."""
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task

    async def refused(self) -> bool:
        """Whether the breaker refused the call, retrieving the refusal."""
        if self.admitted:
            await self.finish()
            return False
        with suppress(Exception):
            await self._task
        return True


def _breaker(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    *,
    error_threshold: int = 1,
    success_threshold: int = 1,
    half_open_capacity: int = 1,
) -> CircuitBreaker:
    return CircuitBreaker.consecutive_count(
        f"rounds-{next(_names)}",
        error_threshold=error_threshold,
        success_threshold=success_threshold,
        reset_timeout=reset_timeout,
        half_open_capacity=half_open_capacity,
        backend=backend,
    )


async def _open_then_half_open(cb: CircuitBreaker, wait_out: WaitOut) -> None:
    """Trip the circuit with one failure and let its reset timeout pass."""
    tripping = await _Call.start(cb)
    await tripping.finish(fail=True)
    assert cb.state is CircuitBreakerState.OPEN
    await wait_out()


async def closed_success_frees_no_probe_slot(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check a success admitted while closed frees no probe slot and counts not."""
    cb = _breaker(backend, reset_timeout, success_threshold=2)
    closed = await _Call.start(cb)
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)
    assert probe.admitted

    await closed.finish()

    assert cb.state is CircuitBreakerState.HALF_OPEN
    assert cb.metrics().consecutive_success_count == 0
    assert await (await _Call.start(cb)).refused()
    await probe.finish()
    assert cb.metrics().consecutive_success_count == 1


async def closed_success_never_closes(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check a success admitted while closed leaves a half-open circuit open."""
    cb = _breaker(backend, reset_timeout)
    closed = await _Call.start(cb)
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)

    await closed.finish()

    assert cb.state is CircuitBreakerState.HALF_OPEN
    await probe.finish()
    assert cb.state is CircuitBreakerState.CLOSED


async def closed_error_never_reopens(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check an error admitted while closed does not reopen the circuit."""
    cb = _breaker(backend, reset_timeout)
    closed = await _Call.start(cb)
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)

    await closed.finish(fail=True)

    assert cb.state is CircuitBreakerState.HALF_OPEN
    assert cb.metrics().consecutive_error_count == 0
    await probe.finish()
    assert cb.state is CircuitBreakerState.CLOSED


async def closed_cancel_frees_no_probe_slot(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check a call admitted while closed and cancelled frees no probe slot."""
    cb = _breaker(backend, reset_timeout)
    closed = await _Call.start(cb)
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)

    await closed.cancel()

    assert await (await _Call.start(cb)).refused()
    await probe.finish()
    assert cb.state is CircuitBreakerState.CLOSED


async def probe_error_after_close_never_reopens(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check a probe failing after another one closed the circuit is ignored."""
    cb = _breaker(backend, reset_timeout, half_open_capacity=2)
    await _open_then_half_open(cb, wait_out)
    first = await _Call.start(cb)
    second = await _Call.start(cb)
    assert second.admitted
    await first.finish()
    assert cb.state is CircuitBreakerState.CLOSED

    await second.finish(fail=True)

    assert cb.state is CircuitBreakerState.CLOSED
    assert cb.metrics().consecutive_error_count == 0


async def start_call(cb: CircuitBreaker) -> _Call:
    """Start a call held inside `cb` until the test ends it."""
    return await _Call.start(cb)


async def closed_admission_cancelled_frees_no_probe_slot(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
) -> None:
    """Check a closed admission whose caller left frees no probe slot later.

    The backend admits the call while closed, but the answer arrives once
    the caller was cancelled and the circuit has turned half-open. The
    admission is then given back in the background.
    """
    cb = _breaker(backend, reset_timeout)
    strategy: Any = cb._bound_strategy(backend)
    admit = strategy._admit
    decided: list[object] = []
    admitted = asyncio.Event()
    answer = asyncio.Event()

    async def slow_admit() -> object:
        admission = await admit()
        decided.append(admission)
        admitted.set()
        await answer.wait()
        return admission

    strategy._admit = slow_admit
    leaving = _Call(cb)
    await admitted.wait()
    del strategy._admit
    await leaving.cancel()
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)
    assert probe.admitted

    answer.set()
    for _ in range(20):
        await asyncio.sleep(0.01)

    assert await (await _Call.start(cb)).refused()
    await probe.finish()
    assert cb.state is CircuitBreakerState.CLOSED
    assert decided == [_Admission.CLOSED]


async def each_half_open_round_stores_a_larger_number(
    backend: CircuitBreakerBackend,
    reset_timeout: timedelta,
    wait_out: WaitOut,
    read_round: ReadRound,
) -> None:
    """Check each half-open round stores a larger number than the one before.

    The circuit turns half-open on its own twice, then by a manual
    transition. Probes still count as before.
    """
    cb = _breaker(backend, reset_timeout)
    await _open_then_half_open(cb, wait_out)
    probe = await _Call.start(cb)
    assert probe.admitted
    first = await read_round(cb.name)
    await probe.finish(fail=True)
    assert cb.state is CircuitBreakerState.OPEN

    await wait_out()
    probe = await _Call.start(cb)
    assert probe.admitted
    second = await read_round(cb.name)
    await cb._bound_strategy(backend).transition(
        desired=CircuitBreakerState.HALF_OPEN
    )
    third = await read_round(cb.name)
    await probe.finish()

    assert 0 < first < second < third
    assert cb.state is CircuitBreakerState.CLOSED


type StepClock = Callable[[], Awaitable[None]]
"""Move the backend clock between two rounds, or leave it where it is."""


async def rounds_never_repeat_across_a_close(
    backend: CircuitBreakerBackend,
    read_round: ReadRound,
    step_clock: StepClock,
) -> None:
    """Check a circuit never stores a round number twice, a close between.

    Each round starts by a manual transition and ends by a probe whose
    success closes the circuit, or by a manual close, which drops the
    stored state. `step_clock` runs between rounds, so a frozen clock or
    one that steps back is checked too.
    """
    cb = _breaker(backend, timedelta(seconds=30))
    strategy = cb._bound_strategy(backend)
    seen: list[int] = []
    for index in range(4):
        await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)
        seen.append(await read_round(cb.name))
        if index % 2:
            await strategy.transition(desired=CircuitBreakerState.CLOSED)
        else:
            probe = await _Call.start(cb)
            assert probe.admitted
            await probe.finish()
        assert cb.state is CircuitBreakerState.CLOSED
        await step_clock()

    assert seen == sorted(set(seen))


async def transitions_keep_the_round(
    backend: CircuitBreakerBackend,
    read_round: ReadRound,
) -> None:
    """Check a manual transition other than to half-open keeps the round."""
    cb = _breaker(backend, timedelta(seconds=30))
    strategy = cb._bound_strategy(backend)
    await strategy.transition(desired=CircuitBreakerState.HALF_OPEN)
    stored = await read_round(cb.name)

    for desired in (
        CircuitBreakerState.OPEN,
        CircuitBreakerState.FORCED_OPEN,
        CircuitBreakerState.FORCED_CLOSED,
    ):
        await strategy.transition(desired=desired)
        assert await read_round(cb.name) == stored, desired


ROUND_SCENARIOS: list[Scenario] = [
    closed_success_frees_no_probe_slot,
    closed_success_never_closes,
    closed_error_never_reopens,
    closed_cancel_frees_no_probe_slot,
    closed_admission_cancelled_frees_no_probe_slot,
    probe_error_after_close_never_reopens,
]
"""Every round sequence, for a backend test to parametrize over."""
