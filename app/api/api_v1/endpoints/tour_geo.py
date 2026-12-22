"""Owner controls for scene positions, location and the linked property."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.models.enums import UserRole
from app.schemas.tour_geo import (
    ScenePositionsConfirm,
    ScenePositionsPut,
    ScenePositionsResponse,
    TourLocationPatch,
    TourLocationResponse,
    TourPropertyLinkPut,
    TourPropertyLinkResponse,
)
from app.schemas.user import User as UserSchema
from app.services.tour import locations, positions, property_link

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


@router.put(
    "/{tour_id}/scene-positions",
    response_model=ScenePositionsResponse,
    summary="Correct and confirm scene positions",
)
async def put_scene_positions(
    tour_id: str,
    body: ScenePositionsPut,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> ScenePositionsResponse:
    """Set positions in metres. A heading is clockwise from the plan's positive z axis."""
    return await positions.put_scene_positions(db, tour_id, current_user.id, body)


@router.post(
    "/{tour_id}/scene-positions/confirm",
    response_model=ScenePositionsResponse,
    summary="Confirm estimated scene positions",
)
async def confirm_scene_positions(
    tour_id: str,
    body: ScenePositionsConfirm,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> ScenePositionsResponse:
    """Omit scene_ids to confirm all estimates. Scenes without a position stay unchanged."""
    return await positions.confirm_scene_positions(db, tour_id, current_user.id, body)


@router.put(
    "/{tour_id}/property",
    response_model=TourPropertyLinkResponse,
    summary="Link a tour to a property or remove the link",
)
async def put_tour_property(
    tour_id: str,
    body: TourPropertyLinkPut,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourPropertyLinkResponse:
    """The caller must own both the tour and the property or be an administrator."""
    tour = await property_link.set_tour_property(
        db,
        tour_id,
        caller_id=current_user.id,
        is_admin=current_user.role == UserRole.admin,
        property_id=body.property_id,
    )
    return TourPropertyLinkResponse(tour_id=tour.id, property_id=tour.property_id)
