"""Give each unfinished scene in a copy its own output and a durable job.

A copy may refer to its owner's original. It must never write to the source
prefix. Pending stitches have a stable key so the source purge can see the
reference even if the stitch has yet to write the file.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import AIJobType, TourUploadKind
from app.models.tours import AIJob, Scene, Tour
from app.services.r2 import keys
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import enqueue_job

_STITCH = AIJobType.pano_stitch_v3.value
_MEDIA = (_STITCH, AIJobType.pano_derive.value, AIJobType.pano_preprocess.value)
_SHARED_FIELDS = ("original_etag", "intake", "scene_updates", "options", "awaiting_stitch_job_id")


def stitch_original_key(prefix: str, job_id: str) -> str:
    return keys.upload_key(prefix, TourUploadKind.pano_original, job_id.replace("-", ""), "jpg")


async def queue_copy(
    db: AsyncSession, source: Scene, target: Scene, original: Tour, copy: Tour
) -> None:
    """Called with the source tour locked. Retain the worker's options on nested copies."""
    await keys.ensure_tour_storage_prefix(db, copy)
    prior = await db.scalar(
        select(AIJob)
        .where(
            AIJob.user_id == original.user_id,
            AIJob.tour_id == original.id,
            AIJob.scene_id == source.id,
            AIJob.job_type.in_(_MEDIA),
            AIJob.payload.is_not(None),
        )
        .order_by(AIJob.created_at.desc(), AIJob.id.desc())
        .limit(1)
    )
    payload: dict[str, Any] = {
        "scene_id": target.id,
        "expected_image_url": "",
        "copy_source_tour_id": original.id,
    }
    key = ((source.assets or {}).get("original") or {}).get("key")
    if prior and prior.job_type == _STITCH and original.storage_prefix:
        key = stitch_original_key(original.storage_prefix, prior.id)
        payload["awaiting_stitch_job_id"] = prior.id
    elif prior:
        previous = prior.payload or {}
        key = previous.get("original_key") or key
        payload.update({k: previous[k] for k in _SHARED_FIELDS if k in previous})
        payload["copy_source_tour_id"] = previous.get("copy_source_tour_id", original.id)
    parsed = keys.parse_upload_key(key) if isinstance(key, str) else None
    # Serialize with both the deferred scheduler and the purge's last
    # reference check. A deleted ancestor may only be inherited through a
    # reference that the still-live source actually holds, never a stale job.
    owner = (
        await db.execute(
            select(Tour.storage_prefix, Tour.deleted_at)
            .where(Tour.user_id == copy.user_id, Tour.id == payload["copy_source_tour_id"])
            .with_for_update()
        )
    ).one_or_none()
    attached = ((source.assets or {}).get("original") or {}).get("key")
    if (
        owner
        and owner.storage_prefix
        and parsed == (owner.storage_prefix, TourUploadKind.pano_original)
        and (owner.deleted_at is None or key == attached)
    ):
        payload["original_key"] = key
        target.assets = {"original": {"key": key}}
    else:
        # Keep legacy failures visible even when their input is no longer recoverable.
        target.assets = None
        key = None
    target.is_processed = False
    await enqueue_job(
        db,
        user_id=copy.user_id,
        tour_id=copy.id,
        scene_id=target.id,
        job_type=AIJobType.pano_derive,
        payload=payload,
        input_ref=key,
        charge=False,
        commit=False,
    )


async def resolve_copy(db: AsyncSession, ctx: JobContext) -> JobContext:
    """Validate the durable authorization and collect a completed stitch's quality block."""
    source_id = ctx.payload.get("copy_source_tour_id")
    if not source_id:
        return ctx
    key = ctx.payload.get("original_key")
    if not isinstance(key, str):
        raise NonRetryableJobError("SOURCE_UNAVAILABLE: The source scene has no panorama original.")
    # The source may have been soft deleted. A live copy holds its media reference.
    prefix = await db.scalar(
        select(Tour.storage_prefix).where(Tour.id == source_id, Tour.user_id == ctx.user_id)
    )
    permitted = await db.scalar(
        select(AIJob.id)
        .join(Scene, Scene.id == AIJob.scene_id)
        .where(
            AIJob.id == ctx.job_id,
            AIJob.scene_id == ctx.scene_id,
            AIJob.user_id == ctx.user_id,
            AIJob.tour_id == ctx.tour_id,
            AIJob.input_ref == key,
            AIJob.payload["copy_source_tour_id"].as_string() == source_id,
            Scene.tour_id == ctx.tour_id,
            Scene.assets["original"]["key"].as_string() == key,
        )
    )
    if (
        not prefix
        or not permitted
        or keys.parse_upload_key(key) != (prefix, TourUploadKind.pano_original)
    ):
        raise NonRetryableJobError("SOURCE_UNAVAILABLE: The copy cannot use this original.")
    dependency = ctx.payload.get("awaiting_stitch_job_id")
    if not dependency:
        return ctx
    parent = await db.scalar(
        select(AIJob).where(
            AIJob.id == dependency,
            AIJob.job_type == _STITCH,
            AIJob.user_id == ctx.user_id,
            AIJob.tour_id == source_id,
        )
    )
    if (
        not parent
        or parent.status != "completed"
        or (parent.result or {}).get("original_key") != key
    ):
        raise NonRetryableJobError(
            "SOURCE_STITCH_FAILED: The source stitch failed or was cancelled."
        )
    child = await db.scalar(
        select(AIJob).where(
            AIJob.id == (parent.result or {}).get("next_job_id"),
            AIJob.user_id == ctx.user_id,
            AIJob.input_ref == key,
            AIJob.tour_id == source_id,
        )
    )
    if not child:
        raise NonRetryableJobError(
            "SOURCE_STITCH_FAILED: The source output is no longer available."
        )
    fields = child.payload or {}
    return replace(
        ctx, payload={**ctx.payload, **{k: fields[k] for k in _SHARED_FIELDS if k in fields}}
    )
