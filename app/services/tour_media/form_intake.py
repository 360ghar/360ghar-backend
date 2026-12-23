"""Private multipart intake for both assembly algorithms. Use presigned uploads for large sets."""

from __future__ import annotations

import asyncio
from hashlib import sha256
from uuid import uuid4

from fastapi import UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, ValidationException
from app.core.logging import get_logger
from app.models.enums import AIJobType, TourSourceMode, TourStatus, TourUploadKind, TourVisibility
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour import (
    AIJobBase,
    SceneFromUpload,
    TourGenerationRequest,
    TourGenerationResponse,
)
from app.services import tour_credits
from app.services.r2 import ObjectInfo, ObjectStore, get_object_store, keys
from app.services.storage.service import MAX_BATCH_UPLOAD_TOTAL_BYTES
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.request_keys import identify_request
from app.services.tour_ai.jobs import enqueue_job, get_ai_job
from app.services.tour_media.intake import PROBE_BYTES, HeaderProbe, IntakeError, probe_header
from app.services.tour_media.intake_service import attach_panorama
from app.services.tour_media.uploads import UPLOAD_RULES, check_upload
from app.services.tour_media.write_guard import retire_cleanup, schedule_cleanup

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
    info = await store.head(store.private_bucket, key)
    if not info or not info.etag or info.size_bytes != len(data):
        raise ConflictException("Could not confirm the uploaded panorama. Try again.")
    return item, probe, info


class _FormIdentity(BaseModel):
    options: TourGenerationRequest
    images: list[tuple[str | None, str | None, str]]


async def _form_identity(
    images: list[UploadFile], request: TourGenerationRequest, keyed: bool
) -> _FormIdentity:
    # Count actual bytes even for a stream with no size. Do not conflate two
    # panoramas with the same filename and size on an idempotent retry.
    remaining = MAX_BATCH_UPLOAD_TOTAL_BYTES
    signature = _FormIdentity(options=request, images=[])
    for image in images:
        if not keyed and image.size is not None:
            remaining -= image.size
        else:
            digest = sha256()
            while block := await image.read(1024 * 1024):
                remaining -= len(block)
                if remaining < 0:
                    break
                digest.update(block)
            await image.seek(0)
            signature.images.append((image.filename, image.content_type, digest.hexdigest()))
        if remaining < 0:
            raise ValidationException(
                "Use presigned uploads above 200 MiB.", error_code="UPLOAD_LIMIT_EXCEEDED"
            )
    return signature


async def _replay(db: AsyncSession, user_id: int, job_id: str) -> TourGenerationResponse:
    job = await get_ai_job(db, job_id, user_id)
    if not job.tour_id or job.job_type != AIJobType.generate_tour:
        raise ConflictException("The generated tour is no longer available.")
    await get_owned_live_tour(db, job.tour_id, user_id)
    children = ((job.payload or {}).get("options") or {}).get("preprocess_ids", [])
    rows = await db.execute(
        select(AIJob.id, Scene.id)
        .join(Scene, Scene.id == AIJob.scene_id)
        .where(
            AIJob.id.in_(children),
            AIJob.user_id == user_id,
            AIJob.tour_id == job.tour_id,
            Scene.tour_id == job.tour_id,
        )
    )
    scenes = dict(rows.tuples().all())
    if not children or len(scenes) != len(children):
        raise ConflictException("The generated scenes have changed. Refresh the tour.")
    return TourGenerationResponse(
        tour_id=job.tour_id,
        scene_ids=[scenes[c] for c in children],
        job=AIJobBase.model_validate(job),
    )


