"""Lock."""

import asyncio
import re
import typing
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from functools import partial
from logging import getLogger
from types import TracebackType
from typing import Annotated, Any, ClassVar, Final, Self
from uuid import UUID
from weakref import WeakKeyDictionary

from pydantic import model_validator
from typing_extensions import Doc

from grelmicro._app import resolve_ambient
from grelmicro._async import (
    on_backend_loop,
    raise_backend_not_open,
    raise_event_loop_deadlock,
    run_to_completion,
    sleep_or_stop,
)
from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    resolve_config,
)
from grelmicro._duration import Duration
from grelmicro._environment import record_coordination
from grelmicro.coordination._base import (
    BaseLock,
    BaseLockConfig,
    assert_worker_unchanged,
    jittered_interval,
)
from grelmicro.coordination._handle import LockHandle
from grelmicro.coordination._hold import Hold, RenewedHold, ThreadHold
from grelmicro.coordination._metrics import (
    ACQUIRED,
    ERROR,
    LOST,
    SUCCESS,
    UNAVAILABLE,
    LockMetrics,
)
from grelmicro.coordination._protocol import LockBackend, Seconds
from grelmicro.coordination._tokens import (
    HolderIdentity,
    current_thread_identity,
    generate_task_token,
    generate_thread_token,
)
from grelmicro.coordination.errors import (
    LockAcquireError,
    LockExtendError,
    LockLockedCheckError,
    LockNotOwnedError,
    LockOwnedCheckError,
    LockReentrantError,
    LockReleaseError,
)
from grelmicro.errors import (
    LockTimeoutError,
    SettingsValidationError,
    WouldBlockError,
    _is_shared_lease,
)

logger = getLogger("grelmicro.coordination")

_MIN_RETRY_INTERVAL: float = 0.001
LOCK_NAME_MAX_LENGTH = 200
"""The longest name a lock, task lock or leader election takes."""

_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\-]*$")


