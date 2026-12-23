"""Generate buyer-selectable room treatments. Never replace the source panorama."""

from __future__ import annotations

import io

from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants.limits import MAX_STAGING_SOURCE_BYTES
from app.core.database import get_bg_session_factory
from app.core.exceptions import ConflictException
from app.models.enums import AIJobType, SceneProvenance, TourStatus
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour_assets import SceneAssets, SceneVariant
from app.schemas.tour_builds import StageRoom
from app.services.r2 import get_object_store, keys
from app.services.tour.delivery import register_generated, snapshot, token_for
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.request_keys import identify_request
from app.services.tour.tours import get_tour
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import complete_job, enqueue_job, lock_runner_output


def changed() -> ConflictException:
    return ConflictException(
        detail="Select a processed 4096 px panorama on the latest draft.",
        error_code="STAGING_SOURCE_CHANGED",
    )


async def source(
    db: AsyncSession, tid: str, uid: int, body: StageRoom
) -> tuple[Tour, Scene, str, bool]:
    await get_owned_live_tour(db, tid, uid, lock=True)
    tour = await get_tour(db, tid, uid, include_scenes=True, lock=True)
    scene = next((s for s in tour.scenes if s.id == body.scene_id), None)
    if tour.status != TourStatus.draft or not scene or not scene.is_processed:
        raise changed()
    web = SceneAssets.model_validate(scene.assets or {}).web
    if not web or (web.width, web.height) != (4096, 2048):
        raise changed()
    media = await snapshot(db, tour, partial=True)
    item = media.get(token_for(web.url))
    if not item or item.get("levels") or item.get("worlds"):
        raise changed()
    return tour, scene, str(item["key"]), bool(item["private"])


async def submit(db: AsyncSession, tid: str, uid: int, body: StageRoom, request_key: str) -> str:
    receipt = await identify_request(db, uid, f"staging/{tid}", request_key, body)
    await get_owned_live_tour(db, tid, uid, lock=True)
    if receipt.resource_id:
        prior = await db.get(AIJob, receipt.resource_id)
        if not prior or prior.user_id != uid or prior.tour_id != tid:
            raise changed()
        return prior.id
    tour, scene, key, private = await source(db, tid, uid, body)
    await keys.ensure_tour_storage_prefix(db, tour)
    store = get_object_store()
    info = await store.head(store.private_bucket if private else store.public_bucket, key)
    if (
        not info
        or not info.etag
        or info.etag.startswith("W/")
        or info.size_bytes > MAX_STAGING_SOURCE_BYTES
    ):
        raise changed()
    job = await enqueue_job(
        db,
        user_id=uid,
        tour_id=tid,
        scene_id=scene.id,
        job_type=AIJobType.stage_room,
        payload={
            "body": body.model_dump(mode="json"),
            "key": key,
            "etag": info.etag,
            "revision": scene.updated_at.isoformat(),
        },
        commit=False,
    )
    receipt.bind(db, job.id)
    await db.commit()
    return job.id


async def process(ctx: JobContext) -> None:
    from app.services.tour_ai.staging_faces import stage

    if not ctx.tour_id:
        raise NonRetryableJobError("Missing tour")
    body = StageRoom.model_validate(ctx.payload["body"])
    store = get_object_store()
    factory = get_bg_session_factory()
    async with factory() as db:

        async def current() -> tuple[Tour, Scene, str, str]:
            if not ctx.tour_id:
                raise changed()
            await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
            tour, scene, key, private = await source(db, ctx.tour_id, ctx.user_id, body)
            bucket = store.private_bucket if private else store.public_bucket
            info = await store.head(bucket, key)
            if (
                not info
                or ctx.payload["key"] != key
                or ctx.payload["etag"] != info.etag
                or scene.updated_at.isoformat() != ctx.payload["revision"]
            ):
                raise changed()
            return tour, scene, bucket, key

        _, _, bucket, key = await current()
        await db.rollback()
        data = await store.get_bytes(
            bucket, key, max_bytes=MAX_STAGING_SOURCE_BYTES, if_match=ctx.payload["etag"]
        )

        async def guard() -> None:
            # Release the job and tour locks before each provider request.
            await current()
            await db.rollback()

        edited = await stage(data, body.mode, body.style, before_face=guard)
        with Image.open(io.BytesIO(edited), formats=["JPEG"]) as image:
            if image.size != (4096, 2048):
                raise NonRetryableJobError("Staging output dimensions changed")
            image.verify()
        tour, scene, _, _ = await current()
        dest = keys.job_key(tour.storage_prefix or "", ctx.job_id, "edited.jpg")
        await store.put_bytes(store.private_bucket, dest, edited, content_type="image/jpeg")
        variant = SceneVariant(
            key=f"{body.mode}-{body.style}",
            label=("Staged" if body.mode == "stage" else "Decluttered")
            + f" · {body.style} · AI edited",
            url=register_generated(tour, dest),
            provenance=SceneProvenance.ai_edited,
        )
        assets = SceneAssets.model_validate(scene.assets)
        assets.variants = [v for v in assets.variants if v.key != variant.key] + [variant]
        scene.assets = assets.model_dump(mode="json", exclude_none=True)
        await complete_job(
            db,
            ctx.job_id,
            ctx.worker_id,
            {"outputs": {"edited.jpg": dest}, "data": {"variant": variant.key}},
        )
