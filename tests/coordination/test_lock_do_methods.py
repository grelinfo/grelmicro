"""The `do_*` steps of the locks, public by mistake and removed in 0.47.0.

`Lock`, `TaskLock` and the read and write modes of a `ReadWriteLock` run
these steps as private methods now. Each public `do_*` name still calls its
step and warns at the caller, until 0.47.0 removes it.
"""

from unittest.mock import AsyncMock

import pytest

from grelmicro.coordination import Lock, ReadWriteLock, TaskLock
from grelmicro.errors import Grelmicro047Warning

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
    """`do_x(...)` warns at the caller, then calls `_do_x(...)` as before."""
    instance = _instances()[owner]
    step = AsyncMock(return_value="result")
    monkeypatch.setattr(type(instance), f"_{name}", step)

    with pytest.warns(Grelmicro047Warning) as caught:
        result = await getattr(instance, name)("token", duration=5)

    assert result == "result"
    step.assert_awaited_once_with("token", duration=5)
    assert len(caught) == 1
    message = str(caught[0].message)
    assert f"`{owner}.{name}` is removed in 0.47.0" in message
    assert "`acquire()`, `release()`" in message
    assert caught[0].filename == __file__


def test_every_public_do_name_is_listed() -> None:
    """No `do_*` name is left without its warning alias."""
    for owner, instance in _instances().items():
        served = sorted(n for n in dir(type(instance)) if n.startswith("do_"))
        assert served == sorted(NAMES[owner])
        for name in served:
            assert hasattr(type(instance), f"_{name}")
