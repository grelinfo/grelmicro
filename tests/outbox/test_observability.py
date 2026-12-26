"""Observability: metrics emitted by the relay and trace propagation."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from uuid import uuid7

import pytest
from opentelemetry.sdk.trace import TracerProvider

from grelmicro.outbox import Message, Outbox, _otel
from grelmicro.outbox.memory import MemoryOutboxAdapter
from tests._logs import records_of

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.metrics.conftest import MetricsHarness

pytestmark = [pytest.mark.timeout(5)]


def _fast_outbox(*, max_attempts: int = 10) -> Outbox:
    """Build an outbox on the memory backend tuned for fast tests."""
    return Outbox(
        MemoryOutboxAdapter(),
        poll_interval=0.05,
        retry_base=0.02,
        retry_jitter=0,
        max_attempts=max_attempts,
    )


async def _wait(
    predicate: Callable[[], object],
    timeout: float = 2.0,  # noqa: ASYNC109
) -> None:
    """Poll until `predicate()` is truthy or the timeout elapses."""
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_delivery_emits_metrics(metrics_reader: MetricsHarness) -> None:
    """A successful delivery records the delivered counter and duration."""
    outbox = _fast_outbox()
    seen: list[object] = []

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        seen.append(message)

    async with outbox:
        await outbox.publish(None, "job", {"n": 1})
        await _wait(lambda: seen)
        await _wait(lambda: metrics_reader.points("grelmicro.outbox.delivered"))

    published = metrics_reader.points("grelmicro.outbox.published")
    delivered = metrics_reader.points("grelmicro.outbox.delivered")
    duration = metrics_reader.points("grelmicro.outbox.handler_duration")
    assert published
    assert published[0][1]["grelmicro.outbox.topic"] == "job"
    assert delivered
    assert delivered[0][0] == 1.0
    assert duration


async def test_dead_letter_emits_metric(metrics_reader: MetricsHarness) -> None:
    """An exhausted message records the dead-lettered counter."""
    outbox = _fast_outbox(max_attempts=1)
    calls = 0

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:  # noqa: ARG001
        nonlocal calls
        calls += 1
        msg = "boom"
        raise RuntimeError(msg)

    async with outbox:
        await outbox.publish(None, "job", {})
        await _wait(
            lambda: metrics_reader.points("grelmicro.outbox.dead_lettered")
        )

    assert metrics_reader.points("grelmicro.outbox.dead_lettered")


async def test_publish_injects_trace_context() -> None:
    """`publish` writes a `traceparent` header inside an active span."""
    tracer = TracerProvider().get_tracer("test")

    backend = MemoryOutboxAdapter()
    outbox = Outbox(backend, relay=False)
    async with outbox:
        with tracer.start_as_current_span("request"):
            await outbox.publish(None, "job", {"n": 1})

    (row,) = backend._rows.values()
    assert "traceparent" in row.record.headers


async def test_trace_context_reaches_handler() -> None:
    """The publisher's trace id rides the headers all the way to the handler.

    This is the cross-process link: `publish` injects the context, it
    persists on the message, and the relay hands it to the handler on
    delivery, so a consumer span parents on the original request.
    """
    tracer = TracerProvider().get_tracer("test")
    outbox = _fast_outbox()
    seen: list[Message[object]] = []

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        seen.append(message)

    async with outbox:
        with tracer.start_as_current_span("request") as parent:
            trace_id = format(parent.get_span_context().trace_id, "032x")
            await outbox.publish(None, "job", {"n": 1})
        await _wait(lambda: seen)

    assert trace_id in seen[0].headers["traceparent"]


async def test_trace_helpers_are_noop_without_otel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The trace helpers do nothing when OpenTelemetry is unavailable."""
    monkeypatch.setattr(_otel, "_otel", lambda: None)
    headers: dict[str, object] = {}
    _otel.inject_trace_context(headers)
    assert headers == {}
    with _otel.consumer_span(topic="job", message_id=uuid7(), headers={}):
        pass


