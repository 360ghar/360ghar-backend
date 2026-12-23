"""Attach one confirmed panorama at a time. A failed item cannot roll back its neighbours."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BaseAPIException, ValidationException
from app.models.enums import TourLocationSource, TourUploadKind
from app.models.tours import AIJob, Scene
from app.schemas.tour import AIJobBase, SceneFromUpload
from app.schemas.tour import Scene as SceneResponse
from app.schemas.tour_assets import AssetOriginal, CaptureMeta, SceneAssets
from app.schemas.tour_intake import (
    SceneBatchDeriveResponse,
    SceneBatchError,
    SceneBatchFromUpload,
    SceneBatchItem,
)
from app.schemas.tour_pipeline import ScenePreprocessOptions
from app.services.r2 import ObjectInfo, ObjectNotFoundError, get_object_store
from app.services.r2.service import ObjectStoreError
from app.services.tour_media.intake import PROBE_BYTES, HeaderProbe, IntakeError, probe_header
from app.services.tour_media.preprocess import enqueue_preprocess
from app.services.tour_media.uploads import (
    UploadNotInStorageError,
    get_owned_tour,
    require_stored_upload,
)

_META = TypeAdapter(CaptureMeta)


def _capture_meta(data: SceneFromUpload, probe: HeaderProbe) -> dict[str, Any]:
    meta = {"method": "upload", **(data.capture_meta or {})}
    for key in ("intake", "covered_yaw_deg", "covered_pitch_deg"):
        meta.pop(key, None)
    if probe.info:
        meta.update(probe.info.metadata())
        if probe.camera:
            meta["intake"]["camera"] = probe.camera
        if data.filename:
            meta["intake"]["filename"] = data.filename
    try:
        return _META.validate_python(meta)
    except ValidationError as exc:
        raise ValidationException(
            "The panorama metadata exceeds 16 KiB.", error_code="INVALID_CAPTURE_META"
        ) from exc


async def _previous(db: AsyncSession, tour_id: str, user_id: int, key: str) -> AIJob | None:
    """Only replay the original create job while this scene still uses this exact upload."""
    job: AIJob | None = await db.scalar(
        select(AIJob)
        .join(Scene, AIJob.scene_id == Scene.id)
        .where(
            AIJob.tour_id == tour_id,
            AIJob.user_id == user_id,
            Scene.tour_id == tour_id,
            AIJob.input_ref == key,
            AIJob.job_type.in_(["pano_derive", "pano_preprocess"]),
            Scene.assets["original"]["key"].as_string() == key,
        )
        .order_by(AIJob.created_at, AIJob.id)
        .limit(1)
    )
    return job


async def create_scene_from_upload(
    db: AsyncSession, *, tour_id: str, user_id: int, data: SceneFromUpload
) -> tuple[Scene, AIJob]:
    """Probe the private object, lock the live tour, then attach and queue in one transaction."""
    # Imported here: app.services.tour imports tour_ai, which imports tour_media.
    from app.services.tour import get_scene

    store = get_object_store()
    key = data.original_key
    tour = await get_owned_tour(db, tour_id, user_id)
    info = await require_stored_upload(store, tour, key, TourUploadKind.pano_original)
    try:
        head = await store.get_range(store.private_bucket, key, start=0, length=PROBE_BYTES)
        probe = await asyncio.to_thread(probe_header, head, data.filename)
    except ObjectNotFoundError as exc:
        raise UploadNotInStorageError() from exc
    except IntakeError as exc:
        raise ValidationException(exc.message, error_code=exc.code) from exc
    await get_owned_tour(db, tour_id, user_id, lock=True)
    # Serialize against abort and reject a replacement between the probe and the lock.
    current = await store.head(store.private_bucket, key)
    if current is None or (current.etag, current.size_bytes) != (info.etag, info.size_bytes):
        raise UploadNotInStorageError()
    existing = await _previous(db, tour_id, user_id, key)
    if existing and existing.scene_id:
        approved = (existing.payload or {}).get("original_etag")
        if approved and approved != current.etag:
            raise UploadNotInStorageError()
        scene = await get_scene(db, existing.scene_id, user_id)
        await db.commit()
        return scene, existing

    pending, job = await attach_panorama(
        db, tour_id=tour_id, user_id=user_id, data=data, probe=probe, info=info
    )
    scene_id = pending.id
    await db.commit()
    return await get_scene(db, scene_id, user_id), job


async def attach_panorama(
    db: AsyncSession,
    *,
    tour_id: str,
    user_id: int,
    data: SceneFromUpload,
    probe: HeaderProbe,
    info: ObjectInfo,
) -> tuple[Scene, AIJob]:
    """Add one private image. The caller owns the tour lock and commits the jobs together."""
    from app.services.tour.locations import record_location

    if not info.etag or info.etag.startswith("W/"):
        raise ValidationException(
            "Upload the panorama again to confirm its version.",
            error_code="PANORAMA_VERSION_MISSING",
        )
    meta = _capture_meta(data, probe)
    key = data.original_key
    gps = probe.gps
    if gps:
        await record_location(
            db,
            tour_id,
            source=TourLocationSource.exif,
            latitude=gps["latitude"],
            longitude=gps["longitude"],
            altitude_m=gps.get("altitude"),
        )
    max_order = await db.scalar(select(func.max(Scene.order_index)).where(Scene.tour_id == tour_id))
    scene_id = str(uuid4())
    pending = Scene(
        id=scene_id,
        tour_id=tour_id,
        title=data.title,
        description=data.description,
        image_url="",
        thumbnail_url=None,
        order_index=(-1 if max_order is None else max_order) + 1,
        is_processed=False,
        position_m=data.position_m.model_dump() if data.position_m else None,
        heading_deg=data.heading_deg,
        floor_index=data.floor_index,
        room_key=data.room_key,
        provenance=data.provenance,
        capture_meta=meta,
        scene_metadata={"gps": {k: gps[k] for k in ("latitude", "longitude")}} if gps else None,
        assets=SceneAssets(
            original=AssetOriginal(
                key=key, size_bytes=info.size_bytes, content_type=info.content_type
            )
        ).model_dump(mode="json"),
    )
    db.add(pending)
    await db.flush()
    job = await enqueue_preprocess(
        db,
        user_id=user_id,
        scene=pending,
        original_key=key,
        original_etag=info.etag,
        options=data.preprocess or ScenePreprocessOptions(),
        intake=probe.info.payload() if probe.info else None,
        commit=False,
    )
    return pending, job


async def create_scenes_from_uploads(
    db: AsyncSession, *, tour_id: str, user_id: int, data: SceneBatchFromUpload
) -> SceneBatchDeriveResponse:
    """Handle file errors per item. A missing tour or storage configuration fails the batch."""
    get_object_store()
    await get_owned_tour(db, tour_id, user_id)
    results = []
    for index, item in enumerate(data.items):
        result = SceneBatchItem(index=index, original_key=item.original_key)
        try:
            scene, job = await create_scene_from_upload(
                db, tour_id=tour_id, user_id=user_id, data=item
            )
            result.scene = SceneResponse.model_validate(scene)
            result.job = AIJobBase.model_validate(job)
        except BaseAPIException as exc:
            await db.rollback()
            result.error = SceneBatchError(code=exc.error_code, message=str(exc.detail))
        except (ObjectStoreError, BotoCoreError, ClientError, TimeoutError):
            await db.rollback()
            result.error = SceneBatchError(
                code="UPLOAD_READ_FAILED", message="Could not read the panorama. Retry this file."
            )
        results.append(result)
    response = SceneBatchDeriveResponse(items=results)
    if any(item.scene and item.scene.image_url for item in results):
        from app.services.tour.delivery import owner_page

        # Project the whole batch in one snapshot, including mixed retries.
        return (await owner_page(db, tour_id, user_id, [response]))[0]
    return response
