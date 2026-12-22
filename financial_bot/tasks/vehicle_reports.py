from typing import Any

from loguru import logger

from services.celery_app import app
from services.scheduled_reports import send_monthly_stats, send_weekly_stats, reconcile_events, alert_stuck_events
from services.worker_loop import run_in_worker_loop

celery_app = app


@celery_app.task(
    name="financial_bot.vehicle_reports.send_weekly_stats_task",
    bind=True,
    max_retries=2,
)
def send_weekly_stats_task(self: Any) -> None:
    try:
        run_in_worker_loop(send_weekly_stats())
        logger.info("Weekly stats mailing completed successfully.")
    except Exception:
        logger.exception("Critical error during weekly stats mailing.")
        raise


@celery_app.task(
    name="financial_bot.vehicle_reports.send_monthly_stats_task",
    bind=True,
    max_retries=2,
)
def send_monthly_stats_task(self: Any) -> None:
    try:
        run_in_worker_loop(send_monthly_stats())
        logger.info("Monthly stats mailing completed successfully.")
    except Exception:
        logger.exception("Critical error during monthly stats mailing.")
        raise



@celery_app.task(
    name="financial_bot.vehicle_reports.reconcile_events_task",
    bind=True,
    max_retries=2,
)
def reconcile_events_task(self: Any) -> int :
    try:
        run_in_worker_loop(reconcile_events())
        logger.info("Reconcile events completed successfully.")
    except Exception:
        logger.exception("Critical error during Reconcile events.")
        raise


@celery_app.task(
    name="financial_bot.vehicle_reports.alert_stuck_events_task",
    bind=True,
    max_retries=2,
)
def alert_stuck_events_task(self: Any) -> int :

    try:
        run_in_worker_loop(alert_stuck_events())
        logger.info("Alert_stuck_events completed successfully.")
    except Exception:
        logger.exception("Critical error during Alert_stuck_events_task.")
        raise