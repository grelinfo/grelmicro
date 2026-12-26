"""Cron Task."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Any, Final, Literal

from grelmicro._async import sleep_or_stop
from grelmicro._duration import check_duration
from grelmicro._environment import record_coordination
from grelmicro._task import Task
from grelmicro._timezone import UTC_NAME
from grelmicro._unset import UNSET, Unset
from grelmicro.metrics import _emit
from grelmicro.task import _gate
from grelmicro.task._fire import FireInfo, FireOutcome, FireRecorder
from grelmicro.task._utils import (
    normalize_timezone,
    resolve_timezone,
    validate_and_generate_reference,
)
from grelmicro.task.errors import CronError, TaskAddOperationError

if TYPE_CHECKING:
    from collections.abc import Callable

    from grelmicro.coordination._protocol import LockPrimitive, ScheduleBackend
    from grelmicro.coordination.leaderelection import LeaderElection
    from grelmicro.task._gated import LeaderWatch

logger = getLogger("grelmicro.task")


_NO_BACKEND: Final = (
    "CronTask({name!r}) resolved no backend.",
    (
        "Register a Coordination component, pass backend=, or run the call "
        "inside `async with micro:`."
    ),
)
"""What `backend` raises when no `backend=` was passed and none resolves.

The lead names the miss, and the fix is given when no app is bound.
"""


# Wall-clock seam for the current time. Tests pin it to a fixed instant so
# cron matching is deterministic and never straddles a real minute boundary.
# Mirrors the `_now` seam in the cache.
_now = datetime.now


# Maximum number of years to search for the next matching datetime before
# giving up. Covers Feb-29 schedules (every 4 years) with margin so an
# impossible date such as ``30 2 31 2 *`` (Feb 31) raises instead of looping.
_MAX_SEARCH_YEARS = 5

_SECONDS_PER_MINUTE = 60
_MIN_DELAY = 0.05
"""Floor on a computed wait, so a boundary already reached is not a busy loop."""


def _delay_to_next_minute(now: datetime) -> float:
    """Return the seconds left until the next whole minute.

    Used when the computed next fire is not in the future. Inside the
    hour a fall-back transition repeats, wall-clock arithmetic resolves
    the next matching minute to the first pass, which has already gone
    by, and waiting on a past instant would spin for the whole hour.
    """
    elapsed = now.second + now.microsecond / 1_000_000
    return max(_SECONDS_PER_MINUTE - elapsed, _MIN_DELAY)


_FIELD_NAMES = ("minute", "hour", "day of month", "month", "day of week")
_FIELD_COUNT = 5
_SUNDAY_ALIAS = 7
_DECEMBER = 12


def _parse_step(step_spec: str, name: str, part: str) -> int:
    """Parse the step component after ``/``.

    Raises:
        CronError: If the step is missing, non-numeric, or not positive.
    """
    if not step_spec:
        reason = f"missing step in {name} field: {part!r}"
        raise CronError(reason)
    try:
        step = int(step_spec)
    except ValueError:
        reason = f"invalid step in {name} field: {part!r}"
        raise CronError(reason) from None
    if step <= 0:
        reason = f"step must be positive in {name} field: {part!r}"
        raise CronError(reason)
    return step


def _parse_bounds(
    range_spec: str,
    low: int,
    high: int,
    name: str,
    part: str,
    *,
    stepped: bool,
) -> tuple[int, int]:
    """Parse the start and end bounds of a single part.

    Raises:
        CronError: If the bounds are malformed.
    """
    if range_spec == "*":
        return low, high
    if "-" in range_spec:
        start_spec, _, end_spec = range_spec.partition("-")
        try:
            start, end = int(start_spec), int(end_spec)
        except ValueError:
            reason = f"invalid range in {name} field: {part!r}"
            raise CronError(reason) from None
        if start > end:
            reason = f"range start after end in {name} field: {part!r}"
            raise CronError(reason)
        return start, end
    if stepped:
        reason = f"step requires '*' or a range in {name} field: {part!r}"
        raise CronError(reason)
    try:
        value = int(range_spec)
    except ValueError:
        reason = f"invalid value in {name} field: {part!r}"
        raise CronError(reason) from None
    return value, value


def _parse_field(field: str, low: int, high: int, name: str) -> frozenset[int]:
    """Parse a single cron field into the set of matching integers.

    Supports ``*``, ``*/step``, ``a-b``, ``a-b/step``, a bare integer, and a
    comma list of any of the above.

    Raises:
        CronError: If the field is malformed or out of range.
    """
    values: set[int] = set()
    for part in field.split(","):
        if not part:
            reason = f"empty value in {name} field"
            raise CronError(reason)
        range_spec, sep, step_spec = part.partition("/")
        step = _parse_step(step_spec, name, part) if sep else 1
        start, end = _parse_bounds(
            range_spec, low, high, name, part, stepped=bool(sep)
        )
        if start < low or end > high:
            reason = (
                f"value out of range [{low}-{high}] in {name} field: {part!r}"
            )
            raise CronError(reason)
        values.update(range(start, end + 1, step))

    return frozenset(values)


class CronExpression:
    """Parsed 5-field cron expression.

    Fields are ``minute hour day-of-month month day-of-week``. Day of week
    uses 0-6 with 0 = Sunday, and accepts 7 as an alias for Sunday.

    Day-of-month and day-of-week follow standard Vixie cron semantics: when
    both are restricted (neither is ``*``), a day matches if it matches
    EITHER field. When only one is restricted, only that one applies.
    """

    def __init__(self, expr: str) -> None:
        """Parse the cron expression.

        Raises:
            CronError: If the expression is malformed.
        """
        self._expr = expr
        fields = expr.split()
        if len(fields) != _FIELD_COUNT:
            reason = f"expected 5 fields, got {len(fields)}: {expr!r}"
            raise CronError(reason)

        self._minutes = _parse_field(fields[0], 0, 59, _FIELD_NAMES[0])
        self._hours = _parse_field(fields[1], 0, 23, _FIELD_NAMES[1])
        self._days = _parse_field(fields[2], 1, 31, _FIELD_NAMES[2])
        self._months = _parse_field(fields[3], 1, 12, _FIELD_NAMES[3])
        # Parse day of week against 0-7, then normalize 7 to 0 (Sunday).
        dow = _parse_field(fields[4], 0, _SUNDAY_ALIAS, _FIELD_NAMES[4])
        self._weekdays = frozenset(0 if d == _SUNDAY_ALIAS else d for d in dow)

        self._dom_restricted = fields[2].strip() != "*"
        self._dow_restricted = fields[4].strip() != "*"

    def __repr__(self) -> str:
        """Return the source expression."""
        return f"CronExpression({self._expr!r})"

    def _day_matches(self, candidate: datetime) -> bool:
        """Return whether the candidate's day matches dom and dow rules."""
        # Python weekday(): Monday = 0 .. Sunday = 6. Convert to cron's
        # Sunday = 0 .. Saturday = 6.
        cron_dow = (candidate.weekday() + 1) % 7
        dom_match = candidate.day in self._days
        dow_match = cron_dow in self._weekdays
        if self._dom_restricted and self._dow_restricted:
            return dom_match or dow_match
        if self._dom_restricted:
            return dom_match
        if self._dow_restricted:
            return dow_match
        return True

    def next_after(self, dt: datetime) -> datetime:
        """Return the next datetime strictly after ``dt`` that matches.

        The result is timezone-aware with the same ``tzinfo`` as ``dt`` and
        truncated to whole minutes.

        Raises:
            CronError: If no matching datetime is found within five years
                (an impossible schedule such as ``30 2 31 2 *``).
        """
        # Start at the next whole minute strictly after dt.
        candidate = dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
        # A timedelta bound, not `replace(year=...)`, so a Feb 29 candidate
        # never lands on a non-leap year and raises.
        limit = candidate + timedelta(days=_MAX_SEARCH_YEARS * 366)

        while candidate <= limit:
            if candidate.month not in self._months:
                # Advance to the first day of the next valid month.
                candidate = self._advance_month(candidate)
                continue
            if not self._day_matches(candidate):
                candidate = candidate.replace(hour=0, minute=0) + timedelta(
                    days=1
                )
                continue
            if candidate.hour not in self._hours:
                candidate = candidate.replace(minute=0) + timedelta(hours=1)
                continue
            if candidate.minute not in self._minutes:
                candidate = candidate + timedelta(minutes=1)
                continue
            return candidate

        reason = (
            f"no matching time within {_MAX_SEARCH_YEARS} years for "
            f"{self._expr!r}"
        )
        raise CronError(reason)

    def previous_or_equal(self, dt: datetime) -> datetime | None:
        """Return the most recent matching datetime at or before ``dt``.

        The result is timezone-aware with the same ``tzinfo`` as ``dt`` and
        truncated to whole minutes. Returns ``None`` when no match falls
        within five years before ``dt``.

        An ambiguous wall time, the hour a fall-back transition repeats,
        always resolves to its first occurrence. A wall-clock match is a
        single fire whether or not the clock passes it twice, so the
        second pass never claims a fire the first pass already took. During
        that second pass, a first occurrence already passed is at or before
        ``dt``.
        """
        first = dt.replace(fold=0).utcoffset()
        second = dt.utcoffset()
        if first is None or second is None or first == second:
            return self._previous_or_equal_wall(dt)
        shift = first - second
        # Search from the latest wall time whose first occurrence can still
        # be at or before `dt`, then step back past any that are later.
        instant = dt.timestamp()
        found = self._previous_or_equal_wall(dt + shift)
        while found is not None and found.timestamp() > instant:
            found = self._previous_or_equal_wall(found - timedelta(minutes=1))
        return found

    def _previous_or_equal_wall(self, dt: datetime) -> datetime | None:
        """Return the most recent match at or before the wall time of ``dt``."""
        candidate = dt.replace(second=0, microsecond=0, fold=0)
        # A timedelta bound, not `replace(year=...)`, so a Feb 29 candidate
        # never lands on a non-leap year and raises.
        limit = candidate - timedelta(days=_MAX_SEARCH_YEARS * 366)

        while candidate >= limit:
            if candidate.month not in self._months:
                candidate = self._retreat_month(candidate)
                continue
            if not self._day_matches(candidate):
                candidate = candidate.replace(hour=23, minute=59) - timedelta(
                    days=1
                )
                continue
            if candidate.hour not in self._hours:
                candidate = candidate.replace(minute=59) - timedelta(hours=1)
                continue
            if candidate.minute not in self._minutes:
                candidate = candidate - timedelta(minutes=1)
                continue
            return candidate

        return None

    def _advance_month(self, candidate: datetime) -> datetime:
        """Return midnight on the first day of the next month."""
        if candidate.month == _DECEMBER:
            return candidate.replace(
                year=candidate.year + 1,
                month=1,
                day=1,
                hour=0,
                minute=0,
            )
        return candidate.replace(
            month=candidate.month + 1, day=1, hour=0, minute=0
        )

    def _retreat_month(self, candidate: datetime) -> datetime:
        """Return 23:59 on the last day of the previous month."""
        first_of_month = candidate.replace(day=1, hour=0, minute=0)
        return first_of_month - timedelta(minutes=1)


