"""Complete all eligible waypoints and their credit reservations in one transaction."""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import BadRequestException, SceneNotFoundException
from app.core.utils import utc_now
from app.models.capture import CaptureFrame, CaptureSession
from app.models.enums import CaptureSessionStatus, SceneProvenance
from app.models.tours import MediaFile, Scene, Tour
from app.schemas.capture import CaptureSessionComplete
from app.schemas.stitch_v3 import FrameQuat, FrameVec3, StitchV3FrameInput, allowed_frame_url
from app.services.capture.drafts import new_capture_draft
from app.services.capture.progress import sync_session_status as sync_session_status
from app.services.capture.sessions import _COMPLETABLE, get_session, get_session_response
from app.services.r2 import get_object_store
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour_media.stitch_v3 import enqueue_stitch_v3

Waypoint = tuple[str, str]
FrameGroups = dict[Waypoint, list[CaptureFrame]]


def _source(frame: CaptureFrame, urls: dict[str, str]) -> dict[str, str] | None:
    if frame.r2_key:
        return {"key": frame.r2_key}
    url = frame.image_url or urls.get(frame.media_file_id or "")
    if not url:
        return None
    try:
        return {"url": allowed_frame_url(url)}
    except ValueError:
        return None


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def build_stitch_frames(
    frames: list[CaptureFrame], media_urls: dict[str, str]
) -> tuple[list[StitchV3FrameInput] | None, str | None]:
    """Return one reason for the whole waypoint, in a stable order."""
    if len(frames) < 2:
        return None, "too_few_frames"
    if len(frames) > settings.TOUR_STITCH_V3_MAX_FRAMES:
        return None, "too_many_frames"
    sources = [_source(frame, media_urls) for frame in frames]
    if not all(sources):
        return None, "missing_source"
    metadata = [frame.frame_metadata or {} for frame in frames]
    poses = [_mapping(meta.get("pose")) for meta in metadata]
    try:
        for pose in poses:
            FrameQuat.model_validate(pose.get("orientation_quat"))
            if pose.get("position_m") is not None:
                FrameVec3.model_validate(pose["position_m"])
    except ValidationError:
        return None, "missing_pose"
    inputs = []
    for source, meta, pose in zip(sources, metadata, poses, strict=True):
        camera = _mapping(meta.get("camera"))
        try:
            inputs.append(
                StitchV3FrameInput.model_validate(
                    {
                        **(source or {}),
                        "orientation_quat": pose.get("orientation_quat"),
                        "position_m": pose.get("position_m"),
                        "tracking_quality": pose.get("tracking_quality"),
                        "intrinsics": camera.get("intrinsics"),
                        "resolution": camera.get("resolution"),
                        "distortion": camera.get("distortion"),
                        "exposure": meta.get("exposure"),
                    }
                )
            )
        except ValidationError:
            return None, "missing_intrinsics"
    return inputs, None


async def _groups(db: AsyncSession, session: CaptureSession) -> tuple[FrameGroups, dict[str, str]]:
    ids = {frame.media_file_id for frame in session.frames if frame.media_file_id}
    urls: dict[str, str] = {}
    if ids:
        rows = await db.execute(
            select(MediaFile.id, MediaFile.file_url, MediaFile.cdn_url).where(
                MediaFile.id.in_(ids),
                MediaFile.user_id == session.user_id,
                MediaFile.upload_status == "complete",
            )
        )
        for row in rows:
            for url in (row.file_url, row.cdn_url):
                if url:
                    try:
                        urls[row.id] = allowed_frame_url(url)
                        break
                    except ValueError:
                        continue
    groups: FrameGroups = defaultdict(list)
    for frame in session.frames:
        groups[(frame.room_id, frame.waypoint_id)].append(frame)
    for group in groups.values():
        group.sort(key=lambda frame: frame.frame_index)
    return groups, urls


async def _tour(db: AsyncSession, session: CaptureSession) -> Tour:
    if session.tour_id:
        return await get_owned_live_tour(db, session.tour_id, session.user_id, lock=True)
    tour = await new_capture_draft(db, session.user_id, session.title)
    session.tour_id = tour.id
    session.created_tour = True
    return tour


def _capture_meta(session: CaptureSession, group: list[CaptureFrame]) -> dict[str, Any]:
    # Old frame rows have default capture and tracking values. Only a session
    # can say which mode and tracking source the client actually selected.
    meta: dict[str, Any] = dict(session.capture_meta or {})
    if session.device_info:
        meta["device"] = session.device_info
    for frame in group:
        heading = (frame.frame_metadata or {}).get("compass_heading_deg")
        if heading is not None:
            meta["compass_heading_deg"] = heading
            break
    return meta


