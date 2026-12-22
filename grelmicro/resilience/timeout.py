"""Timeout."""

from __future__ import annotations

import asyncio
import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Self

from pydantic import BaseModel, PositiveFloat
from typing_extensions import Doc

from grelmicro._async import is_async_callable
from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    new_from_config,
    resolve_config,
)
from grelmicro._wrapping import refuse_generator, refuse_registered
from grelmicro.metrics import _emit
from grelmicro.resilience.errors import DeadlineExceededError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from types import TracebackType

__all__ = [
    "Timeout",
    "TimeoutConfig",
]


def _current_task() -> asyncio.Task[Any]:
    """Return the current asyncio task or raise if none is running."""
    task = asyncio.current_task()
    if task is None:  # pragma: no cover
        msg = "Timeout requires a running asyncio task"
        raise RuntimeError(msg)
    return task


class TimeoutConfig(BaseModel, frozen=True, extra="forbid"):
    """Timeout policy configuration.

    Frozen Pydantic data class. Three-paths configuration: kwargs,
    instance, or env vars.

    Read more in the [Timeout](../resilience/timeout.md) docs.
    """

    seconds: Annotated[
        PositiveFloat,
        Doc(
            "Deadline in seconds. The inner block is cancelled and "
            "``DeadlineExceededError`` is raised when the deadline elapses."
        ),
    ]


@dataclass(frozen=True, slots=True)
class _State:
    """Read-side snapshot of the timeout config."""

    config: TimeoutConfig


class Timeout(Reconfigurable[TimeoutConfig]):
    """Timeout policy.

    A named, reusable async deadline with three-paths configuration
    and live reconfiguration. Use as an async context manager or as
    a decorator on async functions.

    Read more in the [Timeout](../resilience/timeout.md) docs.
    """

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                "The name of the timeout policy. Used as the env "
                "namespace and exposed via the ``name`` property."
            ),
        ],
        *,
        seconds: Annotated[
            PositiveFloat | None,
            Doc(
                "Deadline in seconds. Required unless the value comes from env."
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                "Whether to read environment variables. Defaults to "
                "the process-wide ``GREL_ENV_LOAD`` flag. "
                "Pass False when the values here are the whole "
                "truth, because env reads fill every field not passed."
            ),
        ] = None,
    ) -> None:
        """Initialize the timeout policy."""
        env_prefix, kind_prefix = env_prefixes("TIMEOUT", name)
        self._setup(
            name,
            resolve_config(
                TimeoutConfig,
                explicit=None,
                kwargs={"seconds": seconds},
                env_prefix=env_prefix,
                kind_env_prefix=kind_prefix,
                env_load=env_load,
            ),
        )
        self._track_reconfigure(env_prefix)

    def _setup(self, name: str, config: TimeoutConfig) -> None:
        """Wire the validated config and runtime state onto the instance."""
        self._name = name
        self._metric_attrs: dict[str, Any] = {"grelmicro.timeout.name": name}
        self._config = config
        self._state = _State(config=config)
        self._reconfigure_lock = asyncio.Lock()
        self._scopes: dict[
            asyncio.Task[Any], list[tuple[asyncio.Timeout, float]]
        ] = {}

    @property
    def name(self) -> str:
        """Return the timeout policy identity."""
        return self._name

    @classmethod
    def from_config(
        cls,
        name: Annotated[str, Doc("The name of the timeout policy.")],
        config: Annotated[
            TimeoutConfig,
            Doc("The pre-built timeout configuration."),
        ],
    ) -> Self:
        """Construct a `Timeout` from a name and a pre-built `TimeoutConfig`.

        The config is taken as-is: no environment variable is read, and
        the instance is not registered for live reconfiguration.
        """
        instance = new_from_config(cls, config)
        instance._setup(name, config)  # noqa: SLF001
        return instance

    async def __aenter__(self) -> Self:
        """Open a fresh deadline scope for the current task."""
        task = _current_task()
        seconds = self._state.config.seconds
        scope = asyncio.timeout(seconds)
        await scope.__aenter__()
        # The deadline travels with its scope, so a reconfigure mid-call
        # cannot make the error report a deadline this block never ran under.
        entry = (scope, seconds)
        stack = self._scopes.get(task)
        if stack is None:
            self._scopes[task] = [entry]
        else:
            stack.append(entry)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        """Close the most recently opened scope for the current task."""
        task = _current_task()
        stack = self._scopes[task]
        scope, seconds = stack.pop()
        if not stack:
            del self._scopes[task]
        try:
            await scope.__aexit__(exc_type, exc, tb)
        except TimeoutError:
            # `asyncio.timeout` reports the elapsed deadline as a bare
            # builtin, which carries nothing a caller or an HTTP response
            # can read. Restate it as the error that names the policy and
            # the deadline, still a builtin `TimeoutError` underneath.
            raise DeadlineExceededError(
                name=self._name, timeout=seconds
            ) from None
        finally:
            if scope.expired():
                _emit.incr(
                    "grelmicro.timeout.exceeded",
                    self._metric_attrs,
                    unit="{call}",
                )
        return None

    def __call__[**P, R](
        self, fn: Callable[P, Awaitable[R]], /
    ) -> Callable[P, Awaitable[R]]:
        """Decorate ``fn`` so each call runs under this timeout.

        Raises:
            TypeError: If `fn` is a generator function or is not async,
                or a registrar already holds it, so this would wrap
                direct calls alone.
        """
        refuse_registered(fn, f"Timeout {self._name!r}")
        return self._wrap(fn)

    def _wrap[**P, R](
        self, fn: Callable[P, Awaitable[R]], /
    ) -> Callable[P, Awaitable[R]]:
        """Wrap `fn` without the guard, for composing inside a `Stack`."""
        if not is_async_callable(fn):
            refuse_generator(fn, f"Timeout {self._name!r}")
            msg = (
                "Timeout only decorates async functions. asyncio cannot "
                f"cancel sync code, got {fn!r}."
            )
            raise TypeError(msg)

        @functools.wraps(fn)
        async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            async with self:
                return await fn(*args, **kwargs)

        return async_wrapper

    async def _apply_reconfigure(self, new_config: TimeoutConfig) -> None:
        """Publish a fresh snapshot. In-flight scopes keep their deadline."""
        self._state = _State(config=new_config)
