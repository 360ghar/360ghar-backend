"""Flatmate visit scheduling helpers."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException
from app.models.enums import VisitContext, VisitStatus
from app.models.properties import Visit
from app.services.flatmates.realtime import EVENT_VISIT_UPDATED, queue_flatmates_realtime_event
from app.services.visit import (
    _ensure_no_visit_conflict,
    ensure_may_confirm_meet,
    proposed_meet_status,
)


async def update_visit_status(
    db: AsyncSession,
    user_id: int,
    visit_id: int,
    payload: Any,
) -> dict[str, Any]:
    visit = await db.get(Visit, visit_id, with_for_update=True, populate_existing=True)
    if (
        visit is None
        or visit.visit_context != VisitContext.flatmate_meet.value
        or user_id not in {visit.user_id, visit.counterparty_user_id}
    ):
        raise BadRequestException(detail="Visit not found")
    if visit.status in (VisitStatus.cancelled, VisitStatus.completed):
        raise BadRequestException(detail=f"A {visit.status.value} visit cannot be changed")

    new_status = payload.status
    new_date = payload.scheduled_date
    if new_date == visit.scheduled_date:
        new_date = None
    if new_status == VisitStatus.confirmed and new_date is None:
        ensure_may_confirm_meet(visit, user_id)
    elif new_status not in (VisitStatus.completed, VisitStatus.cancelled) and (
        new_status is not None or new_date is not None
    ):
        # This person proposes a time, so the other one has to confirm it.
        new_status = proposed_meet_status(visit, user_id)

    if new_date is not None:
        # The rules of POST /visits/{id}/reschedule: a time in the future that is free.
        if new_date < datetime.now(UTC):
            raise BadRequestException(detail="scheduled_date must be in the future")
        await _ensure_no_visit_conflict(
            db, visit.user_id, visit.property_id, new_date, exclude_visit_id=visit.id
        )
        visit.scheduled_date = new_date
    if new_status is not None:
        visit.status = new_status
    await db.flush()

    effective_status = visit.status.value

    for uid in (visit.user_id, visit.counterparty_user_id):
        queue_flatmates_realtime_event(
            db,
            user_id=uid,
            event_type=EVENT_VISIT_UPDATED,
            payload={"visit_id": visit_id, "status": effective_status},
        )
    await db.commit()

    # Note: Push notifications for visit status changes are handled by
    # app.services.visit.update_visit (canonical endpoint). This stub
    # duplicates that endpoint and should be removed once consolidated.

    return {"id": visit_id, "status": effective_status, "updated": True}