class _RemovedDo:
    """A public `do_*` name that warns, then runs the step it names.

    It runs the `_do_*` step of the class that defines it, so an override of
    `do_*` in a subclass can still call it with `super()` without calling
    itself again.
    """

    __slots__ = ("_name", "_owner")

    def __init__(self, name: str) -> None:
        """Serve the step `_name` as `name`."""
        self._name = name
        self._owner: type | None = None

    def __set_name__(self, owner: type, attr: str) -> None:
        """Remember the class whose `_do_*` step this name runs."""
        self._owner = owner

    def __get__(self, instance: object, owner: type | None = None) -> Any:  # noqa: ANN401
        """Return the warning call bound to `instance`, or this descriptor."""
        if instance is None:
            return self
        return partial(self._call, instance)

    def _call(self, instance: object, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Warn at the caller, then run the step of the defining class."""
        from grelmicro._deprecation import LOCK_DO_METHODS  # noqa: PLC0415

        replace(
            LOCK_DO_METHODS, old=f"{type(instance).__name__}.{self._name}"
        ).warn()
        step = vars(self._owner)[f"_{self._name}"]
        return step(instance, *args, **kwargs)


def removed_do_method(name: str) -> Any:  # noqa: ANN401
    """Return the public `do_*` name `name`, which warns until 0.47.0.

    For the `do_*` steps of `Lock`, `TaskLock` and the read-write lock modes,
    public by mistake. They run as `_do_*` now.
    """
    return _RemovedDo(name)


def route_do_overrides(cls: type) -> None:
    """Keep calling the `do_*` overrides of the subclass `cls`, and warn.

    The steps now run as `_do_*`, so an override of a `do_*` name would no
    longer be called. It still is until 0.47.0, and the class statement warns
    once per override.
    """
    for name, value in list(vars(cls).items()):
        if not name.startswith("do_") or isinstance(value, _RemovedDo):
            continue
        if not any(
            isinstance(vars(base).get(name), _RemovedDo)
            for base in cls.__mro__[1:]
        ):
            continue
        setattr(cls, f"_{name}", value)
        from grelmicro._deprecation import lock_do_override  # noqa: PLC0415
        from grelmicro._unset import call_site  # noqa: PLC0415

        # A lock class is built through `abc` (frozen) and, when generic,
        # `typing`: neither is the class statement the warning points at.
        lock_do_override(cls.__name__, name).warn_at(
            call_site(skip=("<frozen", typing.__file__))
        )


def validate_lock_name(name: str) -> None:
    """Reject lock names that would land as ugly or ambiguous backend keys.

    The pattern accepts letters, digits, and the separators ``._:/-`` after
    a leading alphanumeric, up to 200 characters. This blocks whitespace,
    control characters, and shell metacharacters while staying broad
    enough for namespaced names like ``users:42`` or ``payments/eu``.
    """
    if (
        not name
        or len(name) > LOCK_NAME_MAX_LENGTH
        or not _NAME_PATTERN.fullmatch(name)
    ):
        msg = (
            f"Invalid lock name {name!r}: must match "
            f"^[A-Za-z0-9][A-Za-z0-9._:/-]*$ and be at most "
            f"{LOCK_NAME_MAX_LENGTH} chars. "
            f"Valid examples: 'cart', 'users:42', 'payments/eu'."
        )
        raise SettingsValidationError(msg)


def is_lock_name(name: str) -> bool:
    """Return whether `name` is a valid lock name, without raising."""
    return len(name) <= LOCK_NAME_MAX_LENGTH and bool(
        _NAME_PATTERN.fullmatch(name)
    )


_NO_BACKEND: Final = (
    "Lock({name!r}) resolved no backend.",
    (
        "Register a Coordination component, pass backend=, or run the call "
        "inside `async with micro:`."
    ),
)
"""What `backend` raises when no `backend=` was passed and none resolves.

The lead names the miss, and the fix is given when no app is bound.
"""


class LockConfig(BaseLockConfig):
    """Lock Config."""

    lease_duration: Annotated[
        Duration,
        Doc(
            """
            The lease duration for the lock, in whole seconds or as a
            `timedelta`.

            A float is refused. From text, such as an environment
            variable, it reads whole seconds (`"60"`) or an ISO 8601
            duration (`"PT0.5S"`).
            """,
        ),
    ] = timedelta(seconds=60)
    retry_interval: Annotated[
        Seconds,
        Doc(
            """
            The interval in seconds between attempts to acquire the lock.

            Must be >= 0.001 to prevent flooding the lock backend.
            """,
        ),
    ] = 0.1
    retry_jitter: Annotated[
        float,
        Doc(
            """
            Factor for randomized jitter applied to each retry sleep.

            Each sleep becomes retry_interval * uniform(1 - retry_jitter, 1 + retry_jitter).
            Set to 0 to disable jitter. Must be >= 0 and < 1.
            """,
        ),
    ] = 0.1

    @model_validator(mode="after")
    def _validate(self) -> Self:
        if self.retry_interval < _MIN_RETRY_INTERVAL:
            msg = f"retry_interval must be >= {_MIN_RETRY_INTERVAL}"
            raise ValueError(msg)
        if not (0 <= self.retry_jitter < 1):
            msg = "retry_jitter must be >= 0 and < 1"
            raise ValueError(msg)
        return self


class Lock(Reconfigurable[LockConfig], BaseLock):
    """Lock.

    This lock is a distributed lock that is used to acquire a resource across multiple workers. The
    lock is acquired asynchronously and can be extended multiple times manually. The lock is
    automatically released after a duration if not extended.

    Supports live reconfiguration via
    `reconfigure(new_config)`.
    A swap takes effect on the next call. In-flight calls keep the
    config they started with. The `worker` field cannot change.
    Changing it raises `ValueError`. See
    [Live reconfiguration](../architecture/reconfigure.md).
    """

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Keep calling a `do_*` override of a subclass until 0.47.0, and warn."""
        super().__init_subclass__(**kwargs)
        route_do_overrides(cls)

    _LOCK_PREFIX = "lock"

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"worker"}
    )

    def __init__(
        self,
        name: Annotated[
            str,
            Doc(
                """
                The name of the resource to lock.

                It will be used as the lock name so make sure it is unique on the lock backend.
                """,
            ),
        ],
        *,
        backend: Annotated[
            LockBackend | str | None,
            Doc("""
                The distributed lock backend used to acquire and release the lock.

                Accepts a backend instance, the name of a registered backend
                (e.g. `"analytics"`), or `None` to use the registered
                `"default"` backend.
                """),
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
                How long the lock is held by default, in whole seconds or
                as a `timedelta`. A float is refused.

                Default: 60. When unset and env reads are enabled (see ``env_load`` and
                ``GREL_ENV_LOAD``), resolves from the environment
                variable `GREL_LOCK_LEASE_DURATION` for the default
                instance (`GREL_LOCK_{NAME_UPPER}_LEASE_DURATION` for a
                named one) if present, otherwise falls back to the
                `LockConfig` default.
                """,
            ),
        ] = None,
        retry_interval: Annotated[
            Seconds | None,
            Doc(
                """
                The duration in seconds between attempts to acquire the lock.

                Default: 0.1. Must be >= 0.001 to prevent flooding
                the lock backend. When unset and env reads are enabled (see ``env_load`` and
                ``GREL_ENV_LOAD``), resolves from the
                environment variable
                `GREL_LOCK_RETRY_INTERVAL` for the default instance
                (`GREL_LOCK_{NAME_UPPER}_RETRY_INTERVAL` for a named
                one) if present, otherwise falls back to the
                `LockConfig` default.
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
                Set to 0 to disable jitter. When unset and env reads are
                enabled (see ``env_load`` and ``GREL_ENV_LOAD``), resolves
                from the environment variable
                `GREL_LOCK_RETRY_JITTER` for the default instance
                (`GREL_LOCK_{NAME_UPPER}_RETRY_JITTER` for a named one)
                if present, otherwise falls back to the `LockConfig`
                default.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str | None,
            Doc(
                """
                Override the auto-derived environment variable prefix.

                Default: `GREL_LOCK_` for the default instance,
                `GREL_LOCK_{NAME_UPPER}_` for a named one. Set this to a
                custom prefix when the application uses a different
                naming convention, for example `MYAPP_LOCK_CART_`.
                """,
            ),
        ] = None,
        env_load: Annotated[
            bool | None,
            Doc(
                """
                Whether to read environment variables.

                When None (the default), follow the process-wide
                ``GREL_ENV_LOAD`` flag. Pass True or False to
                override the flag for this construction.

                Pass False when the values here are the whole truth.
                Env reads fill every field not passed, so a config
                half taken from somewhere else silently gets the rest
                from the environment.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the lock."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "LOCK", name, env_prefix
        )
        config = resolve_config(
            LockConfig,
            explicit=None,
            kwargs={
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
            Doc(
                """
                The name of the resource to lock.

                Acts as the instance identity. Used as the backend
                lock key and exposed via the `name` property.
                """,
            ),
        ],
        config: Annotated[
            LockConfig,
            Doc(
                """
                The pre-built lock configuration.

                Use this path when the configuration is assembled at
                startup from a settings tree (for example YAML, Vault,
                or a `pydantic-settings` aggregator). The environment
                path is bypassed and the config is used as-is.
                """,
            ),
        ],
        *,
        backend: Annotated[
            LockBackend | str | None,
            Doc("""
                The distributed lock backend used to acquire and release the lock.

                Accepts a backend instance, the name of a registered backend
                (e.g. `"analytics"`), or `None` to use the registered
                `"default"` backend.
                """),
        ] = None,
    ) -> Self:
        """Construct a `Lock` from a name and a pre-built `LockConfig`."""
        instance = cls.__new__(cls)
        instance._setup(name, config, backend)  # noqa: SLF001
        return instance

    def _setup(
        self,
        name: str,
        config: LockConfig,
        backend: LockBackend | str | None,
    ) -> None:
        """Wire the validated config and runtime deps onto the instance."""
        validate_lock_name(name)
        self._name = name
        self._config = config
        self._reconfigure_lock = asyncio.Lock()
        self._lock_name = f"{self._LOCK_PREFIX}:{name}"
        self._metrics = LockMetrics(name, "exclusive")
        self._backend: LockBackend | None = (
            backend if not isinstance(backend, str) else None
        )
        self._backend_name: str | None = (
            backend if isinstance(backend, str) else None
        )
        if self._backend is not None:
            record_coordination(self, self._backend, "lock")
        # Weak keys so a holder that exits without releasing does not pin
        # its object in memory and does not risk colliding with a future
        # holder that lands on the same id(). Threads need it as much as
        # tasks: a set of idents told the next thread it already held a
        # lock it never took.
        self._held_by_tasks: WeakKeyDictionary[asyncio.Task[object], int] = (
            WeakKeyDictionary()
        )
        self._held_by_threads: WeakKeyDictionary[HolderIdentity, int] = (
            WeakKeyDictionary()
        )
        self._from_thread: ThreadLockAdapter | None = None

    @property
    def name(self) -> str:
        """Return the lock identity."""
        return self._name

    @property
    def backend(self) -> LockBackend:
        """Bound lock backend, resolved on each call.

        When a backend instance was passed at construction it is
        always returned. Otherwise the active `Grelmicro` app is
        consulted on every access so that
        `micro.override(Coordination(...))` blocks take effect.

        Raises:
            OutOfContextError: No backend resolved in this scope.
                Register a `Coordination` Component, pass `backend=`,
                or run the call inside `async with micro:`.
                `micro.install(app)` covers request and message handlers,
                and not a lifespan of your own.
        """
        if self._backend is not None:
            return self._backend
        return resolve_ambient(
            ("coordination", self._backend_name or "default"),
            _NO_BACKEND,
            self._name,
        ).lock_backend

    async def __aenter__(self) -> LockHandle:
        """Acquire the lock with the async context manager.

        Returns the `LockHandle` for this acquisition so the body can read
        `held.fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
        """
        return await self.acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Release the lock with the async context manager.

        Raises:
            LockNotOwnedError: If the lock is not owned by the current token.
            LockReleaseError: If the lock cannot be released due to an error on the backend.

        """
        await self.release()
        return None

    @property
    def from_thread(self) -> ThreadLockAdapter:
        """Return the lock adapter for a worker thread."""
        if self._from_thread is None:
            self._from_thread = ThreadLockAdapter(lock=self)
        return self._from_thread

    def _running_task(self) -> asyncio.Task[object]:
        """Return the running task."""
        task = asyncio.current_task()
        if task is None:  # pragma: no cover
            msg = "Lock async APIs must be called from a running asyncio task"
            raise RuntimeError(msg)
        return task

    def hold(
        self,
        *,
        timeout: Annotated[
            Seconds | None,
            Doc(
                """
                Seconds to wait for the lock before raising
                `LockTimeoutError`. It bounds the wait, never the lease.
                `0` makes one attempt, and `None` waits as long as
                `async with lock:` does.
                """,
            ),
        ],
        auto_extend: Annotated[
            bool,
            Doc(
                """
                Extend the lease every third of `lease_duration` while
                the body runs.

                When the lease is lost, the body is cancelled at its next
                `await` and leaving raises `LockNotOwnedError`.
                """,
            ),
        ] = False,
    ) -> Hold[LockHandle]:
        """Hold the lock for the body of `async with`, waiting at most `timeout`.

        ```python
        async with lock.hold(timeout=5) as held:
            ...
        ```

        Entering raises `LockTimeoutError` when `timeout` elapses first,
        and the body does not run. Leaving releases the lock.

        With `auto_extend=True`, a task renews the lease until the body
        ends. A renewal the backend fails is retried every tenth of the
        lease, until only a tenth of the lease is left. The lease is lost
        when the backend no longer holds it or when the retries run out.
        A lost lease logs one warning, cancels the body at its next
        `await`, and makes leaving raise `LockNotOwnedError`. A
        cancellation from outside is raised as it is.
        """
        if not auto_extend:
            return Hold(self.acquire, self.__aexit__, timeout)
        return RenewedHold(
            self.acquire,
            self.__aexit__,
            timeout,
            name=self._name,
            keep=self._keep_lease,
            drop=self._drop_lost_lease,
        )

    async def _keep_lease(
        self, held: LockHandle, stop: asyncio.Event, lost: Callable[[], None]
    ) -> None:
        """Extend the lease `held` names until `stop` is set.

        Extends every third of the lease in force. Each extension asks
        for the `lease_duration` read when it is sent, so a `reconfigure`
        sets the lease from the next extension on. An extension the
        backend fails or does not answer is retried every tenth of the
        lease in force. The retries stop when less than a tenth of that
        lease since the last extension that worked is left.

        Returns once `stop` is set. When the backend no longer holds the
        lease, grants it again under a new fencing token, or the retries
        ran out, calls `lost`, lets the loop run once, then logs one
        warning and returns.
        """
        token = held.token
        loop = asyncio.get_running_loop()
        extended_at = loop.time()
        lease = self._config.lease_duration.total_seconds()
        failing = False
        while True:
            if await sleep_or_stop(lease / 10 if failing else lease / 3, stop):
                return
            duration = self._config.lease_duration
            sent = loop.time()
            cutoff = extended_at + lease - lease / 10
            try:
                async with asyncio.timeout_at(cutoff):
                    fencing_token = await self._backend_extend(token, duration)
            except LockNotOwnedError:
                fencing_token = None
            except (LockExtendError, TimeoutError) as error:
                self._metrics.extension(ERROR)
                if loop.time() + lease / 10 < cutoff:
                    failing = True
                    continue
                lost()
                await asyncio.sleep(0)
                logger.warning(
                    "Lock could not extend its lease in time: %s",
                    self._name,
                    exc_info=error,
                )
                return
            if fencing_token != held.fencing_token:
                self._metrics.extension(LOST)
                lost()
                await asyncio.sleep(0)
                logger.warning(
                    "Lock lost its lease while the body ran: %s", self._name
                )
                return
            self._metrics.extension(SUCCESS)
            extended_at = sent
            lease = duration.total_seconds()
            failing = False

    async def _drop_lost_lease(self) -> None:
        """Let go of a lost lease and stop counting this task as its holder.

        The release is still sent, so a lease the backend kept is freed
        now. Its "not owned" answer and its backend error are dropped.
        """
        task = self._running_task()
        try:
            with suppress(LockNotOwnedError, LockReleaseError):
                await self.release()
        finally:
            self._forget(task)

    async def acquire(
        self,
        *,
        timeout: Annotated[  # noqa: ASYNC109
            Seconds | None,
            Doc(
                """
                Maximum number of seconds to wait for the lock.

                When None (the default), waits indefinitely. When set to
                a positive number, retries until the deadline then raises
                LockTimeoutError.
                """,
            ),
        ] = None,
    ) -> LockHandle:
        """Acquire the lock.

        Returns the `LockHandle` for this acquisition, carrying the ownership
        `token` and the strictly increasing `fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
            LockTimeoutError: If `timeout` is set and the lock was not acquired
                within that time. Subclasses builtin `TimeoutError`.

        """
        config = self._config
        task = self._running_task()
        if task in self._held_by_tasks:
            raise LockReentrantError(name=self._name)
        token = generate_task_token(config.worker)
        fencing_token = await self._acquire_until(token, config, timeout)
        self._held_by_tasks[task] = fencing_token
        self._metrics.hold(1)
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def _acquire_until(
        self,
        token: str,
        config: LockConfig,
        timeout: Seconds | None,  # noqa: ASYNC109
    ) -> int:
        """Ask the backend for the lease of `token` until it grants it.

        A retry sleep ends at the deadline at the latest.

        Raises:
            LockAcquireError: If the backend call fails.
            LockTimeoutError: If `timeout` elapsed before the grant.
        """
        duration = config.lease_duration
        loop = asyncio.get_running_loop()
        # Stamped whether or not a timeout is set, so the deadline is
        # `started + timeout` and the guard narrows `timeout` where it
        # reports the wait that elapsed.
        started = loop.time()
        fencing_token = await self._acquire_once(token, duration)
        while fencing_token is None:
            interval = jittered_interval(
                config.retry_interval, config.retry_jitter
            )
            if timeout is not None:
                left = started + timeout - loop.time()
                if left <= 0:
                    raise LockTimeoutError(name=self._name, timeout=timeout)
                interval = min(interval, left)
            await asyncio.sleep(interval)
            fencing_token = await self._acquire_once(token, duration)
        return fencing_token

    async def _acquire_once(
        self, token: str, duration: timedelta
    ) -> int | None:
        """Ask the backend once for the lease of `token`.

        An attempt that ends early, by a cancel or a backend error,
        releases the lease the backend may have granted before it
        re-raises. That release runs to its end and drops its own failure.

        Raises:
            LockAcquireError: If the backend call fails.
        """
        try:
            return await self._do_acquire(token=token, duration=duration)
        except BaseException as exc:
            # Refused before any write, so nothing to release. A release
            # by the same token frees the Lease the other name holds.
            if not _is_shared_lease(exc):
                with suppress(LockReleaseError):
                    await run_to_completion(
                        self._do_release(token),
                        what=f"release of lock {self._name!r}",
                    )
            raise

    async def extend(self) -> LockHandle:
        """Extend the lease for another `lease_duration` without releasing.

        The fencing token is unchanged when the lease is still held. If the
        lease has expired or was released by another path, the backend returns
        None and this method raises `LockNotOwnedError`.

        Returns:
            LockHandle: The handle for this lock with the same fencing token.

        Raises:
            LockNotOwnedError: If this task does not hold the lock or the lease was lost.
            LockExtendError: If the backend call fails.

        """
        config = self._config
        held = self._held_by_tasks.get(self._running_task())
        if held is None:
            raise LockNotOwnedError(name=self._name)
        token = generate_task_token(config.worker)
        fencing_token = await self._extend_held(
            token, config.lease_duration, held
        )
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def acquire_nowait(self) -> LockHandle:
        """Acquire the lock, without blocking.

        Returns the `LockHandle` for this acquisition, carrying the ownership
        `token` and the strictly increasing `fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            WouldBlockError: If the lock cannot be acquired without blocking.
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
        """
        config = self._config
        task = self._running_task()
        if task in self._held_by_tasks:
            raise LockReentrantError(name=self._name)
        token = generate_task_token(config.worker)
        fencing_token = await self._acquire_once(token, config.lease_duration)
        if fencing_token is None:
            msg = f"Lock not acquired: name={self._name}, token={token}"
            raise WouldBlockError(msg)
        self._held_by_tasks[task] = fencing_token
        self._metrics.hold(1)
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def release(self) -> None:
        """Release the lock.

        Raises:
            LockNotOwnedError: If the lock is not owned by the current token.
            LockReleaseError: If the lock cannot be released due to an error on the backend.

        """
        token = generate_task_token(self._config.worker)
        # The release runs to its end even when the task is cancelled.
        released = await run_to_completion(
            self._release(token, self._running_task()),
            what=f"release of lock {self._name!r}",
        )
        if not released:
            raise LockNotOwnedError(name=self._name)

    async def _release(self, token: str, task: asyncio.Task[object]) -> bool:
        """Release `token` on the backend, then forget that `task` holds it.

        Raises:
            LockReleaseError: The backend call failed.
        """
        # Local ownership is cleared only after the backend has
        # responded. A backend error keeps the marker so the caller
        # can retry release. A "not owned" answer still clears it
        # because the distributed truth is authoritative, and so does
        # a release that ran past the lease, which the backend ended.
        try:
            released = await self._do_release(token)
        except LockReleaseError as error:
            if isinstance(error.__cause__, TimeoutError):
                self._forget(task)
            raise
        self._forget(task)
        return released

    def _forget(self, task: asyncio.Task[object]) -> None:
        """Stop counting `task` as a holder of this lock."""
        if self._held_by_tasks.pop(task, None) is not None:
            self._metrics.hold(-1)

    async def locked(self) -> bool:
        """Check if the lock is acquired.

        Raises:
            LockLockedCheckError: If the lock cannot be checked due to an error on the backend.
        """
        backend = self.backend
        try:
            return await backend.locked(name=self._lock_name)
        except Exception as exc:
            raise LockLockedCheckError(name=self._name) from exc

    async def owned(self) -> bool:
        """Check if the lock is owned by the current token.

        Raises:
            LockBackendError: If the lock cannot be checked due to an error on the backend.
        """
        return await self._do_owned(generate_task_token(self._config.worker))

    # The `do_*` steps were public by mistake. They warn until 0.47.0.
    do_acquire = removed_do_method("do_acquire")
    do_release = removed_do_method("do_release")
    do_owned = removed_do_method("do_owned")
    do_thread_acquire = removed_do_method("do_thread_acquire")
    do_thread_extend = removed_do_method("do_thread_extend")
    do_thread_acquire_nowait = removed_do_method("do_thread_acquire_nowait")
    do_thread_release = removed_do_method("do_thread_release")

    async def _do_acquire(
        self, token: str, *, duration: timedelta
    ) -> int | None:
        """Acquire the lock.

        This method should not be called directly. Use `acquire` instead.

        Args:
            token: The token to register on the backend.
            duration: The lease duration to request. The
                caller captures this from `self._config.lease_duration`
                at the start of the operation so the request is
                consistent across retries even when `reconfigure`
                runs concurrently.

        Returns:
            int | None: The fencing token if the lock was acquired, None if
                the lock was not acquired.

        Raises:
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
        """
        try:
            fencing_token = await self._backend_acquire(token, duration)
        except Exception:
            self._metrics.attempt(ERROR)
            raise
        self._metrics.attempt(
            UNAVAILABLE if fencing_token is None else ACQUIRED
        )
        return fencing_token

    async def _backend_acquire(
        self, token: str, duration: timedelta
    ) -> int | None:
        """Ask the backend for the lease, without counting the outcome.

        Raises:
            LockAcquireError: If the backend call fails.
        """
        return await self._ask_backend(token, duration, LockAcquireError)

    async def _backend_extend(
        self, token: str, duration: timedelta
    ) -> int | None:
        """Ask the backend to extend the lease, without counting the outcome.

        Raises:
            LockExtendError: If the backend call fails.
            LockNotOwnedError: If the lease is held under another name.
        """
        return await self._ask_backend(token, duration, LockExtendError)

    async def _extend_held(
        self, token: str, duration: timedelta, fencing_token: int
    ) -> int:
        """Extend the lease `token` holds under `fencing_token`.

        A lease the backend grants again under a new fencing token is
        released at once, and counts as lost.

        Raises:
            LockNotOwnedError: If the backend no longer holds the lease
                under `fencing_token`.
            LockExtendError: If the backend call fails.
        """
        try:
            granted = await self._backend_extend(token, duration)
        except LockExtendError:
            self._metrics.extension(ERROR)
            raise
        except LockNotOwnedError:
            self._metrics.extension(LOST)
            raise
        if granted != fencing_token:
            self._metrics.extension(LOST)
            if granted is not None:
                with suppress(LockReleaseError):
                    await run_to_completion(
                        self._do_release(token),
                        what=f"release of lock {self._name!r}",
                    )
            raise LockNotOwnedError(name=self._name)
        self._metrics.extension(SUCCESS)
        return granted

    async def _ask_backend(
        self,
        token: str,
        duration: timedelta,
        error: type[LockAcquireError | LockExtendError],
    ) -> int | None:
        """Ask the backend for the lease, raising `error` when the call fails.

        Raises:
            LockAcquireError: If the backend call fails and `error` is it.
            LockExtendError: If the backend call fails and `error` is it.
            LockNotOwnedError: If an extension finds the lease held under
                another name.
        """
        backend = self.backend
        try:
            return await backend.acquire(
                name=self._lock_name,
                token=token,
                duration=duration,
            )
        except Exception as exc:
            if _is_shared_lease(exc):
                # A name that shares its Lease reaches the caller as itself. A
                # renewal finds the lease held under another name, so it is lost.
                if error is LockAcquireError:
                    raise
                raise LockNotOwnedError(name=self._name) from exc
            raise error(name=self._name) from exc

    async def _do_release(self, token: str) -> bool:
        """Release the lock.

        This method should not be called directly. Use `release` instead.

        Returns:
            bool: True if the lock was released, False otherwise.

        Raises:
            LockReleaseError: Cannot release the lock due to backend error.
        """
        backend = self.backend
        try:
            # Past the lease the backend frees the lock on its own.
            async with asyncio.timeout(
                self._config.lease_duration.total_seconds()
            ):
                return await backend.release(name=self._lock_name, token=token)
        except Exception as exc:
            raise LockReleaseError(name=self._name) from exc

    async def _do_owned(self, token: str) -> bool:
        """Check if the lock is owned by the current token.

        This method should not be called directly. Use `owned` instead.

        Returns:
            bool: True if the lock is owned by the current token, False otherwise.

        Raises:
            LockOwnedCheckError: Cannot check if the lock is owned due to backend error.
        """
        backend = self.backend
        try:
            return await backend.owned(name=self._lock_name, token=token)
        except Exception as exc:
            raise LockOwnedCheckError(name=self._name) from exc

    async def _apply_reconfigure(self, new_config: LockConfig) -> None:
        """Validate the immutable `worker` field before publishing `new_config`."""
        assert_worker_unchanged(self._config, new_config)

    async def _do_thread_acquire(
        self,
        owner: HolderIdentity,
        *,
        timeout: Seconds | None = None,  # noqa: ASYNC109
    ) -> LockHandle:
        """Acquire the lock from a worker thread (blocking).

        Runs on the event loop so the reentrant check and backend acquire
        are atomic with respect to other threads.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
            LockTimeoutError: If `timeout` is set and the lock was not acquired
                within that time. Subclasses builtin `TimeoutError`.
        """
        config = self._config
        if owner in self._held_by_threads:
            raise LockReentrantError(name=self._name)
        token = generate_thread_token(config.worker, identity=owner)
        fencing_token = await self._acquire_until(token, config, timeout)
        self._held_by_threads[owner] = fencing_token
        self._metrics.hold(1)
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def _do_thread_extend(self, owner: HolderIdentity) -> LockHandle:
        """Extend the lease from a worker thread without releasing.

        Runs on the event loop so the ownership check and backend acquire
        are atomic with respect to other threads.

        Raises:
            LockNotOwnedError: If this thread does not hold the lock or the lease was lost.
            LockExtendError: If the backend call fails.
        """
        config = self._config
        held = self._held_by_threads.get(owner)
        if held is None:
            raise LockNotOwnedError(name=self._name)
        token = generate_thread_token(config.worker, identity=owner)
        fencing_token = await self._extend_held(
            token, config.lease_duration, held
        )
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def _do_thread_acquire_nowait(
        self, owner: HolderIdentity
    ) -> LockHandle:
        """Acquire the lock from a worker thread (non-blocking).

        Runs on the event loop so the reentrant check and backend acquire
        are atomic with respect to other threads.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            WouldBlockError: If the lock cannot be acquired without blocking.
            LockAcquireError: If the lock cannot be acquired due to an error on the backend.
        """
        config = self._config
        if owner in self._held_by_threads:
            raise LockReentrantError(name=self._name)
        token = generate_thread_token(config.worker, identity=owner)
        fencing_token = await self._acquire_once(token, config.lease_duration)
        if fencing_token is None:
            msg = f"Lock not acquired: name={self._name}, token={token}"
            raise WouldBlockError(msg)
        self._held_by_threads[owner] = fencing_token
        self._metrics.hold(1)
        return LockHandle(
            name=self._name, token=token, fencing_token=fencing_token
        )

    async def _do_thread_release(self, owner: HolderIdentity) -> None:
        """Release the lock from a worker thread.

        Runs on the event loop so the backend release is atomic with respect
        to other threads.

        Raises:
            LockNotOwnedError: If the lock is not owned by the current token.
            LockReleaseError: If the lock cannot be released due to an error on the backend.
        """
        token = generate_thread_token(self._config.worker, identity=owner)
        released = await self._do_release(token)
        if self._held_by_threads.pop(owner, None) is not None:
            self._metrics.hold(-1)
        if not released:
            raise LockNotOwnedError(name=self._name)


class ThreadLockAdapter:
    """Lock adapter for a worker thread spawned from an asyncio event loop.

    Schedules the lock's coroutine methods back onto the event loop
    captured at construction (or first async op) using
    ``asyncio.run_coroutine_threadsafe``.
    """

    def __init__(self, lock: Lock) -> None:
        """Initialize the lock adapter."""
        self._lock = lock

    @property
    def _backend_loop(self) -> asyncio.AbstractEventLoop:
        """Return the event loop the backend captured on ``__aenter__``."""
        loop = self._lock.backend._loop  # noqa: SLF001
        if loop is None:
            raise_backend_not_open(f"Lock {self._lock.name!r}")
        if on_backend_loop(loop):
            raise_event_loop_deadlock(
                f"Lock {self._lock.name!r} `from_thread`",
                "Use `async with lock:` from async code, or run the sync "
                "call through `asyncio.to_thread(...)`.",
            )
        return loop

    def __enter__(self) -> LockHandle:
        """Acquire the lock with the context manager.

        Returns the `LockHandle` for this acquisition so the body can read
        `held.fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: Cannot acquire the lock due to backend error.
        """
        return self.acquire()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Release the lock with the context manager.

        Raises:
            LockNotOwnedError: If the lock is not currently held.
            LockReleaseError: Cannot release the lock due to backend error.
        """
        self.release()

    def hold(
        self,
        *,
        timeout: Annotated[
            Seconds | None,
            Doc(
                """
                Seconds to wait for the lock before raising
                `LockTimeoutError`. It bounds the wait, never the lease.
                `0` makes one attempt, and `None` waits as long as
                `with lock.from_thread:` does.
                """,
            ),
        ],
    ) -> ThreadHold[LockHandle]:
        """Hold the lock for the body of `with`, waiting at most `timeout`.

        ```python
        with lock.from_thread.hold(timeout=5) as held:
            ...
        ```

        Entering raises `LockTimeoutError` when `timeout` elapses first,
        and the body does not run. Leaving releases the lock.
        """
        return ThreadHold(self.acquire, self.__exit__, timeout)

    def acquire(self, *, timeout: Seconds | None = None) -> LockHandle:
        """Acquire the lock.

        Returns the `LockHandle` for this acquisition, carrying the ownership
        `token` and the strictly increasing `fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: Cannot acquire the lock due to backend error.
            LockTimeoutError: If `timeout` is set and the lock was not acquired
                within that time. Subclasses builtin `TimeoutError`.
        """
        loop = self._backend_loop
        return asyncio.run_coroutine_threadsafe(
            self._lock._do_thread_acquire(  # noqa: SLF001
                current_thread_identity(), timeout=timeout
            ),
            loop,
        ).result()

    def extend(self) -> LockHandle:
        """Extend the lease without releasing.

        Returns the `LockHandle` with the same fencing token.

        Raises:
            LockNotOwnedError: If this thread does not hold the lock or the lease was lost.
            LockExtendError: Cannot extend the lock due to backend error.
        """
        loop = self._backend_loop
        return asyncio.run_coroutine_threadsafe(
            self._lock._do_thread_extend(current_thread_identity()),  # noqa: SLF001
            loop,
        ).result()

    def acquire_nowait(self) -> LockHandle:
        """Acquire the lock, without blocking.

        Returns the `LockHandle` for this acquisition, carrying the ownership
        `token` and the strictly increasing `fencing_token`.

        Raises:
            LockReentrantError: If the lock is already acquired (nested usage is not supported).
            LockAcquireError: Cannot acquire the lock due to backend error.
            WouldBlockError: If the lock cannot be acquired without blocking.
        """
        loop = self._backend_loop
        return asyncio.run_coroutine_threadsafe(
            self._lock._do_thread_acquire_nowait(current_thread_identity()),  # noqa: SLF001
            loop,
        ).result()

    def release(self) -> None:
        """Release the lock.

        Raises:
            LockReleaseError: Cannot release the lock due to backend error.
            LockNotOwnedError: If the lock is not currently held.
        """
        loop = self._backend_loop
        asyncio.run_coroutine_threadsafe(
            self._lock._do_thread_release(current_thread_identity()),  # noqa: SLF001
            loop,
        ).result()

    def locked(self) -> bool:
        """Return True if the lock is currently held."""
        loop = self._backend_loop
        return asyncio.run_coroutine_threadsafe(
            self._lock.locked(),
            loop,
        ).result()

    def owned(self) -> bool:
        """Return True if the lock is currently held by the current worker thread."""
        loop = self._backend_loop
        return asyncio.run_coroutine_threadsafe(
            self._lock._do_owned(  # noqa: SLF001
                generate_thread_token(
                    self._lock._config.worker,  # noqa: SLF001
                    identity=current_thread_identity(),
                ),
            ),
            loop,
        ).result()
