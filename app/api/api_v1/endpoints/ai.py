"""
AI Processing API Endpoints for 360 Virtual Tours.

This module provides REST API endpoints for AI-powered features:
- Scene analysis (room detection, quality scoring)
- Hotspot suggestions
- Description generation
- AI job management
- Tour credits (balance, tier, grant and usage)

Every route that enqueues a job has a per-IP burst limit (``ai_limit``) and
reserves the job's credits when it enqueues. Too few credits give 402
``QUOTA_EXCEEDED``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import (
    get_current_active_user,
    get_current_active_user_short_session,
)
from app.api.api_v1.dependencies.tour_request import TourRequestHeader
from app.core.database import get_bg_session_factory, get_db
from app.core.exceptions import QuotaExceededError
from app.core.logging import get_logger
from app.middleware.ai_limits import ai_limit
from app.models.enums import AIJobStatus, AIJobType
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.tour import (
    AIJobBase,
    AIJobResponse,
    AIJobStatusResponse,
    DescriptionOptions,
    TourAssembleRequest,
    TourGenerationRequest,
    TourGenerationResponse,
)
from app.schemas.tour_credits import TourCreditSummary
from app.schemas.user import User as UserSchema
from app.services import tour_ai, tour_credits
from app.services.storage import storage_service
from app.services.tour_ai.assembly import enqueue_assembly
from app.services.tour_media.form_intake import generate_from_private_images

router = APIRouter()
logger = get_logger(__name__)

# Per-IP burst limits of the routes that enqueue a tour AI job.
_analyze_limit = ai_limit("tours-ai:analyze", per_minute=10)
_connect_spatial_limit = ai_limit("tours-ai:connect-spatial", per_minute=5)
_generate_limit = ai_limit("tours-ai:generate", per_minute=3, per_hour=20)
_scene_hotspots_limit = ai_limit("tours-ai:scene-hotspots", per_minute=10)
_descriptions_limit = ai_limit("tours-ai:descriptions", per_minute=10)

# Error responses of every route that enqueues a job (documented in the OpenAPI file).
JOB_ROUTE_RESPONSES: dict[int | str, dict[str, Any]] = {
    402: {"description": "Not enough tour credits for the job (code QUOTA_EXCEEDED)."},
    429: {"description": "Too many calls from this client (code RATE_LIMIT_EXCEEDED)."},
}
# A single-scene job needs the scene image (image_url not empty).
SCENE_JOB_ROUTE_RESPONSES: dict[int | str, dict[str, Any]] = {
    **JOB_ROUTE_RESPONSES,
    409: {
        "description": "The scene image is not ready: its pano_derive job has not ended "
        "(code SCENE_NOT_READY)."
    },
}


# ====================
# Scene Analysis
# ====================


@router.post(
    "/tours/{tour_id}/analyze",
    response_model=AIJobResponse,
    summary="Analyze tour scenes",
    dependencies=[Depends(_analyze_limit)],
    responses=JOB_ROUTE_RESPONSES,
)
async def analyze_tour_scenes(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Analyze all scenes in a tour using AI.

    Detects room types, suggests titles/descriptions, and evaluates image quality.
    Returns a job ID for tracking progress.
    """
    job = await tour_ai.analyze_tour_scenes(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return {"job": job}


# ====================
# Spatial Connect (re-run AI room linking on an existing tour)
# ====================


@router.post(
    "/tours/{tour_id}/connect-spatial",
    response_model=AIJobResponse,
    summary="Connect tour rooms with AI",
    dependencies=[Depends(_connect_spatial_limit)],
    responses=JOB_ROUTE_RESPONSES,
)
async def connect_tour_spatial(
    tour_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Re-run doorway linking on an existing tour with AI.

    Replaces previously AI-generated navigation hotspots with a fresh, fully
    reachable set built from the scenes' panoramas; manually placed hotspots are
    kept. Returns a job ID for tracking progress.
    """
    job = await tour_ai.spatial_connect_existing_tour(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
    )
    return {"job": job}


# ====================
# Tour Generation & Optimization
# ====================


@router.post(
    "/tours/{tour_id}/assemble",
    response_model=AIJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Assemble ready scenes into a tour",
    dependencies=[Depends(ai_limit("tours-ai:assemble", per_minute=3, per_hour=20))],
    responses={
        **JOB_ROUTE_RESPONSES,
        409: {"description": "SCENES_PROCESSING, SCENE_NOT_READY or IDEMPOTENCY_KEY_CONFLICT."},
    },
)
async def assemble_tour(
    tour_id: str,
    body: TourAssembleRequest,
    idempotency_key: TourRequestHeader = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> AIJobResponse:
    """Use existing ready scenes. Reserve 10 credits and return a generate_tour job."""
    job = await enqueue_assembly(
        db, tour_id, current_user.id, body, idempotency_key=idempotency_key
    )
    return AIJobResponse(job=AIJobBase.model_validate(job))


@router.post(
    "/tours/generate",
    response_model=TourGenerationResponse,
    summary="Generate tour",
    dependencies=[Depends(_generate_limit)],
    responses=JOB_ROUTE_RESPONSES,
)
async def generate_tour(
    images: list[UploadFile] = File(..., description="360 panorama images to create tour from"),
    title: str | None = Form(None, max_length=255, description="Tour title"),
    description: str | None = Form(None, max_length=5000, description="Tour description"),
    generate_titles: bool = Form(True, description="Generate scene titles with AI"),
    generate_descriptions: bool = Form(True, description="Generate AI descriptions for scenes"),
    suggest_hotspots: bool = Form(
        False, description="Suggest hotspot placements without spatial detection"
    ),
    assembly: Literal["v1", "v2"] = Form("v1", description="Use v2 for estimated plan geometry"),
    spatial: bool = Form(True, description="Use spatial doorway detection for hotspot placement"),
    apply_to_scenes: bool = Form(
        True, description="Apply the generated titles and descriptions to the scenes"
    ),
    language: str | None = Form(
        None, max_length=20, description="Language for generated text, for example en"
    ),
    idempotency_key: TourRequestHeader = None,
    current_user: UserSchema = Depends(get_current_active_user_short_session),
):
    """
    Generate a new tour from uploaded 360 images using AI.

    Accepts multipart/form-data with up to 200 MiB of images. Use presigned
    uploads for larger sets. Reuse Idempotency-Key on retries of v2 requests.
    Images are uploaded to storage and then processed by AI to:
    - Detect room types
    - Generate scene titles and descriptions
    - Optionally suggest hotspot placements using spatial doorway detection

    The credits are checked before the upload. Too few credits give 402
    QUOTA_EXCEEDED and nothing is uploaded. When a parallel request uses the
    credits first, the 402 comes after the upload and the uploaded files are
    deleted.
    """
    if not images:
        raise HTTPException(status_code=400, detail="At least one image is required")

    # Validate image files
    allowed_types = {"image/jpeg", "image/png", "image/webp"}
    if assembly == "v2":
        allowed_types.update({"image/heic", "image/heif"})
    for img in images:
        if img.content_type not in allowed_types:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid file type: {img.content_type}. Allowed: {', '.join(allowed_types)}",
            )

    # Check the credits before the uploads, in a short session (this route holds
    # no request session). The enqueue checks again under the entitlement lock.
    session_factory = get_bg_session_factory()
    if assembly == "v1":
        async with session_factory() as credit_db:
            await tour_credits.assert_can_afford(
                credit_db, current_user.id, AIJobType.generate_tour
            )

    tour_title = title if title else f"AI Generated Tour ({len(images)} scenes)"
    options = TourGenerationRequest(
        title=tour_title,
        description=description,
        generate_titles=generate_titles,
        generate_descriptions=generate_descriptions,
        suggest_hotspots=suggest_hotspots and not spatial,
        spatial=spatial,
        assembly=assembly,
        apply_to_scenes=apply_to_scenes,
        language=language,
    )
    if assembly == "v2":
        async with session_factory() as db:
            return await generate_from_private_images(
                db, current_user.id, images, options, idempotency_key=idempotency_key
            )

    # Keep the original v1 upload contract.
    upload_results = await storage_service.upload_batch(
        images,
        db=None,
        user_id=current_user.id,
        visibility="private",
    )

    # upload_batch returns one item per file: {index, filename, status, result?, error?}.
    # Only "uploaded" items carry result["public_url"].
    image_urls: list[str] = []
    stored_paths: list[str] = []
    for item in upload_results:
        if item["status"] != "uploaded":
            logger.warning("Tour image upload failed: %s", item.get("error"))
            continue
        result = item.get("result") or {}
        if result.get("file_path"):
            stored_paths.append(result["file_path"])
        url = result.get("public_url")
        if url:
            image_urls.append(url)
        else:
            logger.warning("Upload result missing URL: %s", item)

    if not image_urls:
        raise HTTPException(status_code=500, detail="Failed to upload images")

    payload = options.model_copy(update={"image_urls": image_urls})

    try:
        async with session_factory() as db:
            job, tour, scene_ids = await tour_ai.generate_tour(
                db=db,
                user_id=current_user.id,
                data=payload,
            )
            return {"job": job, "tour_id": tour.id, "scene_ids": scene_ids}
    except QuotaExceededError:
        # The check above is advisory: a parallel request can use the credits
        # first. The enqueue then rolled back the tour, so delete the uploads.
        for path in stored_paths:
            await asyncio.to_thread(storage_service.delete_file, path)
        raise


# ====================
# Hotspot Suggestions
# ====================


@router.post(
    "/scenes/{scene_id}/hotspots",
    response_model=AIJobResponse,
    summary="Suggest scene hotspots",
    dependencies=[Depends(_scene_hotspots_limit)],
    responses=SCENE_JOB_ROUTE_RESPONSES,
)
async def suggest_scene_hotspots(
    scene_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get AI-suggested hotspots for a scene.

    Analyzes the panorama to suggest optimal navigation and info hotspot placements.
    """
    job = await tour_ai.suggest_scene_hotspots(
        db=db,
        scene_id=scene_id,
        user_id=current_user.id,
    )
    return {"job": job}


# ====================
# Description Generation
# ====================


@router.post(
    "/tours/{tour_id}/descriptions",
    response_model=AIJobResponse,
    summary="Generate tour descriptions",
    dependencies=[Depends(_descriptions_limit)],
    responses=JOB_ROUTE_RESPONSES,
)
async def generate_tour_descriptions(
    tour_id: str,
    options: DescriptionOptions | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Generate AI descriptions for all scenes in a tour.

    Creates descriptions for each scene based on panorama content.
    """
    job = await tour_ai.generate_tour_descriptions(
        db=db,
        tour_id=tour_id,
        user_id=current_user.id,
        options=options.model_dump() if options else None,
    )
    return {"job": job}


# ====================
# Tour Credits
# ====================


@router.get("/credits", response_model=TourCreditSummary, summary="Get tour credits")
async def get_tour_credits(
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get the caller's tour credits for the current UTC month.

    Returns the tier, the monthly grant, the balance, the credits used,
    refunded and adjusted this month, the time of the next reset, and the
    cost of each job type. Credits do not roll over to the next month.
    """
    summary = await tour_credits.get_credit_summary(db, current_user.id)
    return TourCreditSummary.model_validate(summary)


# ====================
# AI Job Management
# ====================


@router.get("/jobs", response_model=CursorPage[AIJobBase], summary="List AI jobs")
async def list_ai_jobs(
    page: CursorParams = Depends(),
    tour_id: str | None = Query(
        None, min_length=1, description="Filter by tour. Jobs of its scenes are included."
    ),
    status_filter: AIJobStatus | None = Query(
        None, alias="status", description="Filter by job status"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """List the current user's AI jobs with optional tour and status filters."""
    filters = {"tour_id": tour_id, "status": status_filter}
    jobs, next_payload, total = await tour_ai.get_user_ai_jobs(
        db=db,
        user_id=current_user.id,
        status_filter=status_filter.value if status_filter else None,
        tour_id=tour_id,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
    )
    return build_cursor_page(
        [AIJobBase.model_validate(job) for job in jobs],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.get("/jobs/{job_id}", response_model=AIJobStatusResponse, summary="Get AI job")
async def get_ai_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Get the status and result of an AI processing job.

    Returns the job details including progress and results if completed.
    """
    job = await tour_ai.get_ai_job(
        db=db,
        job_id=job_id,
        user_id=current_user.id,
    )
    return {"job": job, "result": job.result}


@router.post(
    "/jobs/{job_id}/cancel",
    response_model=AIJobStatusResponse,
    summary="Cancel AI job",
    responses={
        409: {"description": "The job already finished or was cancelled, or is a system job."}
    },
)
async def cancel_ai_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """
    Cancel a running AI processing job. Returns the job after cancellation.

    Only pending or processing jobs can be cancelled. Any other state returns
    409 with code JOB_NOT_CANCELLABLE. A system job (the media purge after a
    tour delete) also returns 409 JOB_NOT_CANCELLABLE.
    """
    cancelled = await tour_ai.cancel_ai_job(
        db=db,
        job_id=job_id,
        user_id=current_user.id,
    )
    if not cancelled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "JOB_NOT_CANCELLABLE",
                "message": "Only pending or processing jobs can be cancelled.",
            },
        )
    job = await tour_ai.get_ai_job(db=db, job_id=job_id, user_id=current_user.id)
    return {"job": job, "result": job.result}
