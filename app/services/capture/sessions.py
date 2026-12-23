"""
Capture session CRUD and frame registration.

Store private frame references. Completion queues a calibrated stitch for each valid waypoint.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    BadRequestException,
    ForbiddenException,
    NotFoundException,
    TourNotFoundException,
)
from app.core.logging import get_logger
from app.models.capture import CaptureFrame, CaptureSession
from app.models.enums import CaptureSessionStatus, TourLocationSource, TourUploadKind
from app.models.tours import MediaFile, Scene, Tour
from app.schemas.capture import (
    CaptureFrameCreate,
    CaptureSessionComplete,
    CaptureSessionCreate,
    CaptureSessionUpdate,
)
from app.schemas.pagination import keyset_filter, keyset_sort_value, trim_keyset_lookahead
from app.services.capture.cleanup import empty_created_tour, stop_items
from app.services.capture.drafts import new_capture_draft
from app.services.capture.progress import items_for, sync_session_status
from app.services.r2 import get_object_store
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.locations import record_location
from app.services.tour.request_keys import identify_request
from app.services.tour.tours import delete_tour
from app.services.tour_media.uploads import require_stored_upload

logger = get_logger(__name__)

# Terminal states. Nothing moves out of these.
_TERMINAL = {
    CaptureSessionStatus.ready,
    CaptureSessionStatus.failed,
    CaptureSessionStatus.cancelled,
}

# The whole state machine. Every path checks it: PATCH (client), complete (server
# or client) and cancel. Any non-terminal state may move to failed.
#
#   draft -> capturing -> review -> uploading -> processing -> ready
#                                   (complete_session drives processing -> ready)
#
# A client PATCH may move: draft->capturing, capturing->review, review->capturing,
# review->uploading, uploading->review, and any non-terminal state -> failed.
# processing and ready are server-owned.
_CLIENT_TRANSITIONS: dict[CaptureSessionStatus, frozenset[CaptureSessionStatus]] = {
    CaptureSessionStatus.draft: frozenset(
        {CaptureSessionStatus.capturing, CaptureSessionStatus.failed}
    ),
    CaptureSessionStatus.capturing: frozenset(
        {CaptureSessionStatus.review, CaptureSessionStatus.failed}
    ),
    CaptureSessionStatus.review: frozenset(
        {
            CaptureSessionStatus.capturing,
            CaptureSessionStatus.uploading,
            CaptureSessionStatus.failed,
        }
    ),
    CaptureSessionStatus.uploading: frozenset(
        {CaptureSessionStatus.review, CaptureSessionStatus.failed}
    ),
    CaptureSessionStatus.processing: frozenset({CaptureSessionStatus.failed}),
}

# States from which complete_session may start processing.
_COMPLETABLE = frozenset(
    {CaptureSessionStatus.capturing, CaptureSessionStatus.review, CaptureSessionStatus.uploading}
)


def _session_to_dict(session: CaptureSession, frame_count: int) -> dict[str, Any]:
    return {
        "id": session.id,
        "user_id": session.user_id,
        "title": session.title,
        "description": session.description,
        "status": session.status,
        "progress": session.progress,
        "plan": session.plan,
        "device_info": session.device_info,
        "tour_id": session.tour_id,
        "created_tour": session.created_tour,
        "capture_meta": session.capture_meta,
        "processing": session.processing,
        "error_message": session.error_message,
        "frame_count": frame_count,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
    }


def _frame_to_dict(frame: CaptureFrame) -> dict[str, Any]:
    return {
        "id": frame.id,
        "session_id": frame.session_id,
        "room_id": frame.room_id,
        "room_label": frame.room_label,
        "waypoint_id": frame.waypoint_id,
        "waypoint_index": frame.waypoint_index,
        "frame_index": frame.frame_index,
        "media_file_id": frame.media_file_id,
        "image_url": frame.image_url,
        "r2_key": frame.r2_key,
        "frame_metadata": frame.frame_metadata,
        "created_at": frame.created_at,
    }


async def create_session(
    db: AsyncSession,
    user_id: int,
    data: CaptureSessionCreate,
    *,
    is_admin: bool = False,
    idempotency_key: str | None = None,
) -> dict:
    receipt = await identify_request(db, user_id, "capture.create", idempotency_key, data)
    if receipt.resource_id:
        prior = await get_session(db, receipt.resource_id, user_id)
        if prior.tour_id is None:
            raise TourNotFoundException()
        await get_owned_live_tour(db, prior.tour_id, user_id)
        return await get_session_response(db, prior.id, user_id)
    if data.tour_id:
        tour = await get_owned_live_tour(db, data.tour_id, user_id, lock=True)
        if data.property_id is not None and data.property_id != tour.property_id:
            raise BadRequestException(detail="Change a property link on the tour before capture.")
    else:
        tour = await new_capture_draft(
            db, user_id, data.title, property_id=data.property_id, is_admin=is_admin
        )
    if data.location:
        await record_location(
            db, tour.id, source=TourLocationSource.capture, **data.location.model_dump()
        )
    plan = data.plan.model_dump() if data.plan else {"template": None, "rooms": []}
    device_info = data.device_info.model_dump(exclude_none=True) if data.device_info else None

    session = CaptureSession(
        user_id=user_id,
        title=data.title,
        description=data.description,
        status=CaptureSessionStatus.draft,
        progress=0,
        plan=plan,
        device_info=device_info,
        capture_meta=data.capture_meta.model_dump(mode="json", exclude_none=True)
        if data.capture_meta
        else None,
        tour_id=tour.id,
        created_tour=data.tour_id is None,
    )
    db.add(session)
    await db.flush()
    receipt.bind(db, session.id)
    await db.commit()
    await db.refresh(session)
    logger.info("capture_session_created: %s by user %s", session.id, user_id)
    return _session_to_dict(session, frame_count=0)


async def list_sessions_page(
    db: AsyncSession,
    user_id: int,
    *,
    status_filter: CaptureSessionStatus | None,
    cursor_payload: dict[str, Any],
    limit: int,
    include_total: bool = False,
) -> tuple[list[dict], dict[str, Any] | None, int | None]:
    """One keyset page of the user's sessions, newest first. total is set only with include_total."""
    base = select(CaptureSession).where(CaptureSession.user_id == user_id)
    if status_filter is not None:
        base = base.where(CaptureSession.status == status_filter)
    total: int | None = None
    if include_total:
        total = int(
            (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
        )

    # Correlated scalar subquery keeps the count work bounded to the page rows
    # (a global GROUP BY would aggregate every frame of every user).
    frame_count_expr = (
        select(func.count(CaptureFrame.id))
        .where(CaptureFrame.session_id == CaptureSession.id)
        .correlate(CaptureSession)
        .scalar_subquery()
    )

    stmt = base.add_columns(frame_count_expr.label("frame_count"))
    predicate = keyset_filter(
        CaptureSession.created_at, CaptureSession.id, cursor_payload, descending=True
    )
    if predicate is not None:
        stmt = stmt.where(predicate)
    stmt = stmt.order_by(CaptureSession.created_at.desc(), CaptureSession.id.desc()).limit(
        limit + 1
    )

    rows = (await db.execute(stmt)).all()
    page_rows, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda row: keyset_sort_value(row[0].created_at),
        item_id=lambda row: row[0].id,
    )
    changed = False
    for session, _ in page_rows:
        changed = await sync_session_status(db, session) or changed
    items = [_session_to_dict(session, int(count or 0)) for session, count in page_rows]
    if changed:
        await db.commit()
    return items, next_payload, total


