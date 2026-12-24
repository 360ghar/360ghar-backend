"""Reserve calibrated phone stitches. Check the scene and lease before queueing output."""

from __future__ import annotations

import asyncio
from time import perf_counter
from typing import Any

import cv2
import numpy as np
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.exceptions import SceneNotFoundException, ValidationException
from app.core.logging import get_logger
from app.models.capture import CaptureSession
from app.models.enums import AIJobType, TourUploadKind
from app.models.tours import AIJob, Scene, Tour
from app.schemas.stitch_v3 import StitchV3FrameInput, StitchV3Payload
from app.schemas.tour import SceneStitchRequest
from app.schemas.tour_pipeline import PanoStitchV3Result, ScenePreprocessOptions, StitchV3Quality
from app.services.capture_stitch.compose import ImageArray
from app.services.capture_stitch.pipeline import StitchV3Frame, stitch_v3
from app.services.r2 import PUBLIC_CACHE_CONTROL, ObjectStore, get_object_store, keys
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import AIJobCancelledError, enqueue_job, update_job_status
from app.services.tour_ai.panorama import validate_equirect
from app.services.tour_media import uploads
from app.services.tour_media.copies import stitch_original_key
from app.services.tour_media.derive import derive_revision, record_scene_failure
from app.services.tour_media.media_target import (
    SceneImageReplacedError,
    can_discard_revision,
    check_image,
    lock_media_job,
)
from app.services.tour_media.preprocess import enqueue_preprocess
from app.services.tour_media.preprocess_ops import fill_mask_png
from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.inpaint import OpenCvInpaintProvider, get_inpaint_provider
from app.services.tour_media.stitch_frames import read_frames
from app.services.tour_media.write_guard import writing_media

logger = get_logger(__name__)
_STITCH_SLOT = asyncio.Semaphore(1)


async def request_scene_stitch_v3(
    db: AsyncSession, *, user_id: int, scene: Scene, body: SceneStitchRequest
) -> AIJob:
    """Check private uploads before charging or locking a tour."""
    if not body.capture_mode:
        raise ValidationException(detail="Calibrated frames require capture_mode.")
    store = get_object_store()
    frames = [f.as_stitch_frame() for f in body.frames or []]
    tour = await uploads.get_owned_tour(db, scene.tour_id, user_id)
    # Check the whole set before taking the lock. Verify the same objects
    # again under the abort lock before reserving credits.
    checked = {}
    for frame in frames:
        if frame.key and frame.key not in checked:
            checked[frame.key] = await uploads.require_stored_upload(
                store, tour, frame.key, TourUploadKind.capture_frame
            )
    locked = await uploads.get_owned_tour(db, scene.tour_id, user_id, lock=True)
    for key, before in checked.items():
        current = await uploads.require_stored_upload(
            store, locked, key, TourUploadKind.capture_frame
        )
        if current != before:
            raise uploads.UploadNotInStorageError()
    return await enqueue_stitch_v3(
        db,
        user_id=user_id,
        tour=locked,
        scene_id=scene.id,
        frames=frames,
        capture_meta=body.model_dump(
            mode="json", include={"capture_mode", "pose_source"}, exclude_none=True
        ),
    )


