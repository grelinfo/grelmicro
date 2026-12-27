"""Outbox relay: claims due messages and runs their handlers."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from datetime import timedelta
from functools import partial
from logging import getLogger
from typing import TYPE_CHECKING, Self

from pydantic import ValidationError

from grelmicro._duration import SECOND
from grelmicro.clock._seam import sleep
from grelmicro.metrics import _emit
from grelmicro.outbox._control import Cancel, Retry
from grelmicro.outbox._otel import consumer_span

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from grelmicro.outbox._config import OutboxConfig
    from grelmicro.outbox._message import OutboxRecord
    from grelmicro.outbox._protocol import OutboxBackend
    from grelmicro.outbox._registry import OutboxRegistry

logger = getLogger("grelmicro.outbox")


def _report_task_crash(task: asyncio.Task[None], *, what: str) -> None:
    """Log a background task that ended on an exception.

    Attached as a done callback so the error surfaces when the task dies,
    not at shutdown: `asyncio.wait` in `__aexit__` never re-raises, so a
    loop that crashed on day one would otherwise report only on the way
    out, long after delivery stopped.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.error(
            "Outbox %s crashed, messages stopped being delivered",
            what,
            exc_info=error,
        )


async def _settle(tasks: set[asyncio.Task[None]], deadline: float) -> None:
    """Wait for `tasks` until `deadline`, then cancel the ones still running."""
    pending = tasks
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining > 0:
        _, pending = await asyncio.wait(tasks, timeout=remaining)
    await _cancel_all(pending)


async def _cancel_all(tasks: set[asyncio.Task[None]]) -> None:
    """Cancel `tasks` and wait until each has ended."""
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


_RANDOM = secrets.SystemRandom()
_MAX_BACKOFF_EXPONENT = 63


_MAX_ATTEMPTS_EXCEEDED = "max_attempts_exceeded"
"""The `error.type` of a message reclaimed past its attempt budget.

The handler crashed the relay before the message could settle, so no
exception is left to name.
"""


