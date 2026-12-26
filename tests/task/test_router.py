"""Test Task Router."""

import inspect
import re
from datetime import timedelta
from functools import partial

import pytest

from grelmicro import _markers as markers
from grelmicro.coordination.lock import Lock
from grelmicro.coordination.memory import MemoryLockAdapter
from grelmicro.coordination.tasklock import TaskLock
from grelmicro.task import TaskRouter
from grelmicro.task._cron import CronTask
from grelmicro.task._interval import IntervalTask
from grelmicro.task._job import Job
from grelmicro.task.errors import (
    FunctionTypeError,
    TaskAddOperationError,
    TaskError,
    TaskRouterError,
)
from tests._future import DERIVED_NAME
from tests.task.samples import EventTask, SimpleClass, test1, test2, test3

pytestmark = [pytest.mark.filterwarnings(DERIVED_NAME)]


def test_router_init() -> None:
    """Test Task Router Initialization."""
    # Arrange
    custom_task = EventTask()

    # Act
    router = TaskRouter()
    router_with_task = TaskRouter(tasks=[custom_task])

    # Assert
    assert router.tasks == []
    assert router_with_task.tasks == [custom_task]


@pytest.mark.parametrize("task_class", [IntervalTask, CronTask, Job])
def test_a_task_class_takes_every_argument_by_keyword(task_class: type) -> None:
    """A task class takes `function=` and `name=` like its decorator does."""
    # Arrange
    parameters = inspect.signature(task_class).parameters.values()

    # Act
    positional = [p.name for p in parameters if p.kind != p.KEYWORD_ONLY]

    # Assert
    assert positional == []
    assert {"function", "name"} <= {p.name for p in parameters}


def test_router_add_task() -> None:
    """Test Task Router Add Task."""
    # Arrange
    custom_task1 = EventTask()
    custom_task2 = EventTask()
    router = TaskRouter()
    router_with_task = TaskRouter(tasks=[custom_task1])

    # Act
    router.add_task(custom_task1)
    router_with_task.add_task(custom_task2)

    # Assert
    assert router.tasks == [custom_task1]
    assert router_with_task.tasks == [custom_task1, custom_task2]


def test_router_include_router() -> None:
    """Test Task Router Include Router."""
    # Arrange
    custom_task1 = EventTask()
    custom_task2 = EventTask()
    router = TaskRouter(tasks=[custom_task1])
    router_with_task = TaskRouter(tasks=[custom_task2])

    # Act
    router.include_router(router_with_task)

    # Assert
    assert router.tasks == [custom_task1, custom_task2]


def test_router_interval() -> None:
    """Test Task Router add interval task."""
    # Arrange
    task_count = 4
    custom_task = EventTask()
    router = TaskRouter(tasks=[custom_task])
    sync = Lock(backend=MemoryLockAdapter(), name="testlock")

    # Act
    router.every(name="test1", interval=10, sync=sync)(test1)
    router.every(name="test2", interval=20)(test2)
    router.every(interval=10)(test3)

    # Assert
    assert len(router.tasks) == task_count
    assert (
        sum(isinstance(task, IntervalTask) for task in router.tasks)
        == task_count - 1
    )
    assert router.tasks[0].name == "event_task"
    assert router.tasks[1].name == "test1"
    assert router.tasks[2].name == "test2"
    assert router.tasks[3].name == "tests.task.samples:test3"


def test_router_interval_with_timedelta() -> None:
    """Test Task Router add interval task with a timedelta interval."""
    # Arrange
    router = TaskRouter()
    interval = timedelta(minutes=2)
    seconds = 5

    # Act
    router.every(interval=interval)(test1)
    router.every(interval=seconds)(test2)

    # Assert
    assert isinstance(router.tasks[0], IntervalTask)
    assert router.tasks[0]._interval == interval
    assert isinstance(router.tasks[1], IntervalTask)
    assert router.tasks[1]._interval == timedelta(seconds=seconds)


def test_router_interval_name_generation() -> None:
    """Test Task Router Interval Name Generation."""
    # Arrange
    router = TaskRouter()

    # Act
    router.every(interval=10)(test1)
    router.every(interval=10)(SimpleClass.static_method)
    router.every(interval=10)(SimpleClass.method)

    # Assert
    assert router.tasks[0].name == "tests.task.samples:test1"
    assert (
        router.tasks[1].name == "tests.task.samples:SimpleClass.static_method"
    )
    assert router.tasks[2].name == "tests.task.samples:SimpleClass.method"


