"""Memory Provider."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Self

from grelmicro.providers._base import Provider

if TYPE_CHECKING:
    from types import TracebackType

    from grelmicro.cache.memory import MemoryCacheAdapter
    from grelmicro.coordination.memory import (
        MemoryLeaderElectionAdapter,
        MemoryLockAdapter,
        MemoryReadWriteLockAdapter,
        MemoryScheduleAdapter,
        MemorySemaphoreAdapter,
    )
    from grelmicro.outbox.memory import MemoryOutboxAdapter
    from grelmicro.resilience.circuitbreaker.memory import (
        MemoryCircuitBreakerAdapter,
    )
    from grelmicro.resilience.ratelimiter.memory import (
        MemoryRateLimiterAdapter,
    )
    from grelmicro.task.memory import MemoryJobAdapter


__all__ = [
    "MemoryProvider",
]


_SQL_OUTBOX_SETTINGS = frozenset({"table", "auto_migrate", "notify"})
"""Outbox settings that describe a database, which memory has none of."""


class MemoryProvider(Provider):
    """In-process provider.

    Gives Memory the same provider-direct surface as Redis, Postgres, and
    SQLite. Each factory hands back one cached adapter per kind, so the
    provider owns a single in-process store per kind instead of handing out
    disconnected islands. `memory.lock_backend()` called twice returns the same
    `MemoryLockAdapter`, so a later call re-fetches the live store for a test
    or an introspection. Wire each kind into one component, the same way you
    would a Redis adapter. The provider owns no external resource: it stores
    state in process and disappears on restart.

    Use it for tests and single-process apps. Reach for a Redis, Postgres,
    or SQLite provider for durable, distributed coordination.

    ```python
    from grelmicro import Grelmicro
    from grelmicro.coordination import Coordination
    from grelmicro.providers.memory import MemoryProvider

    memory = MemoryProvider()
    micro = Grelmicro(uses=[memory, Coordination(memory)])
    ```

    Read more in the [Providers](../providers/index.md) docs.
    """

    short_name: ClassVar[str] = "memory"

    def __init__(self) -> None:
        """Initialize the provider with empty per-kind adapter stores."""
        self._lock: MemoryLockAdapter | None = None
        self._leaderelection: MemoryLeaderElectionAdapter | None = None
        self._schedule: MemoryScheduleAdapter | None = None
        self._job: MemoryJobAdapter | None = None
        self._rwlock: MemoryReadWriteLockAdapter | None = None
        self._semaphore: MemorySemaphoreAdapter | None = None
        self._cache: MemoryCacheAdapter | None = None
        self._outbox: MemoryOutboxAdapter | None = None
        self._ratelimiter: MemoryRateLimiterAdapter | None = None
        self._circuitbreaker: MemoryCircuitBreakerAdapter | None = None

    def __repr__(self) -> str:
        """Return a representation of the provider."""
        return "MemoryProvider()"

    def lock_backend(self, **kwargs: Any) -> MemoryLockAdapter:  # noqa: ANN401
        """Return the shared `MemoryLockAdapter` for this provider."""
        if self._lock is None:
            from grelmicro.coordination.memory import (  # noqa: PLC0415
                MemoryLockAdapter,
            )

            self._lock = MemoryLockAdapter(**kwargs)
        return self._lock

    def readwritelock_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> MemoryReadWriteLockAdapter:
        """Return the shared `MemoryReadWriteLockAdapter` for this provider."""
        if self._rwlock is None:
            from grelmicro.coordination.memory import (  # noqa: PLC0415
                MemoryReadWriteLockAdapter,
            )

            self._rwlock = MemoryReadWriteLockAdapter(**kwargs)
        return self._rwlock

    def leaderelection_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> MemoryLeaderElectionAdapter:
        """Return the shared `MemoryLeaderElectionAdapter` for this provider."""
        if self._leaderelection is None:
            from grelmicro.coordination.memory import (  # noqa: PLC0415
                MemoryLeaderElectionAdapter,
            )

            self._leaderelection = MemoryLeaderElectionAdapter(**kwargs)
        return self._leaderelection

    def schedule_backend(self, **kwargs: Any) -> MemoryScheduleAdapter:  # noqa: ANN401
        """Return the shared `MemoryScheduleAdapter` for this provider."""
        if self._schedule is None:
            from grelmicro.coordination.memory import (  # noqa: PLC0415
                MemoryScheduleAdapter,
            )

            self._schedule = MemoryScheduleAdapter(**kwargs)
        return self._schedule

    def job_backend(self, **kwargs: Any) -> MemoryJobAdapter:  # noqa: ANN401
        """Return the shared `MemoryJobAdapter` for this provider."""
        if self._job is None:
            from grelmicro.task.memory import MemoryJobAdapter  # noqa: PLC0415

            self._job = MemoryJobAdapter(**kwargs)
        return self._job

    def semaphore_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> MemorySemaphoreAdapter:
        """Return the shared `MemorySemaphoreAdapter` for this provider."""
        if self._semaphore is None:
            from grelmicro.coordination.memory import (  # noqa: PLC0415
                MemorySemaphoreAdapter,
            )

            self._semaphore = MemorySemaphoreAdapter(**kwargs)
        return self._semaphore

    def cache_backend(self, **kwargs: Any) -> MemoryCacheAdapter:  # noqa: ANN401
        """Return the shared `MemoryCacheAdapter` for this provider."""
        if self._cache is None:
            from grelmicro.cache.memory import (  # noqa: PLC0415
                MemoryCacheAdapter,
            )

            self._cache = MemoryCacheAdapter(**kwargs)
        return self._cache

    def outbox_backend(self, **kwargs: Any) -> MemoryOutboxAdapter:  # noqa: ANN401
        """Return the shared `MemoryOutboxAdapter` for this provider.

        The staging settings a SQL outbox takes (`table`, `auto_migrate`,
        `notify`) describe a database, so they are accepted and ignored here:
        messages live in a dict and the relay is woken directly. Any other
        keyword raises, as it does on every other factory.

        Raises:
            TypeError: If a keyword other than the SQL staging settings is
                passed.
        """
        unexpected = sorted(set(kwargs) - _SQL_OUTBOX_SETTINGS)
        if unexpected:
            msg = (
                f"MemoryProvider.outbox_backend() got an unexpected keyword argument "
                f"{unexpected[0]!r}"
            )
            raise TypeError(msg)
        if self._outbox is None:
            from grelmicro.outbox.memory import (  # noqa: PLC0415
                MemoryOutboxAdapter,
            )

            self._outbox = MemoryOutboxAdapter()
        return self._outbox

    def ratelimiter_backend(self, **kwargs: Any) -> MemoryRateLimiterAdapter:  # noqa: ANN401
        """Return the shared `MemoryRateLimiterAdapter` for this provider."""
        if self._ratelimiter is None:
            from grelmicro.resilience.ratelimiter.memory import (  # noqa: PLC0415
                MemoryRateLimiterAdapter,
            )

            self._ratelimiter = MemoryRateLimiterAdapter(**kwargs)
        return self._ratelimiter

    def circuitbreaker_backend(
        self,
        **kwargs: Any,  # noqa: ANN401
    ) -> MemoryCircuitBreakerAdapter:
        """Return the shared `MemoryCircuitBreakerAdapter` for this provider."""
        if self._circuitbreaker is None:
            from grelmicro.resilience.circuitbreaker.memory import (  # noqa: PLC0415
                MemoryCircuitBreakerAdapter,
            )

            self._circuitbreaker = MemoryCircuitBreakerAdapter(**kwargs)
        return self._circuitbreaker

    async def check(self) -> None:
        """Report readiness. The in-process backend is always ready."""

    async def __aenter__(self) -> Self:
        """Open the provider. It owns no external resource."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Close the provider. It owns no external resource."""
