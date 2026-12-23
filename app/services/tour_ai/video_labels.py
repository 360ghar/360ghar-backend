"""Label only the generated rooms of this walkthrough. Preserve subsequent edits."""

from __future__ import annotations

import asyncio
import base64
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_bg_session_factory
from app.models.enums import AIJobType, HotspotType, TourStatus
from app.models.tours import Hotspot, Scene, Tour
from app.services.r2 import get_object_store, keys
from app.services.tour_ai.helpers import _get_ai_provider_safe
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import complete_job, enqueue_job, lock_runner_output
from app.services.tour_ai.parse_plan import clean_image
from app.services.tour_ai.scene_analysis import analyze_room


async def queue_labels(db: AsyncSession, tour: Tour, parent_id: str, scenes: list[Scene]) -> None:
    # The video build already paid for the room analysis.
    await enqueue_job(
        db,
        user_id=tour.user_id,
        tour_id=tour.id,
        job_type=AIJobType.analyze_scenes,
        charge=False,
        commit=False,
        payload={
            "video_parent": parent_id,
            "scenes": [scene.id for scene in scenes],
        },
    )


async def process(ctx: JobContext) -> None:
    store = get_object_store()
    factory = get_bg_session_factory()
    scene_ids = ctx.payload["scenes"]
    if not ctx.tour_id or not 1 <= len(scene_ids) <= 60:
        raise NonRetryableJobError("Missing video rooms")
    results: list[dict[str, Any]] = []
    provider = await _get_ai_provider_safe()
    async with factory() as db:

        async def current(i: int, sid: str) -> tuple[Scene, str] | None:
            if not ctx.tour_id:
                raise NonRetryableJobError("Missing tour")
            await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
            tour = await db.scalar(
                select(Tour)
                .where(
                    Tour.id == ctx.tour_id,
                    Tour.user_id == ctx.user_id,
                    Tour.status == TourStatus.draft,
                    Tour.deleted_at.is_(None),
                )
                .with_for_update()
            )
            if not tour or not tour.storage_prefix:
                raise NonRetryableJobError("Draft no longer available")
            scene = await db.scalar(
                select(Scene).where(Scene.tour_id == tour.id, Scene.id == sid).with_for_update()
            )
            key = keys.job_key(tour.storage_prefix, ctx.payload["video_parent"], f"web-{i}.jpg")
            if (
                not scene
                or scene.title != f"View {i + 1}"
                or scene.room_key != f"frame-{i}"
                or (tour.generated_media or {}).get(scene.image_url) != key
                or (scene.scene_metadata or {}).get("room_type")
            ):
                return None
            return scene, key

        for i, sid in enumerate(scene_ids):
            before = await current(i, sid)
            await db.rollback()
            if not before:
                continue
            raw = await store.get_bytes(store.private_bucket, before[1], max_bytes=32 * 1024**2)
            image = await asyncio.to_thread(clean_image, raw, "image/jpeg")
            allowed = await current(i, sid)
            await db.rollback()
            if not allowed:
                continue
            info = await analyze_room(provider, base64.b64encode(image).decode(), "image/jpeg")
            after = await current(i, sid)
            if not after:
                await db.rollback()
                continue
            scene = after[0]
            # Only use the controlled vocabulary. Never promote free-form model output to a link.
            category = info["room_type"]
            title = category.replace("_", " ").title() if category != "other" else scene.title
            await db.execute(
                update(Hotspot)
                .where(
                    Hotspot.scene_id.in_(scene_ids),
                    Hotspot.target_scene_id == sid,
                    Hotspot.type == HotspotType.navigation,
                    Hotspot.title == scene.title,
                )
                .values(title=title)
            )
            scene.title = title
            scene.scene_metadata = {**(scene.scene_metadata or {}), "room_type": category}
            results.append({"scene_id": sid, "room_type": category})
            await db.commit()
        await complete_job(db, ctx.job_id, ctx.worker_id, {"analysis": results})
