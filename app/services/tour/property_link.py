"""Set the marketplace property of a live tour under owner and property locks."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    TourNotFoundException,
)
from app.models.tours import Tour
from app.services.tour.publication import sync_gallery


async def set_tour_property(
    db: AsyncSession, tour_id: str, *, caller_id: int, is_admin: bool, property_id: int | None
) -> Tour:
    """A non-admin must own both rows. Only explicit null unlinks a tour."""
    query = select(Tour).where(Tour.id == tour_id, Tour.deleted_at.is_(None))
    if not is_admin:
        query = query.where(Tour.user_id == caller_id)
    tour = await db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if tour is None:
        raise TourNotFoundException()
    old_id = tour.property_id
    tour.property_id = property_id
    await sync_gallery(db, tour, old_id, allow_admin=is_admin, relink=True)
    await db.commit()
    await db.refresh(tour)
    return tour
