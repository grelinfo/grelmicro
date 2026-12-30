from grelmicro.task import TaskRouter, Tasks

reports = TaskRouter()


@reports.every(interval=60)
async def send_report():
    print("report sent")


cleanup = TaskRouter()


@cleanup.every(interval=300)
async def delete_old_files():
    print("old files deleted")


tasks = Tasks(routers=[reports, cleanup])
