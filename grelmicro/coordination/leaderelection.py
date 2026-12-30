"""Leader Election."""

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from logging import getLogger
from time import monotonic
from types import TracebackType
from typing import Annotated, Any, ClassVar, Final, Self
from uuid import UUID

from pydantic import model_validator
from typing_extensions import Doc

from grelmicro._app import resolve_ambient
from grelmicro._async import run_to_completion, sleep_or_stop
from grelmicro._config import (
    Reconfigurable,
    env_prefixes,
    resolve_config,
)
from grelmicro._duration import Duration
from grelmicro._environment import record_coordination
from grelmicro._task import Task
from grelmicro.coordination._base import (
    BaseLockConfig,
    assert_worker_unchanged,
    jittered_interval,
)
from grelmicro.coordination._metrics import (
    ACQUIRED,
    ERROR,
    UNAVAILABLE,
)
from grelmicro.coordination._protocol import (
    LeaderElectionBackend,
    LeaderRecord,
    LockPrimitive,
    Seconds,
    _held_by,
)
from grelmicro.coordination._tokens import resolve_worker
from grelmicro.coordination.errors import CoordinationError
from grelmicro.coordination.lock import validate_lock_name
from grelmicro.errors import (
    OutOfContextError,
    WouldBlockError,
    _is_shared_lease,
)
from grelmicro.metrics import _emit

logger = getLogger("grelmicro.leader_election")

_METADATA_KEY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?")
"""A metadata key: the name segment of a Kubernetes annotation key.

1 to 63 ASCII characters, letters, digits, `-`, `_` and `.`, starting and
ending with a letter or a digit. The Kubernetes backend stores each key as the
`grelmicro.io/<key>` annotation of its Lease.
"""


def _warn_invalid_metadata_keys(metadata: Mapping[str, str] | None) -> None:
    """Warn once for the keys of `metadata` outside `_METADATA_KEY`.

    The warning names every such key and reports the first line outside
    grelmicro. Valid keys warn nothing.
    """
    invalid = [
        key for key in metadata or {} if not _METADATA_KEY.fullmatch(str(key))
    ]
    if not invalid:
        return
    from grelmicro._deprecation import invalid_metadata_keys  # noqa: PLC0415

    invalid_metadata_keys(invalid).warn(outside=True)


_GENERATED_POD_NAME = r".-(?:[bcdfghjklmnpqrstvwxz2456789]{5}|[0-9]+)"
"""The end of a pod name Kubernetes generates.

A Deployment, a Job or a DaemonSet ends its pod names in five characters
from an alphabet with no vowels, and a StatefulSet in the ordinal of the pod.
"""


def _is_own_pod_name(worker: str) -> bool:
    """Return whether `worker` is the name Kubernetes gave the pod this runs in.

    A pod's hostname is its name, unique in its namespace, so a worker set to
    it, as `GREL_LEADERELECTION_WORKER` from the downward API does, is held by
    one pod. A Deployment that sets `spec.hostname` gives every pod that one
    hostname, so only a hostname that ends like a generated pod name counts.
    Outside Kubernetes two processes on one host share a hostname, so the
    hostname alone proves nothing there.
    """
    import os  # noqa: PLC0415
    import re  # noqa: PLC0415
    import socket  # noqa: PLC0415

    return (
        bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
        and worker == socket.gethostname()
        and re.fullmatch(f".*{_GENERATED_POD_NAME}", worker) is not None
    )


def _warn_set_worker(name: str, config: LeaderElectionConfig) -> None:
    """Warn once when `worker` was set, in code, in a config or in the environment.

    The lease is held as that worker alone, so every process given the same
    value, such as replicas that share one `GREL_LEADERELECTION_WORKER`, is
    one holder and leads at once. A generated worker is unique and warns
    nothing, and so does the name of the Kubernetes pod it runs in. A lock,
    a read-write lock and a task lock add an identity of their own task to
    the worker, so they never share a holder.
    """
    if "worker" not in config.model_fields_set or _is_own_pod_name(
        str(config.worker)
    ):
        return
    from grelmicro._deprecation import shared_worker  # noqa: PLC0415

    shared_worker(name, str(config.worker)).warn(outside=True)


