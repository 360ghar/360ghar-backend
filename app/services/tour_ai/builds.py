"""Create and finish versioned builds under the tour lock."""

from __future__ import annotations

import asyncio
import math
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, ValidationException
from app.models.enums import (
    AIJobType,
    HotspotAutoSource,
    HotspotType,
    SceneProvenance,
    TourStatus,
    TourUploadKind,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import PlanModel, TourWorld
from app.models.tours import AIJob, Hotspot, Scene, Tour
from app.schemas.tour_assets import PlanModelData, ScenePosition
from app.schemas.tour_builds import Build, BuildReceipt, Dollhouse, Massing
from app.services.compute.gpu import check_gpu_limits, get_gpu_backend, video_etag
from app.services.r2 import get_object_store, keys
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.request_keys import identify_request
from app.services.tour.worlds import MAX_WORLDS_PER_TOUR
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import enqueue_job, lock_runner_output
from app.services.tour_ai.metric_plan import layout, simple, validate_plan
from app.services.tour_media.uploads import require_stored_upload


async def _plan(db: AsyncSession, tour_id: str, body: Dollhouse) -> PlanModelData:
    saved = await db.scalar(
        select(PlanModel)
        .where(PlanModel.tour_id == tour_id, PlanModel.floor_index == body.floor_index)
        .with_for_update()
    )
    if not saved or not saved.verified or saved.updated_at != body.expected_updated_at:
        raise ConflictException(
            detail="Confirm the current plan first.", error_code="PLAN_MODEL_CHANGED"
        )
    try:
        return validate_plan(PlanModelData.model_validate(saved.plan))
    except ValueError as exc:
        raise ValidationException(
            detail="Correct the plan geometry before building.", error_code="PLAN_GEOMETRY_INVALID"
        ) from exc


async def start(
    db: AsyncSession, tour_id: str, user_id: int, body: Build, key: str
) -> BuildReceipt:
    identity = await identify_request(db, user_id, f"build/{tour_id}", key, body)
    tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)
    if identity.resource_id:
        existing = await db.get(TourWorld, identity.resource_id)
        if not existing or existing.tour_id != tour_id or not existing.job_id:
            raise ConflictException(detail="This build was removed.", error_code="BUILD_REMOVED")
        return BuildReceipt(world_id=existing.id, job_id=existing.job_id)
    if tour.status != TourStatus.draft:
        raise ConflictException(
            detail="Create a draft before building.", error_code="BUILD_NEEDS_DRAFT"
        )
    count = await db.scalar(select(func.count(TourWorld.id)).where(TourWorld.tour_id == tour_id))
    if (count or 0) >= MAX_WORLDS_PER_TOUR:
        raise ConflictException(detail="Too many worlds.", error_code="WORLD_LIMIT_REACHED")
    store = get_object_store()
    world_id = str(uuid4())
    params = body.model_dump(mode="json", exclude={"input_key"})
    params.update(build_version=1, world_id=world_id)
    inputs = []
    input_ref = None
    geo = None
    fmt = WorldFormat.glb
    sizes: list[int | None] = []
    outputs = {"world.glb": "model/gltf-binary"}
    if isinstance(body, Massing):
        if body.footprint:
            try:
                simple(body.footprint)
            except ValueError as exc:
                raise ValidationException(
                    detail="Draw a simple building outline.", error_code="INVALID_FOOTPRINT"
                ) from exc
        typ = AIJobType.building_massing
        provenance = WorldProvenance.map_data
        geo = {"lat": body.lat, "lng": body.lng}
    elif isinstance(body, Dollhouse):
        plan = await _plan(db, tour_id, body)
        typ = AIJobType.floorplan_build
        provenance = WorldProvenance.rendered_from_plan
        params["plan"] = plan.model_dump(mode="json", by_alias=True)
        check_gpu_limits(typ, params, [])
        try:
            params["cameras"] = layout(plan)[0]
        except ValueError as exc:
            raise ValidationException(detail=str(exc), error_code="PLAN_GEOMETRY_INVALID") from exc
        for i in range(len(plan.rooms)):
            outputs.update(
                {
                    f"room-{i}.jpg": "image/jpeg",
                    f"web-{i}.jpg": "image/jpeg",
                    f"depth-{i}.png": "image/png",
                }
            )
    else:
        info = await require_stored_upload(store, tour, body.input_key, TourUploadKind.video)
        version = video_etag(info.etag)
        if version is None:
            raise ConflictException(
                detail="Upload the video again before building.", error_code="VIDEO_VERSION_MISSING"
            )
        params["video_etag"] = version
        sizes = [info.size_bytes]
        typ = AIJobType.video_to_world
        provenance = WorldProvenance.video_capture
        fmt = WorldFormat.sog
        params["video_duration_s"] = body.duration_s
        input_ref = body.input_key
        inputs = [{"name": "video", "key": input_ref}]
        if body.lat is not None and body.lng is not None:
            geo = {"lat": body.lat, "lng": body.lng}
        outputs = {
            "world.sog": "application/octet-stream",
            "world.spz": "application/octet-stream",
            "world.glb": "model/gltf-binary",
        }
        if body.kind == "splat":
            outputs.update({f"web-{i}.jpg": "image/jpeg" for i in range(60)})
    if not isinstance(body, Massing):
        check_gpu_limits(typ, params, sizes)
        get_gpu_backend()
    await keys.ensure_tour_storage_prefix(db, tour)
    params["format"] = fmt.value
    payload = {
        "params": params,
        "inputs": inputs,
        "outputs": [{"name": name, "content_type": ct} for name, ct in outputs.items()],
    }
    job = await enqueue_job(
        db,
        user_id=user_id,
        job_type=typ,
        tour_id=tour_id,
        payload=payload,
        input_ref=input_ref,
        commit=False,
    )
    db.add(
        TourWorld(
            id=world_id,
            tour_id=tour_id,
            job_id=job.id,
            kind=WorldKind(body.kind),
            format=fmt,
            provenance=provenance,
            status=WorldStatus.pending,
            geo_anchor=geo,
        )
    )
    identity.bind(db, world_id)
    receipt = BuildReceipt(world_id=world_id, job_id=job.id)
    await db.commit()
    return receipt