def test_router_interval_name_generation_error() -> None:
    """Test Task Router Interval Name Generation Error."""
    # Arrange
    router = TaskRouter()
    test_instance = SimpleClass()

    # Act
    with pytest.raises(FunctionTypeError, match="nested function"):

        @router.every(interval=10)
        def nested_function() -> None:
            pass

    with pytest.raises(FunctionTypeError, match="lambda"):
        router.every(interval=10)(lambda _: None)

    with pytest.raises(FunctionTypeError, match="method"):
        router.every(interval=10)(test_instance.method)

    with pytest.raises(FunctionTypeError, match=re.escape("partial()")):
        router.every(interval=10)(partial(test1))

    with pytest.raises(
        FunctionTypeError,
        match="callable without __module__ or __qualname__ attribute",
    ):
        router.every(interval=10)(object())  # ty: ignore[invalid-argument-type]


def test_router_interval_with_lock() -> None:
    """Test Task Router add interval task with distributed lock."""
    # Arrange
    backend = MemoryLockAdapter()
    router = TaskRouter()

    # Act
    router.every(
        interval=60,
        gate=TaskLock(
            backend=backend, lease_duration=300, min_hold_duration=60
        ),
    )(test1)

    # Assert
    assert len(router.tasks) == 1
    task = router.tasks[0]
    assert isinstance(task, IntervalTask)
    assert task.name == "tests.task.samples:test1"
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "tests.task.samples:test1"


def test_router_interval_with_lock_default_name_restamped() -> None:
    """Test a default-named lock is re-stamped to the task name."""
    # Arrange
    backend = MemoryLockAdapter()
    router = TaskRouter()

    # Act
    router.every(
        name="cleanup",
        interval=60,
        gate=TaskLock(
            backend=backend, lease_duration=300, min_hold_duration=60
        ),
    )(test1)

    # Assert
    task = router.tasks[0]
    assert isinstance(task, IntervalTask)
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "cleanup"


def test_router_interval_with_lock_explicit_name_honored() -> None:
    """Test an explicit-named lock keeps its name."""
    # Arrange
    backend = MemoryLockAdapter()
    router = TaskRouter()

    # Act
    router.every(
        name="cleanup",
        interval=60,
        gate=TaskLock(
            "shared", backend=backend, lease_duration=300, min_hold_duration=60
        ),
    )(test1)

    # Assert
    task = router.tasks[0]
    assert isinstance(task, IntervalTask)
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.name == "shared"


def test_router_interval_with_lock_and_custom_least() -> None:
    """Test Task Router add interval task with custom min_hold_duration."""
    # Arrange
    min_hold_duration = 90
    backend = MemoryLockAdapter()
    router = TaskRouter()

    # Act
    router.every(
        interval=60,
        gate=TaskLock(
            backend=backend,
            lease_duration=300,
            min_hold_duration=timedelta(seconds=min_hold_duration),
        ),
    )(test1)

    # Assert
    assert len(router.tasks) == 1
    task = router.tasks[0]
    assert isinstance(task, IntervalTask)
    task_lock = task._sync_primitives[0]
    assert isinstance(task_lock, TaskLock)
    assert task_lock.config.min_hold_duration == timedelta(
        seconds=min_hold_duration
    )


def test_router_interval_min_hold_less_than_seconds_raises() -> None:
    """Test a lock min_hold_duration below seconds raises ValueError."""
    # Arrange
    backend = MemoryLockAdapter()
    router = TaskRouter()

    # Act / Assert
    with pytest.raises(
        ValueError,
        match="min_hold_duration must be greater than or equal to interval",
    ):
        router.every(
            interval=60,
            gate=TaskLock(backend=backend, lease_duration=10),
        )(test1)


def test_router_add_task_when_started() -> None:
    """Test Task Router Add Task When Started."""
    # Arrange
    custom_task = EventTask()
    router = TaskRouter()
    router.do_mark_as_started()

    # Act
    with pytest.raises(TaskAddOperationError):
        router.add_task(custom_task)


def test_router_add_task_when_started_error_names_the_fix() -> None:
    """The refusal names when `add_task` has to be called."""
    # Arrange
    router = TaskRouter()
    router.do_mark_as_started()

    # Act / Assert
    with pytest.raises(TaskAddOperationError, match="before starting") as exc:
        router.add_task(EventTask())

    assert "'add_task' and 'include_router'" in str(exc.value)


def test_router_include_router_when_started() -> None:
    """Test Task Router Include Router When Started."""
    # Arrange
    router = TaskRouter()
    router.do_mark_as_started()
    router_child = TaskRouter()

    # Act
    with pytest.raises(TaskAddOperationError):
        router.include_router(router_child)


def test_router_started_propagation() -> None:
    """Test Task Router Started Propagation."""
    # Arrange
    router = TaskRouter()
    router_child = TaskRouter()
    router.include_router(router_child)

    # Act
    router_started_before = router.started()
    router_child_started_before = router_child.started()
    router.do_mark_as_started()
    router_started_after = router.started()
    router_child_started_after = router_child.started()

    # Assert
    assert router_started_before is False
    assert router_child_started_before is False
    assert router_started_after is True
    assert router_child_started_after is True


