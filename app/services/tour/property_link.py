"""Set the marketplace property of a live tour under owner and property locks."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    PropertyNotFoundException,
    PropertyOwnershipError,
    TourNotFoundException,
)
from app.models.properties import Property
from app.models.tours import Tour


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
    if property_id is not None:
        owner = await db.scalar(
            select(Property.owner_id).where(Property.id == property_id).with_for_update()
        )
        if owner is None:
            raise PropertyNotFoundException()
        if owner != tour.user_id and not is_admin:
            raise PropertyOwnershipError(detail="You can only link a tour to your own property")
    tour.property_id = property_id
    await db.commit()
    await db.refresh(tour)
    return tour