async def validate_output_objects(payload: dict[str, Any], result: dict[str, Any]) -> None:
    """Probe already-authorized output keys with no dependency on database state."""
    types = {entry["name"]: entry["content_type"] for entry in payload["outputs"]}
    store = get_object_store()
    pool = asyncio.Semaphore(6)

    async def check(name: str, key: str) -> None:
        if name not in types:
            raise ValueError("Output key mismatch")
        async with pool:
            info = await store.head(store.private_bucket, key)
        limit = (512 if name.startswith("world.") else 96) * 1024**2
        if not info or not 0 < info.size_bytes <= limit or info.content_type != types[name]:
            raise ValueError("Missing or invalid output object")

    async with asyncio.timeout(15):
        await asyncio.gather(*(check(n, k) for n, k in result["outputs"].items()))


async def materialize(db: AsyncSession, job: AIJob, result: dict[str, Any]) -> None:
    """Commit checked outputs under fresh job and tour locks. No storage calls here."""
    from app.services.tour.delivery import register_generated

    params = (job.payload or {})["params"]
    tour = await db.scalar(
        select(Tour)
        .where(Tour.id == job.tour_id, Tour.user_id == job.user_id, Tour.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tour or tour.status != TourStatus.draft or not tour.storage_prefix:
        raise ValueError("Tour is no longer a draft")
    for name, key in result["outputs"].items():
        if key != keys.job_key(tour.storage_prefix, job.id, name):
            raise ValueError("Output key mismatch")
    world = await db.scalar(
        select(TourWorld)
        .where(
            TourWorld.id == params["world_id"],
            TourWorld.tour_id == tour.id,
            TourWorld.job_id == job.id,
        )
        .with_for_update()
    )
    if not world or world.status not in {WorldStatus.pending, WorldStatus.processing}:
        raise ValueError("World is no longer pending")
    urls = {name: register_generated(tour, key) for name, key in result["outputs"].items()}
    main = f"world.{world.format.value}"
    if main not in urls:
        raise ValueError("Missing world")
    world.url = urls[main]
    world.status = WorldStatus.ready
    if world.kind == WorldKind.massing:
        return
    cameras: list[dict[str, Any]] = []
    links: list[tuple[int, int, tuple[float, float]]] = []
    drawing = world.kind == WorldKind.dollhouse
    if drawing:
        try:
            plan = await _plan(
                db,
                tour.id,
                Dollhouse.model_validate({k: params[k] for k in Dollhouse.model_fields}),
            )
        except (ConflictException, ValidationException) as exc:
            raise ValueError("The reviewed plan has changed") from exc
        cameras, links = layout(plan)
    else:
        splats = result["data"].get("splat_count")
        if (
            not isinstance(splats, int)
            or not 1 <= splats <= 10_000_000
            or not {"world.spz", "world.glb"} <= urls.keys()
        ):
            raise ValueError("Invalid splat export")
        world.splat_count = splats
        if world.kind == WorldKind.exterior:
            return
        poses = result["data"].get("positions")
        if not isinstance(poses, list) or not 1 <= len(poses) <= 60:
            raise ValueError("Missing video poses")
        headings = result["data"].get("headings", [0.0] * len(poses))
        if (
            not isinstance(headings, list)
            or len(headings) != len(poses)
            or not all(isinstance(h, (int, float)) and math.isfinite(h) for h in headings)
        ):
            raise ValueError("Invalid video headings")
        for i, value in enumerate(poses):
            pos = ScenePosition.model_validate(value)
            cameras.append(
                {
                    "x": pos.x,
                    "y": pos.y,
                    # The splat faces -Z. The plan and scene navigation face +Z.
                    "z": -pos.z,
                    "estimated": True,
                    "key": f"frame-{i}",
                    "heading": headings[i] % 360,
                    "title": f"View {i + 1}",
                }
            )
            if i:
                links.append((i - 1, i, (pos.x, -pos.z)))
        proposal = result["data"].pop("layout", None)
        tracked = params["video_mode"] == "phone" and params.get("poses")
        metric = result["data"].get("metric_scale") is True
        if proposal is not None and not (tracked and metric):
            raise ValueError("A tracked layout requires aligned phone poses")
        if metric and params.get("poses") and "ranges_mm" in result["data"]:
            from sqlalchemy.dialects.postgresql import insert

            from app.models.enums import PlanSource
            from app.services.tour_ai.metric_plan import tracked_layout, video_plan

            estimate = video_plan(cameras, result["data"]["ranges_mm"])
            if proposal is not None:
                estimate = tracked_layout(proposal, params["poses"], cameras)
            if estimate:
                await db.execute(
                    insert(PlanModel)
                    .values(
                        id=str(uuid4()),
                        tour_id=tour.id,
                        floor_index=0,
                        verified=False,
                        source=PlanSource.video,
                        plan=estimate.model_dump(mode="json", by_alias=True),
                    )
                    .on_conflict_do_nothing(constraint="uq_plan_models_tour_floor")
                )
    last = await db.scalar(select(func.max(Scene.order_index)).where(Scene.tour_id == tour.id))
    offset = last + 1 if last is not None else 0
    scenes = []
    for i, cam in enumerate(cameras):
        web = urls.get(f"web-{i}.jpg")
        vr = urls.get(f"room-{i}.jpg")
        depth = urls.get(f"depth-{i}.png")
        if not web or (drawing and (not vr or not depth)):
            raise ValueError("Missing room deliverables")
        assets: dict[str, Any] = {"web": {"url": web, "width": 4096, "height": 2048}}
        if drawing:
            assets.update(vr={"url": vr, "width": 8192, "height": 4096}, depth_url=depth)
        scene = Scene(
            id=str(uuid4()),
            tour_id=tour.id,
            title=cam["title"],
            image_url=web,
            vr_url=vr,
            assets=assets,
            order_index=offset + i,
            room_key=cam["key"],
            position_m={k: cam[k] for k in ("x", "y", "z", "estimated")},
            floor_index=params.get("floor_index", 0),
            heading_deg=cam.get("heading", 0),
            provenance=SceneProvenance.rendered_from_plan
            if drawing
            else (
                SceneProvenance.video_keyframe
                if params["video_mode"] == "360"
                else SceneProvenance.ai_generated
            ),
            is_processed=True,
        )
        db.add(scene)
        scenes.append(scene)
    await db.flush()
    for a, b, door in links:
        for i, j in ((a, b), (b, a)):
            x, z = door if drawing else (cameras[j]["x"], cameras[j]["z"])
            yaw = math.degrees(math.atan2(x - cameras[i]["x"], z - cameras[i]["z"]))
            yaw = (yaw - cameras[i].get("heading", 0) + 180) % 360 - 180
            db.add(
                Hotspot(
                    scene_id=scenes[i].id,
                    target_scene_id=scenes[j].id,
                    type=HotspotType.navigation,
                    # Video links follow scene centres. A plan link stays on its doorway.
                    auto_source=None if drawing else HotspotAutoSource.geometry,
                    position={"yaw": yaw, "pitch": -10},
                    title=scenes[j].title,
                )
            )
    if not drawing:
        from app.services.tour_ai.video_labels import queue_labels

        await queue_labels(db, tour, job.id, scenes)


async def guard_dispatch(db: AsyncSession, ctx: JobContext, params: dict[str, Any]) -> None:
    """Recheck after signing storage URLs. Do not hold SQL locks across submission."""
    if not ctx.tour_id:
        raise NonRetryableJobError("Build lost its tour")
    await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
    live = await db.scalar(
        select(Tour.id)
        .where(
            Tour.id == ctx.tour_id,
            Tour.user_id == ctx.user_id,
            Tour.deleted_at.is_(None),
            Tour.status == TourStatus.draft,
        )
        .with_for_update()
    )
    pending = await db.scalar(
        select(TourWorld.id)
        .where(
            TourWorld.id == params["world_id"],
            TourWorld.tour_id == ctx.tour_id,
            TourWorld.job_id == ctx.job_id,
            TourWorld.status.in_([WorldStatus.pending, WorldStatus.processing]),
        )
        .with_for_update()
    )
    if not live or not pending:
        raise NonRetryableJobError("Build is no longer pending on the owner's draft")
    if ctx.job_type == AIJobType.floorplan_build:
        try:
            await _plan(
                db,
                ctx.tour_id,
                Dollhouse.model_validate({k: params[k] for k in Dollhouse.model_fields}),
            )
        except (ConflictException, ValidationException) as exc:
            raise NonRetryableJobError("Review the current drawing before rendering") from exc
