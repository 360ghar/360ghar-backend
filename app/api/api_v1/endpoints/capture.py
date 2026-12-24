"""
Guided capture session API.

Mobile capture app uses these endpoints to create sessions, attach
uploaded frames with pose metadata, and complete processing.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.api.api_v1.dependencies.tour_request import TourRequestHeader
from app.core.database import get_db
from app.middleware.ai_limits import ai_limit
from app.models.enums import CaptureSessionStatus, UserRole
from app.schemas.capture import (
    CaptureFrameCreate,
    CaptureFrameResponse,
    CaptureSessionComplete,
    CaptureSessionCreate,
    CaptureSessionDetail,
    CaptureSessionResponse,
    CaptureSessionUpdate,
)
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.user import User as UserSchema
from app.services.capture import completion, session_service

router = APIRouter()


@router.post(
    "",
    response_model=CaptureSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create capture session",
)
async def create_capture_session(
    data: CaptureSessionCreate,
    idempotency_key: TourRequestHeader = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """Create a new guided-capture session (draft)."""
    return await session_service.create_session(
        db,
        current_user.id,
        data,
        is_admin=current_user.role == UserRole.admin,
        idempotency_key=idempotency_key,
    )


@router.get(
    "",
    response_model=CursorPage[CaptureSessionResponse],
    summary="List capture sessions",
)
async def list_capture_sessions(
    page: CursorParams = Depends(),
    status_filter: CaptureSessionStatus | None = Query(
        None, alias="status", description="Filter by session status"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """List the current user's capture sessions (newest first)."""
    filters = {"status": status_filter}
    items, next_payload, total = await session_service.list_sessions_page(
        db,
        current_user.id,
        status_filter=status_filter,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        include_total=page.include_total,
    )
    return build_cursor_page(
        items,
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.get(
    "/{session_id}",
    response_model=CaptureSessionDetail,
    summary="Get capture session",
)
async def get_capture_session(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """Get a capture session with registered frames."""
    return await session_service.get_session_response(
        db, session_id, current_user.id, include_frames=True
    )


@router.patch(
    "/{session_id}",
    response_model=CaptureSessionResponse,
    summary="Update capture session",
)
async def update_capture_session(
    session_id: str,
    data: CaptureSessionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """Update plan, status, progress, or metadata for a session."""
    return await session_service.update_session(db, session_id, current_user.id, data)


@router.post(
    "/{session_id}/frames",
    response_model=CaptureFrameResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register capture frame",
)
async def register_capture_frame(
    session_id: str,
    data: CaptureFrameCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """
    Attach an already-uploaded image to the session.

    Upload the binary via POST /upload or the presigned flow first, then
    send its private r2_key with pose metadata. Legacy frames can use a URL or media_file_id.
    """
    return await session_service.add_frame(db, session_id, current_user.id, data)


@router.post(
    "/{session_id}/complete",
    response_model=CaptureSessionResponse,
    summary="Complete capture session",
    dependencies=[Depends(ai_limit("tours-capture:complete", per_minute=10))],
)
async def complete_capture_session(
    session_id: str,
    body: CaptureSessionComplete | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """
    Mark the session complete and enqueue processing.

    One job per valid waypoint. A retry returns the same jobs and costs no more credits.
    """
    return await completion.complete_session(db, session_id, current_user.id, body)


@router.post(
    "/{session_id}/cancel",
    response_model=CaptureSessionResponse,
    summary="Cancel capture session",
)
async def cancel_capture_session(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> dict[str, Any]:
    """Cancel an in-progress capture session."""
    return await session_service.cancel_session(db, session_id, current_user.id)
