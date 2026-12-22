"""Read or correct the location of the caller's tour."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.schemas.tour_geo import TourLocationPatch, TourLocationResponse
from app.schemas.user import User as UserSchema
from app.services.tour import locations

router = APIRouter()


@router.get(
    "/{tour_id}/location",
    response_model=TourLocationResponse,
    summary="Get the tour location and north bearing",
)
async def get_tour_location(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourLocationResponse:
    return TourLocationResponse(
        location=await locations.get_tour_location(db, tour_id, current_user.id)
    )


@router.patch(
    "/{tour_id}/location",
    response_model=TourLocationResponse,
    summary="Correct the tour location and north bearing",
)
async def patch_tour_location(
    tour_id: str,
    body: TourLocationPatch,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourLocationResponse:
    """Send latitude and longitude together. Send null for both to remove the public fix."""
    return TourLocationResponse(
        location=await locations.patch_tour_location(db, tour_id, current_user.id, body)
    )
