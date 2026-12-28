"""The `do_*` steps of the locks, public by mistake and removed in 0.47.0.

`Lock`, `TaskLock` and the read and write modes of a `ReadWriteLock` run
these steps as private methods now. Each public `do_*` name still calls its
step and warns at the caller, until 0.47.0 removes it.
"""

from unittest.mock import AsyncMock

import pytest

from grelmicro.coordination import Lock, ReadWriteLock, TaskLock
from grelmicro.errors import Grelmicro047Warning
from tests._warnings import first_warning, without_resource_warnings

pytestmark = [pytest.mark.timeout(10)]

NAMES = {
    "Lock": [
        "do_acquire",
        "do_release",
        "do_owned",
        "do_thread_acquire",
        "do_thread_extend",
        "do_thread_acquire_nowait",
        "do_thread_release",
    ],
    "TaskLock": [
        "do_acquire",
        "do_release",
        "do_reacquire",
        "do_thread_enter",
        "do_thread_exit",
        "do_exit",
    ],
    "ReadMode": [
        "do_acquire",
        "do_extend",
        "do_thread_acquire",
        "do_thread_release",
        "do_thread_extend",
    ],
    "WriteMode": [
        "do_acquire",
        "do_extend",
        "do_downgrade",
        "do_thread_acquire",
        "do_thread_release",
        "do_thread_extend",
    ],
}
"""Every public `do_*` name, by the class that serves it."""


def _instances() -> dict[str, object]:
    """Return one instance of each class that serves `do_*` names."""
    rw = ReadWriteLock("catalog")
    return {
        "Lock": Lock("report"),
        "TaskLock": TaskLock("sweep"),
        "ReadMode": rw.read,
        "WriteMode": rw.write,
    }


@pytest.mark.parametrize(
    ("owner", "name"),
    [(owner, name) for owner, names in NAMES.items() for name in names],
)
async def test_a_do_method_warns_and_calls_its_step(
    owner: str, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`do_x(...)` warns at the caller, then runs the `_do_x` step as before."""
    instance = _instances()[owner]
    step = AsyncMock(return_value="result")
    monkeypatch.setattr(type(instance), f"_{name}", step)

    with pytest.warns(Grelmicro047Warning) as caught:
        result = await getattr(instance, name)("token", duration=5)

    assert result == "result"
    step.assert_awaited_once_with(instance, "token", duration=5)
    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert f"`{owner}.{name}` is removed in 0.47.0" in message
    assert "`acquire()`, `release()`" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__


def test_every_public_do_name_is_listed() -> None:
    """No `do_*` name is left without its warning alias."""
    for owner, instance in _instances().items():
        served = sorted(n for n in dir(type(instance)) if n.startswith("do_"))
        assert served == sorted(NAMES[owner])
        for name in served:
            assert hasattr(type(instance), f"_{name}")


def test_a_do_override_is_still_called_and_warns_at_its_class() -> None:
    """A subclass override of a `do_*` step keeps running until 0.47.0.

    Its class statement warns once. The override can still call the step
    with `super()`, which warns at that call and does not call itself again.
    """
    with pytest.warns(Grelmicro047Warning) as caught:

        class AuditedLock(Lock):
            async def do_owned(self, token: str) -> bool:
                calls.append(token)
                return await super().do_owned(token)

    calls: list[str] = []
    lock = AuditedLock("report")

    assert len(without_resource_warnings(caught)) == 1
    message = str(first_warning(caught, Grelmicro047Warning).message)
    assert "`AuditedLock.do_owned` is no longer called" in message
    assert "from 0.47.0" in message
    assert first_warning(caught, Grelmicro047Warning).filename == __file__
    assert AuditedLock._do_owned is vars(AuditedLock)["do_owned"]
    assert lock._do_owned.__func__ is vars(AuditedLock)["do_owned"]


async def test_an_override_that_calls_super_runs_the_step_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the override, `super().do_x()` runs the step of the base class."""
    with pytest.warns(Grelmicro047Warning):

        class CountingTaskLock(TaskLock):
            async def do_release(self, token: str) -> bool:
                calls.append(token)
                return await super().do_release(token)

    calls: list[str] = []
    step = AsyncMock(return_value=True)
    monkeypatch.setattr(TaskLock, "_do_release", step)
    lock = CountingTaskLock("sweep")

    with pytest.warns(
        Grelmicro047Warning, match="`CountingTaskLock.do_release`"
    ):
        released = await lock._do_release("token")

    assert released is True
    assert calls == ["token"]
    step.assert_awaited_once_with(lock, "token")


def test_a_do_method_of_its_own_is_left_alone() -> None:
    """A `do_*` name no base class had is the subclass's own, and is silent."""

    class ReportingLock(Lock):
        def do_report(self) -> str:
            return "held"

    assert "_do_report" not in vars(ReportingLock)
    assert ReportingLock("report").do_report() == "held"