async def _queue(
    db: AsyncSession,
    session: CaptureSession,
    tour: Tour,
    groups: FrameGroups,
    valid: dict[Waypoint, list[StitchV3FrameInput]],
    replacements: dict[Waypoint, str],
) -> list[dict[str, Any]]:
    last = await db.scalar(select(func.max(Scene.order_index)).where(Scene.tour_id == tour.id))
    order = last + 1 if last is not None else 0
    items = []
    for waypoint, frames in valid.items():
        room_id, waypoint_id = waypoint
        group = groups[waypoint]
        scene_id = replacements.get(waypoint)
        replaced = scene_id is not None
        if scene_id is None:
            scene_id = str(uuid4())
            db.add(
                Scene(
                    id=scene_id,
                    tour_id=tour.id,
                    title=group[0].room_label,
                    room_key=room_id[:64],
                    order_index=order,
                    provenance=SceneProvenance.phone_stitch,
                    image_url="",
                    is_processed=False,
                )
            )
            await db.flush()
            order += 1
        job = await enqueue_stitch_v3(
            db,
            user_id=session.user_id,
            tour=tour,
            scene_id=scene_id,
            frames=frames,
            capture_meta=_capture_meta(session, group),
            capture_session_id=session.id,
            room_id=room_id,
            waypoint_id=waypoint_id,
            commit=False,
        )
        items.append(
            {
                "room_id": room_id,
                "waypoint_id": waypoint_id,
                "scene_id": scene_id,
                "job_id": job.id,
                "frame_count": len(frames),
                "replaced": replaced,
                "status": job.status,
                "next_job_id": None,
            }
        )
    return items


async def complete_session(
    db: AsyncSession, session_id: str, user_id: int, body: CaptureSessionComplete | None = None
) -> dict[str, Any]:
    session = await get_session(db, session_id, user_id, include_frames=True, lock=True)
    if session.processing is not None:
        return await get_session_response(db, session_id, user_id)
    if session.status not in _COMPLETABLE:
        raise BadRequestException(
            detail=f"Cannot complete a session in status {session.status.value}"
        )
    if not session.frames:
        raise BadRequestException(detail="Cannot complete a session with no frames")
    groups, urls = await _groups(db, session)
    skipped = []
    valid = {}
    for waypoint, group in groups.items():
        inputs, reason = build_stitch_frames(group, urls)
        if inputs is None:
            skipped.append({"room_id": waypoint[0], "waypoint_id": waypoint[1], "reason": reason})
        else:
            valid[waypoint] = inputs
    if not valid:
        raise BadRequestException(
            detail="No waypoint has enough calibrated frames.",
            error_code="CAPTURE_NOT_STITCHABLE",
            details={"skipped": skipped},
        )
    body = body or CaptureSessionComplete()
    replacements = {(r.room_id, r.waypoint_id): r.scene_id for r in body.replace}
    if replacements.keys() - valid.keys():
        raise BadRequestException(detail="A replacement must identify a stitchable waypoint.")
    selected = (session.capture_meta or {}).get("capture_mode")
    if selected and body.capture_mode and selected != body.capture_mode:
        raise BadRequestException(detail="The capture mode differs from the session.")
    if not selected:
        if not body.capture_mode:
            raise BadRequestException(
                detail="Supply the actual capture_mode to complete this session.",
                error_code="CAPTURE_MODE_REQUIRED",
            )
        session.capture_meta = {**(session.capture_meta or {}), "capture_mode": body.capture_mode}
    get_object_store()
    tour = await _tour(db, session)
    if replacements:
        owned = set(
            await db.scalars(
                select(Scene.id)
                .where(Scene.tour_id == tour.id, Scene.id.in_(replacements.values()))
                .order_by(Scene.id)
                .with_for_update()
            )
        )
        if set(replacements.values()) != owned:
            raise SceneNotFoundException()
    items = await _queue(db, session, tour, groups, valid, replacements)
    session.processing = {"items": items, "skipped": skipped, "started_at": utc_now().isoformat()}
    session.status = CaptureSessionStatus.processing
    session.progress = 0
    session.error_message = None
    await db.commit()
    await db.refresh(session)
    return await get_session_response(db, session_id, user_id)
