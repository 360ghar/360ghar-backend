"""Refresh the per-waypoint queue state that the capture client follows."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.capture import CaptureSession
from app.models.enums import CaptureSessionStatus
from app.models.tours import AIJob
from app.services.tour_ai.jobs import TERMINAL_JOB_STATUSES


def items_for(session: CaptureSession) -> list[dict[str, Any]]:
    items = (session.processing or {}).get("items")
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict) and item.get("job_id")]


async def sync_session_status(db: AsyncSession, session: CaptureSession) -> bool:
    """Use the active session lock. All writers must see the same children and progress."""
    if session.status != CaptureSessionStatus.processing or not session.processing:
        return False
    locked = await db.scalar(
        select(CaptureSession)
        .where(CaptureSession.id == session.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked is None or session.status != CaptureSessionStatus.processing:
        return False
    items = items_for(session)
    if not items:
        return False
    rows = await db.execute(
        select(AIJob.id, AIJob.status, AIJob.progress, AIJob.result).where(
            AIJob.id.in_([item["job_id"] for item in items]),
            AIJob.user_id == session.user_id,
            AIJob.tour_id == session.tour_id,
        )
    )
    jobs = {row.id: row for row in rows}
    progress = 0
    for item in items:
        current = jobs.get(item["job_id"])
        item["status"] = current.status if current else "failed"
        item["next_job_id"] = (current.result or {}).get("next_job_id") if current else None
        progress += (
            100 if item["status"] in TERMINAL_JOB_STATUSES else current.progress if current else 0
        )
    if all(item["status"] in TERMINAL_JOB_STATUSES for item in items):
        worked = any(item["status"] == "completed" for item in items)
        session.status = CaptureSessionStatus.ready if worked else CaptureSessionStatus.failed
        session.error_message = None if worked else "All stitch jobs failed"
    session.progress = progress // len(items)
    session.processing = {**(session.processing or {}), "items": items}
    changed = db.is_modified(session)
    if changed:
        await db.flush()
        await db.refresh(session, attribute_names=["updated_at"])
    return changed