async def enqueue_stitch_v3(
    db: AsyncSession,
    *,
    user_id: int,
    tour: Tour,
    scene_id: str,
    frames: list[StitchV3FrameInput],
    capture_meta: dict[str, Any],
    capture_session_id: str | None = None,
    room_id: str | None = None,
    waypoint_id: str | None = None,
    commit: bool = True,
) -> AIJob:
    """The caller holds the live tour lock and has checked the uploads."""
    get_object_store()
    if tour.user_id != user_id or tour.deleted_at is not None:
        raise SceneNotFoundException()
    if not 2 <= len(frames) <= settings.TOUR_STITCH_V3_MAX_FRAMES:
        raise ValidationException(
            detail=f"A stitch needs 2 to {settings.TOUR_STITCH_V3_MAX_FRAMES} frames."
        )
    prefix = await keys.ensure_tour_storage_prefix(db, tour)
    for frame in frames:
        if frame.key is not None and keys.parse_upload_key(frame.key) != (
            prefix,
            TourUploadKind.capture_frame,
        ):
            raise uploads.UploadNotFoundError()
    scene = await db.scalar(
        select(Scene)
        .where(Scene.id == scene_id, Scene.tour_id == tour.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if scene is None:
        raise SceneNotFoundException()
    try:
        payload = StitchV3Payload(
            scene_id=scene.id,
            tour_id=tour.id,
            frames=frames,
            capture_meta=capture_meta,
            capture_session_id=capture_session_id,
            room_id=room_id,
            waypoint_id=waypoint_id,
            expected_image_url=scene.image_url,
        )
    except ValidationError as exc:
        raise ValidationException(
            detail="Check the frame list and the 8 KiB metadata limit."
        ) from exc
    scene.processing_error = None
    return await enqueue_job(
        db,
        user_id=user_id,
        tour_id=tour.id,
        scene_id=scene.id,
        job_type=AIJobType.pano_stitch_v3,
        payload=payload.model_dump(mode="json", exclude_none=True),
        commit=commit,
    )


async def _target(
    db: AsyncSession, ctx: JobContext, payload: StitchV3Payload, *, lock: bool
) -> tuple[Scene, str]:
    stmt = (
        select(Scene, Tour.storage_prefix)
        .join(Tour, Tour.id == Scene.tour_id)
        .where(
            Scene.id == payload.scene_id,
            Tour.id == payload.tour_id,
            Tour.user_id == ctx.user_id,
            Tour.deleted_at.is_(None),
        )
    )
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = (await db.execute(stmt)).one_or_none()
    if row is None or not row[1]:
        raise NonRetryableJobError("SCENE_NOT_FOUND: Cannot find the live tour and its scene.")
    check_image(row[0], payload.expected_image_url)
    return row[0], row[1]


def _stitch(frames: list[StitchV3Frame], width: int) -> tuple[StitchV3Quality, bytes, bytes | None]:
    """Run OpenCV off the event loop. Keep image buffers in the worker thread."""
    provider = get_inpaint_provider()
    fallback = False

    def fill(face: ImageArray, mask: ImageArray) -> ImageArray:
        nonlocal fallback
        try:
            return provider.inpaint(face, mask)
        except ProviderUnavailableError:
            fallback = True
            return OpenCvInpaintProvider().inpaint(face, mask)

    result = stitch_v3(frames, width=width, inpaint=fill, inpaint_name=provider.name)
    quality = StitchV3Quality.model_validate(result.quality)
    if fallback:
        quality.flags.append("inpaint_fallback")
        quality.inpaint = "opencv"
    coverage = float(np.mean(result.coverage_mask > 0))
    quality.problems.extend(validate_equirect(result.pano, 100 * coverage))
    quality.passed = quality.passed and not quality.problems
    if not quality.passed:
        return quality, b"", None
    start = perf_counter()
    ok, jpeg = cv2.imencode(".jpg", result.pano, [cv2.IMWRITE_JPEG_QUALITY, 92])
    if not ok:
        raise NonRetryableJobError("STITCH_ENCODE_FAILED: Cannot encode the panorama.")
    mask_bytes = None
    if result.fill_mask.any():
        try:
            mask_bytes = fill_mask_png(result.fill_mask)
        except (cv2.error, ValueError) as exc:
            raise NonRetryableJobError(
                "STITCH_ENCODE_FAILED: Cannot encode the fill mask."
            ) from exc
    quality.timings_s.encode = perf_counter() - start
    return quality, jpeg.tobytes(), mask_bytes


async def _check_write_target(ctx: JobContext, body: StitchV3Payload, prefix: str) -> None:
    """Release the job lock and read transaction before each storage request."""
    async with get_bg_session_factory()() as db:
        await lock_media_job(db, ctx)
        _, current = await _target(db, ctx, body, lock=False)
        if current != prefix:
            raise NonRetryableJobError("The stitch target changed during processing.")


async def _save(
    store: ObjectStore,
    prefix: str,
    ctx: JobContext,
    body: StitchV3Payload,
    jpeg: bytes,
    mask: bytes | None,
) -> tuple[str, str | None]:
    if (
        mask is not None
        and settings.ENVIRONMENT == "production"
        and not settings.TOUR_MEDIA_ORIGIN_LOCKED
    ):
        raise NonRetryableJobError("Private delivery origin is not configured.")
    key = stitch_original_key(prefix, ctx.job_id)
    await _check_write_target(ctx, body, prefix)
    await store.put_bytes(store.private_bucket, key, jpeg, content_type="image/jpeg")
    if mask is None:
        return key, None
    # A delete or replacement can complete while the original is in flight.
    await _check_write_target(ctx, body, prefix)
    base = keys.scene_public_base(prefix, body.scene_id, derive_revision(ctx.job_id))
    mask_key = f"{base}/fill_mask.png"
    await store.put_bytes(
        store.public_bucket,
        mask_key,
        mask,
        content_type="image/png",
        cache_control=PUBLIC_CACHE_CONTROL,
    )
    return key, store.public_url(mask_key)


async def _next_job(
    db: AsyncSession,
    ctx: JobContext,
    payload: StitchV3Payload,
    quality: StitchV3Quality,
    key: str,
    mask_url: str | None,
    scene: Scene,
) -> AIJob:
    meta = {
        **payload.capture_meta,
        "method": "phone_stitch_v3",
        "quality": quality.model_dump(mode="json"),
        **payload.model_dump(
            mode="json", include={"capture_session_id", "room_id", "waypoint_id"}, exclude_none=True
        ),
    }
    updates = {
        "provenance": "phone_stitch",
        "capture_meta": meta,
        "assets": {"fill_mask_url": mask_url},
    }
    return await enqueue_preprocess(
        db,
        user_id=ctx.user_id,
        scene=scene,
        original_key=key,
        options=ScenePreprocessOptions(level=False, blur=True, nadir="none", depth=True),
        scene_updates=updates,
        commit=False,
    )


async def _finish(
    ctx: JobContext,
    payload: StitchV3Payload,
    quality: StitchV3Quality,
    stored: tuple[str, str | None] | None,
) -> None:
    """The next job and the final result commit together. A retry cannot insert a second child."""
    async with get_bg_session_factory()() as db:
        await lock_media_job(db, ctx)
        scene, _ = await _target(db, ctx, payload, lock=True)
        if stored is None:
            error = "STITCH_QUALITY_FAILED: " + ", ".join(quality.problems)
            if not scene.is_processed:
                scene.processing_error = error[:500]
            result = PanoStitchV3Result(scene_id=scene.id, passed=False, quality=quality)
            await update_job_status(
                db,
                ctx.job_id,
                "failed",
                100,
                result=result.model_dump(mode="json"),
                error_message=error,
            )
            return
        key, mask_url = stored
        child = await _next_job(db, ctx, payload, quality, key, mask_url, scene)
        result = PanoStitchV3Result(
            scene_id=scene.id,
            passed=True,
            quality=quality,
            original_key=key,
            width=quality.width,
            height=quality.height,
            fill_mask_url=mask_url,
            next_job_id=child.id,
            next_job_type=AIJobType(child.job_type),
        )
        await update_job_status(
            db, ctx.job_id, "completed", 100, result=result.model_dump(mode="json")
        )


async def _compute(
    frames: list[StitchV3Frame], width: int
) -> tuple[StitchV3Quality, bytes, bytes | None]:
    # A thread keeps running after cancellation. Retain the slot until OpenCV has freed the image buffers.
    task = asyncio.create_task(asyncio.to_thread(_stitch, frames, width))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def _run(ctx: JobContext, body: StitchV3Payload) -> None:
    store = get_object_store()
    async with get_bg_session_factory()() as db:
        await lock_media_job(db, ctx)
        _, prefix = await _target(db, ctx, body, lock=False)
        await update_job_status(db, ctx.job_id, "processing", 5)
    start = perf_counter()
    frames = await read_frames(store, prefix, body.frames)
    took = perf_counter() - start
    async with get_bg_session_factory()() as db:
        await update_job_status(db, ctx.job_id, "processing", 20)
    quality, jpeg, mask = await _compute(frames, body.width or settings.TOUR_STITCH_V3_WIDTH)
    quality.timings_s.fetch = took
    async with get_bg_session_factory()() as db:
        await lock_media_job(db, ctx)
        await _target(db, ctx, body, lock=False)
        await update_job_status(db, ctx.job_id, "processing", 90)
    if not quality.passed:
        await _finish(ctx, body, quality, None)
        return
    async with writing_media(get_bg_session_factory(), ctx.user_id, body.tour_id, prefix):
        try:
            stored = await _save(store, prefix, ctx, body, jpeg, mask)
            await _finish(ctx, body, quality, stored)
        except (Exception, asyncio.CancelledError):
            # Only this lease owns the stable stitch keys. A committed child
            # or a replacement worker must retain the same original.
            try:
                async with get_bg_session_factory()() as db:
                    if await can_discard_revision(db, ctx):
                        key = stitch_original_key(prefix, ctx.job_id)
                        base = keys.scene_public_base(
                            prefix, body.scene_id, derive_revision(ctx.job_id)
                        )
                        outcomes = await asyncio.gather(
                            store.delete_object(store.private_bucket, key),
                            store.delete_object(store.public_bucket, f"{base}/fill_mask.png"),
                            return_exceptions=True,
                        )
                        if any(isinstance(outcome, BaseException) for outcome in outcomes):
                            logger.warning("Incomplete stitch cleanup for %s", ctx.job_id)
            except Exception:
                logger.warning("Stitch cleanup unavailable for %s", ctx.job_id, exc_info=True)
            raise


async def run_pano_stitch_v3(ctx: JobContext) -> None:
    """Write both success and quality failure results inside the handler."""
    try:
        try:
            body = StitchV3Payload.model_validate(ctx.payload)
        except ValidationError as exc:
            raise NonRetryableJobError(
                "STITCH_INPUT_INVALID: Check frame sources and calibrated poses."
            ) from exc
        if (
            body.scene_id != ctx.scene_id
            or body.tour_id != ctx.tour_id
            or len(body.frames) > settings.TOUR_STITCH_V3_MAX_FRAMES
        ):
            raise NonRetryableJobError(
                "STITCH_INPUT_INVALID: Frame limit exceeded or target mismatch."
            )
        async with _STITCH_SLOT:
            await _run(ctx, body)
        if body.capture_session_id:
            # Imported here: capture.completion imports this module.
            from app.services.capture.completion import sync_session_status

            # The parent has committed. A session read also refreshes status if this update fails.
            try:
                async with get_bg_session_factory()() as db:
                    session = await db.scalar(
                        select(CaptureSession).where(
                            CaptureSession.id == body.capture_session_id,
                            CaptureSession.user_id == ctx.user_id,
                            CaptureSession.tour_id == body.tour_id,
                        )
                    )
                    if session and await sync_session_status(db, session):
                        await db.commit()
            except Exception:
                logger.warning(
                    "Failed to refresh capture session for job %s", ctx.job_id, exc_info=True
                )
    except (AIJobCancelledError, SceneImageReplacedError):
        raise
    except NonRetryableJobError as exc:
        if ctx.scene_id:
            await record_scene_failure(ctx.scene_id, str(exc), ctx=ctx)
        raise
    except Exception as exc:
        error = f"STITCH_FAILED: Attempt {ctx.attempt} could not process these frames."
        if ctx.scene_id:
            await record_scene_failure(ctx.scene_id, error, ctx=ctx)
        raise RuntimeError(error) from exc
