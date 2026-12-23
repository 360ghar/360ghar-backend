"""CPU worker entry points. Write the deliverables and terminal state atomically."""

from __future__ import annotations

from app.core.database import get_bg_session_factory
from app.models.tours import AIJob
from app.schemas.tour_builds import Massing, ParsePlan
from app.services.r2 import get_object_store, keys
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import complete_job, lock_runner_output


async def building_massing(ctx: JobContext) -> None:
    from app.services.tour_ai import builds, massing

    if not ctx.tour_id:
        raise NonRetryableJobError("Missing tour")
    params = ctx.payload["params"]
    body = Massing.model_validate({k: params[k] for k in Massing.model_fields})
    try:
        data = await massing.build(body)
    except ValueError as exc:
        raise NonRetryableJobError("Check the footprint or draw the building outline.") from exc
    factory = get_bg_session_factory()
    async with factory() as db:
        await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
        job = await db.get(AIJob, ctx.job_id)
        tour = await get_owned_live_tour(db, ctx.tour_id, ctx.user_id, lock=True)
        if not tour.storage_prefix or not job:
            raise NonRetryableJobError("Missing job or storage")
        key = keys.job_key(tour.storage_prefix, ctx.job_id, "world.glb")
        store = get_object_store()
        await store.put_bytes(store.private_bucket, key, data, content_type="model/gltf-binary")
        result = {
            "outputs": {"world.glb": key},
            "data": {
                "attribution": "© OpenStreetMap contributors"
                if not body.footprint
                else "Owner outline"
            },
        }
        try:
            await builds.validate_output_objects(job.payload or {}, result)
        except ValueError as exc:
            raise NonRetryableJobError("Invalid massing output") from exc
        await builds.materialize(db, job, result)
        await complete_job(db, ctx.job_id, ctx.worker_id, result)
        return None


async def floorplan_parse(ctx: JobContext) -> None:
    from app.services.tour_ai.parse_plan import parse

    if not ctx.tour_id:
        raise NonRetryableJobError("Missing tour")
    factory = get_bg_session_factory()
    async with factory() as db:
        await parse(
            db, ctx.tour_id, ctx.user_id, ParsePlan.model_validate(ctx.payload["request"]), ctx
        )
        return None
