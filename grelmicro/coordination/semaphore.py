"""Semaphore."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Self
from weakref import WeakKeyDictionary

from pydantic import PositiveInt
from typing_extensions import Doc

from grelmicro._app import resolve_ambient
from grelmicro._async import run_to_completion, sleep_or_stop
from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    resolve_config,
)
from grelmicro._environment import record_coordination
from grelmicro.coordination._base import (
    assert_worker_unchanged,
    jittered_interval,
)
from grelmicro.coordination._hold import Hold, RenewedHold
from grelmicro.coordination._metrics import (
    ACQUIRED,
    ERROR,
    LOST,
    SUCCESS,
    UNAVAILABLE,
    LockMetrics,
)
from grelmicro.coordination._protocol import SemaphoreBackend
from grelmicro.coordination._tokens import (
    generate_task_token,
    generate_token_nonce,
)
from grelmicro.coordination.errors import (
    CoordinationBackendError,
    LockAcquireError,
    LockExtendError,
    LockLockedCheckError,
    LockNotOwnedError,
    LockOwnedCheckError,
    LockReentrantError,
    LockReleaseError,
)
from grelmicro.coordination.lock import LockConfig, validate_lock_name
from grelmicro.errors import LockTimeoutError, WouldBlockError

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType
    from uuid import UUID

    from grelmicro.coordination._protocol import Seconds

logger = getLogger("grelmicro.coordination")

_NO_BACKEND: Final = (
    "Semaphore({name!r}) resolved no backend.",
    (
        "Register a Coordination component, pass backend=, or run the call "
        "inside `async with micro:`."
    ),
)
"""What `backend` raises when no `backend=` was passed and none resolves."""

NO_KUBERNETES: Final = (
    "Kubernetes has no semaphore backend: a Lease holds one holder, so it "
    "cannot share a limit of N. Run the Semaphore on Redis, Valkey, "
    "Postgres, or SQLite, and keep the Kubernetes Lease for Lock and "
    "LeaderElection."
)
"""Why a Kubernetes adapter is refused, and what to use instead."""


def _check_backend(backend: object) -> None:
    """Refuse a backend that is not a `SemaphoreBackend`, naming the fix.

    Raises:
        CoordinationBackendError: If `backend` cannot hold permits.
    """
    if isinstance(backend, SemaphoreBackend):
        return
    kind = type(backend)
    if kind.__module__.startswith("grelmicro.coordination.kubernetes"):
        raise CoordinationBackendError(NO_KUBERNETES)
    msg = (
        f"{kind.__name__} is not a SemaphoreBackend. Pass a semaphore "
        f"backend, such as RedisProvider(...).semaphore_backend()."
    )
    raise CoordinationBackendError(msg)


@dataclass(frozen=True, slots=True)
class SemaphorePermit:
    """The result of a granted semaphore acquisition.

    Returned by `Semaphore.acquire`, `Semaphore.acquire_nowait`, and
    `Semaphore.__aenter__`. Each acquisition is its own permit under its
    own token.
    """

    name: Annotated[
        str,
        Doc("The semaphore name, as passed to `Semaphore(name)`."),
    ]
    token: Annotated[
        str,
        Doc("The opaque token the backend stored for this permit."),
    ]
    limit: Annotated[
        int,
        Doc("The limit in force when the permit was granted."),
    ]


class SemaphoreConfig(LockConfig):
    """Semaphore Config.

    The `LockConfig` fields, plus the `limit` of permits. `lease_duration`
    is the lease of one permit.
    """

    limit: Annotated[
        PositiveInt,
        Doc(
            """
            How many permits are held at once, across every replica on the
            backend. Each acquire counts against its own limit, so replicas
            that disagree are held to the largest limit in use.
            """,
        ),
    ]


class Semaphore(Reconfigurable[SemaphoreConfig]):
    """Semaphore.

    A distributed semaphore: at most `limit` holders at once, across every
    replica that shares the backend. Each permit is a lease, so a holder
    that dies frees its permit after `lease_duration`, and a holder that
    works longer renews it with `extend()` or `hold(auto_extend=True)`.

    Waiters poll the backend, so the semaphore is not fair: a freed permit
    goes to whichever waiter asks first, not to the one that waited longest.

    Supports live reconfiguration via `reconfigure(new_config)`. A swap,
    `limit` included, takes effect on the next acquire. Permits already
    held are kept. The `worker` field cannot change.
    """

    _LOCK_PREFIX = "semaphore"

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"worker"}
    )

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                """
                The name of the semaphore. Every replica that uses the same
                name on the same backend shares the same permits.
                """,
            ),
        ],
        *,
        limit: Annotated[
            int | None,
            Doc(
                """
                How many permits are held at once, across every replica.

                Required, from here or the environment. Resolves from
                `GREL_SEMAPHORE_LIMIT` for the default instance
                (`GREL_SEMAPHORE_{NAME_UPPER}_LIMIT` for a named one) when
                unset and env reads are enabled.
                """,
            ),
        ] = None,
        backend: Annotated[
            SemaphoreBackend | str | None,
            Doc(
                """
                The semaphore backend that holds the permits.

                Accepts a backend instance, the name of a registered backend
                (e.g. `"analytics"`), or `None` to use the registered
                `"default"` backend.
                """,
            ),
        ] = None,
        worker: Annotated[
            str | UUID | None,
            Doc(
                """
                The worker identity.

                By default, a random 16-character hex token is generated.
                """,
            ),
        ] = None,
        lease_duration: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long a permit is held before it expires unless renewed,
                in whole seconds or as a `timedelta`. A float is refused.

                Default: 60. Resolves from
                `GREL_SEMAPHORE_LEASE_DURATION` when unset and env reads are
                enabled.
                """,
            ),
        ] = None,
        retry_interval: Annotated[
            Seconds | None,
            Doc(
                """
                The duration in seconds between attempts to take a permit.

                Default: 0.1. Must be >= 0.001 to prevent flooding the
                backend. Resolves from `GREL_SEMAPHORE_RETRY_INTERVAL` when
                unset and env reads are enabled.
                """,
            ),
        ] = None,
        retry_jitter: Annotated[
            float | None,
            Doc(
                """
                Factor for randomized jitter applied to each retry sleep.

                Default: 0.1. Each sleep becomes
                retry_interval * uniform(1 - retry_jitter, 1 + retry_jitter).
                Set to 0 to disable jitter. Resolves from
                `GREL_SEMAPHORE_RETRY_JITTER` when unset and env reads are
                enabled.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str | None,
            Doc(
                """
                Override the auto-derived environment variable prefix.

                Default: `GREL_SEMAPHORE_` for the default instance,
                `GREL_SEMAPHORE_{NAME_UPPER}_` for a named one.
                """,
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                """
                Whether to read environment variables.

                When None (the default), follow the process-wide
                ``GREL_ENV_LOAD`` flag. Pass True or False to override the
                flag for this construction.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the semaphore."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "SEMAPHORE", name, env_prefix
        )
        config = resolve_config(
            SemaphoreConfig,
            explicit=None,
            kwargs={
                "limit": limit,
                "worker": worker,
                "lease_duration": lease_duration,
                "retry_interval": retry_interval,
                "retry_jitter": retry_jitter,
            },
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        self._setup(name, config, backend)
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        name: Annotated[
            str,
            Doc("The name of the semaphore."),
        ],
        config: Annotated[
            SemaphoreConfig,
            Doc(
                """
                The pre-built configuration. The environment path is
                bypassed and the config is used as-is.
                """,
            ),
        ],
        *,
        backend: Annotated[
            SemaphoreBackend | str | None,
            Doc("The semaphore backend, a registered name, or `None`."),
        ] = None,
    ) -> Self:
        """Construct a `Semaphore` from a name and a pre-built config."""
        instance = cls.__new__(cls)
        instance._setup(name, config, backend)  # noqa: SLF001
        return instance

    def _setup(
        self,
        name: str,
        config: SemaphoreConfig,
        backend: SemaphoreBackend | str | None,
    ) -> None:
        """Wire the validated config and runtime deps onto the instance."""
        validate_lock_name(name)
        if backend is not None and not isinstance(backend, str):
            _check_backend(backend)
        self._name = name
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._lock_name = f"{self._LOCK_PREFIX}:{name}"
        self._metrics = LockMetrics(name, "semaphore")
        self._backend: SemaphoreBackend | None = (
            backend if not isinstance(backend, str) else None
        )
        self._backend_name: str | None = (
            backend if isinstance(backend, str) else None
        )
        if self._backend is not None:
            record_coordination(self, self._backend, "semaphore")
        # Weak keys, so a task that ends without releasing does not pin
        # itself in memory. The value is the token of the permit it holds.
        self._held_by_tasks: WeakKeyDictionary[asyncio.Task[object], str] = (
            WeakKeyDictionary()
        )

    @property
    def name(self) -> str:
        """Return the semaphore name."""
        return self._name

    @property
    def limit(self) -> int:
        """Return the limit the next acquire counts against."""
        return self._config.limit

    @property
    def backend(self) -> SemaphoreBackend:
        """Bound semaphore backend, resolved on each call.

        When a backend instance was passed at construction it is always
        returned. Otherwise the active `Grelmicro` app is consulted on
        every access so that `micro.override(Coordination(...))` blocks
        take effect.

        Raises:
            OutOfContextError: No backend resolved in this scope.
            CoordinationBackendError: The resolved `Coordination` has no
                semaphore backend.
        """
        if self._backend is not None:
            return self._backend
        return resolve_ambient(
            ("coordination", self._backend_name or "default"),
            _NO_BACKEND,
            self._name,
        ).semaphore_backend

    async def __aenter__(self) -> SemaphorePermit:
        """Take a permit, waiting as long as it takes.

        Raises:
            LockReentrantError: If this task already holds a permit of this
                semaphore.
            LockAcquireError: If the backend call failed.
        """
        return await self.acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Release the permit.

        Raises:
            LockNotOwnedError: If the permit expired before the release.
            LockReleaseError: If the backend call failed.
        """
        await self.release()
        return None

    def _running_task(self) -> asyncio.Task[object]:
        """Return the running task."""
        task = asyncio.current_task()
        if task is None:  # pragma: no cover
            msg = (
                "Semaphore async APIs must be called from a running asyncio"
                " task"
            )
            raise RuntimeError(msg)
        return task

    def _new_token(self) -> str:
        """Return a token of its own for one acquisition."""
        return generate_task_token(self._config.worker, generate_token_nonce())

    def _permit(self, token: str, limit: int) -> SemaphorePermit:
        """Return the permit `token` was granted under `limit`."""
        return SemaphorePermit(name=self._name, token=token, limit=limit)

    def hold(
        self,
        *,
        timeout: Annotated[
            Seconds | None,
            Doc(
                """
                Seconds to wait for a permit before raising
                `LockTimeoutError`. It bounds the wait, never the lease.
                `0` makes one attempt, and `None` waits as long as
                `async with semaphore:` does.
                """,
            ),
        ],
        auto_extend: Annotated[
            bool,
            Doc(
                """
                Renew the permit every third of `lease_duration` while the
                body runs.

                When the permit is lost, the body is cancelled at its next
                `await` and leaving raises `LockNotOwnedError`.
                """,
            ),
        ] = False,
    ) -> Hold[SemaphorePermit]:
        """Hold a permit for the body of `async with`, waiting at most `timeout`.

        ```python
        async with exports.hold(timeout=5, auto_extend=True):
            ...
        ```

        Entering raises `LockTimeoutError` when `timeout` elapses first,
        and the body does not run. Leaving releases the permit.

        With `auto_extend=True`, a task renews the permit until the body
        ends. A renewal the backend fails is retried every tenth of the
        lease, until only a tenth of the lease is left. A lost permit logs
        one warning, cancels the body at its next `await`, and makes
        leaving raise `LockNotOwnedError`.
        """
        if not auto_extend:
            return Hold(self.acquire, self.__aexit__, timeout)
        return RenewedHold(
            self.acquire,
            self.__aexit__,
            timeout,
            name=self._name,
            keep=self._keep_permit,
            drop=self._drop_lost_permit,
        )

    async def acquire(
        self,
        *,
        timeout: Annotated[  # noqa: ASYNC109
            Seconds | None,
            Doc(
                """
                Maximum number of seconds to wait for a permit.

                When None (the default), waits indefinitely. When set,
                retries until the deadline then raises `LockTimeoutError`.
                """,
            ),
        ] = None,
    ) -> SemaphorePermit:
        """Take a permit, waiting until one is free.

        Raises:
            LockReentrantError: If this task already holds a permit of this
                semaphore.
            LockAcquireError: If the backend call failed.
            LockTimeoutError: If `timeout` elapsed before a permit was free.
                Subclasses builtin `TimeoutError`.
        """
        config = self._config
        task = self._running_task()
        if task in self._held_by_tasks:
            raise LockReentrantError(name=self._name)
        token = self._new_token()
        loop = asyncio.get_running_loop()
        started = loop.time()
        while not await self._acquire_once(token, config):
            interval = jittered_interval(
                config.retry_interval, config.retry_jitter
            )
            if timeout is not None:
                left = started + timeout - loop.time()
                if left <= 0:
                    raise LockTimeoutError(name=self._name, timeout=timeout)
                interval = min(interval, left)
            await asyncio.sleep(interval)
        return self._granted(task, token, config.limit)

    async def acquire_nowait(self) -> SemaphorePermit:
        """Take a permit, without waiting.

        Raises:
            LockReentrantError: If this task already holds a permit of this
                semaphore.
            WouldBlockError: If every permit is held.
            LockAcquireError: If the backend call failed.
        """
        config = self._config
        task = self._running_task()
        if task in self._held_by_tasks:
            raise LockReentrantError(name=self._name)
        token = self._new_token()
        if not await self._acquire_once(token, config):
            msg = (
                f"Semaphore has no free permit: name={self._name}, "
                f"limit={config.limit}"
            )
            raise WouldBlockError(msg)
        return self._granted(task, token, config.limit)

    def _granted(
        self, task: asyncio.Task[object], token: str, limit: int
    ) -> SemaphorePermit:
        """Record that `task` holds the permit of `token`."""
        self._held_by_tasks[task] = token
        self._metrics.hold(1)
        return self._permit(token, limit)

    async def _acquire_once(self, token: str, config: SemaphoreConfig) -> bool:
        """Ask the backend once for a permit under `token`.

        An attempt that ends early, by a cancel or a backend error, releases
        the permit the backend may have granted before it re-raises.

        Raises:
            LockAcquireError: If the backend call failed.
        """
        backend = self.backend
        try:
            granted = await backend.acquire_permit(
                name=self._lock_name,
                token=token,
                limit=config.limit,
                duration=config.lease_duration,
            )
        except BaseException as exc:
            with suppress(LockReleaseError):
                await run_to_completion(
                    self._backend_release(token),
                    what=f"release of semaphore {self._name!r}",
                )
            if isinstance(exc, Exception):
                self._metrics.attempt(ERROR)
                raise LockAcquireError(name=self._name) from exc
            raise
        self._metrics.attempt(ACQUIRED if granted else UNAVAILABLE)
        return granted

    async def extend(self) -> SemaphorePermit:
        """Renew the permit this task holds for another `lease_duration`.

        Raises:
            LockNotOwnedError: If this task holds no permit, or its permit
                expired. An expired permit is never granted back.
            LockExtendError: If the backend call failed.
        """
        token = self._held_by_tasks.get(self._running_task())
        if token is None:
            raise LockNotOwnedError(name=self._name)
        await self._renew(token, self._config.lease_duration)
        return self._permit(token, self._config.limit)

    async def _renew(self, token: str, duration: timedelta) -> None:
        """Renew the permit of `token`, counting the outcome.

        Raises:
            LockNotOwnedError: If the permit expired.
            LockExtendError: If the backend call failed.
        """
        backend = self.backend
        try:
            renewed = await backend.renew_permit(
                name=self._lock_name, token=token, duration=duration
            )
        except Exception as exc:
            self._metrics.extension(ERROR)
            raise LockExtendError(name=self._name) from exc
        if not renewed:
            self._metrics.extension(LOST)
            raise LockNotOwnedError(name=self._name)
        self._metrics.extension(SUCCESS)

    async def _keep_permit(
        self,
        held: SemaphorePermit,
        stop: asyncio.Event,
        lost: Callable[[], None],
    ) -> None:
        """Renew the permit `held` names until `stop` is set.

        Renews every third of the lease in force. A renewal the backend
        fails or does not answer is retried every tenth of the lease, until
        less than a tenth of the lease since the last renewal that worked
        is left. A permit the backend no longer holds, or retries that ran
        out, call `lost`, then log one warning.
        """
        loop = asyncio.get_running_loop()
        renewed_at = loop.time()
        lease = self._config.lease_duration.total_seconds()
        failing = False
        while True:
            if await sleep_or_stop(lease / 10 if failing else lease / 3, stop):
                return
            duration = self._config.lease_duration
            sent = loop.time()
            cutoff = renewed_at + lease - lease / 10
            try:
                async with asyncio.timeout_at(cutoff):
                    await self._renew(held.token, duration)
            except LockNotOwnedError:
                lost()
                await asyncio.sleep(0)
                logger.warning(
                    "Semaphore lost its permit while the body ran: %s",
                    self._name,
                )
                return
            except (LockExtendError, TimeoutError) as error:
                if loop.time() + lease / 10 < cutoff:
                    failing = True
                    continue
                lost()
                await asyncio.sleep(0)
                logger.warning(
                    "Semaphore could not renew its permit in time: %s",
                    self._name,
                    exc_info=error,
                )
                return
            renewed_at = sent
            lease = duration.total_seconds()
            failing = False

    async def _drop_lost_permit(self) -> None:
        """Let go of a lost permit and stop counting this task as a holder."""
        task = self._running_task()
        try:
            with suppress(LockNotOwnedError, LockReleaseError):
                await self.release()
        finally:
            self._forget(task)

    async def release(self) -> None:
        """Release the permit this task holds.

        Only this task's own permit is dropped, never another holder's,
        even when this one already expired.

        Raises:
            LockNotOwnedError: If this task holds no permit, or its permit
                expired before the release.
            LockReleaseError: If the backend call failed.
        """
        task = self._running_task()
        token = self._held_by_tasks.get(task)
        if token is None:
            raise LockNotOwnedError(name=self._name)
        # The release runs to its end even when the task is cancelled.
        released = await run_to_completion(
            self._release(token, task),
            what=f"release of semaphore {self._name!r}",
        )
        if not released:
            raise LockNotOwnedError(name=self._name)

    async def _release(self, token: str, task: asyncio.Task[object]) -> bool:
        """Release `token` on the backend, then forget that `task` holds it.

        A backend error keeps the record so the caller can retry, unless
        the call ran past the lease, which the backend ended on its own.

        Raises:
            LockReleaseError: The backend call failed.
        """
        try:
            released = await self._backend_release(token)
        except LockReleaseError as error:
            if isinstance(error.__cause__, TimeoutError):
                self._forget(task)
            raise
        self._forget(task)
        return released

    async def _backend_release(self, token: str) -> bool:
        """Drop the permit of `token`, given up on after one lease.

        Raises:
            LockReleaseError: The backend call failed.
        """
        backend = self.backend
        try:
            async with asyncio.timeout(
                self._config.lease_duration.total_seconds()
            ):
                return await backend.release_permit(
                    name=self._lock_name, token=token
                )
        except Exception as exc:
            raise LockReleaseError(name=self._name) from exc

    def _forget(self, task: asyncio.Task[object]) -> None:
        """Stop counting `task` as a holder of this semaphore."""
        if self._held_by_tasks.pop(task, None) is not None:
            self._metrics.hold(-1)

    async def holders(self) -> int:
        """Return how many permits are held, by every replica.

        Raises:
            LockLockedCheckError: If the backend call failed.
        """
        backend = self.backend
        try:
            return await backend.permits_held(name=self._lock_name)
        except Exception as exc:
            raise LockLockedCheckError(name=self._name) from exc

    async def owned(self) -> bool:
        """Return whether this task holds a live permit.

        Raises:
            LockOwnedCheckError: If the backend call failed.
        """
        token = self._held_by_tasks.get(self._running_task())
        if token is None:
            return False
        backend = self.backend
        try:
            return await backend.owns_permit(name=self._lock_name, token=token)
        except Exception as exc:
            raise LockOwnedCheckError(name=self._name) from exc

    async def _apply_reconfigure(self, new_config: SemaphoreConfig) -> None:
        """Validate the immutable `worker` field before publishing."""
        assert_worker_unchanged(self._config, new_config)
