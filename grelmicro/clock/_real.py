"""Real (wall-clock) clock backend."""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Annotated, ClassVar, Self

from typing_extensions import Doc

from grelmicro.clock._seam import install_clock, restore_clock

if TYPE_CHECKING:
    from types import TracebackType


class RealClock:
    """The production clock: `time.monotonic` and `asyncio.sleep`.

    This is the default behavior even when no clock is registered. Register it
    explicitly (`Grelmicro(uses=[RealClock()])`) only to make the choice
    visible, or to shadow a `VirtualClock` in a nested scope.
    """

    kind: ClassVar[str] = "clock"

    def __init__(
        self,
        *,
        name: Annotated[
            str,
            Doc("Registration name when used as a component."),
        ] = "default",
    ) -> None:
        """Initialize the clock."""
        self._name = name

    @property
    def name(self) -> str:
        """Return the registration name."""
        return self._name

    def monotonic(self) -> float:
        """Return `time.monotonic()`."""
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        """Sleep with `asyncio.sleep()`."""
        await asyncio.sleep(seconds)

    async def __aenter__(self) -> Self:
        """Install this clock for the surrounding scope."""
        install_clock(self)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Restore the previously active clock."""
        restore_clock()