class TestBackgroundCrashIsObservable:
    """A crashed relay task must never stop delivery quietly."""

    async def test_crash_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A task that ended on an exception reports what stopped working."""
        # Arrange
        from grelmicro.outbox._relay import (  # noqa: PLC0415
            _report_task_crash,
        )

        async def boom() -> None:
            msg = "relay died"
            raise RuntimeError(msg)

        task = asyncio.create_task(boom())
        await asyncio.wait({task})

        # Act
        with caplog.at_level(logging.ERROR, logger="grelmicro.outbox"):
            _report_task_crash(task, what="relay loop")

        # Assert
        assert any("relay loop crashed" in r.message for r in caplog.records)
        assert any(r.levelno == logging.ERROR for r in caplog.records)

    async def test_cancellation_is_not_a_crash(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A task cancelled at shutdown is not reported as a failure."""
        # Arrange
        from contextlib import suppress  # noqa: PLC0415

        from grelmicro.outbox._relay import (  # noqa: PLC0415
            _report_task_crash,
        )

        async def never() -> None:
            await asyncio.sleep(3600)

        task = asyncio.create_task(never())
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

        # Act
        with caplog.at_level(logging.ERROR, logger="grelmicro.outbox"):
            _report_task_crash(task, what="relay loop")

        # Assert
        assert not records_of(caplog, "grelmicro.outbox")

    async def test_relay_loop_crash_is_logged_when_it_happens(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A crashed relay loop reports at crash time, not at shutdown."""
        # Arrange
        from grelmicro.outbox._config import OutboxConfig  # noqa: PLC0415
        from grelmicro.outbox._registry import (  # noqa: PLC0415
            OutboxRegistry,
        )
        from grelmicro.outbox._relay import Relay  # noqa: PLC0415

        async def boom(_self: object) -> None:
            msg = "relay died"
            raise RuntimeError(msg)

        monkeypatch.setattr(Relay, "_run", boom)
        relay = Relay(
            backend=MemoryOutboxAdapter(),
            registry=OutboxRegistry(),
            config=OutboxConfig(),
        )

        # Act
        with caplog.at_level(logging.ERROR, logger="grelmicro.outbox"):
            async with relay:
                # Still inside the context: the crash must already be logged,
                # which is the whole point of reporting at crash time.
                for _ in range(20):
                    await asyncio.sleep(0)
                crashed = [
                    r
                    for r in caplog.records
                    if "relay loop crashed" in r.message
                ]

        # Assert
        assert crashed
        assert crashed[0].levelno == logging.ERROR


def _outcomes(metrics_reader: MetricsHarness) -> dict[str, dict[str, object]]:
    """Return the attributes of each `grelmicro.outbox.deliveries` outcome."""
    return {
        str(attributes["grelmicro.outcome"]): dict(attributes)
        for _, attributes in metrics_reader.points(
            "grelmicro.outbox.deliveries"
        )
    }


async def test_publishes_and_deliveries_carry_name_and_outcome(
    metrics_reader: MetricsHarness,
) -> None:
    """The 0.47 counters name the outbox and the outcome, beside the old ones."""
    outbox = Outbox(MemoryOutboxAdapter(), name="orders", poll_interval=0.05)
    seen: list[object] = []

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:
        seen.append(message)

    async with outbox:
        await outbox.publish(None, "job", {"n": 1})
        await _wait(lambda: "success" in _outcomes(metrics_reader))

    (published,) = metrics_reader.points("grelmicro.outbox.publishes")
    assert published[0] == 1.0
    assert published[1] == {
        "grelmicro.outbox.name": "orders",
        "grelmicro.outbox.topic": "job",
        "grelmicro.outcome": "success",
    }
    assert _outcomes(metrics_reader)["success"] == {
        "grelmicro.outbox.name": "orders",
        "grelmicro.outbox.topic": "job",
        "grelmicro.outcome": "success",
    }
    assert metrics_reader.points("grelmicro.outbox.published")
    assert metrics_reader.points("grelmicro.outbox.delivered")


async def test_a_failing_handler_counts_retried_then_dead_lettered(
    metrics_reader: MetricsHarness,
) -> None:
    """A raising handler is `retried`, then `dead_lettered`, with its error."""
    outbox = _fast_outbox(max_attempts=2)

    @outbox.handler("job")
    async def handle(message: Message[object]) -> None:  # noqa: ARG001
        msg = "boom"
        raise RuntimeError(msg)

    async with outbox:
        await outbox.publish(None, "job", {})
        await _wait(lambda: "dead_lettered" in _outcomes(metrics_reader))

    outcomes = _outcomes(metrics_reader)
    assert outcomes["retried"]["error.type"] == "RuntimeError"
    assert outcomes["dead_lettered"]["error.type"] == "RuntimeError"
    assert outcomes["dead_lettered"]["grelmicro.outbox.name"] == "default"
    assert metrics_reader.points("grelmicro.outbox.retried")
    assert metrics_reader.points("grelmicro.outbox.dead_lettered")
