"""
360 Virtual Tour API Endpoints.

This module provides REST API endpoints for managing virtual tours,
including CRUD operations, publishing, duplication, and analytics.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.api.api_v1.dependencies.tour_request import TourRequestHeader
from app.core.database import get_db
from app.core.logging import get_logger
from app.middleware.ai_limits import ai_limit
from app.models.enums import TourStatus, UserRole
from app.models.tours import Tour as TourRow
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.tour import (
    AIJobBase,
    PublicTourWithScenes,
    Scene,
    SceneCreate,
    SceneDeriveResponse,
    SceneFromUpload,
    SceneReorder,
    Tour,
    TourAnalytics,
    TourCreate,
    TourHeatmapData,
    TourUpdate,
    TourWithScenes,
)
from app.schemas.user import User as UserSchema
from app.services import tour as tour_service
from app.services.tour import delivery
from app.services.tour.delivery import owner_page
from app.services.tour_media import intake_service

router = APIRouter()
logger = get_logger(__name__)

# Per-IP burst limit of the route that queues a pano_derive job.
_derive_limit = ai_limit("tours-media:derive", per_minute=30)

_FROM_UPLOAD_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {
        "description": "Not a tour of the caller, or the key is not a panorama original "
        "of this tour (code UPLOAD_NOT_FOUND)."
    },
    409: {"description": "The original is not in storage (code UPLOAD_NOT_IN_STORAGE)."},
    422: {
        "description": "The stored original breaks the pano_original limits "
        "(codes UPLOAD_TYPE_NOT_ALLOWED, UPLOAD_LIMIT_EXCEEDED, INSTA360_EXPORT_REQUIRED, "
        "NOT_A_PANORAMA, PANORAMA_TOO_LARGE)."
    },
    429: {"description": "Too many calls from this client (code RATE_LIMIT_EXCEEDED)."},
    503: {"description": "R2 storage is not configured (code R2_NOT_CONFIGURED)."},
}


@router.get(
    "",
    response_model=CursorPage[Tour],
    response_model_exclude={"items": {"__all__": {"scenes"}}},
    summary="List tours",
)
async def list_tours(
    page: CursorParams = Depends(),
    status: TourStatus | None = Query(None, description="Filter by status"),
    search: str | None = Query(None, description="Search in title/description"),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    List all tours for the current user.

    Returns paginated list of tours with optional filtering by status and search.
    """
    filters = {"status": status, "search": search}
    tours, next_payload, total = await tour_service.get_tours(
        db=db,
        user_id=current_user.id,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
        status_filter=status,
        search=search,
    )
    return build_cursor_page(
        [Tour.model_validate(t) for t in tours],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


async def _owner_response(db: AsyncSession, tour: TourRow) -> Tour:
    """Use the same cover and settings URLs as the owner detail response."""
    view = Tour.model_validate(tour)
    if not tour.generated_media and not delivery.settings.TOUR_MEDIA_ORIGIN_LOCKED:
        return view
    return delivery.projection(
        view,
        delivery.preview_base(tour, "owner"),
        await delivery.snapshot(db, tour, partial=True),
        owner=True,
    )


@router.post("", response_model=Tour, status_code=status.HTTP_201_CREATED, summary="Create tour")
async def create_tour(
    tour_data: TourCreate,
    idempotency_key: TourRequestHeader = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Create a new virtual tour.

    Creates a tour in draft status. Add scenes and hotspots before publishing.
    """
    tour = await tour_service.create_tour(
        db=db,
        user_id=current_user.id,
        data=tour_data,
        idempotency_key=idempotency_key,
        is_admin=current_user.role == UserRole.admin,
    )
    return await _owner_response(db, tour)


@router.get(
    "/{tour_id}",
    response_model=TourWithScenes | PublicTourWithScenes,
    summary="Get tour",
)
async def get_tour(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get a tour by ID with all scenes and hotspots.

    The owner gets the owner shape (user_id, inactive hotspots, floor plans, every
    world, moderation state). Any other caller gets the public shape of a published
    tour: no user_id, inactive hotspots removed, ready worlds only. A tour the caller
    cannot see (also a flagged or rejected tour of another user) returns 404.
    """
    tour = await tour_service.get_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return await tour_service.tour_detail_view(db, tour, current_user.id)


@router.patch("/{tour_id}", response_model=Tour, summary="Update tour")
async def update_tour(
    tour_id: str,
    tour_data: TourUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Update a tour's details.

    Can update title, description, settings, and other tour properties.
    """
    tour = await tour_service.update_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        data=tour_data,
        is_admin=current_user.role == UserRole.admin,
    )
    return await _owner_response(db, tour)


@router.delete("/{tour_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete tour")
async def delete_tour(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Delete a tour (soft delete).

    The tour is marked as deleted but not permanently removed from the database.
    A background job then deletes its media files (R2 storage and its Cloudinary
    folder), except files that another live tour (for example a copy) still uses.
    """
    await tour_service.delete_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return None


@router.post("/{tour_id}/publish", response_model=Tour, summary="Publish tour")
async def publish_tour(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Publish a tour to make it publicly accessible.

    Sets the tour status to 'published' and records the publish timestamp.
    """
    tour = await tour_service.publish_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return await _owner_response(db, tour)


@router.post("/{tour_id}/unpublish", response_model=Tour, summary="Unpublish tour")
async def unpublish_tour(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Unpublish a tour to make it private again.

    Sets the tour status back to 'draft'.
    """
    tour = await tour_service.unpublish_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return await _owner_response(db, tour)


@router.post(
    "/{tour_id}/duplicate",
    response_model=Tour,
    status_code=status.HTTP_201_CREATED,
    summary="Duplicate tour",
)
async def duplicate_tour(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Duplicate an existing tour.

    Creates a complete copy of the tour including all scenes and hotspots.
    The new tour will be in draft status. A tour that moderation flagged or
    rejected gives 409 `TOUR_UNDER_MODERATION`.
    """
    tour = await tour_service.duplicate_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return await _owner_response(db, tour)


@router.get("/{tour_id}/analytics", response_model=TourAnalytics, summary="Get tour analytics")
async def get_tour_analytics(
    tour_id: str,
    start_date: date | None = Query(None, description="Analytics start date"),
    end_date: date | None = Query(None, description="Analytics end date"),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get analytics data for a tour.

    Returns view counts, engagement metrics, device breakdown, and daily views.
    """
    return await tour_service.get_tour_analytics(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        start_date=start_date,
        end_date=end_date,
    )


# Scene endpoints nested under tours
@router.get("/{tour_id}/scenes", response_model=CursorPage[Scene], summary="List tour scenes")
async def list_scenes(
    tour_id: str,
    page: CursorParams = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    List the scenes of a tour, in order_index order.

    A caller who does not own the (published) tour gets no capture_meta and no
    assets.original.
    """
    items, next_payload, total = await tour_service.get_scenes_page(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        cursor_payload=page.decoded(),
        limit=page.limit,
        include_total=page.include_total,
    )
    scenes = [Scene.model_validate(item) for item in items]
    if scenes:
        tour = await tour_service.get_tour(db, tour_id, current_user.id, include_scenes=False)
        if tour.user_id != current_user.id:
            from app.services.tour.delivery import for_public

            scenes = [for_public(tour, tour_service.scene_for_non_owner(scene)) for scene in scenes]
        else:
            scenes = await owner_page(db, tour_id, current_user.id, scenes)
    return build_cursor_page(scenes, limit=page.limit, next_payload=next_payload, total=total)


@router.post(
    "/{tour_id}/scenes",
    response_model=Scene,
    status_code=status.HTTP_201_CREATED,
    summary="Create tour scene",
)
async def create_scene(
    tour_id: str,
    scene_data: SceneCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Add a new scene to a tour.

    The scene will be added at the end of the tour's scene list.
    """
    scene = await tour_service.create_scene(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        data=scene_data,
    )
    return (await owner_page(db, tour_id, current_user.id, [Scene.model_validate(scene)]))[0]


@router.post(
    "/{tour_id}/scenes/from-upload",
    response_model=SceneDeriveResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Create a scene from an uploaded panorama",
    dependencies=[Depends(_derive_limit)],
    responses=_FROM_UPLOAD_RESPONSES,
)
async def create_scene_from_upload(
    tour_id: str,
    body: SceneFromUpload,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> SceneDeriveResponse:
    """
    Add a scene from a panorama original that the owner uploaded to R2.

    Upload the original first (POST /tours/{tour_id}/uploads, kind pano_original,
    then /uploads/complete). The scene goes last. It has image_url "" and
    is_processed false until processing makes the 4096 px web image, the
    thumbnail, the VR texture and any tiles. Privacy blur is on by default.
    Follow the job on /ws/jobs/{job_id}.
    Public views do not show the scene before then. Send the provenance that you
    know; without it the scene stores null.
    """
    scene, job = await intake_service.create_scene_from_upload(
        db, tour_id=tour_id, user_id=current_user.id, data=body
    )
    view = Scene.model_validate(scene)
    if view.image_url:
        # A replay can return a completed scene with protected renditions.
        view = (await owner_page(db, tour_id, current_user.id, [view]))[0]
    return SceneDeriveResponse(scene=view, job=AIJobBase.model_validate(job))


@router.post(
    "/{tour_id}/scenes/reorder", response_model=CursorPage[Scene], summary="Reorder tour scenes"
)
async def reorder_scenes(
    tour_id: str,
    reorder_data: SceneReorder,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Reorder scenes within a tour.

    Provide every scene ID in the desired order. Returns the reordered scenes in one page.
    """
    scenes = await tour_service.reorder_scenes(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        scene_ids=reorder_data.scene_ids,
    )
    views = await owner_page(
        db, tour_id, current_user.id, [Scene.model_validate(s) for s in scenes]
    )
    return build_cursor_page(views, limit=max(len(views), 1), next_payload=None)


# Used when PUBLIC_BASE_URL is unset. Matches the default in app/factory.py and the MCP auth provider.
PUBLIC_API_FALLBACK_URL = "https://api.360ghar.com"


class _TourQRSource(Protocol):
    """Anything exposing ``id`` + ``short_code`` — the ORM model or response schema."""

    id: str
    short_code: str | None


def _build_tour_qr_url(
    tour: _TourQRSource,
    *,
    public_base_url: str | None,
    public_app_url: str | None,
) -> str:
    """Build the URL encoded into a tour QR code.

    Prefers the short link ``/v/{short_code}`` when present; otherwise the
    frontend viewer path ``/view/{tour_id}``.

    Accepts either the ORM tour model or the response schema (both expose
    ``id`` and ``short_code``).
    """
    short_code = tour.short_code
    tour_id = tour.id
    # Same host as the share links: /v/{code} is served by the API (app/api/share.py).
    if short_code:
        base_url = (public_base_url or PUBLIC_API_FALLBACK_URL).rstrip("/")
        return f"{base_url}/v/{short_code}"
    base_url = (public_app_url or public_base_url or PUBLIC_API_FALLBACK_URL).rstrip("/")
    return f"{base_url}/view/{tour_id}"


@router.get("/{tour_id}/qr-code", summary="Get tour QR code")
async def get_tour_qr_code(
    tour_id: str,
    size: int = Query(256, ge=64, le=1024, description="QR code size in pixels"),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> StreamingResponse:
    """
    Generate a QR code for the tour URL.

    Returns a PNG image of the QR code that links to the public tour page.
    """
    from io import BytesIO

    import qrcode

    tour = await tour_service.get_tour(db=db, tour_id=tour_id, user_id=current_user.id)
    if not tour:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Tour not found or not authorized"
        )

    from app.config import settings

    tour_url = _build_tour_qr_url(
        tour,
        public_base_url=settings.PUBLIC_BASE_URL,
        public_app_url=settings.PUBLIC_APP_URL,
    )

    # Generate QR code
    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=4,
    )
    qr.add_data(tour_url)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")

    # Resize to requested size
    from PIL import Image

    img = img.resize((size, size), Image.Resampling.LANCZOS)

    # Convert to bytes
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="image/png",
        headers={"Content-Disposition": f"inline; filename=tour-{tour_id}-qr.png"},
    )


@router.get("/{tour_id}/heatmap", response_model=TourHeatmapData, summary="Get tour heatmap")
async def get_tour_heatmap(
    tour_id: str,
    scene_id: str | None = Query(None, description="Filter by specific scene"),
    start_date: date | None = Query(None, description="Start date for filtering"),
    end_date: date | None = Query(None, description="End date for filtering"),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get aggregated heatmap data for a tour. The owner only.

    Returns one flat list of points. Each point has its scene_id, a 5-degree
    yaw and pitch cell, a 0-1 intensity and the view count, from scene_view events.
    """
    heatmap_data = await tour_service.get_tour_heatmap(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        scene_id=scene_id,
        start_date=start_date,
        end_date=end_date,
    )

    return {"tour_id": tour_id, "heatmap": heatmap_data}