class CronTask(Task):
    """Cron Task.

    Use the `Tasks.cron()` or `TaskRouter.cron()` decorator instead of
    creating CronTask objects directly.

    The ``gate`` decides which workers run each fire:

    - ``None``: every worker, every fire. Left out, it is the same, and a
      task reports ``ungated-cron`` each time it starts beside a schedule
      backend, except in ``development`` and ``test``.
    - ``"claim"``: each tick computes the most recent scheduled fire at or
      before now and asks the schedule backend to claim it. Exactly one
      worker wins the claim and runs the body. The backend stores the last
      fire durably, so a fire missed while every worker was down replays
      once on restart, bounded by ``misfire_grace``. Only the most
      recent missed fire runs, never a backlog.
    - A ``LeaderElection``: the elected worker claims each fire, as with
      ``"claim"``. Every other worker skips it. A follower that becomes the
      leader replays the fire missed while no worker led.
    """

    def __init__(
        self,
        *,
        function: Callable[..., Any],
        expr: str,
        timezone: str | None = None,
        name: str | None = None,
        misfire_grace: int | timedelta | None = None,
        backend: ScheduleBackend | None = None,
        gate: Literal["claim"] | LeaderElection | Unset | None = UNSET,
        sync: LockPrimitive | None = None,
    ) -> None:
        """Initialize the CronTask.

        Raises:
            FunctionTypeError: If the function is not supported.
            CronError: If the cron expression is invalid.
            TimezoneError: If the timezone is not an IANA timezone name.
            TypeError: If `gate` is not a supported value, or `sync` is
                a leader election.
            ValueError: If `backend` is passed without a gate.
            ValueError: If `misfire_grace` is not whole seconds or a
                `timedelta`, is not greater than zero, or is over 100
                years.
        """
        self._gate_omitted = isinstance(gate, Unset)
        chosen = _gate.spell_gate(None if isinstance(gate, Unset) else gate)
        gate_label = _gate.gate_label(chosen, takes_lock=False)
        _gate.check_sync(sync)
        if backend is not None and chosen is None:
            msg = "backend is only read by a gated task, pass gate='claim'"
            raise ValueError(msg)
        self._expr = CronExpression(expr)
        self._expr_source = expr
        # `None` leaves the task open to the timezone of the `Tasks` that
        # owns it, applied in one pass when the tasks start. Until then,
        # and for a task no `Tasks` ever resolves, fires compute in UTC.
        self._declared_timezone = (
            normalize_timezone(timezone) if timezone is not None else None
        )
        self._timezone = self._declared_timezone
        self._tz = resolve_timezone(self._timezone or UTC_NAME)
        self._running = False

        alt_name = validate_and_generate_reference(function)
        self._name = name or alt_name
        if not name and chosen == "claim":
            from grelmicro._deprecation import derived_task_name  # noqa: PLC0415

            derived_task_name("cron task", alt_name, keeps_key=True).warn(
                outside=True
            )
        self._function = function
        self._fire = FireRecorder(
            self._name,
            function,
            clock=self._wall_clock,
            join_thread=sync is not None,
        )

        self._misfire_grace = (
            check_duration(misfire_grace, "misfire_grace")
            if misfire_grace is not None
            else None
        )
        self._backend = backend
        if backend is not None:
            record_coordination(self, backend, "schedule")
        self._gate = chosen
        self._leader: LeaderElection | None = None
        self._watched_run: int | None = None
        self._watch: LeaderWatch | None = None
        if chosen is not None and not isinstance(chosen, str):
            from grelmicro.task._gated import LeaderWatch  # noqa: PLC0415

            self._leader = chosen
            self._watch = LeaderWatch(chosen, self._name)
        # Set when a leader-gated tick skipped a fire as a follower.
        self._owes_catchup = False
        # The last fire a gated tick claimed, ran or reported.
        self._ticked_due: float | None = None
        self._gate_label = gate_label
        self._sync = sync

        self._next_fire_time: datetime | None = None

    def _wall_clock(self) -> datetime:
        """Return the current time in the task's timezone."""
        return _now(self._tz)

    @property
    def function(self) -> Callable[..., Any]:
        """The function the task runs, as it was registered.

        `Tasks.add_task` reads it to mark the function, so a decorator
        applied below the one that registered the task is refused
        rather than silently absent from every run.
        """
        return self._function

    @property
    def name(self) -> str:
        """Return the task name."""
        return self._name

    @property
    def timezone(self) -> str | None:
        """The IANA timezone name used to compute fire times.

        The name passed to the decorator, or the one the owning `Tasks`
        resolved when it started. `None` while neither applies, which
        computes fire times in UTC.
        """
        return self._timezone

    def _set_default_timezone(self, timezone: str) -> None:
        """Apply ``timezone`` unless the task was given one of its own.

        Called once by the owning `Tasks` as it starts. A task built with
        an explicit ``timezone=`` keeps it.

        Raises:
            TaskAddOperationError: If the task is already running.
            TimezoneError: If no timezone of that name can be loaded.
        """
        if self._running:
            msg = (
                "Could not set the default timezone on a running task. Pass "
                "timezone= to the cron task, or set it on Tasks before it "
                "starts."
            )
            raise TaskAddOperationError(msg)
        if self._declared_timezone is not None:
            return
        self._tz = resolve_timezone(timezone)
        self._timezone = timezone

    @property
    def next_fire_time(self) -> datetime | None:
        """The next scheduled fire time, or None when not started."""
        return self._next_fire_time

    @property
    def last_fire(self) -> FireInfo | None:
        """The most recent fire info, or None before the first fire."""
        return self._fire.last

    @property
    def backend(self) -> ScheduleBackend:
        """Bound schedule backend, resolved on each tick.

        When a backend instance was passed at construction it is always
        returned. Otherwise the active `Grelmicro` app is consulted on
        every access, so `micro.override(Coordination(...))` and a
        `Bulkhead` scope take effect.

        Raises:
            OutOfContextError: No backend resolved in this scope.
                Register a `Coordination` Component, pass `backend=`,
                or run the call inside `async with micro:`.
                `micro.install(app)` covers request and message handlers,
                and not a lifespan of your own.
        """
        if self._backend is not None:
            return self._backend
        from grelmicro._app import resolve_ambient  # noqa: PLC0415

        return resolve_ambient(
            ("coordination", "default"), _NO_BACKEND, self.name
        ).schedule_backend

    async def __call__(
        self,
        *,
        ready: asyncio.Future[None] | None = None,
        stop: asyncio.Event | None = None,
    ) -> None:
        """Run the cron task loop."""
        self._begin(ready)
        try:
            # Replay a fire missed while this worker was down before sleeping
            # to the next one. Only meaningful with a gate: without one there
            # is no past state, so startup is the baseline.
            await self._tick_guarded(catchup=True)
            leader = self._leader
            # The fire an ungated task last ran, past which the next one is.
            ran: datetime | None = None
            while True:
                now = _now(self._tz)
                next_fire = self._expr.next_after(
                    now if ran is None else max(now, ran)
                )
                self._next_fire_time = next_fire
                _emit.observe(
                    "grelmicro.task.next_run",
                    next_fire.timestamp(),
                    self._fire.metric_attrs,
                    unit="s",
                )
                delay = next_fire.timestamp() - now.timestamp()
                if delay <= 0:
                    # The next match resolved to an instant already gone by,
                    # which happens inside the hour a fall-back transition
                    # repeats. Wait for the next minute and compute again.
                    # No tick: nothing is due, and a tick would run the body
                    # of an ungated task, where every tick is a fire.
                    if await sleep_or_stop(_delay_to_next_minute(now), stop):
                        break
                    continue
                if leader is not None and not self._leads(leader):
                    # A follower that becomes leader before the next fire
                    # replays the fire missed while no worker led. The wait
                    # watches the run this task last led or waited in, so a
                    # shared Lease that ended it meanwhile still ends the task.
                    if self._watched_run is None:
                        self._watched_run = leader._current_run()  # noqa: SLF001
                    if await self._wait_for_leadership(
                        leader, delay, stop, self._watched_run
                    ):
                        await self._tick_guarded(catchup=True)
                        continue
                    if stop is not None and stop.is_set():
                        break
                elif self._owes_catchup:
                    # This worker skipped a fire as a follower and leads
                    # again, whether it took over or won leadership back.
                    # Replay that fire before sleeping to the next one.
                    await self._tick_guarded(catchup=True)
                    continue
                # Wait until the next fire instant, waking early on stop.
                elif await sleep_or_stop(delay, stop):
                    break
                ran = await self._tick_scheduled(next_fire)
        finally:
            self._running = False
            logger.info("Task stopped: %s", self.name)

    @property
    def gate(self) -> Literal["claim"] | LeaderElection | None:
        """The gate the task was built with.

        `"claim"` reads back as the string, a `LeaderElection` as the
        object passed, and `None` when every worker runs it, `gate=`
        left out included. `gate_omitted` tells the two apart.
        """
        return self._gate

    @property
    def gate_omitted(self) -> bool:
        """Whether the task was built without `gate=`."""
        return self._gate_omitted

    def _begin(self, ready: asyncio.Future[None] | None) -> None:
        """Mark the task running, report a left-out gate and signal ready."""
        self._running = True
        # A restarted task watches the runs from now on, not an earlier one.
        self._watched_run = None
        logger.info(
            "Task started (cron: %s, timezone: %s, gate: %s): %s",
            self._expr_source,
            self._timezone or UTC_NAME,
            self._gate_label,
            self.name,
        )
        if self._gate_omitted:
            _gate.report_ungated_cron(self.name, self._function)
        if self._watch is not None:
            self._watch.start()
        if ready is not None and not ready.done():  # pragma: no branch
            ready.set_result(None)

    def _leads(self, leader: LeaderElection) -> bool:
        """Return whether this worker leads, noting the run it leads in."""
        if leader.is_leader():
            self._watched_run = leader._runs  # noqa: SLF001
            return True
        return False

    @staticmethod
    async def _wait_for_leadership(
        leader: LeaderElection,
        delay: float,
        stop: asyncio.Event | None,
        since: int | None = None,
    ) -> bool:
        """Wait up to `delay` seconds for this worker to become the leader.

        Returns True when it became the leader, and False when the delay
        ran out or `stop` was set first. Leadership won and lost again
        before it is checked keeps the wait going until the delay ends.
        A shared-Lease failure of the run going or a later one ends the
        wait, and so does one of run `since` or later when it is given.

        Raises:
            CoordinationError: The election ended on a shared Kubernetes
                Lease. Chained from the error that ended it.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        while (remaining := deadline - loop.time()) > 0:
            leading: asyncio.Future[object] = asyncio.ensure_future(
                leader._wait_for_leader(  # noqa: SLF001
                    leader._current_run() if since is None else since  # noqa: SLF001
                )
            )
            waiters: list[asyncio.Future[object]] = [leading]
            if stop is not None:
                waiters.append(asyncio.ensure_future(stop.wait()))
            try:
                await asyncio.wait(
                    waiters,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for waiter in waiters:
                    waiter.cancel()
            if leading.done() and not leading.cancelled():
                failure = leading.exception()
                if failure is not None:
                    raise failure
            if stop is not None and stop.is_set():
                return False
            if leader.is_leader():
                return True
        return False

    async def _tick_scheduled(self, fire: datetime) -> datetime | None:
        """Run the tick of the fire a sleep waited for.

        Returns the fire an ungated task ran, past which its next fire is.
        Without a gate every tick runs the body, so the tick is for `fire`,
        also when the wall clock stepped back or ran slow during the sleep
        and still reads before it. Read from that clock, it would run the
        fire before again. A gate claims each fire once, so its tick reads
        the clock.
        """
        if self._gate is not None:
            await self._tick_guarded(catchup=False)
            return None
        await self._tick_guarded(catchup=False, fire=fire)
        return fire

    async def _tick_guarded(
        self, *, catchup: bool, fire: datetime | None = None
    ) -> None:
        """Run one tick, catching the errors a single fire may raise."""
        tick = (
            self._tick(catchup=catchup)
            if fire is None
            else self._tick(catchup=catchup, fire=fire)
        )
        await self._fire.guard(tick)

    async def _tick(
        self, *, catchup: bool, fire: datetime | None = None
    ) -> None:
        """Evaluate the current fire and run the body when this worker claims it.

        Computes ``due``, the most recent scheduled fire at or before now.
        Without a gate, runs the body for a scheduled fire (every worker) and
        skips the startup catch-up tick. With a gate, claims ``due`` against
        the durable ``last_fired`` and runs only on a won claim, dropping
        coalesced or out-of-grace fires. A leader gate skips the fire on a
        worker that is not the leader before touching the backend.

        `fire`, given on an ungated scheduled tick, is the fire it runs.
        """
        now = _now(self._tz)
        due_dt = self._expr.previous_or_equal(now) if fire is None else fire
        if due_dt is None:  # pragma: no cover - schedule always has a past fire
            return
        due = due_dt.timestamp()

        if self._gate is None:
            # No durable state, so a past fire cannot be replayed. Skip the
            # startup catch-up and run the body for scheduled fires.
            if not catchup:
                await self._run(due)
            return
        if self._skips_as_follower(now, catchup=catchup):
            return

        backend = self.backend

        last = await backend.last_fired(self.name)
        if last is None:
            # First sight of this schedule: establish the baseline without
            # running, so only later fires count as missed and replay. No
            # fire was ever due here, so nothing is reported.
            await backend.claim(self.name, due)
            self._ticked_due = due
            return
        if due <= last:
            # Already handled (coalesce: only the most recent fire matters).
            # On a scheduled tick that means a peer claimed this fire while
            # this worker was reading, which is where most losers land. A
            # wake before the fire, the wall clock stepped back or slow,
            # reads the fire before, which this worker handled already.
            if not catchup and due != self._ticked_due:
                self._fire.unrun(now, FireOutcome.SKIPPED)
                self._ticked_due = due
            return
        self._ticked_due = due
        if (
            self._misfire_grace is not None
            and now.astimezone(UTC) - due_dt.astimezone(UTC)
            > self._misfire_grace
        ):
            await self._drop_late_fire(backend, due, now)
            return
        await self._claim_and_run(backend, due, now)

    def _skips_as_follower(self, now: datetime, *, catchup: bool) -> bool:
        """Return True when a leader gate turns this worker away from the fire.

        A follower owes a catch-up, so the fire it skips replays once it
        leads, however leadership came back. A scheduled skip is reported,
        a startup catch-up skip is not.
        """
        leader = self._leader
        if leader is None:
            return False
        if self._leads(leader):
            self._owes_catchup = False
            return False
        self._owes_catchup = True
        if not catchup:
            self._fire.unrun(now, FireOutcome.SKIPPED)
            if self._watch is not None:  # pragma: no branch
                self._watch.check()
        return True

    async def _drop_late_fire(
        self, backend: ScheduleBackend, due: float, now: datetime
    ) -> None:
        """Drop a fire that came back too late to replay.

        Advances the baseline so the fire is not retried forever. Only the
        worker that wins the claim reports the drop, so one dropped fire
        counts once however many workers saw it.
        """
        if await backend.claim(self.name, due):
            logger.warning(
                "Task fire missed, too late to replay: %s (%.0fs late)",
                self.name,
                now.timestamp() - due,
            )
            outcome = FireOutcome.MISSED
        else:
            outcome = FireOutcome.SKIPPED
        self._fire.unrun(now, outcome)

    async def _claim_and_run(
        self, backend: ScheduleBackend, due: float, now: datetime
    ) -> None:
        """Run the body when this worker wins the claim for `due`."""
        if not await backend.claim(self.name, due):
            self._fire.unrun(now, FireOutcome.SKIPPED)
            return
        # The claim advanced the baseline, so no peer replays this fire.
        await self._fire.claimed(self._run(due), at=now)

    async def _run(self, due: float) -> None:
        """Run the body, optionally under the resource sync lock, with metrics."""
        if self._sync is not None:
            async with self._sync:
                await self._run_body(due)
        else:
            await self._run_body(due)

    async def _run_body(self, due: float) -> None:
        """Run the task body and emit metrics.

        `due` is the scheduled instant of this fire, as a Unix timestamp.
        The distance from it to the moment the body starts is the schedule
        delay, which is seconds of queueing on a healthy worker and the
        full replay age on a fire that came back after a restart.
        """
        fire = self._fire
        started_at = fire.now()
        await fire.run(started_at, max(started_at.timestamp() - due, 0.0))
