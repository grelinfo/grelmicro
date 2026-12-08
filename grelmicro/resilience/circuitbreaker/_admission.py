"""Admission of a circuit breaker call, tied to the round that admitted it."""

from __future__ import annotations

from abc import abstractmethod
from enum import IntEnum
from typing import TYPE_CHECKING, Protocol

from grelmicro.resilience._protocol import CircuitBreakerStrategy

if TYPE_CHECKING:
    from grelmicro.resilience._protocol import CircuitBreakerSnapshot


class _Admission(IntEnum):
    """How a strategy answered one admission.

    Only `REFUSED` is false, so the answer reads as the `try_acquire`
    boolean.
    """

    REFUSED = 0
    """The call was refused."""

    CLOSED = 1
    """The call was admitted outside a probe round."""

    PROBE = 2
    """The call was admitted as a half-open probe and holds a slot."""

    UNKNOWN = 3
    """The call was admitted by a strategy that tells no rounds apart."""


def _outside_its_round(admission: _Admission, *, half_open: bool) -> bool:
    """Tell whether the circuit has left the round that admitted a call.

    A probe belongs to a half-open circuit and any other call to a
    circuit that is not. An `UNKNOWN` admission counts wherever it ends.
    """
    if admission is _Admission.PROBE:
        return not half_open
    if admission is _Admission.CLOSED:
        return half_open
    return False


class _Rounds(Protocol):
    """The admission steps `CircuitBreaker` drives for each call."""

    async def _admit(self) -> _Admission:
        """Admit a call and tell in which round."""
        ...

    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record an outcome, ignored once its round has ended."""
        ...

    async def _give_back(self, admission: _Admission) -> None:
        """Return the probe slot of a call that produced no outcome."""
        ...


class _RoundAwareStrategy(CircuitBreakerStrategy):
    """A strategy that records an outcome only in the round that admitted it.

    `CircuitBreaker` keeps the `_Admission` of each call and hands it
    back with the outcome. The protocol methods know no admission, so
    they count an outcome wherever it ends.
    """

    @abstractmethod
    async def _admit(self) -> _Admission:
        """Admit a call and tell in which round."""

    @abstractmethod
    async def _record(
        self, *, success: bool, admission: _Admission
    ) -> CircuitBreakerSnapshot:
        """Record an outcome, ignored once its round has ended."""

    @abstractmethod
    async def _give_back(self, admission: _Admission) -> None:
        """Return the probe slot of a call that produced no outcome."""

    async def try_acquire(self) -> bool:
        """Attempt to admit a call."""
        return bool(await self._admit())

    async def abandon(self) -> None:
        """Give back an admission that produced no outcome."""
        await self._give_back(_Admission.UNKNOWN)

    async def record_outcome(
        self,
        *,
        success: bool,
        duration: float = 0.0,  # noqa: ARG002
    ) -> CircuitBreakerSnapshot:
        """Record a call outcome and return the resulting snapshot."""
        return await self._record(success=success, admission=_Admission.UNKNOWN)


class _PublicRounds:
    """Drive a strategy that tells no rounds apart through its protocol."""

    def __init__(self, strategy: CircuitBreakerStrategy) -> None:
        self._strategy = strategy

    async def _admit(self) -> _Admission:
        if await self._strategy.try_acquire():
            return _Admission.UNKNOWN
        return _Admission.REFUSED

    async def _record(
        self,
        *,
        success: bool,
        admission: _Admission,  # noqa: ARG002
    ) -> CircuitBreakerSnapshot:
        return await self._strategy.record_outcome(success=success)

    async def _give_back(self, admission: _Admission) -> None:  # noqa: ARG002
        await self._strategy.abandon()


def _round_aware(strategy: CircuitBreakerStrategy) -> _Rounds:
    """Return `strategy` able to tell rounds apart, wrapping it if needed."""
    if isinstance(strategy, _RoundAwareStrategy):
        return strategy
    return _PublicRounds(strategy)
