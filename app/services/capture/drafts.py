"""Use the caller's live tour or save a new private capture draft."""

from __future__ import annotations

from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import TourSourceMode, TourStatus, TourVisibility
from app.models.tours import Tour
from app.services.tour.helpers import ensure_property_link_allowed


async def new_capture_draft(
    db: AsyncSession,
    user_id: int,
    title: str,
    *,
    property_id: int | None = None,
    is_admin: bool = False,
) -> Tour:
    if property_id is not None:
        await ensure_property_link_allowed(db, property_id, user_id, is_admin)
    tour = Tour(
        id=str(uuid4()),
        user_id=user_id,
        title=title,
        source_mode=TourSourceMode.capture,
        property_id=property_id,
        visibility=TourVisibility.private,
        is_public=False,
        status=TourStatus.draft,
    )
    db.add(tour)
    await db.flush()
    return tour
