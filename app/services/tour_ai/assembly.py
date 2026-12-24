"""Build a tour from the owner's ready web images. Reserve once for each request key."""

from __future__ import annotations

import asyncio
import base64
import io
from collections.abc import Awaitable, Callable
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, SceneNotReadyError, TourNotFoundException
from app.models.enums import AIJobType
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour import TourAssembleRequest, merge_ai_scene_metadata
from app.schemas.tour_assets import PanoCoverage
from app.schemas.tour_pipeline import (
    AssemblyHotspots,
    AssemblyPlanModel,
    AssemblySkippedScene,
    TourAssemblyReport,
)
from app.services.r2 import ObjectStoreError, R2NotConfiguredError
from app.services.tour_ai.assembly_layout import apply_pose, valid_estimate, write_estimated_plan
from app.services.tour_ai.assembly_links import replace_links
from app.services.tour_ai.assembly_media import AssemblyMedia
from app.services.tour_ai.doorway_angles import coverage_of
from app.services.tour_ai.helpers import _download_image_as_base64, vision_image_url
from app.services.tour_ai.jobs import enqueue_job, lock_runner_output
from app.services.tour_ai.scene_analysis import analyze_room
from app.services.tour_ai.spatial import (
    analyze_panorama,
    assign_scene_ids,
    build_graph,
    refine_openings,
)
from app.services.tour_media.preprocess_ops import png16_to_depth
from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.pose import PosePanoInput, get_pose_provider


async def _inputs(
    db: AsyncSession, tour_id: str, skip_processing: bool
) -> tuple[list[Scene], list[AssemblySkippedScene]]:
    busy = (
        select(AIJob.id)
        .where(
            AIJob.tour_id == tour_id,
            AIJob.scene_id == Scene.id,
            AIJob.status.in_(("pending", "processing")),
            AIJob.job_type.in_(("pano_stitch_v3", "pano_preprocess", "pano_derive")),
        )
        .exists()
    )
    rows = await db.execute(
        select(Scene, busy)
        .where(Scene.tour_id == tour_id)
        .order_by(Scene.order_index, Scene.id)
        .execution_options(populate_existing=True)
    )
    ready = []
    skipped = []
    for scene, running in rows:
        if scene.image_url:
            ready.append(scene)
        else:
            skipped.append(
                AssemblySkippedScene(
                    scene_id=scene.id,
                    reason="processing"
                    if running
                    else "failed"
                    if scene.processing_error
                    else "not_ready",
                )
            )
    pending = [s.scene_id for s in skipped if s.reason == "processing"]
    if pending and not skip_processing:
        raise ConflictException(
            "Wait for the remaining images or skip them.",
            error_code="SCENES_PROCESSING",
            details={"scene_ids": pending},
        )
    if not ready:
        raise SceneNotReadyError()
    return ready, skipped


async def enqueue_assembly(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    data: TourAssembleRequest,
    *,
    idempotency_key: str | None = None,
) -> AIJob:
    """A retry replays the original job even if scene readiness has changed since submission."""
    from app.services.tour.helpers import get_owned_live_tour
    from app.services.tour.request_keys import identify_request

    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    identity = await identify_request(db, user_id, f"assembly:{tour_id}", idempotency_key, data)
    if identity.resource_id:
        previous = await db.scalar(
            select(AIJob)
            .where(
                AIJob.id == identity.resource_id,
                AIJob.user_id == user_id,
                AIJob.tour_id == tour_id,
                AIJob.job_type == AIJobType.generate_tour.value,
            )
            .execution_options(populate_existing=True)
        )
        if not previous:
            raise TourNotFoundException()
        return previous
    await _inputs(db, tour_id, data.skip_processing_scenes)
    options: dict[str, Any] = {**data.model_dump(mode="json"), "assembly": "v2"}
    job = await enqueue_job(
        db,
        user_id=user_id,
        tour_id=tour_id,
        job_type=AIJobType.generate_tour,
        payload={"user_id": user_id, "tour_id": tour_id, "options": options},
        commit=False,
    )
    identity.bind(db, job.id)
    await db.commit()
    await db.refresh(job)
    return job