async def get_session(
    db: AsyncSession,
    session_id: str,
    user_id: int,
    *,
    include_frames: bool = False,
    lock: bool = False,
) -> CaptureSession:
    query = select(CaptureSession).where(CaptureSession.id == session_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    if include_frames:
        query = query.options(selectinload(CaptureSession.frames))

    result = await db.execute(query)
    session = result.scalar_one_or_none()
    if session is None:
        raise NotFoundException(detail="Capture session not found")
    if session.user_id != user_id:
        raise ForbiddenException(detail="Not authorized to access this capture session")
    return session


async def get_session_response(
    db: AsyncSession,
    session_id: str,
    user_id: int,
    *,
    include_frames: bool = False,
) -> dict:
    session = await get_session(db, session_id, user_id, include_frames=include_frames)
    # Refreshing a session under lock expires its relationships. Read the
    # loaded frames before the refresh so the response needs no lazy IO.
    frames = [_frame_to_dict(f) for f in session.frames] if include_frames else []
    if await sync_session_status(db, session):
        await db.commit()
    if include_frames:
        frame_count = len(frames)
    else:
        # Count explicitly instead of lazily touching session.frames — after a
        # commit/refresh the relationship is not loaded and lazy access would
        # raise outside an awaited ORM call.
        frame_count = (
            await db.execute(
                select(func.count())
                .select_from(CaptureFrame)
                .where(CaptureFrame.session_id == session.id)
            )
        ).scalar_one()
    payload = _session_to_dict(session, frame_count=int(frame_count))
    if include_frames:
        payload["frames"] = frames
    return payload


async def update_session(
    db: AsyncSession,
    session_id: str,
    user_id: int,
    data: CaptureSessionUpdate,
) -> dict:
    session = await get_session(db, session_id, user_id, lock=True)

    new_status = data.status
    if new_status is not None:
        # The terminal check runs for every PATCH that sends a status. A repeat of the
        # current terminal status returns the row unchanged, with no write.
        if session.status in _TERMINAL:
            if new_status == session.status:
                return await get_session_response(db, session_id, user_id)
            raise BadRequestException(
                detail=f"Session in status {session.status.value} cannot change status"
            )
        if new_status != session.status:
            allowed = _CLIENT_TRANSITIONS.get(session.status, frozenset())
            if new_status not in allowed:
                raise BadRequestException(
                    detail=(
                        f"Status transition {session.status.value} -> "
                        f"{new_status.value} is not allowed via PATCH"
                    )
                )

    updates = data.model_dump(exclude_unset=True)
    # error_message is only written with a transition to failed.
    updates.pop("error_message", None)
    if new_status == CaptureSessionStatus.failed:
        session.error_message = data.error_message or "Failed by client"
    if "plan" in updates and data.plan is not None:
        updates["plan"] = data.plan.model_dump()
    if "device_info" in updates and data.device_info is not None:
        updates["device_info"] = data.device_info.model_dump(exclude_none=True)

    for key, value in updates.items():
        setattr(session, key, value)

    await db.commit()
    await db.refresh(session)
    return await get_session_response(db, session_id, user_id)


async def cancel_session(db: AsyncSession, session_id: str, user_id: int) -> dict:
    # With no jobs, keep the lock until cancel commits. Complete can then
    # either win and expose all its jobs, or lose without enqueueing anything.
    session = await get_session(db, session_id, user_id, lock=True)
    if session.status in {CaptureSessionStatus.ready, CaptureSessionStatus.failed}:
        raise BadRequestException(
            detail=f"Cannot cancel a session in status {session.status.value}"
        )
    if session.status == CaptureSessionStatus.cancelled:
        return await get_session_response(db, session_id, user_id)
    items = items_for(session)
    if items:
        tour_id = session.tour_id
        await db.commit()
        stopped = await stop_items(db, items, user_id, tour_id)
        session = await get_session(db, session_id, user_id, lock=True)
        if session.status == CaptureSessionStatus.cancelled:
            return await get_session_response(db, session_id, user_id)
        if session.status in {CaptureSessionStatus.ready, CaptureSessionStatus.failed}:
            raise BadRequestException(
                detail=f"Cannot cancel a session in status {session.status.value}"
            )
        await sync_session_status(db, session)
        if not stopped and session.status in {
            CaptureSessionStatus.ready,
            CaptureSessionStatus.failed,
        }:
            # The workers completed first, even if no poll had yet refreshed the session.
            await db.commit()
            raise BadRequestException(
                detail=f"Cannot cancel a session in status {session.status.value}"
            )
    session.status = CaptureSessionStatus.cancelled
    session.error_message = "Cancelled by user"
    if session.tour_id:
        tour = await db.scalar(
            select(Tour)
            .where(Tour.id == session.tour_id, Tour.user_id == user_id, Tour.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if tour is not None:
            disposable = [item["scene_id"] for item in items if not item["replaced"]]
            if disposable:
                await db.execute(
                    delete(Scene).where(
                        Scene.tour_id == tour.id,
                        Scene.id.in_(disposable),
                        Scene.is_processed.is_not(True),
                        Scene.image_url == "",
                    )
                )
            await db.flush()
            if await empty_created_tour(db, session, tour):
                await delete_tour(db, tour.id, user_id)
    await db.commit()
    await db.refresh(session)
    return await get_session_response(db, session_id, user_id)


async def add_frame(
    db: AsyncSession,
    session_id: str,
    user_id: int,
    data: CaptureFrameCreate,
) -> dict:
    # Do not hold the session lock during a remote HEAD request.
    initial = await get_session(db, session_id, user_id)
    if sum(value is not None for value in (data.image_url, data.media_file_id, data.r2_key)) != 1:
        raise BadRequestException(
            detail="Supply exactly one of image_url, media_file_id and r2_key."
        )
    if data.r2_key and initial.tour_id:
        tour = await get_owned_live_tour(db, initial.tour_id, user_id)
        await require_stored_upload(
            get_object_store(), tour, data.r2_key, TourUploadKind.capture_frame
        )
    elif data.r2_key:
        raise TourNotFoundException()
    session = await get_session(db, session_id, user_id, lock=True)
    if session.tour_id:
        locked_tour = await get_owned_live_tour(db, session.tour_id, user_id, lock=True)
        # An abort can complete between the first HEAD and the tour lock.
        if data.r2_key:
            await require_stored_upload(
                get_object_store(), locked_tour, data.r2_key, TourUploadKind.capture_frame
            )
    if session.status in {
        CaptureSessionStatus.ready,
        CaptureSessionStatus.failed,
        CaptureSessionStatus.cancelled,
        CaptureSessionStatus.processing,
    }:
        raise BadRequestException(
            detail=f"Cannot add frames to a session in status {session.status.value}"
        )

    # Resolve the media reference so a frame can never point at a file that is
    # not this user's (or that never finished uploading).
    if data.media_file_id:
        media = (
            await db.execute(
                select(MediaFile).where(
                    MediaFile.id == data.media_file_id,
                    MediaFile.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if media is None:
            raise BadRequestException(
                detail="media_file_id does not reference an uploaded file owned by this user"
            )
        if media.upload_status != "complete":
            raise BadRequestException(
                detail="media_file_id has not finished uploading (upload_status != complete)"
            )

    # Auto-advance draft → capturing on first frame
    if session.status == CaptureSessionStatus.draft:
        session.status = CaptureSessionStatus.capturing

    meta = data.metadata.model_dump(mode="json", exclude_none=True) if data.metadata else None
    # Upsert on the logical frame identity so a retry after a lost response
    # converges on the existing row instead of duplicating the frame.
    stmt = (
        pg_insert(CaptureFrame)
        .values(
            session_id=session.id,
            room_id=data.room_id,
            room_label=data.room_label,
            waypoint_id=data.waypoint_id,
            waypoint_index=data.waypoint_index,
            frame_index=data.frame_index,
            media_file_id=data.media_file_id,
            image_url=data.image_url,
            r2_key=data.r2_key,
            frame_metadata=meta,
        )
        .on_conflict_do_update(
            index_elements=[
                CaptureFrame.session_id,
                CaptureFrame.room_id,
                CaptureFrame.waypoint_id,
                CaptureFrame.frame_index,
            ],
            set_={
                "room_label": data.room_label,
                "waypoint_index": data.waypoint_index,
                "media_file_id": data.media_file_id,
                "image_url": data.image_url,
                "r2_key": data.r2_key,
                "frame_metadata": meta,
            },
        )
        .returning(CaptureFrame)
    )
    frame = (await db.execute(stmt)).scalar_one()
    await db.commit()
    await db.refresh(frame)

    return _frame_to_dict(frame)


async def complete_session(
    db: AsyncSession, session_id: str, user_id: int, body: CaptureSessionComplete | None = None
) -> dict:
    """Compatibility entry point for service callers."""
    # Imported here because completion uses the session access checks above.
    from app.services.capture.completion import complete_session as complete

    return await complete(db, session_id, user_id, body)