def test_registering_a_task_that_refuses_the_mark() -> None:
    """A function that cannot carry the mark is still registered."""
    router = TaskRouter()

    def refuse(*_: object) -> None:
        msg = "read only"
        raise TypeError(msg)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(markers, "setattr", refuse, raising=False)
        assert router.every(interval=1, name="unmarkable")(test1) is test1

    assert len(router.tasks) == 1


def test_an_interrupt_while_marking_a_task_is_never_swallowed() -> None:
    """A real interrupt still gets out of the raise-proof write."""

    class Interrupting:
        """A value whose attribute write interrupts."""

        def __setattr__(self, name: str, value: object) -> None:
            raise KeyboardInterrupt

    class Registry:
        """Stands in for the registrar that would hold it."""

    with pytest.raises(KeyboardInterrupt):
        markers.mark_registered(
            Interrupting(), markers.Registered.TASK, Registry()
        )


# --- routers= and refused includes (#1310) -------------------------------


def _router_with(name: str) -> TaskRouter:
    """Return a router holding one interval task named `name`."""
    router = TaskRouter()
    router.add_task(IntervalTask(name=name, function=test1, interval=1))
    return router


def _names(router: TaskRouter) -> list[str]:
    """Return the names of every task below `router`, in order."""
    return [task.name for task in router.tasks]


def test_router_routers_argument_includes_each_router() -> None:
    """`TaskRouter(routers=[...])` is `include_router` for each, in order."""
    # Arrange
    first, second = _router_with("first"), _router_with("second")
    included = TaskRouter()
    included.include_router(_router_with("first"))
    included.include_router(_router_with("second"))

    # Act
    router = TaskRouter(routers=[first, second])

    # Assert
    assert _names(router) == _names(included) == ["first", "second"]


def test_router_routers_argument_keeps_own_tasks_first() -> None:
    """A router's own tasks come before those of the routers it includes."""
    # Arrange
    own = EventTask()

    # Act
    router = TaskRouter(tasks=[own], routers=[_router_with("child")])

    # Assert
    assert router.tasks[0] is own
    assert _names(router)[1:] == ["child"]


def test_router_routers_argument_accepts_any_iterable() -> None:
    """`routers=` takes a generator, read once."""
    # Act
    router = TaskRouter(routers=(_router_with(n) for n in ("a", "b")))

    # Assert
    assert _names(router) == ["a", "b"]


def test_router_routers_argument_routers_inherit_the_timezone() -> None:
    """A router passed in `routers=` takes the timezone of its parent."""
    # Arrange
    child = TaskRouter()
    child.add_task(CronTask(function=test1, expr="0 8 * * *", name="morning"))

    # Act
    parent = TaskRouter(timezone="Europe/Zurich", routers=[child])
    parent._resolve_timezones("UTC")

    # Assert
    (task,) = child.tasks
    assert isinstance(task, CronTask)
    assert task.timezone == "Europe/Zurich"


def test_router_refuses_to_include_itself() -> None:
    """A router included in itself would make reading its tasks never end."""
    # Arrange
    router = _router_with("only")

    # Act / Assert
    with pytest.raises(TaskRouterError, match="cannot include itself"):
        router.include_router(router)
    assert _names(router) == ["only"]


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_router_refuses_a_router_that_includes_it(depth: int) -> None:
    """A router is refused under any router it includes, at any depth."""
    # Arrange
    top = TaskRouter()
    node = top
    for _ in range(depth):
        child = TaskRouter()
        node.include_router(child)
        node = child

    # Act / Assert
    with pytest.raises(TaskRouterError, match="a router that includes it"):
        node.include_router(top)
    assert top.tasks == []


def test_router_refusal_includes_none_of_the_routers() -> None:
    """A refused `include_router` leaves the router as it was."""
    # Arrange
    parent = TaskRouter()
    child = _router_with("child")
    parent.include_router(child)

    # Act
    with pytest.raises(TaskRouterError):
        child.include_router(parent)

    # Assert
    assert _names(parent) == ["child"]
    assert _names(child) == ["child"]


def test_router_accepts_the_same_router_under_two_parents() -> None:
    """A diamond is no cycle: one router may sit under two others."""
    # Arrange
    shared = _router_with("shared")
    left, right = TaskRouter(routers=[shared]), TaskRouter(routers=[shared])

    # Act
    top = TaskRouter(routers=[left, right])

    # Assert
    assert _names(top) == ["shared", "shared"]


def test_router_include_still_refused_after_start() -> None:
    """An include after the tasks started raises as before."""
    # Arrange
    router = TaskRouter()
    router.do_mark_as_started()

    # Act / Assert
    with pytest.raises(TaskAddOperationError):
        router.include_router(TaskRouter())


def test_router_task_router_error_is_a_value_error() -> None:
    """`TaskRouterError` is a `TaskError` and a `ValueError`."""
    assert issubclass(TaskRouterError, TaskError)
    assert issubclass(TaskRouterError, ValueError)
