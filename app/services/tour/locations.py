"""Serialize writers on the tour row. The earliest location is authoritative."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import TourNotFoundException
from app.models.enums import TourLocationSource
from app.models.tours import Tour
from app.models.tours import TourLocation as LocationRow
from app.schemas.tour_geo import PublicTourLocation, TourLocation, TourLocationPatch
from app.services.tour.helpers import get_owned_live_tour


async def _first(db: AsyncSession, tour_id: str) -> LocationRow | None:
    row: LocationRow | None = await db.scalar(
        select(LocationRow)
        .where(LocationRow.tour_id == tour_id)
        .order_by(LocationRow.created_at, LocationRow.id)
        .limit(1)
        .execution_options(populate_existing=True)
    )
    return row


async def _save(
    db: AsyncSession, tour_id: str, source: TourLocationSource, fields: dict[str, Any]
) -> TourLocation:
    row = await _first(db, tour_id)
    if row is None:
        row = LocationRow(tour_id=tour_id, source=source)
        db.add(row)
    elif source == TourLocationSource.owner:
        row.source = source
    elif row.source == TourLocationSource.owner:
        return TourLocation.model_validate(row)
    elif row.source is None:
        row.source = source
    for field, value in fields.items():
        name = "elevation" if field == "altitude_m" else field
        if source == TourLocationSource.owner or getattr(row, name) is None:
            setattr(row, name, value)
    await db.flush()
    await db.refresh(row)
    return TourLocation.model_validate(row)


async def record_location(
    db: AsyncSession,
    tour_id: str,
    *,
    source: TourLocationSource,
    latitude: float | None = None,
    longitude: float | None = None,
    altitude_m: float | None = None,
    accuracy_m: float | None = None,
    heading_deg: float | None = None,
    heading_accuracy_deg: float | None = None,
) -> TourLocation | None:
    """Fill missing values with capture or EXIF data in the caller's transaction."""
    if source == TourLocationSource.owner:
        raise ValueError("owner corrections require an authenticated patch")
    values = {
        "latitude": latitude,
        "longitude": longitude,
        "altitude_m": altitude_m,
        "accuracy_m": accuracy_m,
        "heading_deg": heading_deg,
        "heading_accuracy_deg": heading_accuracy_deg,
    }
    fields = {name: value for name, value in values.items() if value is not None}
    if not fields:
        return None
    patch = TourLocationPatch.model_validate(fields)
    locked = await db.scalar(
        select(Tour.id).where(Tour.id == tour_id, Tour.deleted_at.is_(None)).with_for_update()
    )
    if locked is None:
        raise TourNotFoundException()
    return await _save(db, tour_id, source, patch.model_dump(exclude_unset=True))


async def copy_owner_location(db: AsyncSession, source_id: str, target_id: str) -> None:
    """Copy a correction or an explicit clear before queuing any image work.

    The caller holds the source lock and creates the target for the same owner.
    Keep independent rows so edits to the copy do not affect the original.
    """
    row = await _first(db, source_id)
    if row is None or row.source != TourLocationSource.owner:
        return
    db.add(
        LocationRow(
            tour_id=target_id,
            source=TourLocationSource.owner,
            name=row.name,
            address=row.address,
            city=row.city,
            state=row.state,
            country=row.country,
            postal_code=row.postal_code,
            timezone=row.timezone,
            latitude=row.latitude,
            longitude=row.longitude,
            elevation=row.elevation,
            accuracy_m=row.accuracy_m,
            heading_deg=row.heading_deg,
            heading_accuracy_deg=row.heading_accuracy_deg,
        )
    )
    await db.flush()


async def get_tour_location(db: AsyncSession, tour_id: str, user_id: int) -> TourLocation | None:
    await get_owned_live_tour(db, tour_id, user_id)
    row = await _first(db, tour_id)
    return TourLocation.model_validate(row) if row else None


async def patch_tour_location(
    db: AsyncSession, tour_id: str, user_id: int, data: TourLocationPatch
) -> TourLocation:
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    result = await _save(db, tour_id, TourLocationSource.owner, data.model_dump(exclude_unset=True))
    await db.commit()
    return result


async def public_location(db: AsyncSession, tour_id: str) -> PublicTourLocation | None:
    """The caller has already checked the visibility and moderation rules."""
    row = await _first(db, tour_id)
    if row is None or row.latitude is None or row.longitude is None:
        return None
    try:
        location = PublicTourLocation(latitude=row.latitude, longitude=row.longitude)
    except ValidationError:
        # Validate before rounding so a broken legacy fix cannot become valid.
        return None
    # Public maps show a neighbourhood marker (~1 km), never the full GPS fix.
    location.latitude = round(location.latitude, 2)
    location.longitude = round(location.longitude, 2)
    heading = row.heading_deg
    if heading is not None and 0 <= heading < 360:
        location.heading_deg = heading
    return location


async def plan_north_deg(db: AsyncSession, tour_id: str) -> float | None:
    """Get the plan bearing of north from the same row the owner corrects."""
    row = await _first(db, tour_id)
    if row is None or row.heading_deg is None:
        return None
    return (-row.heading_deg) % 360
