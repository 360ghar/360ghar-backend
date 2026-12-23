"""Queue owner-approved image operations and produce all variants in a single attempt."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, SceneNotFoundException
from app.models.enums import AIJobType, TourUploadKind
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour_assets import AssetOriginal
from app.schemas.tour_pipeline import PanoPreprocessResult, ScenePreprocessOptions
from app.services.r2 import ObjectStore, get_object_store, keys
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import enqueue_job
from app.services.tour_media import derive
from app.services.tour_media.preprocess_image import process_image
from app.services.tour_media.uploads import require_stored_upload


async def enqueue_preprocess(
    db: AsyncSession,
    *,
    user_id: int,
    scene: Scene,
    original_key: str,
    options: ScenePreprocessOptions,
    intake: dict[str, Any] | None = None,
    scene_updates: dict[str, Any] | None = None,
    commit: bool = True,
    copy_source_tour_id: str | None = None,
    original_etag: str | None = None,
) -> AIJob:
    """The caller holds the tour lock. The requested image must still be current at commit."""
    payload: dict[str, Any] = {
        "scene_id": scene.id,
        "original_key": original_key,
        "options": options.model_dump(mode="json"),
        "expected_image_url": scene.image_url,
    }
    if original_etag:
        payload["original_etag"] = original_etag
    if scene_updates is not None:
        payload["scene_updates"] = scene_updates
    else:
        payload["intake"] = intake
    if copy_source_tour_id:
        payload["copy_source_tour_id"] = copy_source_tour_id
    scene.processing_error = None
    return await enqueue_job(
        db,
        user_id=user_id,
        scene_id=scene.id,
        tour_id=scene.tour_id,
        job_type=AIJobType.pano_preprocess if options.any_step else AIJobType.pano_derive,
        input_ref=original_key,
        payload=payload,
        commit=commit,
    )


async def _reuse_active_job(db: AsyncSession, job: AIJob, options: ScenePreprocessOptions) -> AIJob:
    if (job.payload or {}).get("options") != options.model_dump(mode="json"):
        raise ConflictException("This image is still processing.", error_code="SCENES_PROCESSING")
    await db.commit()
    return job


async def _retry_stitched_image(
    db: AsyncSession, scene: Scene, tour: Tour, options: ScenePreprocessOptions
) -> AIJob | None:
    """A replacement keeps its old image until privacy and delivery succeed.

    Use only the latest scene operation, the original recorded by a successful
    stitch of this owner, and the image that operation expected to replace.
    The previous scene asset can still point to a different panorama.
    """
    latest = await db.scalar(
        select(AIJob)
        .where(
            AIJob.scene_id == scene.id,
            AIJob.tour_id == tour.id,
            AIJob.user_id == tour.user_id,
            AIJob.job_type.in_(("pano_stitch_v3", "pano_preprocess", "pano_derive")),
        )
        .order_by(AIJob.created_at.desc(), AIJob.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if latest is None or latest.status not in ("failed", "pending", "processing"):
        return None
    payload = latest.payload or {}
    updates = payload.get("scene_updates")
    key = latest.input_ref
    if (
        not isinstance(updates, dict)
        or updates.get("provenance") != "phone_stitch"
        or payload.get("expected_image_url") != scene.image_url
        or not key
        or payload.get("original_key") != key
        or not tour.storage_prefix
        or keys.parse_upload_key(key) != (tour.storage_prefix, TourUploadKind.pano_original)
    ):
        return None
    parent = await db.scalar(
        select(AIJob.id)
        .where(
            AIJob.scene_id == scene.id,
            AIJob.tour_id == tour.id,
            AIJob.user_id == tour.user_id,
            AIJob.job_type == "pano_stitch_v3",
            AIJob.status == "completed",
            AIJob.result["original_key"].as_string() == key,
        )
        .limit(1)
    )
    if not parent:
        return None
    if "level" not in options.model_fields_set:
        # Stitching already used the gravity direction.
        options = options.model_copy(update={"level": False})
    if latest.status != "failed":
        return await _reuse_active_job(db, latest, options)
    await require_stored_upload(get_object_store(), tour, key, TourUploadKind.pano_original)
    return await enqueue_preprocess(
        db,
        user_id=tour.user_id,
        scene=scene,
        original_key=key,
        options=options,
        scene_updates=updates,
    )


async def request_preprocess(
    db: AsyncSession, *, scene_id: str, user_id: int, options: ScenePreprocessOptions
) -> AIJob:
    """Only an owner can repeat processing. Never accept a storage key from this request."""
    row = (
        await db.execute(
            select(Scene, Tour)
            .join(Tour, Tour.id == Scene.tour_id)
            .where(Scene.id == scene_id, Tour.user_id == user_id, Tour.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise SceneNotFoundException()
    scene, tour = row
    retry = await _retry_stitched_image(db, scene, tour, options)
    if retry is not None:
        return retry
    original = (scene.assets or {}).get("original")
    key = original.get("key") if isinstance(original, dict) else None
    parsed = keys.parse_upload_key(key) if isinstance(key, str) else None
    if not isinstance(key, str) or not parsed or parsed[1] != TourUploadKind.pano_original:
        raise ConflictException(
            "This scene has no private original.", error_code="SCENE_HAS_NO_ORIGINAL"
        )
    source = tour
    if parsed[0] != tour.storage_prefix:
        owner_source = await db.scalar(
            select(Tour).where(Tour.storage_prefix == parsed[0], Tour.user_id == user_id)
        )
        if owner_source is None:
            raise SceneNotFoundException()
        source = owner_source
    # The scene lock serializes retries. A lost reply must not launch two
    # workers with competing privacy settings for the same image.
    active = await db.scalar(
        select(AIJob)
        .where(
            AIJob.scene_id == scene.id,
            AIJob.tour_id == tour.id,
            AIJob.user_id == user_id,
            AIJob.job_type.in_(("pano_preprocess", "pano_derive")),
            AIJob.status.in_(("pending", "processing")),
            AIJob.input_ref == key,
            AIJob.payload["expected_image_url"].as_string() == scene.image_url,
        )
        .order_by(AIJob.created_at.desc(), AIJob.id.desc())
        .limit(1)
        .execution_options(populate_existing=True)
    )
    if active is not None:
        return await _reuse_active_job(db, active, options)
    info = await require_stored_upload(
        get_object_store(), source, key, TourUploadKind.pano_original
    )
    # A new processing request must not bless an overwrite of the approved
    # source. Keep the version private in the durable job, including copies.
    approved = await db.scalar(
        select(AIJob.payload["original_etag"].as_string())
        .where(
            AIJob.user_id == user_id,
            AIJob.input_ref == key,
            AIJob.job_type.in_(("pano_preprocess", "pano_derive")),
            AIJob.payload["original_etag"].as_string().is_not(None),
        )
        .order_by(AIJob.created_at, AIJob.id)
        .limit(1)
    )
    if not info.etag or info.etag.startswith("W/") or (approved and approved != info.etag):
        raise ConflictException("The panorama original changed.", error_code="SCENE_IMAGE_REPLACED")
    # Ready copies share the original until the first new rendition. Allocate
    # their destination under the existing tour lock in the enqueue transaction.
    if source.id != tour.id:
        await keys.ensure_tour_storage_prefix(db, tour)
    return await enqueue_preprocess(
        db,
        user_id=user_id,
        scene=scene,
        original_key=key,
        options=options,
        original_etag=info.etag,
        copy_source_tour_id=source.id if source.id != tour.id else None,
    )


async def process_source(
    ctx: JobContext,
    *,
    source: derive._Source,
    original: AssetOriginal,
    store: ObjectStore,
    base: str,
) -> PanoPreprocessResult:
    """Keep one decoded image and one revision. Do not write any pixels before privacy checks."""
    from app.services.tour_ai.helpers import _download_image_bytes

    try:
        options = ScenePreprocessOptions.model_validate(ctx.payload.get("options", {}))
    except ValidationError as exc:
        raise NonRetryableJobError(
            "INVALID_PREPROCESS_OPTIONS: Check the panorama settings."
        ) from exc
    if ctx.scene_id is None:
        raise NonRetryableJobError("SCENE_NOT_FOUND: Missing target.")
    logo = None
    if options.nadir == "logo" and source.info.kind == "full" and options.nadir_logo_url:
        logo = await _download_image_bytes(options.nadir_logo_url)
    await derive._report_progress(ctx, 10)
    result = await derive.in_media_thread(process_image, source.image, source.info, options, logo)
    try:
        # A cancel or lost scene during CPU work must stop the publish.
        await derive._report_progress(ctx, 25)
        await derive._load_target(ctx, ctx.scene_id, original.key)
        updates = dict(ctx.payload.get("scene_updates") or {})
        assets = dict(updates.get("assets") or {})
        attachments: dict[str, bytes] = {}
        for field, name, data in (
            ("depth_url", "depth.png", result.depth_png),
            ("fill_mask_url", "fill_mask.png", result.fill_mask_png),
        ):
            if data is not None:
                attachments[name] = data
                assets[field] = store.public_url(f"{base}/{name}")
        updates["assets"] = assets
        steps = {
            name: value.model_dump(mode="json") if value is not None else None
            for name, value in (
                ("level", result.level),
                ("privacy", result.privacy),
                ("nadir", result.nadir),
                ("depth", result.depth),
            )
        }
        updates["capture_meta"] = {**(updates.get("capture_meta") or {}), "preprocess": steps}
        derived = await derive.derive_scene_from_image(
            ctx,
            scene_id=ctx.scene_id,
            original=original,
            image=result.image,
            intake=source.info,
            scene_updates=updates,
            attachments=attachments,
        )
        return PanoPreprocessResult(
            scene_id=ctx.scene_id,
            kind=source.info.kind,
            level=result.level,
            privacy=result.privacy,
            nadir=result.nadir,
            depth=result.depth,
            derive=derived,
        )
    finally:
        result.image.close()


async def run_pano_preprocess(ctx: JobContext) -> dict[str, Any]:
    """Use the same slot, image guard, storage bounds and error reporting as pano_derive."""
    return await derive.run_media_job(ctx)
