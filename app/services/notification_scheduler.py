"""Daily, consent-aware marketing notification scheduler."""

from __future__ import annotations

from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI

from app.config import settings
from app.core.database import AsyncSessionLocalBG
from app.core.logging import get_logger
from app.infrastructure.scheduler import get_scheduler
from app.services.notification_dispatcher import (
    dispatch_notification_to_users,
    find_user_ids_for_segment,
)

logger = get_logger(__name__)


MARKETING_BATCH_SIZE = 200
MARKETING_TYPE = "promotion_generic"
MARKETING_TITLE = "Good morning!"
MARKETING_BODY = "Check out new updates today."


async def _daily_marketing_job() -> None:
    """Send the daily marketing message through the per-user consent gate."""
    try:
        async with AsyncSessionLocalBG() as db:
            # shortcut: one in-memory audience snapshot; paginate by a stable user key before it exceeds worker memory.
            user_ids = await find_user_ids_for_segment(db, is_active=True, limit=None)
            succeeded = 0
            for start in range(0, len(user_ids), MARKETING_BATCH_SIZE):
                summary = await dispatch_notification_to_users(
                    db,
                    user_db_ids=user_ids[start : start + MARKETING_BATCH_SIZE],
                    type_key=MARKETING_TYPE,
                    title=MARKETING_TITLE,
                    body=MARKETING_BODY,
                )
                succeeded += int(summary["succeeded"])

        logger.info(
            "Daily marketing notification completed",
            extra={"requested": len(user_ids), "succeeded": succeeded},
        )
    except Exception as exc:  # noqa: BLE001 - scheduled jobs must not stop the scheduler
        logger.error("Daily marketing notification failed: %s", exc, exc_info=True)


def start_notification_scheduler(app: FastAPI) -> None:
    """Register the daily marketing job when the feature is enabled."""
    del app
    if not settings.ENABLE_NOTIF_SCHEDULER:
        logger.info("Notification scheduler disabled via settings")
        return

    scheduler = get_scheduler()
    scheduler.add_job(
        _daily_marketing_job,
        CronTrigger(hour=9, minute=0, timezone=settings.NOTIF_SCHED_TZ or "Asia/Kolkata"),
        id="daily_marketing_notification",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    logger.info(
        "Daily marketing notification job registered",
        extra={"timezone": settings.NOTIF_SCHED_TZ or "Asia/Kolkata"},
    )