def _pose_image(data: str) -> npt.NDArray[np.uint8]:
    with Image.open(io.BytesIO(base64.b64decode(data))) as image:
        if image.width * image.height > 4096 * 4096:
            raise ValueError("The scene needs a web-size image before analysis.")
        rgb = image.convert("RGB").resize((1024, 512), Image.Resampling.LANCZOS)
        return np.ascontiguousarray(np.asarray(rgb)[:, :, ::-1], dtype=np.uint8)


async def _depth(media: AssemblyMedia, url: object) -> npt.NDArray[np.float32] | None:
    if not isinstance(url, str):
        return None
    try:
        data = await media.read(url, depth=True)
        depth = await asyncio.to_thread(png16_to_depth, data)
        if depth.shape[1] > 1024:
            depth = np.asarray(
                cv2.resize(depth, (1024, 512), interpolation=cv2.INTER_NEAREST), dtype=np.float32
            )
        return depth
    except (ValueError, cv2.error, ObjectStoreError, R2NotConfiguredError):
        # Depth is optional. Analysis and doorway links still work without it.
        return None


async def doorway_analysis(
    provider: Any,
    image: str,
    mime: str,
    coverage: PanoCoverage | None = None,
) -> dict[str, Any]:
    """Resolve doorways without a filename or room title hint."""
    analysis = await analyze_panorama(provider, image, mime, filename_hint=None, coverage=coverage)
    # The second pass wraps a window around an entire sphere. A crop must
    # keep the measured fractions of the visible image instead.
    if analysis["openings"] and coverage is None:
        analysis["openings"] = await refine_openings(
            provider, image, analysis["room_type"], analysis["openings"]
        )
    return analysis