class Relay:
    """Background worker that delivers staged messages.

    Claims due messages for the registered topics with a visibility lease,
    runs their handlers outside any transaction, and marks them delivered.
    Failures are retried with backoff and dead-lettered after
    `max_attempts`.
    """

    def __init__(
        self,
        *,
        backend: OutboxBackend,
        registry: OutboxRegistry,
        config: OutboxConfig,
        shutdown_timeout: float = 30.0,
        name: str = "default",
    ) -> None:
        """Initialize the relay of the outbox `name`."""
        self._name = name
        self._backend = backend
        self._registry = registry
        self._config = config
        self._shutdown_timeout = shutdown_timeout
        # Zero deletes delivered rows on success. None keeps them for good,
        # and a window keeps them until the janitor purges them.
        keep = config.keep_delivered
        self._keep = keep != timedelta(0)
        self._retention = None if keep is None or keep == timedelta(0) else keep
        self._stop = asyncio.Event()
        self._slot_freed = asyncio.Event()
        self._inflight: set[asyncio.Task[None]] = set()
        self._loop_task: asyncio.Task[None] | None = None
        self._purge_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        """Start the relay loop and, when set, the retention janitor."""
        self._stop = asyncio.Event()
        self._loop_task = asyncio.create_task(self._run(), name="outbox-relay")
        self._loop_task.add_done_callback(
            partial(_report_task_crash, what="relay loop")
        )
        if self._retention is not None:
            self._purge_task = asyncio.create_task(
                self._purge_loop(self._retention), name="outbox-purge"
            )
            self._purge_task.add_done_callback(
                partial(_report_task_crash, what="purge loop")
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Stop the loop and drain in-flight handlers.

        The loop, the janitor and the handlers share `shutdown_timeout`. A
        loop or janitor still waiting on the backend past it is cancelled.
        A cancelled shutdown cancels every task it was waiting on before it
        propagates, so no handler outlives the relay.
        """
        self._stop.set()
        self._slot_freed.set()
        deadline = asyncio.get_running_loop().time() + self._shutdown_timeout
        workers = {
            task
            for task in (self._loop_task, self._purge_task)
            if task is not None
        }
        try:
            if workers:
                # `wait` never raises for a task's own error or
                # cancellation, only for a cancellation of this await.
                await _settle(workers, deadline)
            self._loop_task = None
            self._purge_task = None
            await self._drain(deadline)
        except asyncio.CancelledError:
            await _cancel_all(workers | self._inflight)
            self._inflight.clear()
            raise

    async def _drain(self, deadline: float) -> None:
        """Let in-flight handlers finish, cancelling stragglers at `deadline`.

        A cancelled handler leaves its message claimed. The lease lapses and
        another relay reclaims it, so cancelling is always safe.
        """
        handles = set(self._inflight)
        if handles:
            await _settle(handles, deadline)
        self._inflight.clear()

    async def _run(self) -> None:
        """Claim and dispatch messages until stopped."""
        cfg = self._config
        while not self._stop.is_set():
            topics = self._registry.topics()
            if not topics:
                await self._idle(cfg.poll_interval)
                continue
            free = cfg.concurrency - len(self._inflight)
            if free <= 0:
                await self._wait_slot()
                continue
            try:
                claimed = await self._backend.claim(
                    topics=topics,
                    limit=min(cfg.batch_size, free),
                    lease=cfg.lease_duration,
                )
            except Exception:
                logger.exception("Outbox claim failed, backing off")
                await self._idle(cfg.poll_interval)
                continue
            if not claimed:
                await self._idle(cfg.poll_interval)
                continue
            for record in claimed:
                self._dispatch(record)

    async def _purge_loop(self, retention: timedelta) -> None:
        """Purge delivered rows past the retention window on an interval.

        Runs only when `keep_delivered` is a window. Dead rows are never
        touched, since a dead-letter is a failure to inspect and redrive.
        The delete is idempotent, so every replica running it is safe.
        """
        interval = max(60.0, min(retention / SECOND / 10, 3600.0))
        while not self._stop.is_set():
            try:
                removed = await self._backend.purge(
                    older_than=retention, states=("delivered",)
                )
            except Exception:
                logger.exception("Outbox purge failed, backing off")
            else:
                logger.debug(
                    "Outbox purged %d delivered rows past retention", removed
                )
            await self._race_stop(sleep(interval))

    def _dispatch(self, record: OutboxRecord) -> None:
        """Start a handler task for a claimed record."""
        task = asyncio.create_task(
            self._deliver(record), name=f"outbox:{record.topic}"
        )
        self._inflight.add(task)
        task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task[None]) -> None:
        """Free the handler slot when a delivery finishes."""
        self._inflight.discard(task)
        self._slot_freed.set()

    async def _deliver(self, record: OutboxRecord) -> None:
        """Run one handler and settle the message."""
        cfg = self._config
        if cfg.dead_letter and record.attempts > cfg.max_attempts:
            # A message reclaimed past its attempt budget crashed the relay
            # before it could settle in-process. Dead-letter it without
            # running the handler again, so a poison message that kills the
            # process cannot loop forever.
            await self._settle_dead(
                record,
                f"exceeded max_attempts ({cfg.max_attempts})",
                error_type=_MAX_ATTEMPTS_EXCEEDED,
            )
            return
        try:
            message = self._registry.build_message(record)
        except ValidationError as error:
            # A payload that cannot validate never will, so retrying only
            # burns attempts. Dead-letter it at once.
            await self._settle_dead(
                record,
                f"invalid payload: {error}",
                error_type=type(error).__name__,
            )
            return
        except Exception as error:  # noqa: BLE001  # pragma: no cover
            await self._settle_retry(
                record,
                f"{type(error).__name__}: {error}",
                None,
                error_type=type(error).__name__,
            )
            return
        try:
            entry = self._registry.get(record.topic)
            started = time.monotonic()
            with consumer_span(
                topic=record.topic,
                message_id=record.id,
                headers=record.headers,
            ):
                await entry.fn(message)
        except asyncio.CancelledError:
            raise
        except Cancel as cancel:
            await self._settle_dead(record, cancel.reason, outcome="discarded")
        except Retry as retry:
            await self._settle_retry(
                record, "retry requested", retry.delay, outcome="deferred"
            )
        except Exception as error:  # noqa: BLE001
            await self._settle_retry(
                record,
                f"{type(error).__name__}: {error}",
                None,
                error_type=type(error).__name__,
            )
        else:
            _emit.record_duration(
                "grelmicro.outbox.handler_duration",
                time.monotonic() - started,
                {"grelmicro.outbox.topic": record.topic},
            )
            _emit.incr(
                "grelmicro.outbox.delivered",
                {"grelmicro.outbox.topic": record.topic},
                unit="{message}",
            )
            self._count_delivery(record, "success")
            await self._settle(
                self._backend.complete(
                    message_id=record.id,
                    attempts=record.attempts,
                    keep=self._keep,
                ),
                record,
                "mark delivered",
            )

    async def _settle_retry(
        self,
        record: OutboxRecord,
        error: str,
        delay: float | None,
        *,
        outcome: str = "error",
        error_type: str | None = None,
    ) -> None:
        """Reschedule a failed message or dead-letter it when exhausted.

        `outcome` is the `grelmicro.outcome` of this attempt: `error` when
        the handler raised, `deferred` when it asked for a retry.
        """
        cfg = self._config
        if cfg.dead_letter and record.attempts >= cfg.max_attempts:
            logger.error(
                "Outbox message %s on %r dead-lettered after %d attempts: %s",
                record.id,
                record.topic,
                record.attempts,
                error,
            )
            await self._settle_dead(
                record, error, outcome=outcome, error_type=error_type
            )
            return
        backoff = delay if delay is not None else self._backoff(record.attempts)
        logger.warning(
            "Outbox message %s on %r failed (attempt %d), retrying in %.1fs: %s",
            record.id,
            record.topic,
            record.attempts,
            backoff,
            error,
        )
        _emit.incr(
            "grelmicro.outbox.retried",
            {"grelmicro.outbox.topic": record.topic},
            unit="{message}",
        )
        self._count_delivery(record, outcome, error_type, next_step="retry")
        await self._settle(
            self._backend.reschedule(
                message_id=record.id,
                attempts=record.attempts,
                delay=backoff,
                error=error,
                dead=False,
            ),
            record,
            "reschedule",
        )

    async def _settle_dead(
        self,
        record: OutboxRecord,
        error: str,
        *,
        outcome: str = "error",
        error_type: str | None = None,
    ) -> None:
        """Move a message to the dead state.

        `outcome` is the `grelmicro.outcome` of this attempt: `error` when
        it failed, `discarded` when the handler asked to drop it.
        """
        _emit.incr(
            "grelmicro.outbox.dead_lettered",
            {"grelmicro.outbox.topic": record.topic},
            unit="{message}",
        )
        self._count_delivery(record, outcome, error_type, next_step="dead")
        await self._settle(
            self._backend.reschedule(
                message_id=record.id,
                attempts=record.attempts,
                delay=0,
                error=error,
                dead=True,
            ),
            record,
            "dead-letter",
        )

    def _count_delivery(
        self,
        record: OutboxRecord,
        outcome: str,
        error_type: str | None = None,
        *,
        next_step: str | None = None,
    ) -> None:
        """Count one delivery attempt of `record` on `grelmicro.outbox.deliveries`.

        `next_step` is `retry` or `dead` for a message not delivered, and
        goes on `grelmicro.outbox.next`. The point is sent beside the counter
        of each outcome, which 0.47.0 removes.
        """
        attributes = {
            "grelmicro.outbox.name": self._name,
            "grelmicro.outbox.topic": record.topic,
            "grelmicro.outcome": outcome,
        }
        if next_step is not None:
            attributes["grelmicro.outbox.next"] = next_step
        if error_type is not None:
            attributes["error.type"] = error_type
        _emit.incr("grelmicro.outbox.deliveries", attributes, unit="{message}")

    async def _settle(
        self, action: Awaitable[None], record: OutboxRecord, what: str
    ) -> None:
        """Run a settle action, logging failures instead of hiding them.

        A settle failure (the database is briefly unreachable) is not fatal:
        the lease lapses and another relay reclaims the message. It must be
        visible though, so it is logged rather than suppressed silently.
        """
        try:
            await action
        except Exception:
            logger.exception(
                "Outbox failed to %s message %s on %r",
                what,
                record.id,
                record.topic,
            )

    def _backoff(self, attempts: int) -> float:
        """Return the next delay with capped exponential backoff and jitter."""
        cfg = self._config
        exponent = min(attempts - 1, _MAX_BACKOFF_EXPONENT)
        raw = min(cfg.retry_max, cfg.retry_base * 2.0**exponent)
        floor = raw * (1 - cfg.retry_jitter)
        return floor + _RANDOM.random() * (raw - floor)

    async def _idle(self, timeout: float) -> None:  # noqa: ASYNC109
        """Wait for a wake notification, the timeout, or a stop signal.

        A backend whose `wait_notify` raises instantly would return here
        with no delay, spinning the loop and its claim query. Falling back
        to a plain sleep bounds both that and the warning it logs.
        """
        if await self._race_stop(self._backend.wait_notify(timeout=timeout)):
            await self._race_stop(sleep(timeout))

    async def _wait_slot(self) -> None:
        """Wait for a free handler slot or a stop signal."""
        self._slot_freed.clear()
        await self._race_stop(self._slot_freed.wait())

    async def _race_stop(self, awaitable: Awaitable[object]) -> bool:
        """Await `awaitable` but return early when the stop signal fires.

        Returns whether `awaitable` ended on an exception, so a caller can
        back off instead of retrying a wait that fails instantly.
        """
        stop_wait = asyncio.ensure_future(self._stop.wait())
        other = asyncio.ensure_future(awaitable)
        errored = False
        try:
            await asyncio.wait(
                {stop_wait, other}, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (stop_wait, other):
                if task.done():
                    # Retrieve any exception so it is not reported as never
                    # retrieved.
                    if not task.cancelled() and task.exception() is not None:
                        errored = errored or task is other
                        # A wait that keeps raising makes the relay spin, so
                        # this is not debug-level noise.
                        logger.warning(
                            "Outbox relay wait task errored",
                            exc_info=task.exception(),
                        )
                else:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        return errored
