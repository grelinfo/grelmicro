from grelmicro.task import Tasks

tasks = Tasks()


@tasks.every(interval=60, gate="claim", name="cleanup")
async def cleanup():
    print("Running cleanup...")
