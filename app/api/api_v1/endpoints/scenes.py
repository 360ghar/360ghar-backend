"""
Scene API Endpoints.

This module provides REST API endpoints for managing scenes within virtual tours,
including CRUD operations and hotspot management.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.core.exceptions import ForbiddenException, SceneNotFoundException
from app.core.logging import get_logger
from app.middleware.ai_limits import ai_limit
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.stitch_v3 import LEGACY_FRAME_KEYS
from app.schemas.tour import (
    AIJobBase,
    AIJobResponse,
    Hotspot,
    HotspotCreate,
    Scene,
    SceneStitchRequest,
    SceneUpdate,
)
from app.schemas.tour_pipeline import ScenePreprocessOptions
from app.schemas.user import User as UserSchema
from app.services import tour as tour_service
from app.services import tour_ai
from app.services.tour.delivery import owner_hotspots, owner_page
from app.services.tour_media.preprocess import request_preprocess
from app.services.tour_media.stitch_v3 import request_scene_stitch_v3

router = APIRouter()
logger = get_logger(__name__)

# Per-IP burst limit of the stitch route, which enqueues a panorama_stitch job.
_stitch_limit = ai_limit("tours-ai:stitch", per_minute=6)
_preprocess_limit = ai_limit("tours-media:preprocess", per_minute=30)


@router.post(
    "/{scene_id}/preprocess",
    response_model=AIJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(_preprocess_limit)],
    summary="Repeat panorama processing",
    responses={
        404: {"description": "Scene unavailable."},
        409: {"description": "No original file is attached."},
    },
)
async def preprocess_scene(
    scene_id: str,
    body: ScenePreprocessOptions,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> AIJobResponse:
    """Use the attached private original. Keep the current photo until the new one is ready."""
    job = await request_preprocess(db, scene_id=scene_id, user_id=current_user.id, options=body)
    return AIJobResponse(job=AIJobBase.model_validate(job))


@router.patch("/{scene_id}", response_model=Scene, summary="Update scene")
async def update_scene(
    scene_id: str,
    scene_data: SceneUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Update a scene's details.

    Can update title, description, image URLs, and metadata.
    """
    scene = await tour_service.update_scene(
        db=db,
        scene_id=scene_id,
        user_id=current_user.id,
        data=scene_data,
    )
    if not scene:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found or not authorized"
        )
    return (await owner_page(db, scene.tour_id, current_user.id, [Scene.model_validate(scene)]))[0]


@router.delete("/{scene_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete scene")
async def delete_scene(
    scene_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Delete a scene from a tour.

    This will also delete all hotspots associated with the scene.
    """
    success = await tour_service.delete_scene(
        db=db,
        scene_id=scene_id,
        user_id=current_user.id,
    )
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found or not authorized"
        )
    return None


@router.post(
    "/{scene_id}/stitch",
    response_model=AIJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Stitch scene frames",
    dependencies=[Depends(_stitch_limit)],
    responses={
        402: {"description": "Not enough tour credits for the job (code QUOTA_EXCEEDED)."},
        429: {"description": "Too many calls from this client (code RATE_LIMIT_EXCEEDED)."},
    },
)
async def stitch_scene(
    scene_id: str,
    stitch_data: SceneStitchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Stitch captured frames into a panorama for a scene in the cloud.

    Complete calibrated poses and intrinsics select the CPU stitch v3 job.
    With legacy per-frame metadata (`frames` + `camera_profile`) the metadata-driven
    equirect blend runs and the scene image is replaced only when quality
    validation passes. Legacy requests (frame_urls only) use the OpenCV
    path. Returns a job ID for tracking progress (also broadcast over the
    jobs WebSocket). The job reserves tour credits; too few credits give 402
    QUOTA_EXCEEDED.
    """
    try:
        scene = await tour_service.get_scene(db=db, scene_id=scene_id, user_id=current_user.id)
    except ForbiddenException:
        # Present foreign scenes as missing to avoid leaking their existence.
        raise SceneNotFoundException() from None

    if stitch_data.uses_v3:
        job = await request_scene_stitch_v3(
            db, user_id=current_user.id, scene=scene, body=stitch_data
        )
        return {"job": job}

    frames = (
        [f.model_dump(include=LEGACY_FRAME_KEYS) for f in stitch_data.frames]
        if stitch_data.frames
        else None
    )
    job = await tour_ai.request_scene_stitch(
        db=db,
        user_id=current_user.id,
        tour_id=scene.tour_id,
        scene_id=scene_id,
        frame_urls=stitch_data.frame_urls or [],
        frames=frames,
        camera_profile=(
            stitch_data.camera_profile.model_dump() if stitch_data.camera_profile else None
        ),
    )
    return {"job": job}


# Hotspot endpoints nested under scenes
@router.get(
    "/{scene_id}/hotspots", response_model=CursorPage[Hotspot], summary="List scene hotspots"
)
async def list_hotspots(
    scene_id: str,
    page: CursorParams = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    List the hotspots of a scene, in order_index order. Only the tour owner can list them.
    """
    items, next_payload, total = await tour_service.get_hotspots_page(
        db=db,
        scene_id=scene_id,
        user_id=current_user.id,
        cursor_payload=page.decoded(),
        limit=page.limit,
        include_total=page.include_total,
    )
    views = await owner_hotspots(
        db, scene_id, current_user.id, [Hotspot.model_validate(item) for item in items]
    )
    return build_cursor_page(views, limit=page.limit, next_payload=next_payload, total=total)


@router.post(
    "/{scene_id}/hotspots",
    response_model=Hotspot,
    status_code=status.HTTP_201_CREATED,
    summary="Create scene hotspot",
)
async def create_hotspot(
    scene_id: str,
    hotspot_data: HotspotCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Add a new hotspot to a scene.

    Hotspots can be navigation links, info popups, or media elements.
    """
    hotspot = await tour_service.create_hotspot(
        db=db,
        scene_id=scene_id,
        user_id=current_user.id,
        data=hotspot_data,
    )
    if not hotspot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Scene not found or not authorized"
        )
    return (
        await owner_hotspots(
            db, hotspot.scene_id, current_user.id, [Hotspot.model_validate(hotspot)]
        )
    )[0]
