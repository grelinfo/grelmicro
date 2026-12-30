"""Task Router."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator
from datetime import timedelta
from typing import TYPE_CHECKING, Annotated, Any, Concatenate, Literal

from typing_extensions import Doc

from grelmicro._duration import check_duration
from grelmicro._markers import Registered, mark_registered
from grelmicro._timezone import UTC_NAME
from grelmicro._unset import UNSET, Unset
from grelmicro.task._cron import CronTask
from grelmicro.task._interval import IntervalTask
from grelmicro.task._utils import normalize_timezone
from grelmicro.task.errors import TaskAddOperationError, TaskRouterError

if TYPE_CHECKING:
    from grelmicro._task import Task
    from grelmicro.coordination._protocol import (
        LockPrimitive,
        ScheduleBackend,
    )
    from grelmicro.coordination.leaderelection import LeaderElection
    from grelmicro.coordination.tasklock import TaskLock
    from grelmicro.task._job import Job, Progress
    from grelmicro.task._protocol import JobBackend
    from grelmicro.types import BackendScope


class TaskRouter:
    """Task Router.

    `TaskRouter` class, used to group task schedules, for example to structure an app in
    multiple files. It would then be included in the `Tasks`, or in another
    `TaskRouter`.
    """

    def __init__(
        self,
        *,
        tasks: Annotated[
            list[Task] | None,
            Doc(
                """
                A list of tasks to be scheduled.
                """,
            ),
        ] = None,
        timezone: Annotated[
            str | None,
            Doc(
                """
                The IANA timezone name every cron task in this router uses.

                A cron task that passes its own ``timezone=`` keeps it.
                When None (the default), the router takes the timezone of
                the `Tasks` or `TaskRouter` that includes it, and falls
                back to ``"UTC"`` when nothing sets one.
                """,
            ),
        ] = None,
        routers: Annotated[
            Iterable[TaskRouter] | None,
            Doc("Routers to include, the same as `include_router` for each."),
        ] = None,
    ) -> None:
        """Initialize the task router.

        Raises:
            TimezoneError: If no timezone of that name can be loaded.
        """
        self._started = False
        self._tasks: list[Any] = []
        self._routers: list[TaskRouter] = []
        self._timezone = (
            normalize_timezone(timezone) if timezone is not None else None
        )
        for task in tasks or []:
            self._add_task(task)
        self._include(routers or ())

    @property
    def tasks(self) -> list[Task]:
        """List of scheduled tasks."""
        return self._tasks + [
            task for router in self._routers for task in router.tasks
        ]

    @property
    def timezone(self) -> str | None:
        """The timezone this router declares, or None when it declares none.

        A router reports only what it was given. The timezone its tasks
        end up using is resolved by the owning `Tasks` when it starts, and
        a router does not read the value it would inherit.
        """
        return self._timezone

    def add_task(self, task: Task) -> None:
        """Add a task to the scheduler.

        Marks the function a task exposes as `function`, so a decorator
        applied below the one that registered it is refused instead of
        wrapping calls the schedule will never make. `IntervalTask` and
        `CronTask` both expose it. A `Task` of your own is marked when
        it does the same, and left alone when it does not.
        """
        self._add_task(task)

    def _add_task(self, task: Task) -> None:
        """Add a task without going through the overridable entry point.

        The constructor adds this way, because a subclass that overrides
        `add_task` would otherwise run it against a half-built instance
        of its own.
        """
        if self._started:
            raise TaskAddOperationError

        try:
            function = getattr(task, "function", None)
        except KeyboardInterrupt, SystemExit:
            raise
        except BaseException:  # noqa: BLE001
            function = None
        if callable(function):
            mark_registered(function, Registered.TASK, self)
        self._tasks.append(task)

    def _resolve_timezones(self, inherited: str) -> None:
        """Give every cron task below this router its effective timezone.

        Walks the tree once, so the result does not depend on the order
        the routers were included or the tasks were added. A router that
        declares a timezone overrides the inherited one for its own
        subtree, and a task that declares one keeps it.
        """
        effective = self._timezone or inherited
        for task in self._tasks:
            if isinstance(task, CronTask):
                task._set_default_timezone(effective)  # noqa: SLF001
        for router in self._routers:
            router._resolve_timezones(effective)  # noqa: SLF001

    def _zoned(self, inherited: str) -> Iterator[tuple[Task, str | None]]:
        """Yield every task below this router with the timezone it fires in.

        Walks the tree the way `_resolve_timezones` does, in the order
        `tasks` lists them. A cron task gets its own timezone, else the
        nearest one a router declares, else `inherited`. Any other task
        gets `None`.
        """
        effective = self._timezone or inherited
        for task in self._tasks:
            if isinstance(task, CronTask):
                yield task, task._declared_timezone or effective  # noqa: SLF001
            else:
                yield task, None
        for router in self._routers:
            yield from router._zoned(effective)  # noqa: SLF001

    def every(
        self,
        *,
        interval: Annotated[
            int | timedelta,
            Doc(
                """
                The duration between each task run.

                Takes whole seconds or a `timedelta`, up to 100 years. A
                float is refused. Write `timedelta(milliseconds=500)` for
                an interval under a second.

                Accuracy is not guaranteed and may vary with system load. Consider the
                execution time of the task when setting the interval.
                """,
            ),
        ],
        name: Annotated[
            str | None,
            Doc(
                """
                The name of the task.

                If None, a name will be generated automatically from the function.
                A gate locks under the task name, unless it is a `TaskLock`
                with a name of its own, so a name passed here must then be
                a valid lock name, like `Lock`, that does not start with
                `task-`. A generated name that is not one, such as
                `__main__:job`, locks under `task-__main__:job`.
                """,
            ),
        ] = None,
        gate: Annotated[
            Literal["claim"] | TaskLock | LeaderElection | None,
            Doc(
                """
                Which workers run each interval.

                - `None` (the default): every worker runs every interval.
                - `"claim"`: one worker claims each interval and runs it. The
                  claim is held for the whole interval, with a lease of two
                  intervals.
                - A `TaskLock`: one worker claims each interval, with the
                  lock's own `lease_duration`, `backend` and `worker`. Its
                  `min_hold_duration` must be at least `interval`, now and on
                  every later `reconfigure`. A lock without a name takes
                  the task name.
                - A `LeaderElection`: only the elected worker runs the task.
                  It claims each interval as with `"claim"`, so a leader
                  handover never runs one interval twice.

                A gated task renews its claim every third of the lease from
                the moment it holds it until the body ends, so a body, and a
                wait for a `sync` lock before it, may take as long as needed. A
                worker that crashes frees its claim within the lease. A
                claim lost anyway, to a backend outage or a stalled event
                loop, logs a warning and lets the body finish.
                """,
            ),
        ] = None,
        sync: Annotated[
            LockPrimitive | None,
            Doc(
                """
                Optional resource-level synchronization primitive.

                Wraps the body once the gate lets this worker through. Use a
                `Lock` to serialise execution against a shared resource.
                Which workers run the task is set by `gate`, not this
                parameter.
                """,
            ),
        ] = None,
    ) -> Callable[
        [Callable[..., Any | Awaitable[Any]]],
        Callable[..., Any | Awaitable[Any]],
    ]:
        """Decorate a function to run it on a fixed interval.

        Every worker runs it by default. Pass `gate="claim"` to run it
        on one worker per interval, or a `LeaderElection` to run it on
        the elected worker.

        Raises:
            FunctionTypeError: If the task name generation fails.
            ValueError: If `interval` is not whole seconds or a
                `timedelta`, is not greater than zero, or is over 100
                years.
            ValueError: If the gate `TaskLock` already gates another task.
            SettingsValidationError: If the gate `TaskLock` holds a claim
                for less than `interval`, or the gate locks under a `name`
                that is not a valid lock name or starts with `task-`.
            TypeError: If `gate` is not a supported value, or `sync` is a
                leader election.
        """
        interval = check_duration(interval, "interval")

        def decorator(
            function: Callable[[], Awaitable[None] | None],
        ) -> Callable[[], Awaitable[None] | None]:
            self.add_task(
                IntervalTask(
                    name=name,
                    function=function,
                    interval=interval,
                    gate=gate,
                    sync=sync,
                ),
            )
            # `add_task` marks the same function already. This covers a
            # subclass that overrides it and schedules another way.
            mark_registered(function, Registered.TASK, self)
            return function

        return decorator

    def cron(
        self,
        expr: Annotated[
            str,
            Doc(
                """
                The 5-field cron expression: ``minute hour day-of-month month day-of-week``.

                Each field supports ``*``, ``*/step``, ``a-b``, ``a-b/step``,
                a comma list, and a bare integer. Day of week is 0-6 with
                0 = Sunday (7 also means Sunday). When both day-of-month and
                day-of-week are restricted, a day matches if it matches either.
                """,
            ),
        ],
        *,
        timezone: Annotated[
            str | None,
            Doc(
                """
                The IANA timezone name used to compute fire times.

                When None (the default), the task takes the timezone
                configured on the `Tasks` or `TaskRouter` it belongs to,
                and falls back to ``"UTC"`` when nothing sets one. Pass a
                name here to pin one task to a different timezone than
                the rest.
                """,
            ),
        ] = None,
        name: Annotated[
            str | None,
            Doc(
                """
                The name of the task.

                If None, a name will be generated automatically from the function.
                Also used as the schedule name for the durable last-fire state.
                """,
            ),
        ] = None,
        misfire_grace: Annotated[
            int | timedelta | None,
            Doc(
                """
                How late a missed fire may run when a worker comes back.

                Takes whole seconds or a `timedelta`, up to 100 years. A
                float is refused.

                Read only by a gated task. A fire missed while every worker
                was down replays once on restart only when now is within
                this duration of the fire. Past the budget, the fire is
                dropped. ``None`` (default) sets no budget, so any missed
                fire replays once, however late.
                Only the most recent missed fire ever runs, never a backlog.
                """,
            ),
        ] = None,
        backend: Annotated[
            ScheduleBackend | None,
            Doc(
                """
                The durable schedule backend.

                Read only by a gated task. By default, resolves through the
                active `Grelmicro` app's `Coordination` component.
                """,
            ),
        ] = None,
        gate: Annotated[
            Literal["claim"] | LeaderElection | Unset | None,
            Doc(
                """
                Which workers run each fire.

                - `None`: every worker runs every fire. Left out, it is the
                  same, and the task reports `ungated-cron` each time it
                  starts beside a schedule backend, except in `development`
                  and `test`. Pass `None` to say every worker on purpose.
                - `"claim"`: one worker claims each fire against the durable
                  schedule backend and runs it. A fire missed while every
                  worker was down replays once on restart.
                - A `LeaderElection`: only the elected worker runs the task.
                  It claims each fire as with `"claim"`, so a leader handover
                  never runs one fire twice. A fire missed while no worker
                  led replays once when a worker becomes the leader.

                A gated task with no schedule backend in scope reports a
                coordination error on every fire and runs nothing.
                """,
            ),
        ] = UNSET,
        sync: Annotated[
            LockPrimitive | None,
            Doc(
                """
                Optional resource-level synchronization primitive.

                Wraps the body once the gate lets this worker through. Use a
                `Lock` to serialise execution against a shared resource.
                Which workers run the task is set by `gate`, not this
                parameter.
                """,
            ),
        ] = None,
    ) -> Callable[
        [Callable[..., Any | Awaitable[Any]]],
        Callable[..., Any | Awaitable[Any]],
    ]:
        """Decorate function to add it as a cron task.

        Runs the task whenever the wall-clock time matches the cron
        expression in the given timezone.

        Every worker runs each fire by default. Left out beside a schedule
        backend, `gate` is reported as `ungated-cron` each time the task
        starts, except in `development` and `test`. With `gate="claim"` or a
        `LeaderElection`, each fire is claimed against a durable last-fire
        state, so the task runs at most once across every worker per fire.
        A fire missed while every worker was down replays once on restart,
        bounded by ``misfire_grace``, and only the most recent
        missed fire runs.

        The claim guarantee is at-most-once. A worker that claims a fire and then
        crashes mid-run does not retry it, because the last-fire state already
        advanced. Make the body idempotent, or wrap it with ``@retry``, when
        correctness depends on completion.

        Raises:
            FunctionTypeError: If the task name generation fails.
            CronError: If the cron expression is invalid.
            TimezoneError: If the timezone is not an IANA timezone name.
            TypeError: If `gate` is not a supported value, or `sync` is a
                leader election.
            ValueError: If `backend` is passed without a gate.
            ValueError: If `misfire_grace` is not whole seconds or a
                `timedelta`, is not greater than zero, or is over 100
                years.
        """
        misfire_grace = (
            check_duration(misfire_grace, "misfire_grace")
            if misfire_grace is not None
            else None
        )

        def decorator(
            function: Callable[[], Awaitable[None] | None],
        ) -> Callable[[], Awaitable[None] | None]:
            self.add_task(
                CronTask(
                    name=name,
                    function=function,
                    expr=expr,
                    timezone=timezone,
                    misfire_grace=misfire_grace,
                    backend=backend,
                    gate=gate,
                    sync=sync,
                ),
            )
            # `add_task` marks the same function already. This covers a
            # subclass that overrides it and schedules another way.
            mark_registered(function, Registered.TASK, self)
            return function

        return decorator

    def job[**P](
        self,
        *,
        name: Annotated[
            str | None,
            Doc(
                """
                The name of the job.

                If None, a name is generated from the function, as for
                `every`. It names the job in `JobInfo.name`, logs and
                metric labels.
                """,
            ),
        ] = None,
        max_concurrent: Annotated[
            int,
            Doc(
                """
                How many jobs of this function run at once, on each replica.

                Jobs submitted past it wait in a queue and start in
                submission order as slots free up.
                """,
            ),
        ] = 1,
        max_queued: Annotated[
            int | None,
            Doc(
                """
                How many jobs may wait for a slot.

                `submit` raises `JobRefusedError` past it. `0` takes a job
                only when this replica can start it now. `None` means no
                limit.
                """,
            ),
        ] = None,
        max_wait: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long a queued job may wait for a slot.

                Takes whole seconds or a `timedelta`. Past it, the job ends
                `failed`. `None` means no limit.
                """,
            ),
        ] = 86400,
        max_run: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long a job may run once it starts.

                Takes whole seconds or a `timedelta`, counted from
                `started_at`. Past it, the job ends `failed` with the error
                `"Job not finished in time"`. `None` means no limit.
                """,
            ),
        ] = None,
        keep: Annotated[
            int | timedelta | None,
            Doc(
                """
                How long a finished job stays readable.

                Takes whole seconds or a `timedelta`, counted from the moment
                the job finished. After it, `get` returns `None`. `0` keeps
                nothing. `None` means no limit.
                """,
            ),
        ] = 86400,
        max_kept_succeeded: Annotated[
            int | None,
            Doc(
                """
                How many jobs of this function that succeeded stay readable.

                Counted in the store, across every replica and owner. Past
                it, the job that finished first is forgotten, even before
                `keep` runs out, and `get` returns `None` for it. Takes an
                int from `0` to `2**63 - 1`. `0` keeps nothing. `None` means
                no limit.
                """,
            ),
        ] = None,
        max_kept_failed: Annotated[
            int | None,
            Doc(
                """
                How many jobs of this function that did not succeed stay
                readable.

                Counts every job that ended `failed` or `cancelled`, in the
                store, across every replica and owner. Past it, the job that
                finished first is forgotten, even before `keep` runs out,
                and `get` returns `None` for it. Takes an int from `0` to
                `2**63 - 1`. `0` keeps nothing. `None` means no limit.
                """,
            ),
        ] = None,
        backend: Annotated[
            JobBackend | None,
            Doc(
                """
                The store that holds the job's queue, status and result.

                If None, the job takes the job store of the app's
                `Coordination` when its tasks start, and keeps it while
                they run. A Redis, Valkey, Postgres or SQLite provider in
                `uses=` wires one. Without
                one, jobs live in the process. A store passed here is not
                opened by the job: open it as you open its provider.
                """,
            ),
        ] = None,
        requires: Annotated[
            BackendScope | None,
            Doc(
                """
                The smallest scope the store must reach: `"process"`,
                `"host"` or `"cluster"`.

                Defaults to `"cluster"`, so any replica can answer a poll or
                a cancel. Pass `"process"` to run one replica on purpose.
                Checked when the app opens, see
                [the backend check](../deployment.md#the-backend-check).
                """,
            ),
        ] = None,
    ) -> Callable[
        [Callable[Concatenate[Progress, P], object]],
        Job[P],
    ]:
        """Decorate a function to run it once each time it is submitted.

        Returns a `Job`. Call `submit` on it with the function's arguments
        after `progress`, then `get` to follow the job.

        Raises:
            FunctionTypeError: If the job name generation fails.
            TypeError: If the function does not take `progress: Progress`
                as its first parameter.
            ValueError: If `max_concurrent` is not an int of at least 1,
                `max_queued` is not an int of at least 0,
                `max_kept_succeeded` or `max_kept_failed` is not an int from
                0 to `2**63 - 1`, `max_wait` or `max_run` is not
                whole seconds or a `timedelta` above zero, `keep` is not
                whole seconds or a `timedelta` from zero, or any of them is
                over 100 years.
        """
        from grelmicro.task._job import Job  # noqa: PLC0415

        def decorator(
            function: Callable[Concatenate[Progress, P], object],
        ) -> Job[P]:
            job: Job[P] = Job(
                name=name,
                function=function,
                max_concurrent=max_concurrent,
                max_queued=max_queued,
                max_wait=max_wait,
                max_run=max_run,
                keep=keep,
                max_kept_succeeded=max_kept_succeeded,
                max_kept_failed=max_kept_failed,
                backend=backend,
                requires=requires,
            )
            self.add_task(job)
            # A decorator above `@tasks.job` receives the job, so mark it
            # too, and that decorator refuses instead of wrapping it.
            mark_registered(job, Registered.TASK, self)
            return job

        return decorator

    def include_router(self, router: TaskRouter) -> None:
        """Include another router in this router.

        Raises:
            TaskAddOperationError: If the tasks have already started.
            TaskRouterError: If `router` is this router or one that
                includes it.
        """
        self._include((router,))

    def _include(self, routers: Iterable[TaskRouter]) -> None:
        """Include every router in `routers`, or none of them.

        Raises:
            TaskAddOperationError: If the tasks have already started.
            TaskRouterError: If a router is this router or one that includes
                it.
        """
        listed = list(routers)
        if not listed:
            return
        if self._started:
            raise TaskAddOperationError
        for router in listed:
            if any(node is self for node in _subtree(router)):
                msg = (
                    "A router cannot include itself or a router that "
                    "includes it: reading its tasks would never end. "
                    "Include each router once, from the top down."
                )
                raise TaskRouterError(msg)
        self._routers.extend(listed)

    def started(self) -> bool:
        """Check if the task manager has started."""
        return self._started

    def do_mark_as_started(self) -> None:
        """Mark the task manager as started.

        Do not call this method directly. It is called by the task manager when the task
        manager is started.
        """
        self._started = True
        for router in self._routers:
            router.do_mark_as_started()


def _subtree(router: TaskRouter) -> Iterator[TaskRouter]:
    """Yield `router`, then every router below it, depth first.

    An object that only looks like a router is yielded and not walked.
    """
    yield router
    for child in getattr(router, "_routers", ()):
        yield from _subtree(child)


def scheduled_tasks(
    items: Iterable[object],
) -> list[tuple[Task, str | None]]:
    """Return every task the routers in `items` hold, with its timezone.

    In registration order, the tasks of included routers after their
    router's own. The timezone is the one a cron task fires in once its
    `Tasks` starts, and `None` for any other task.
    """
    return [
        entry
        for item in items
        if isinstance(item, TaskRouter)
        for entry in item._zoned(UTC_NAME)  # noqa: SLF001
    ]


def ungated_cron_names(items: Iterable[object]) -> list[str] | None:
    """Return the names of the cron tasks in `items` that left `gate=` out.

    Reads every `TaskRouter` in `items`, with the routers it includes.
    Returns `None` when no cron task is found.
    """
    crons = [
        task
        for item in items
        if isinstance(item, TaskRouter)
        for task in item.tasks
        if isinstance(task, CronTask)
    ]
    if not crons:
        return None
    return [task.name for task in crons if task.gate_omitted]
