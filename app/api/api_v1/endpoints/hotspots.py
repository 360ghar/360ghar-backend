"""
Hotspot API Endpoints.

This module provides REST API endpoints for managing hotspots within scenes,
including CRUD operations and position updates.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.core.logging import get_logger
from app.schemas.tour import (
    Hotspot,
    HotspotPositionUpdate,
    HotspotUpdate,
)
from app.schemas.user import User as UserSchema
from app.services import tour as tour_service
from app.services.tour.delivery import owner_hotspots

router = APIRouter()
logger = get_logger(__name__)


@router.patch("/{hotspot_id}", response_model=Hotspot, summary="Update hotspot")
async def update_hotspot(
    hotspot_id: str,
    hotspot_data: HotspotUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Update a hotspot's properties (partial update).

    Can update type, position, target scene, title, description, icon, and custom data.
    Only the fields provided in the request body will be updated.
    An explicit null clears a nullable field.
    """
    hotspot = await tour_service.update_hotspot(
        db=db,
        hotspot_id=hotspot_id,
        user_id=current_user.id,
        data=hotspot_data,
    )
    if not hotspot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Hotspot not found or not authorized"
        )
    return (
        await owner_hotspots(
            db, hotspot.scene_id, current_user.id, [Hotspot.model_validate(hotspot)]
        )
    )[0]


@router.delete("/{hotspot_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete hotspot")
async def delete_hotspot(
    hotspot_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Delete a hotspot from a scene.
    """
    success = await tour_service.delete_hotspot(
        db=db,
        hotspot_id=hotspot_id,
        user_id=current_user.id,
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Hotspot not found or not authorized"
        )
    return None


@router.put("/{hotspot_id}/position", response_model=Hotspot, summary="Update hotspot position")
async def update_hotspot_position(
    hotspot_id: str,
    position_data: HotspotPositionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Update only the position of a hotspot.

    This is a convenience endpoint for drag-and-drop positioning in the editor.
    """
    hotspot = await tour_service.update_hotspot_position(
        db=db,
        hotspot_id=hotspot_id,
        user_id=current_user.id,
        position=position_data,
    )
    if not hotspot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Hotspot not found or not authorized"
        )
    return (
        await owner_hotspots(
            db, hotspot.scene_id, current_user.id, [Hotspot.model_validate(hotspot)]
        )
    )[0]
