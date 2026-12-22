"""Presigned uploads of tour files (panorama originals, videos, capture logs, plans).

The client sends the file straight to R2 with the presigned URLs of a ticket,
then confirms it. Only the tour owner can upload. Mounted at ``/tours``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.schemas.tour_uploads import (
    TourUploadAbort,
    TourUploadComplete,
    TourUploadCreate,
    TourUploadRefresh,
    TourUploadResult,
    TourUploadTicket,
)
from app.schemas.user import User as UserSchema
from app.services.tour_media import uploads as upload_service

router = APIRouter()

_NOT_CONFIGURED: dict[int | str, dict[str, Any]] = {
    503: {"description": "R2 storage is not configured (code R2_NOT_CONFIGURED)."},
}


@router.post(
    "/{tour_id}/uploads",
    response_model=TourUploadTicket,
    status_code=status.HTTP_201_CREATED,
    summary="Start a tour file upload",
    responses={
        404: {"description": "Not a tour of the caller."},
        422: {
            "description": "The file type or size is not allowed for the kind "
            "(codes INSTA360_EXPORT_REQUIRED, UPLOAD_TYPE_NOT_ALLOWED, UPLOAD_LIMIT_EXCEEDED)."
        },
        **_NOT_CONFIGURED,
    },
)
async def create_tour_upload(
    tour_id: str,
    body: TourUploadCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourUploadTicket:
    """
    Get presigned URLs to upload one file into the tour's private storage.

    A file of at most 100 MiB gets one PUT URL. A larger file gets a multipart
    upload with 64 MiB parts; all part URLs come in this response. Limits:
    pano_original 200 MiB (JPEG, PNG, WebP, HEIC or HEIF), video 4 GiB (MP4,
    QuickTime), capture_log 500 MiB (ZIP), floor_plan 50 MiB (raster image or
    PDF), roomplan 200 MiB (JSON, USDZ), capture_frame 50 MiB (JPEG; one frame
    of a capture session).
    """
    return await upload_service.create_upload_ticket(
        db, tour_id=tour_id, user_id=current_user.id, data=body
    )


@router.post(
    "/{tour_id}/uploads/refresh",
    response_model=TourUploadTicket,
    summary="Renew the part URLs for an upload",
    responses={404: {"description": "Unknown tour or key."}, **_NOT_CONFIGURED},
)
async def refresh_tour_upload(
    tour_id: str,
    body: TourUploadRefresh,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourUploadTicket:
    """Keep the ETags of completed parts. PUT only the missing parts to the new URLs."""
    return await upload_service.refresh_upload_ticket(
        db, tour_id=tour_id, user_id=current_user.id, data=body
    )


@router.post(
    "/{tour_id}/uploads/complete",
    response_model=TourUploadResult,
    summary="Confirm a tour file upload",
    responses={
        404: {"description": "The key is not an upload of this tour (code UPLOAD_NOT_FOUND)."},
        409: {"description": "The file is not in storage (code UPLOAD_NOT_IN_STORAGE)."},
        422: {
            "description": "The stored file breaks the limits of its kind. It is deleted "
            "(codes INSTA360_EXPORT_REQUIRED, UPLOAD_TYPE_NOT_ALLOWED, UPLOAD_LIMIT_EXCEEDED)."
        },
        **_NOT_CONFIGURED,
    },
)
async def complete_tour_upload(
    tour_id: str,
    body: TourUploadComplete,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> TourUploadResult:
    """
    Confirm that an uploaded file is in storage.

    For a multipart upload, send the upload id and the part number and ETag
    of every part. The server then completes the upload.
    """
    return await upload_service.complete_upload(
        db, tour_id=tour_id, user_id=current_user.id, data=body
    )


@router.post(
    "/{tour_id}/uploads/abort",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancel a tour file upload",
    responses={
        404: {"description": "The key is not an upload of this tour (code UPLOAD_NOT_FOUND)."},
        **_NOT_CONFIGURED,
    },
)
async def abort_tour_upload(
    tour_id: str,
    body: TourUploadAbort,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> None:
    """Abort a multipart upload (when given) and delete the stored file, if any."""
    await upload_service.abort_upload(db, tour_id=tour_id, user_id=current_user.id, data=body)
