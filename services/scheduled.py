from apscheduler.schedulers.asyncio import AsyncIOScheduler

from financial_bot.tasks.vehicle_reports import (
    send_monthly_stats_task,
    send_weekly_stats_task,
    reconcile_events_task,
    alert_stuck_events, alert_stuck_events_task

)


def setup_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")

    scheduler.add_job(
        send_weekly_stats_task.delay,
        "cron",
        day_of_week=6,
        hour=16,
        minute=1,
    )
    scheduler.add_job(
        send_monthly_stats_task.delay,
        "cron",
        day=1,
        hour=11,
        minute=1,
    )

    scheduler.add_job(
        reconcile_events_task.apply_async,
         "interval",
        minutes=1,
        kwargs={"expires": 55},

    )

    scheduler.add_job(
        alert_stuck_events_task.apply_async,
        "interval",
        minutes=5,
        kwargs={"expires": 240}

    )



    return scheduler
