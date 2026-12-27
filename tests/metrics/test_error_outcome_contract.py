"""Every metric that runs something reports `error` when the work raises.

The documented query on `grelmicro.outcome="error"` finds a failure anywhere
in grelmicro only if each such metric reports one. Every built-in metric
listed with `grelmicro.outcome` in the metrics guide is named here: either
with the test that proves it reports `error` for work that raised, or with
why it runs no work of its own. A new metric added to the guide fails this
test until it is placed.
"""

import importlib
import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.timeout(10)]

GUIDE = Path(__file__).parents[2] / "docs" / "metrics.md"
"""The metrics guide, whose tables list every built-in metric."""

RUNS_WORK: dict[str, tuple[str, str]] = {
    "grelmicro.task.runs": (
        "tests.metrics.test_task_fire",
        "TestRun.test_a_body_that_raises_is_an_error",
    ),
    "grelmicro.task.duration": (
        "tests.metrics.test_job_runs",
        "test_job_past_max_run_counts_a_timed_out_error",
    ),
    "grelmicro.lock.attempts": (
        "tests.metrics.test_auto_coordination",
        "test_lock_counts_a_backend_error_attempt",
    ),
    "grelmicro.lock.extensions": (
        "tests.metrics.test_auto_coordination",
        "test_lock_counts_an_extension_the_backend_refused",
    ),
    "grelmicro.leader_election.attempts": (
        "tests.metrics.test_auto_coordination",
        "test_leader_election_counts_a_backend_error",
    ),
    "grelmicro.circuit_breaker.calls": (
        "tests.metrics.test_auto_resilience",
        "test_circuit_breaker_sync_decorator_emits_calls",
    ),
    "grelmicro.retry.attempts": (
        "tests.metrics.test_auto_resilience",
        "test_retry_emits_error_on_exhaustion",
    ),
    "grelmicro.retry.duration": (
        "tests.metrics.test_auto_resilience",
        "test_retry_emits_error_on_a_non_retryable_exception",
    ),
    "grelmicro.shield.cache_writes": (
        "tests.metrics.test_auto_resilience",
        "test_shield_cache_write_emits_both_outcomes",
    ),
    "grelmicro.shield.cache_reads": (
        "tests.metrics.test_auto_resilience",
        "test_shield_cache_read_on_give_up_emits_both_outcomes",
    ),
    "grelmicro.cache.early_refreshes": (
        "tests.metrics.test_auto_cache",
        "test_early_refresh_emits_both_outcomes",
    ),
    "grelmicro.outbox.publishes": (
        "tests.outbox.test_observability",
        "test_a_publish_that_fails_counts_an_error",
    ),
    "grelmicro.outbox.deliveries": (
        "tests.outbox.test_observability",
        "test_a_raising_handler_counts_an_error_then_its_next_step",
    ),
    "grelmicro.health.check.duration": (
        "tests.metrics.test_auto_health",
        "test_health_emits_down_on_failure",
    ),
}
"""Each metric that runs work, with the test that proves it reports `error`."""

ADMITS = "admits or rejects a call, and the call it admits counts its own"

RUNS_NO_WORK: dict[str, str] = {
    "grelmicro.rate_limiter.calls": ADMITS,
    "grelmicro.bulkhead.calls": ADMITS,
    "grelmicro.cache.operations": "a read, a hit or a miss, runs no loader",
    "grelmicro.idempotency.operations": "decides execute or replay first",
    "grelmicro.authentication.attempts": "a refusal is `refused`, typed",
}
"""Each metric with an outcome that runs no work, with why."""


def _documented() -> set[str]:
    """Return every built-in metric the guide lists with `grelmicro.outcome`."""
    rows = re.findall(
        r"^\| `(grelmicro\.[a-z_.]+)` \| \w+ \| ([^|\n]*)\|",
        GUIDE.read_text(),
        flags=re.MULTILINE,
    )
    return {
        name for name, attributes in rows if "grelmicro.outcome" in attributes
    }


def test_every_documented_outcome_metric_is_placed() -> None:
    """A metric with an outcome either runs work or says why it does not."""
    documented = _documented()

    assert documented, "the metrics guide lists no metric with an outcome"
    assert not set(RUNS_WORK) & set(RUNS_NO_WORK)
    assert documented == set(RUNS_WORK) | set(RUNS_NO_WORK)


@pytest.mark.parametrize(("metric", "proof"), sorted(RUNS_WORK.items()))
def test_each_proof_names_a_test_that_exists(
    metric: str, proof: tuple[str, str]
) -> None:
    """The test that proves an `error` for `metric` exists and names it."""
    module_name, test_name = proof
    module = importlib.import_module(module_name)
    test: object = module
    for part in test_name.split("."):
        test = getattr(test, part)

    assert callable(test)
    assert "error" in Path(module.__file__ or "").read_text()
    assert f'"{metric}"' in Path(module.__file__ or "").read_text()