_NO_BACKEND: Final = (
    "LeaderElection({name!r}) resolved no backend.",
    (
        "Register a Coordination component, pass backend=, or run the call "
        "inside `async with micro:`."
    ),
)
"""What `backend` raises when no `backend=` was passed and none resolves.

The lead names the miss, and the fix is given when no app is bound.
"""


class LeaderElectionConfig(BaseLockConfig):
    """Leader Election Config.

    Leader election based on a leased reentrant distributed lock.
    """

    lease_duration: Annotated[
        Duration,
        Doc(
            """
            The lease duration, in whole seconds or as a `timedelta`.

            A float is refused. From text, such as an environment
            variable, it reads whole seconds (`"15"`) or an ISO 8601
            duration (`"PT0.5S"`).
            """,
        ),
    ] = timedelta(seconds=15)
    renew_deadline: Annotated[
        Duration,
        Doc(
            """
            The renew deadline, in whole seconds or as a `timedelta`.

            A float is refused. From text it reads like
            `lease_duration`.
            """,
        ),
    ] = timedelta(seconds=10)
    retry_interval: Annotated[
        Seconds,
        Doc(
            """
            The retry interval in seconds.
            """,
        ),
    ] = 2
    backend_timeout: Annotated[
        Seconds,
        Doc(
            """
            The backend timeout in seconds.
            """,
        ),
    ] = 5
    error_interval: Annotated[
        Seconds,
        Doc(
            """
            The error interval in seconds.
            """,
        ),
    ] = 30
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
        if self.renew_deadline >= self.lease_duration:
            msg = "Renew deadline must be shorter than lease duration"
            raise ValueError(msg)
        renew_deadline = self.renew_deadline.total_seconds()
        if self.retry_interval >= renew_deadline:
            msg = "Retry interval must be shorter than renew deadline"
            raise ValueError(msg)
        if self.backend_timeout >= renew_deadline:
            msg = "Backend timeout must be shorter than renew deadline"
            raise ValueError(msg)
        if not (0 <= self.retry_jitter < 1):
            msg = "retry_jitter must be >= 0 and < 1"
            raise ValueError(msg)
        return self