def make_doorway_graph(entries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    graph = assign_scene_ids([{**node, "key": key} for key, node in entries.items()])
    build_graph(graph)
    return graph


def _metadata(
    scene: Scene, analysis: dict[str, Any], options: dict[str, Any], reserved: set[str]
) -> None:
    category = analysis["room_type"]
    scene.scene_metadata = merge_ai_scene_metadata(scene.scene_metadata, {"room_type": category})
    if not scene.title and options.get("generate_titles", True):
        scene.title = analysis["suggested_title"]
    if (
        not scene.description
        and options.get("generate_descriptions")
        and analysis["suggested_description"]
    ):
        scene.description = analysis["suggested_description"]
    if not scene.room_key:
        candidate = category
        index = 1
        while candidate in reserved:
            index += 1
            candidate = f"{category}_{index}"
        scene.room_key = candidate
        reserved.add(candidate)


def _media_snapshot(scene: Scene) -> tuple[Any, ...]:
    assets = scene.assets or {}
    return (scene.image_url, vision_image_url(scene), assets.get("depth_url"), coverage_of(assets))


async def run_assembly_v2(
    db: AsyncSession,
    tour: Tour,
    provider: Any,
    options: dict[str, Any],
    progress: Callable[[int], Awaitable[Any]],
    *,
    job_id: str | None = None,
    created_ids: list[str] | None = None,
) -> TourAssemblyReport:
    """Do slow work before locking. A cancellation or image change invalidates the result."""
    from app.services.tour.helpers import get_owned_live_tour

    tour_id, owner = tour.id, tour.user_id
    scenes, skipped = await _inputs(db, tour_id, options.get("skip_processing_scenes", False))
    snapshot = {scene.id: _media_snapshot(scene) for scene in scenes}
    checked = options.get("checked_images")
    if checked is not None and (
        skipped
        or list(snapshot) != list(checked)
        or {sid: fields[:2] for sid, fields in snapshot.items()}
        != {sid: (url, url) for sid, url in checked.items()}
    ):
        raise ConflictException("The uploaded scenes changed. Start assembly again.")
    apply = options.get("apply_to_scenes", True)
    # Direct assembly takes hotspots. The compatibility form instead offers
    # spatial doorway links or the older "next scene" suggestion.
    spatial = bool(options.get("spatial", True))
    requested = options.get("hotspots", spatial or options.get("suggest_hotspots", False))
    do_links = bool(apply and requested and len(scenes) > 1)
    do_plan = apply and options.get("plan", True)
    provider_pose = get_pose_provider() if apply and options.get("positions", True) else None
    if any((s.assets or {}).get("coverage") for s in scenes):
        # Pose model inputs must span the whole sphere.
        provider_pose = None
    media = await AssemblyMedia.for_tour(db, tour)
    await progress(8)
    images = []
    depths = {}
    metadata = {}
    openings = {}
    for index, scene in enumerate(scenes):
        web, mime = await media.vision(snapshot[scene.id][1], _download_image_as_base64)
        metadata[scene.id] = await analyze_room(provider, web, mime, options.get("language"))
        depth = await _depth(media, snapshot[scene.id][2]) if (provider_pose or do_plan) else None
        if depth is not None:
            depths[scene.id] = depth
        if provider_pose:
            images.append(PosePanoInput(scene.id, await asyncio.to_thread(_pose_image, web), depth))
        elif do_links and spatial:
            openings[scene.id] = await doorway_analysis(
                provider, web, mime, coverage_of(scene.assets)
            )
        await progress(8 + int(60 * (index + 1) / len(scenes)))

    estimate = None
    if provider_pose:
        try:
            estimate = await asyncio.to_thread(provider_pose.estimate, images)
        except ProviderUnavailableError:
            pass
    graph = None
    if do_links and spatial and not valid_estimate(estimate, list(snapshot)):
        for scene in scenes:
            if scene.id not in openings:
                web, mime = await media.vision(snapshot[scene.id][1], _download_image_as_base64)
                openings[scene.id] = await doorway_analysis(
                    provider, web, mime, coverage_of(scene.assets)
                )
        graph = make_doorway_graph(openings)
    await progress(85)

    if job_id:
        await lock_runner_output(db, job_id, owner, tour_id)
    if checked is not None:
        from app.services.tour_media.form_intake import locked_form_tour

        locked, _ = await locked_form_tour(
            db, tour_id, owner, options["preprocess_ids"], expected=checked
        )
    else:
        locked = await get_owned_live_tour(db, tour_id, owner, lock=True)
    if media.generated:
        await db.refresh(locked, attribute_names=["generated_media"])
        current_keys = locked.generated_media or {}
        if any(
            media.generated.get(url) != current_keys.get(url)
            for _, web, depth, _ in snapshot.values()
            for url in (web, depth)
            if isinstance(url, str)
        ):
            raise ConflictException(
                "A scene changed during assembly.", error_code="SCENE_IMAGE_REPLACED"
            )
    rows = list(
        await db.scalars(
            select(Scene)
            .where(Scene.tour_id == tour_id)
            .order_by(Scene.order_index, Scene.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    current = [s for s in rows if s.id in snapshot]
    if {s.id: _media_snapshot(s) for s in current} != snapshot:
        raise ConflictException(
            "A scene changed during assembly.", error_code="SCENE_IMAGE_REPLACED"
        )
    if apply:
        reserved = {s.room_key for s in rows if s.room_key}
        for scene in current:
            _metadata(scene, metadata[scene.id], options, reserved)
    positions = apply_pose(current, estimate, depths)
    hotspots = AssemblyHotspots(source="none")
    if do_links:
        hotspots = await replace_links(
            db,
            current,
            graph,
            replace=options.get("replace_ai_hotspots", True),
            sequential=not spatial,
            created_ids=created_ids if created_ids is not None else [],
        )
    model = (
        await write_estimated_plan(db, tour_id, current, depths)
        if do_plan
        else AssemblyPlanModel(status="not_run", reason="Plan disabled.")
    )
    return TourAssemblyReport(
        scenes=len(current),
        room_types={k: v["room_type"] for k, v in metadata.items()},
        skipped_scenes=skipped,
        positions=positions,
        hotspots=hotspots,
        plan_model=model,
    )
