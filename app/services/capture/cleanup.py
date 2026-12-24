"""Cancel both parts of a media chain and preserve shared drafts."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.capture import CaptureSession
from app.models.enums import CaptureSessionStatus, TourStatus
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Scene, Tour
from app.services.tour_ai.jobs import TERMINAL_JOB_STATUSES, cancel_ai_job


async def stop_items(
    db: AsyncSession, items: list[dict[str, Any]], user_id: int, tour_id: str | None
) -> bool:
    """Return whether this cancellation actually stopped a parent or child."""
    stopped = False
    # A stitch commits its result and the child together. Read it again after
    # cancelling the parent so that a concurrent completion cannot hide a child.
    for item in items:
        job_id = item["job_id"]
        for _ in range(2):
            row = (
                await db.execute(
                    select(AIJob.status, AIJob.result).where(
                        AIJob.id == job_id,
                        AIJob.user_id == user_id,
                        AIJob.tour_id == tour_id,
                        AIJob.scene_id == item["scene_id"],
                    )
                )
            ).one_or_none()
            if row is None:
                break
            if row.status not in TERMINAL_JOB_STATUSES:
                if await cancel_ai_job(db, job_id, user_id):
                    stopped = True
                    break
                result = await db.scalar(
                    select(AIJob.result).where(AIJob.id == job_id, AIJob.user_id == user_id)
                )
            else:
                result = row.result
            child = (result or {}).get("next_job_id")
            if not child:
                break
            job_id = child
    return stopped


async def empty_created_tour(db: AsyncSession, session: CaptureSession, tour: Tour) -> bool:
    if not session.created_tour or tour.status != TourStatus.draft:
        return False
    if await db.scalar(select(Scene.id).where(Scene.tour_id == tour.id).limit(1)):
        return False
    if await db.scalar(select(TourWorld.id).where(TourWorld.tour_id == tour.id).limit(1)):
        return False
    other = await db.scalar(
        select(CaptureSession.id)
        .where(
            CaptureSession.tour_id == tour.id,
            CaptureSession.id != session.id,
            CaptureSession.status.in_(
                [
                    CaptureSessionStatus.draft,
                    CaptureSessionStatus.capturing,
                    CaptureSessionStatus.review,
                    CaptureSessionStatus.uploading,
                    CaptureSessionStatus.processing,
                ]
            ),
        )
        .limit(1)
    )
    return other is None