class LeaderElection(Reconfigurable[LeaderElectionConfig], LockPrimitive, Task):
    """Leader Election.

    The leader election is a synchronization primitive with the worker as scope.
    It runs as a task to acquire or renew the distributed lock.

    Supports live reconfiguration via
    `reconfigure(new_config)`.
    A swap takes effect on the next renew loop iteration. The
    `worker` field cannot change. Changing it raises `ValueError`.
    See [Live reconfiguration](../architecture/reconfigure.md).
    """

    _LOCK_PREFIX = "leader"

    _IMMUTABLE_RECONFIGURE_FIELDS: ClassVar[frozenset[str]] = frozenset(
        {"worker"}
    )

    def __init__(  # noqa: PLR0913
        self,
        name: Annotated[
            str,
            Doc(
                """
                The name of the resource representing the leader election.

                It will be used as the lock name so make sure it is unique on the distributed lock
                backend.
                """,
            ),
        ],
        *,
        backend: Annotated[
            LeaderElectionBackend | str | None,
            Doc(
                """
                The leader election backend used to acquire and renew leadership.

                By default, it resolves the `Coordination` component from the active app.
                """,
            ),
        ] = None,
        worker: Annotated[
            str | UUID | None,
            Doc(
                """
                The worker identity.

                By default, a UUIDv1 will be generated.
                """,
            ),
        ] = None,
        lease_duration: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long the lease lasts when it is not renewed, in whole
                seconds or as a `timedelta`. A float is refused.

                Default: 15. If the worker becomes unavailable, the lock
                can only be acquired by another worker after it has
                expired. When unset and env reads are enabled (see ``env_load`` and
                ``GREL_ENV_LOAD``), resolves from the environment
                variable
                `GREL_LEADERELECTION_LEASE_DURATION` for the default
                instance (`GREL_LEADERELECTION_{NAME_UPPER}_LEASE_DURATION`
                for a named one) if present, otherwise falls back to the
                `LeaderElectionConfig` default.
                """,
            ),
        ] = None,
        renew_deadline: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long the leader worker tries to renew the lease before
                giving up, in whole seconds or as a `timedelta`. A float is
                refused.

                Default: 10. Must be shorter than the lease duration.
                In case of multiple errors, the leader worker will
                lose the lead to prevent split-brain scenarios and
                ensure that only one worker is the leader at any
                time.
                """,
            ),
        ] = None,
        retry_interval: Annotated[
            Seconds | None,
            Doc(
                """
                The duration in seconds between attempts to acquire or renew the lock.

                Default: 2. Must be shorter than the renew deadline.
                A shorter schedule enables faster leader elections
                but may increase load on the distributed lock
                backend, while a longer schedule reduces load but
                can delay new leader elections.
                """,
            ),
        ] = None,
        retry_jitter: Annotated[
            float | None,
            Doc(
                """
                The jitter factor applied to the retry interval.

                Default: 0.1. Each sleep becomes `retry_interval *
                uniform(1 - retry_jitter, 1 + retry_jitter)`, so
                contending workers spread their attempts instead of
                retrying in lockstep. Set 0 to disable. Must be >= 0
                and < 1.
                """,
            ),
        ] = None,
        backend_timeout: Annotated[
            Seconds | None,
            Doc(
                """
                The duration in seconds for waiting on backend for acquiring and releasing the lock.

                Default: 5. This value determines how long the system
                will wait before giving up the current operation.
                """,
            ),
        ] = None,
        error_interval: Annotated[
            Seconds | None,
            Doc(
                """
                The duration in seconds between logging error messages.

                Default: 30. If shorter than the retry interval, it
                will log every error. It is used to prevent flooding
                the logs when the lock backend is unavailable.
                """,
            ),
        ] = None,
        env_prefix: Annotated[
            str | None,
            Doc(
                """
                Override the auto-derived environment variable prefix.

                Default: `GREL_LEADERELECTION_` for the default
                instance, `GREL_LEADERELECTION_{NAME_UPPER}_` for a
                named one. Set this to a custom prefix when the
                application uses a different naming convention.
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
        metadata: Annotated[
            Mapping[str, str] | None,
            Doc(
                """
                Key/value pairs stored on the lease while this worker leads,
                for observability (pod name, version, region). Other workers
                read them via `LeaderElection.record`.

                Each key takes 1 to 63 characters: letters, digits, `-`, `_`
                and `.`, starting and ending with a letter or a digit. Any
                other key warns with `Grelmicro047Warning` when the election
                is built, and raises `SettingsValidationError` from 0.47.0.
                """,
            ),
        ] = None,
    ) -> None:
        """Initialize the leader election."""
        resolved_env_prefix, kind_prefix = env_prefixes(
            "LEADERELECTION", name, env_prefix
        )
        config = resolve_config(
            LeaderElectionConfig,
            explicit=None,
            kwargs={
                "worker": worker,
                "lease_duration": lease_duration,
                "renew_deadline": renew_deadline,
                "retry_interval": retry_interval,
                "retry_jitter": retry_jitter,
                "backend_timeout": backend_timeout,
                "error_interval": error_interval,
            },
            env_prefix=resolved_env_prefix,
            kind_env_prefix=kind_prefix,
            env_load=env_load,
        )
        self._setup(name, config, backend, metadata)
        self._track_reconfigure(resolved_env_prefix)

    @classmethod
    def from_config(
        cls,
        name: Annotated[
            str,
            Doc(
                """
                The name of the resource representing the leader election.

                Acts as the instance identity. Used as the backend
                lock key and exposed via the `name` property.
                """,
            ),
        ],
        config: Annotated[
            LeaderElectionConfig,
            Doc(
                """
                The pre-built leader election configuration.

                Use this path when the configuration is assembled at
                startup from a settings tree (for example YAML, Vault,
                or a `pydantic-settings` aggregator). The environment
                path is bypassed and the config is used as-is.
                """,
            ),
        ],
        *,
        backend: Annotated[
            LeaderElectionBackend | str | None,
            Doc(
                """
                The leader election backend used to acquire and renew leadership.

                By default, it resolves the `Coordination` component from the active app.
                """,
            ),
        ] = None,
        metadata: Annotated[
            Mapping[str, str] | None,
            Doc(
                """
                Key/value pairs stored on the lease while this worker leads,
                for observability.

                Each key takes 1 to 63 characters: letters, digits, `-`, `_`
                and `.`, starting and ending with a letter or a digit. Any
                other key warns with `Grelmicro047Warning` when the election
                is built, and raises `SettingsValidationError` from 0.47.0.
                """,
            ),
        ] = None,
    ) -> Self:
        """Construct a `LeaderElection` from a name and a pre-built `LeaderElectionConfig`."""
        instance = cls.__new__(cls)
        instance._setup(name, config, backend, metadata)  # noqa: SLF001
        return instance

    def _setup(
        self,
        name: str,
        config: LeaderElectionConfig,
        backend: LeaderElectionBackend | str | None,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        """Wire the validated config and runtime deps onto the instance."""
        validate_lock_name(name)
        _warn_invalid_metadata_keys(metadata)
        _warn_set_worker(name, config)
        self._name = name
        self._config = config
        self._metadata: dict[str, str] = dict(metadata or {})
        self._record: LeaderRecord | None = None
        self._reconfigure_lock = asyncio.Lock()
        self._lock_name = f"{self._LOCK_PREFIX}:{name}"
        self._metric_attrs: dict[str, Any] = {
            "grelmicro.leader_election.name": name
        }
        self._attempt_attrs: dict[str, dict[str, Any]] = {
            outcome: {
                "grelmicro.leader_election.name": name,
                "grelmicro.outcome": outcome,
            }
            for outcome in (ACQUIRED, UNAVAILABLE, ERROR)
        }
        self._backend: LeaderElectionBackend | None = (
            backend if not isinstance(backend, str) else None
        )
        self._backend_name: str | None = (
            backend if isinstance(backend, str) else None
        )
        if self._backend is not None:
            record_coordination(self, self._backend, "leaderelection")

        self._service_running = False
        self._state_change_condition: asyncio.Condition = asyncio.Condition()
        self._runs = 0
        self._failure: tuple[int, Exception] | None = None
        self._is_leader: bool = False
        self._state_updated_at: float = monotonic()
        # Monotonic timestamp of the last backend response that
        # confirmed this worker still holds leadership. `None` until
        # the first acquisition succeeds. Reset to `None` when
        # leadership is lost. Drives `is_leader_confirmed_within()`.
        self._last_confirmed_at: float | None = None
        self._error_logged_at: float | None = None

    async def __aenter__(self) -> Self:
        """Wait for the leader with the context manager."""
        await self.wait_for_leader()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Exit the context manager (no-op)."""
        return None

    @property
    def name(self) -> str:
        """Return the task name."""
        return self._name

    @property
    def record(self) -> LeaderRecord | None:
        """The most recent `LeaderRecord` seen from the backend.

        `None` until the first acquire/renew attempt completes. Reflects the
        current leader (`record.holder`), when they acquired and renewed the
        lease, how many times leadership has changed, and the holder's
        metadata. Updated on every renew loop iteration.
        """
        return self._record

    @property
    def backend(self) -> LeaderElectionBackend:
        """Bound coordination backend, resolved on each call.

        When a backend instance was passed at construction it is
        always returned. Otherwise the active `Grelmicro` app is
        consulted on every access so that
        `micro.override(Coordination(...))` blocks take effect. The
        backend comes from the `Coordination` component, whose election
        backend can point at a different vendor than its lock backend.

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
        ).leaderelection_backend

    def is_running(self) -> bool:
        """Check if the leader election task is running."""
        return self._service_running

    def is_leader(self) -> bool:
        """Check if the current worker is the leader.

        This is an **advisory** local view. The result reflects the
        last backend response plus the configured `renew_deadline`.
        During a backend partition the answer can remain ``True``
        until the renew deadline elapses, even if another worker has
        already acquired leadership through a reachable backend.

        For work that cannot tolerate stale local leadership, use
        [`is_leader_confirmed_within`][grelmicro.coordination.LeaderElection.is_leader_confirmed_within]
        with a tighter freshness bound, or fence each backend write
        with the lock token.

        Returns:
            True if the current worker is the leader (subject to the
            uncertainty window described above), False otherwise.

        """
        if not self._is_leader:
            return False
        return not self._is_renew_deadline_reached(self._config)

    def last_confirmation_age(self) -> float | None:
        """Seconds since the last backend response that confirmed leadership.

        Returns ``None`` until the first acquisition succeeds, and is
        reset to ``None`` whenever leadership is lost. The value
        grows during a backend partition because the underlying
        timestamp is only refreshed when the backend responds with
        "you still hold the lock".
        """
        if self._last_confirmed_at is None:
            return None
        return monotonic() - self._last_confirmed_at

    def is_leader_confirmed_within(self, max_age: float) -> bool:
        """Stricter than `is_leader`: require a recent backend confirmation.

        Returns ``True`` only when the local view says leader AND the
        last backend response confirming leadership is at most
        ``max_age`` seconds old. Use this for fan-out work that must
        not run on a worker whose leadership is uncertain (for
        example, a global migration step or a single-writer task that
        is not separately fenced).

        Args:
            max_age: Maximum acceptable age in seconds since the
                last backend-confirmed renewal. Typical values are
                less than `renew_deadline`.
        """
        if not self.is_leader() or self._last_confirmed_at is None:
            return False
        return (monotonic() - self._last_confirmed_at) <= max_age

    async def wait_for_leader(self) -> None:
        """Wait until the current worker is the leader.

        Raises:
            CoordinationError: When a run that was going, or that starts
                while this waits, ends before this worker leads because its
                name shares a Kubernetes Lease with another name. The error
                is chained from the one that ended the run. Any other error
                that ends a run keeps this waiting for a restart. An error
                from an earlier run is not raised.
        """
        await self._wait_for_leader(self._current_run())

    async def _wait_for_leader(self, since: int) -> None:
        """Wait until this worker leads, or raise for a shared Lease.

        The check and the wait run under one condition, so no failure of
        run `since` or a later one slips between them.

        Raises:
            CoordinationError: When run `since` or a later one ended before
                this worker led because its name shares a Kubernetes Lease.
        """
        async with self._state_change_condition:
            while not self.is_leader():
                if failure := self._failure_since(since):
                    raise failure
                await self._state_change_condition.wait()

    def _current_run(self) -> int:
        """Return the number of the run going, or of the next one to start."""
        return self._runs if self._service_running else self._runs + 1

    def _failure_since(self, since: int) -> CoordinationError | None:
        """Return the error for a shared-Lease failure of run `since` or later.

        The error is chained from the one that ended the run. Returns
        `None` when no such run ended that way.
        """
        if self._failure is None or self._failure[0] < since:
            return None
        msg = f"Leader Election {self.name} ended on an error before this worker led"
        error = CoordinationError(msg)
        error.__cause__ = self._failure[1]
        return error

    async def wait_lose_leader(self) -> None:
        """Wait until the current worker is no longer the leader."""
        while self.is_leader():
            config = self._config
            timeout = self._seconds_before_renew_deadline(config)
            try:
                async with self._state_change_condition:
                    await asyncio.wait_for(
                        self._state_change_condition.wait(), timeout
                    )
            except TimeoutError:
                pass

    async def lead[T](
        self,
        func: Annotated[
            Callable[..., Awaitable[T]],
            Doc("Coroutine function to run only while this worker leads."),
        ],
        /,
        *args: object,
        repeat: Annotated[
            bool,
            Doc(
                "Re-run `func` after re-acquiring leadership instead of"
                " returning once leadership is lost."
            ),
        ] = False,
    ) -> T | None:
        """Run `func(*args)` only while this worker holds leadership.

        Waits for leadership, then runs `func(*args)` in a child task.
        The moment leadership is lost the task is cancelled, so no stale
        work outlives the lease. This is the difference from a plain
        `if is_leader():` check, which keeps running until the next poll.

        Returns `func`'s result if it finishes while still leader, or
        `None` if leadership was lost first and the body was cancelled.
        With `repeat=True`, waits to re-acquire and runs `func` again
        instead of returning, looping until the surrounding scope is
        cancelled.

        Requires the `LeaderElection` service to be running concurrently
        (wired through `Tasks`, or run as a task), since it renews the
        lease and drives the leadership changes `lead` waits on.

        Any exception raised by `func` propagates out of `lead`.

        Cancellation is cooperative: it takes effect at the body's next
        `await`. Pair with `is_leader_confirmed_within` or a fencing
        token for writes that must never overlap a successor.

        ```python
        async def emit_metrics() -> None:
            while True:
                await push_snapshot()
                await asyncio.sleep(10)

        await election.lead(emit_metrics, repeat=True)
        ```

        Raises:
            CoordinationError: When the election ends because its name
                shares a Kubernetes Lease with another name, while this
                waits to lead, or to lead again with `repeat=True`.
        """
        since = self._current_run()
        while True:
            await self._wait_for_leader(since)
            # A shared Lease that ends the run it leads in ends it too.
            since = self._runs
            result = await self._lead_once(func, *args)
            if not repeat:
                return result

    async def _lead_once[T](
        self, func: Callable[..., Awaitable[T]], *args: object
    ) -> T | None:
        """Run `func` once while leading, cancel it if leadership ends."""
        work: asyncio.Future[T] = asyncio.ensure_future(func(*args))
        loss = asyncio.ensure_future(self.wait_lose_leader())
        racing: set[asyncio.Future[Any]] = {work, loss}
        try:
            await asyncio.wait(racing, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            return None
        finally:
            pending = [task for task in (work, loss) if not task.done()]
            for task in pending:
                task.cancel()
            outcomes = await asyncio.gather(*pending, return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException) and not isinstance(
                    outcome, asyncio.CancelledError
                ):
                    raise outcome

    async def __call__(
        self,
        *,
        ready: asyncio.Future[None] | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        """Run polling loop service to acquire or renew the distributed lock."""
        if ready is not None and not ready.done():  # pragma: no branch
            ready.set_result(None)
        if self._service_running:
            logger.warning("Leader Election already running: %s", self.name)
            return
        self._service_running = True
        self._runs += 1
        logger.info("Leader Election started: %s", self.name)
        try:
            while True:
                config = self._config
                await self._try_acquire_or_renew(config)
                # On a graceful stop, break and let the finally block
                # release leadership on the backend before unwinding.
                interval = jittered_interval(
                    config.retry_interval, config.retry_jitter
                )
                if await sleep_or_stop(interval, stop):
                    break
        except asyncio.CancelledError:
            logger.info("Leader Election stopped: %s", self.name)
            raise
        except BaseException as error:
            logger.exception("Leader Election crashed: %s", self.name)
            if _is_shared_lease(error):
                # Only a shared Lease ends the waiters. Any other crash
                # keeps them waiting for a restart, as in 0.45.
                self._failure = (self._runs, error)
                async with self._state_change_condition:
                    self._state_change_condition.notify_all()
            raise
        finally:
            self._service_running = False
            # The lock is released on the backend before the loop
            # unwinds, through every cancellation delivered meanwhile.
            await run_to_completion(
                self._release(),
                what=f"release of leader election {self._name!r}",
            )

    async def _update_state(
        self, *, is_leader: bool, reason_if_no_more_leader: str
    ) -> None:
        """Update the state of the leader election.

        Wakes the waiters when leadership changes, and when a renewal
        confirms leadership after the renew deadline had passed.
        """
        was_leading = self.is_leader()
        now = monotonic()
        self._state_updated_at = now
        if is_leader:
            self._last_confirmed_at = now
        else:
            self._last_confirmed_at = None
        if is_leader is self._is_leader:
            if is_leader and not was_leading:
                async with self._state_change_condition:
                    self._state_change_condition.notify_all()
            return

        self._is_leader = is_leader

        if is_leader:
            logger.info("Leader Election acquired leadership: %s", self.name)
        else:
            logger.warning(
                "Leader Election lost leadership: %s (%s)",
                self.name,
                reason_if_no_more_leader,
            )

        async with self._state_change_condition:
            self._state_change_condition.notify_all()

    async def _try_acquire_or_renew(self, config: LeaderElectionConfig) -> None:
        """Try to acquire leadership using `config` as the operation snapshot."""
        backend = self.backend
        try:
            async with asyncio.timeout(config.backend_timeout):
                record = await backend.acquire_or_renew(
                    name=self._lock_name,
                    token=resolve_worker(config.worker),
                    duration=config.lease_duration,
                    metadata=self._metadata,
                )
        except Exception as exc:
            if _is_shared_lease(exc):
                # A name that shares its Lease, refused or with the warning turned
                # into an error, fails every retry the same way, so it ends the
                # election. Leadership ends first, so no guard passes meanwhile.
                await self._update_state(
                    is_leader=False, reason_if_no_more_leader="lease shared"
                )
                self._emit_attempt(ERROR)
                raise
            if self._check_error_interval(config):
                logger.exception(
                    "Leader Election failed to acquire lock: %s", self.name
                )
            if self._is_renew_deadline_reached(config):
                await self._update_state(
                    is_leader=False,
                    reason_if_no_more_leader="renew deadline reached",
                )
            # Emitted last, so the iteration that drops leadership
            # publishes the leadership it ends with, not the one it
            # started under.
            self._emit_attempt(ERROR)
        else:
            self._record = record
            await self._update_state(
                is_leader=_held_by(record, resolve_worker(config.worker)),
                reason_if_no_more_leader="lock not acquired",
            )
            self._emit_attempt(ACQUIRED if self._is_leader else UNAVAILABLE)

    def _emit_attempt(self, outcome: str) -> None:
        """Count one acquire-or-renew call and report the leadership gauge.

        The gauge is written on every loop iteration rather than on a
        change, so `sum(grelmicro_leader_election_leading)` reads 1 for a
        healthy fleet and a split brain shows as 2.
        """
        _emit.incr(
            "grelmicro.leader_election.attempts",
            self._attempt_attrs[outcome],
            unit="{attempt}",
        )
        _emit.observe(
            "grelmicro.leader_election.leading",
            1 if self._is_leader else 0,
            self._metric_attrs,
        )

    def _seconds_before_renew_deadline(
        self, config: LeaderElectionConfig
    ) -> float:
        return max(
            self._state_updated_at
            + config.renew_deadline.total_seconds()
            - monotonic(),
            0,
        )

    def _check_error_interval(self, config: LeaderElectionConfig) -> bool:
        """Check if the cooldown interval allows to log the error.

        The cooldown starts again only when the error is logged.
        """
        now = monotonic()
        is_logging_allowed = (
            not self._error_logged_at
            or (now - self._error_logged_at) > config.error_interval
        )
        if is_logging_allowed:
            self._error_logged_at = now
        return is_logging_allowed

    def _is_renew_deadline_reached(self, config: LeaderElectionConfig) -> bool:
        return (
            monotonic() - self._state_updated_at
        ) >= config.renew_deadline.total_seconds()

    def guard(self) -> _LeaderGuard:
        """Return a non-blocking synchronization guard.

        The guard raises ``WouldBlockError`` if the current worker is not the
        leader. Unlike using ``LeaderElection`` directly (which blocks until
        leader), the guard lets the caller skip the work and try again later.

        To run a scheduled task on the leader only, pass the election itself
        as the task ``gate``.
        """
        return _LeaderGuard(self)

    async def _apply_reconfigure(
        self, new_config: LeaderElectionConfig
    ) -> None:
        """Validate the immutable `worker` field before publishing `new_config`."""
        assert_worker_unchanged(self._config, new_config)

    async def _release(self) -> None:
        """Give up leadership here, then release the lease on the backend."""
        # Leadership is given up before the backend is asked, whether or
        # not it answers, so the gauge reads 0 from here. A stopped
        # election that kept reporting 1 makes a handover look like a
        # split brain to the alert that watches the sum.
        await self._update_state(
            is_leader=False, reason_if_no_more_leader="released"
        )
        _emit.observe(
            "grelmicro.leader_election.leading", 0, self._metric_attrs
        )
        try:
            backend = self.backend
        except OutOfContextError:
            # The app context is already gone, so there is nothing to release.
            return
        config = self._config
        try:
            async with asyncio.timeout(config.backend_timeout):
                released = await backend.release(
                    name=self._lock_name, token=resolve_worker(config.worker)
                )
            if not released:
                logger.info(
                    "Leader Election lock already released: %s", self.name
                )
        except Exception:
            logger.exception(
                "Leader Election failed to release lock: %s", self.name
            )


class _LeaderGuard(LockPrimitive):
    """Non-blocking leader election guard.

    Raises ``WouldBlock`` on entry if the worker is not the leader.
    """

    def __init__(self, election: LeaderElection) -> None:
        self._election = election

    async def __aenter__(self) -> Self:
        """Enter the guard, raising WouldBlockError if not leader."""
        if not self._election.is_leader():
            msg = f"Not leader: {self._election.name}"
            raise WouldBlockError(msg)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """Exit the guard (no-op)."""
        return None
