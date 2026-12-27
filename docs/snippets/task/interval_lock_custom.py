from grelmicro.coordination import TaskLock
from grelmicro.task import Tasks

tasks = Tasks()


@tasks.every(
    interval=60,
    name="long-task",
    gate=TaskLock(lease_duration=600, min_hold_duration=60),
)
async def long_task():
    print("Running long task...")
