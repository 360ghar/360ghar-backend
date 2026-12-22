"""Private intake for the v2 form. The presigned uploader remains the path for large folders."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, ValidationException
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import AIJobType, TourSourceMode, TourStatus, TourUploadKind, TourVisibility
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour import (
    AIJobBase,
    SceneFromUpload,
    TourGenerationRequest,
    TourGenerationResponse,
)
from app.services.r2 import ObjectInfo, ObjectStore, get_object_store, keys
from app.services.tour_ai.jobs import enqueue_job
from app.services.tour_media.intake import PROBE_BYTES, HeaderProbe, IntakeError, probe_header
from app.services.tour_media.intake_service import attach_panorama
from app.services.tour_media.uploads import UPLOAD_RULES, check_upload

logger = get_logger(__name__)
_KIND = TourUploadKind.pano_original


async def _stage(
    image: UploadFile, store: ObjectStore, prefix: str
) -> tuple[SceneFromUpload, HeaderProbe, ObjectInfo]:
    """Check before sending. Hold at most one original in memory."""
    name = image.filename or None
    if name and len(name) > 255:
        raise ValidationException(
            "A filename exceeds 255 characters.", error_code="INVALID_FILENAME"
        )
    mime, ext = check_upload(_KIND, image.content_type or "", image.size or 0)
    data = await image.read(UPLOAD_RULES[_KIND].max_bytes + 1)
    check_upload(_KIND, mime, len(data))
    try:
        probe = await asyncio.to_thread(probe_header, data[:PROBE_BYTES], name)
    except IntakeError as exc:
        raise ValidationException(exc.message, error_code=exc.code) from exc
    key = keys.upload_key(prefix, _KIND, uuid4().hex, ext)
    item = SceneFromUpload(original_key=key, filename=name)
    await store.put_bytes(store.private_bucket, key, data, content_type=mime)
    return item, probe, ObjectInfo(key=key, size_bytes=len(data), content_type=mime, etag=None)


async def _retire_cleanup(db: AsyncSession, cleanup_id: str) -> None:
    """Remove the delayed cleanup in the same transaction that makes the tour live."""
    cleanup = await db.scalar(
        select(AIJob).where(AIJob.id == cleanup_id, AIJob.status == "pending").with_for_update()
    )
    if cleanup is None:
        raise ConflictException("The upload expired. Try again.", error_code="UPLOAD_EXPIRED")
    await db.delete(cleanup)


async def generate_from_private_images(
    db: AsyncSession, user_id: int, images: list[UploadFile], request: TourGenerationRequest
) -> TourGenerationResponse:
    """Save only private inputs. Commit the scenes, preprocessing jobs and reserve together."""
    if not 1 <= len(images) <= 50:
        raise ValidationException("Send 1 to 50 panoramas.", error_code="INVALID_IMAGE_COUNT")
    store = get_object_store()
    tid, prefix = str(uuid4()), keys.new_storage_prefix()
    # A lost connection or process must not strand a private original. No tour row
    # is needed for a purge. It will skip the folder if a live tour owns it.
    cleanup = await enqueue_job(
        db,
        user_id=user_id,
        tour_id=tid,
        job_type=AIJobType.tour_media_purge,
        charge=False,
        payload={"tour_id": tid, "storage_prefix": prefix},
        run_after=utc_now() + timedelta(days=1),
    )
    cleanup_id = cleanup.id
    await db.commit()  # Release the connection from the enqueue refresh before uploading.
    try:
        inputs = [await _stage(image, store, prefix) for image in images]
        await _retire_cleanup(db, cleanup_id)
        db.add(
            Tour(
                id=tid,
                user_id=user_id,
                title=request.title,
                description=request.description,
                status=TourStatus.draft,
                visibility=TourVisibility.private,
                is_public=False,
                source_mode=TourSourceMode.upload,
                storage_prefix=prefix,
            )
        )
        await db.flush()
        scene_ids = []
        jobs = []
        for item, probe, info in inputs:
            scene, child = await attach_panorama(
                db, tour_id=tid, user_id=user_id, data=item, probe=probe, info=info
            )
            scene_ids.append(scene.id)
            jobs.append(child.id)
        options = request.model_dump(
            include={
                "generate_titles",
                "generate_descriptions",
                "suggest_hotspots",
                "spatial",
                "assembly",
                "apply_to_scenes",
                "language",
            }
        )
        options["preprocess_ids"] = jobs
        job = await enqueue_job(
            db,
            user_id=user_id,
            tour_id=tid,
            job_type=AIJobType.generate_tour,
            commit=False,
            payload={"tour_id": tid, "user_id": user_id, "options": options},
        )
        response = TourGenerationResponse(
            tour_id=tid, scene_ids=scene_ids, job=AIJobBase.model_validate(job)
        )
    except Exception:
        await db.rollback()
        try:
            await store.delete_prefix(store.private_bucket, keys.tour_root(prefix))
            await _retire_cleanup(db, cleanup_id)
            await db.commit()
        except Exception:
            await db.rollback()
            logger.exception("The delayed purge will retry the failed upload for tour %s", tid)
        raise
    # An uncertain commit must leave the originals alone. Either the tour or
    # the delayed purge now owns them.
    await db.commit()
    return response


async def checked_web_images(
    db: AsyncSession, tour_id: str, user_id: int, job_ids: list[str]
) -> dict[str, str]:
    """Require the exact successful preprocessing results before initializing vision."""
    rows = await db.execute(
        select(AIJob, Scene)
        .join(Scene, Scene.id == AIJob.scene_id)
        .where(
            AIJob.id.in_(job_ids),
            AIJob.tour_id == tour_id,
            AIJob.user_id == user_id,
            AIJob.job_type == AIJobType.pano_preprocess.value,
            AIJob.status == "completed",
            Scene.tour_id == tour_id,
        )
        .execution_options(populate_existing=True)
    )
    checked = {}
    for job, scene in rows:
        result = job.result or {}
        url = (result.get("derive") or {}).get("web_url")
        privacy = result.get("privacy") or {}
        if (
            url
            and url == scene.image_url == ((scene.assets or {}).get("web") or {}).get("url")
            and privacy.get("detector") not in (None, "none")
            and (scene.assets or {}).get("original", {}).get("key") == job.input_ref
        ):
            checked[scene.id] = url
    if not checked or len(checked) != len(job_ids):
        raise ConflictException(
            "A photo failed or changed. Check the scenes before assembly.",
            error_code="FORM_IMAGES_CHANGED",
        )
    return checked