async def generate_from_private_images(
    db: AsyncSession,
    user_id: int,
    images: list[UploadFile],
    request: TourGenerationRequest,
    *,
    idempotency_key: str | None = None,
) -> TourGenerationResponse:
    """Save only private inputs. Commit the scenes, preprocessing jobs and reserve together."""
    if not 1 <= len(images) <= 50:
        raise ValidationException("Send 1 to 50 panoramas.", error_code="INVALID_IMAGE_COUNT")
    body = await _form_identity(images, request, idempotency_key is not None)
    # Preserve existing receipts. The request hash already includes the algorithm.
    scope = "tour-form-v2"
    receipt = await identify_request(db, user_id, scope, idempotency_key, body)
    if receipt.resource_id:
        return await _replay(db, user_id, receipt.resource_id)
    await tour_credits.assert_can_afford(db, user_id, AIJobType.generate_tour)
    # schedule_cleanup commits the preflight transaction before storage I/O.
    store = get_object_store()
    tid, prefix = str(uuid4()), keys.new_storage_prefix()
    # A lost connection or process must not strand a private original. No tour row
    # is needed for a purge. It will skip the folder if a live tour owns it.
    cleanup_id = await schedule_cleanup(db, user_id, tid, prefix)
    try:
        inputs = [await _stage(image, store, prefix) for image in images]
        # Serialize again after I/O. A concurrent attempt can have won. Keep
        # its tour intact and leave our unused prefix to the scheduled purge.
        receipt = await identify_request(db, user_id, scope, idempotency_key, body)
        if receipt.resource_id:
            result = await _replay(db, user_id, receipt.resource_id)
            await db.rollback()
            await store.delete_prefix(store.private_bucket, keys.tour_root(prefix))
            await retire_cleanup(db, cleanup_id)
            await db.commit()
            return result
        await retire_cleanup(db, cleanup_id)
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
        receipt.bind(db, job.id)
        response = TourGenerationResponse(
            tour_id=tid, scene_ids=scene_ids, job=AIJobBase.model_validate(job)
        )
    except Exception:
        await db.rollback()
        try:
            await store.delete_prefix(store.private_bucket, keys.tour_root(prefix))
            await retire_cleanup(db, cleanup_id)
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
    """Lock and verify the exact successful preprocessing results."""
    # Lock the parent before the children, like the owner mutation endpoints.
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    rows = await db.execute(
        select(AIJob.input_ref, AIJob.result, Scene.id, Scene.image_url, Scene.assets)
        .join(Scene, Scene.id == AIJob.scene_id)
        .where(
            AIJob.id.in_(job_ids),
            AIJob.tour_id == tour_id,
            AIJob.user_id == user_id,
            AIJob.job_type == AIJobType.pano_preprocess.value,
            AIJob.status == "completed",
            Scene.tour_id == tour_id,
        )
        .order_by(Scene.order_index, Scene.id)
        .with_for_update(of=Scene)
    )
    checked = {}
    for original, stored_result, scene_id, image_url, assets in rows:
        result = stored_result or {}
        url = (result.get("derive") or {}).get("web_url")
        privacy = result.get("privacy") or {}
        if (
            url
            and url == image_url == ((assets or {}).get("web") or {}).get("url")
            and privacy.get("detector") not in (None, "none")
            and original
            and ((assets or {}).get("original") or {}).get("key") == original
        ):
            checked[scene_id] = url
    if not checked or len(checked) != len(job_ids):
        raise ConflictException(
            "A photo failed or changed. Check the scenes before assembly.",
            error_code="FORM_IMAGES_CHANGED",
        )
    return checked


async def locked_form_tour(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    job_ids: list[str],
    *,
    expected: dict[str, str] | None = None,
) -> tuple[Tour, dict[str, str]]:
    """Reload the exact approved gallery under parent and scene locks.

    The caller must release the locks before contacting storage or vision.
    """
    from app.services.tour import get_tour

    checked = await checked_web_images(db, tour_id, user_id, job_ids)
    # populate_existing also refreshes eager scenes and hotspots, including
    # additions absent from the child job join and any cached ORM objects.
    tour = await get_tour(db, tour_id, user_id, include_scenes=True, lock=True)
    current = {s.id: s.image_url for s in tour.scenes}
    # Navigation depends on order. Dict equality alone misses a reorder.
    if current != checked or (
        expected is not None and list(current.items()) != list(expected.items())
    ):
        raise ConflictException(
            "The uploaded scenes changed. Start assembly again.",
            error_code="FORM_IMAGES_CHANGED",
        )
    return tour, current
