"""A claim-gated task or a shared job named after its function, and 0.47.0.

The name of a claim-gated cron or interval task, and of a job on a shared
store, is a stored key. Without `name=` it comes from where the function
lives, so moving or renaming the function changes the key. From 0.47.0 such
a task raises `SettingsValidationError` without `name=`. Until then it warns
once: a task where it is built, a job when it starts, at the line that built
it.
"""

import warnings
from collections.abc import Callable
from typing import ClassVar, Literal

import pytest

from grelmicro.coordination import LeaderElection, TaskLock
from grelmicro.errors import Grelmicro047Warning
from grelmicro.task import Progress, Tasks
from grelmicro.task.memory import MemoryJobAdapter
from grelmicro.types import BackendScope
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

NAME = "tests.task.test_derived_task_name:cleanup"
"""The name the tasks take from `cleanup`."""


async def cleanup() -> None:
    """Do nothing, on a schedule."""


async def export(progress: Progress) -> None:
    """Do nothing, as a job."""


class _SharedJobs(MemoryJobAdapter):
    """A memory job store that reports the scope of a shared one."""

    scope: ClassVar[BackendScope] = "cluster"


def test_an_unnamed_claim_cron_warns_once_at_the_caller() -> None:
    """A claim-gated cron task without `name=` warns where it is built."""
    tasks = Tasks()

    with pytest.warns(Grelmicro047Warning) as caught:
        tasks.cron("0 3 * * *", gate="claim")(cleanup)

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"The cron task {NAME!r}, named after its function" in message
    assert "from 0.47.0" in message
    assert f"Pass `name={NAME!r}` now to keep the key it has today." in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


@pytest.mark.parametrize(
    "gate",
    [
        pytest.param(lambda: "claim", id="claim"),
        pytest.param(TaskLock, id="unnamed TaskLock"),
        pytest.param(lambda: LeaderElection("leader"), id="leader election"),
    ],
)
def test_an_unnamed_claimed_interval_task_warns(
    gate: Callable[[], Literal["claim"] | TaskLock | LeaderElection],
) -> None:
    """An interval task whose claim takes its derived name warns."""
    tasks = Tasks()
    chosen = gate()

    with pytest.warns(Grelmicro047Warning) as caught:
        tasks.every(interval=1, gate=chosen)(cleanup)

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"The interval task {NAME!r}" in message
    assert "Its claim moves to a key of that name once." in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


def test_tasks_with_a_name_or_their_own_key_are_silent() -> None:
    """A named task, an ungated one and a leader-gated cron warn nothing."""
    tasks = Tasks()

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        tasks.cron("0 3 * * *", gate="claim", name="cleanup")(cleanup)
        tasks.cron("0 4 * * *", gate=None)(cleanup)
        tasks.cron("0 5 * * *", gate=LeaderElection("cron-leader"))(cleanup)
        tasks.every(interval=1, gate="claim", name="sweep")(cleanup)
        tasks.every(interval=1, gate=None)(cleanup)
        tasks.every(interval=1, gate=TaskLock("sweep-lock"))(cleanup)


async def test_an_unnamed_job_on_a_shared_store_warns_at_start() -> None:
    """A job without `name=` on a shared store warns at start, at its build line."""
    tasks = Tasks()
    job = tasks.job(backend=_SharedJobs())(export)

    with pytest.warns(Grelmicro047Warning) as caught:
        async with tasks:
            pass

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"The job {job.name!r}" in message
    assert f"Pass `name={job.name!r}` now" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


async def test_a_named_job_or_a_job_in_this_process_is_silent() -> None:
    """A named job on a shared store and an unnamed one in memory are silent."""
    tasks = Tasks()
    tasks.job(backend=_SharedJobs(), name="export")(export)
    tasks.job()(export)

    with warnings.catch_warnings():
        warnings.simplefilter("error", Grelmicro047Warning)
        async with tasks:
            pass


@pytest.mark.parametrize(
    ("kind", "keeps_key", "jobs"),
    [
        ("cron task", True, False),
        ("interval task", False, False),
        ("job", True, True),
    ],
)
def test_only_a_job_is_told_its_stored_jobs_wait(
    kind: str,
    keeps_key: bool,  # noqa: FBT001
    jobs: bool,  # noqa: FBT001
) -> None:
    """A task stores no job, so only the warning of a job speaks of them."""
    from grelmicro._deprecation import derived_task_name  # noqa: PLC0415

    message = derived_task_name(kind, NAME, keeps_key=keeps_key).message

    assert ("stored jobs wait for a name no code serves" in message) is jobs
    assert message.startswith(f"The {kind} {NAME!r}, named after its function")
