"""Protect a media write against replacement, cancellation and a lost worker lease."""

from __future__ import annotations

from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tours import AIJob, Scene
from app.schemas.stitch_v3 import CAPTURE_MODE, SceneUpdates
from app.schemas.tour_assets import CaptureMeta
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import AIJobLeaseLostError

_META = TypeAdapter(CaptureMeta)


class SceneImageReplacedError(NonRetryableJobError):
    """This attempt used a previous image."""


async def lock_media_job(db: AsyncSession, ctx: JobContext) -> AIJob:
    """Hold the job lock until the same transaction commits its output."""
    job = await db.scalar(
        select(AIJob)
        .where(AIJob.id == ctx.job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        job is None
        or job.status != "processing"
        or job.user_id != ctx.user_id
        or job.tour_id != ctx.tour_id
        or job.scene_id != ctx.scene_id
        or (job.locked_by and (job.locked_by != ctx.worker_id or job.attempts != ctx.attempt))
    ):
        raise AIJobLeaseLostError(ctx.job_id)
    return job


async def can_discard_revision(db: AsyncSession, ctx: JobContext) -> bool:
    """Exclude a new attempt while removing the failed attempt's stable object keys."""
    row = (
        await db.execute(
            select(AIJob.status, AIJob.attempts, AIJob.locked_by)
            .where(AIJob.id == ctx.job_id)
            .with_for_update()
        )
    ).one_or_none()
    # Cancellation or removal can interrupt a write without another worker.
    return row is None or (
        row.status != "completed"
        and row.attempts <= ctx.attempt
        and row.locked_by in (None, ctx.worker_id)
    )


def check_image(scene: Scene, expected: str | None, *, retry_url: str | None = None) -> None:
    if expected is not None and scene.image_url != expected and scene.image_url != retry_url:
        raise SceneImageReplacedError(
            "SCENE_IMAGE_REPLACED: The scene image was replaced during processing."
        )


# These describe the previous image. Owner extensions and view settings survive.
_IMAGE_FIELDS = frozenset(
    {
        "intake",
        "covered_yaw_deg",
        "covered_pitch_deg",
        "compass_heading_deg",
        "capture_session_id",
        "capture_mode",
        "room_id",
        "waypoint_id",
        "lens",
        "pose_source",
        "quality",
        "preprocess",
        "device",
        "extra",
        "gps",
        "exif",
    }
)


def apply_scene_updates(scene: Scene, raw: Any) -> dict[str, Any]:
    """Validate the merged object before modifying a persistent attribute."""
    if raw is None:
        return {}
    try:
        changes = SceneUpdates.model_validate(raw)
        previous = scene.capture_meta or {}
        phone = (
            changes.provenance == "phone_stitch"
            and (changes.capture_meta or {}).get("method") == "phone_stitch_v3"
        )
        if phone:
            CAPTURE_MODE.validate_python((changes.capture_meta or {}).get("capture_mode"))
            previous = {key: value for key, value in previous.items() if key not in _IMAGE_FIELDS}
        meta = _META.validate_python({**previous, **(changes.capture_meta or {})})
    except (TypeError, ValidationError) as exc:
        raise NonRetryableJobError(
            "SCENE_UPDATE_INVALID: Invalid scene updates or capture_meta over 16 KiB."
        ) from exc
    if phone and scene.scene_metadata:
        scene.scene_metadata = {
            k: v
            for k, v in scene.scene_metadata.items()
            if k not in ("gps", "exif", "compass_heading_deg")
        }
    if changes.capture_meta is not None:
        scene.capture_meta = meta
    if changes.provenance is not None:
        scene.provenance = changes.provenance
    if changes.heading_deg is not None:
        scene.heading_deg = changes.heading_deg
    return changes.assets.model_dump(mode="json", exclude_unset=True) if changes.assets else {}
