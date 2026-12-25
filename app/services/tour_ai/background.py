"""
Queued tour AI jobs and apply-suggestion functions for tour AI operations.

The public functions (``optimize_tour``,
``spatial_connect_existing_tour``) enqueue an ``ai_jobs`` row. The worker
process runs the matching ``_run_x`` runner (``app/services/tour_ai/handlers.py``)
with the row payload. The file also has the functions that apply AI suggestions
to scenes and hotspots.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.logging import get_logger
from app.models.enums import AIJobType, HotspotAutoSource, HotspotType
from app.models.tours import AIJob, Hotspot, Tour
from app.schemas.tour import Tour as TourResponse
from app.schemas.tour import ai_hotspot_position, merge_ai_scene_metadata
from app.services.ai import AIMessage, AIProviderError, AIRole, VisionInput

from .assembly_media import AssemblyMedia
from .doorway_angles import coverage_of, visible_marker
from .helpers import (
    _complete_json_with_retry,
    _download_image_as_base64,
    _ensure_navigation_hotspots,
    _get_ai_provider_safe,
    ready_scenes,
    vision_image_url,
)
from .jobs import (
    AIJobCancelledError,
    enqueue_job,
    get_ai_job,
    update_job_status,
)
from .spatial import analyze_and_build_scenes, graph_summary

logger = get_logger(__name__)


# ====================
# Apply Suggestions
# ====================


async def apply_hotspot_suggestions(
    db: AsyncSession,
    scene_id: str,
    user_id: int,
    suggestion_ids: list[str],
    job_id: str | None = None,
) -> list[Hotspot]:
    """Apply AI hotspot suggestions by creating hotspots."""
    from app.services.tour import create_hotspot, get_scene

    scene = await get_scene(db, scene_id, user_id)

    if scene.tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    # Get suggestions from job result if job_id provided
    hotspot_suggestions = []
    if job_id:
        job = await get_ai_job(db, job_id, user_id)
        if job.result and "hotspots" in job.result:
            hotspot_suggestions = job.result["hotspots"]

    # Filter to requested suggestions
    suggestions_to_apply = [s for s in hotspot_suggestions if s.get("id") in suggestion_ids]

    created_hotspots = []

    for suggestion in suggestions_to_apply:
        try:
            from app.models.enums import HotspotType as HT
            from app.schemas.tour import HotspotCreate, HotspotPosition

            hotspot_type = HT.navigation if suggestion.get("type") == "navigation" else HT.info
            position = suggestion.get("position", {})

            hotspot_data = HotspotCreate(
                type=hotspot_type,
                position=HotspotPosition(
                    yaw=position.get("yaw", 0), pitch=position.get("pitch", 0)
                ),
                target_scene_id=suggestion.get("target_scene_id"),
                title=suggestion.get("suggested_title"),
                description=suggestion.get("reasoning"),
            )

            hotspot = await create_hotspot(
                db, scene_id, user_id, hotspot_data, auto_source=HotspotAutoSource.llm
            )
            created_hotspots.append(hotspot)

        except Exception as e:
            logger.error("Error creating hotspot from suggestion: %s", e, exc_info=True)

    logger.info("Applied %s hotspot suggestions for scene %s", len(created_hotspots), scene_id)
    return created_hotspots


# ====================
# Tour Generation
# ====================


async def _run_tour_generation(
    job_id: str,
    tour_id: str,
    user_id: int,
    options: dict[str, Any],
) -> None:
    """Assemble the ready scenes of a tour. The worker calls it (queue handler).

    Creates its own database session.
    """
    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            await update_job_status(db, job_id, "processing", 5, result={"tour_id": tour_id})
            from app.schemas.tour import TourGenerationResult
            from app.services.tour import delivery, get_tour

            # The assembly worker also uses the scene analysis and media packages.
            from .assembly import run_assembly_v2

            tour = await get_tour(db, tour_id, user_id, include_scenes=True)
            if tour.user_id != user_id:
                raise ForbiddenException(detail="Only the owner can assemble a tour.")
            provider = await _get_ai_provider_safe()

            async def report_progress(percent: int) -> None:
                await update_job_status(db, job_id, "processing", percent)

            created_hotspots: list[str] = []
            report = await run_assembly_v2(
                db,
                tour,
                provider,
                options,
                report_progress,
                job_id=job_id,
                created_ids=created_hotspots,
            )
            # The job lock is held until the result is stored.
            await db.flush()
            db.expire_all()

            # Re-fetch tour so hotspot counts reflect newly created hotspots.
            tour = await get_tour(db, tour_id, user_id, include_scenes=True)
            scenes_summary = [
                {
                    "id": s.id,
                    "title": s.title,
                    "description": s.description,
                    "image_url": s.image_url,
                    "thumbnail_url": s.thumbnail_url,
                    "hotspot_count": len(s.hotspots or []),
                }
                for s in (tour.scenes or [])
            ]

            # Job reads and websocket updates use the same completed result.
            # Store only the protected owner view of private delivery fields.
            completed = TourGenerationResult.model_validate(
                {
                    "tour_id": tour_id,
                    "tour": TourResponse.model_validate(tour),
                    "created_hotspots": created_hotspots,
                    "scenes": scenes_summary,
                    "assembly": report,
                }
            )
            if tour.generated_media or settings.TOUR_MEDIA_ORIGIN_LOCKED:
                completed = delivery.projection(
                    completed,
                    delivery.preview_base(tour, "owner"),
                    await delivery.snapshot(db, tour, partial=True),
                    owner=True,
                )
            await update_job_status(
                db, job_id, "completed", 100, result=completed.model_dump(mode="json")
            )
            await db.commit()
            logger.info("Tour generation completed for tour %s", tour_id)

        except AIJobCancelledError:
            await db.rollback()
            raise
        except AIProviderError as e:
            await db.rollback()
            logger.error("AI provider error during tour generation: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
        except Exception as e:
            await db.rollback()
            logger.error("Error during tour generation: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


async def _apply_spatial_navigation(
    db: AsyncSession,
    tour: Tour,
    provider: Any,
    apply_to_scenes: bool = True,
    downloaded_panoramas: dict[str, tuple[str, str]] | None = None,
    relink_job_id: str | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Build Matterport-style spatial navigation hotspots for a tour.

    Downloads each scene's panorama (or reuses pre-downloaded ones), runs the
    spatial pipeline (``analyze_and_build_scenes``), maps the plan's room-typed
    scene ids back to this tour's real Scene rows, and creates navigation Hotspot
    rows positioned on the detected doorways. Also fills missing scene
    titles/initial views.

    Does NOT commit — the caller is responsible for committing the session.

    Returns the ids of created hotspots.
    """
    from uuid import uuid4

    scenes = sorted(ready_scenes(tour.scenes), key=lambda s: s.order_index)
    if len(scenes) < 2:
        return [], {}

    media = await AssemblyMedia.for_tour(db, tour)
    panoramas: list[dict[str, Any]] = []
    for scene in scenes:
        cached = (downloaded_panoramas or {}).get(scene.id)
        if cached:
            image_base64, mime_type = cached
        else:
            try:
                image_base64, mime_type = await media.vision(
                    vision_image_url(scene), _download_image_as_base64
                )
            except Exception as exc:  # noqa: BLE001 - skip unreadable image, keep the rest
                logger.warning("spatial: could not download %s: %s", scene.image_url, exc)
                continue
        panoramas.append(
            {
                "key": scene.id,
                "image_base64": image_base64,
                "mime_type": mime_type,
                "image_url": vision_image_url(scene),
                "filename_hint": scene.title or None,
                "coverage": coverage_of(scene.assets),
            }
        )

    if len(panoramas) < 2:
        if relink_job_id:
            raise ValueError("Spatial linking needs at least two readable panoramas.")
        logger.warning("spatial: fewer than 2 readable panoramas; skipping spatial linking")
        return [], {}

    graph_scenes = await analyze_and_build_scenes(panoramas, provider)
    summary = graph_summary(graph_scenes)
    if relink_job_id and graph_scenes:
        from .assembly_links import prepare_spatial_relink

        processed = {n["key"] for n in graph_scenes}
        await prepare_spatial_relink(
            db,
            relink_job_id,
            tour.id,
            tour.user_id,
            {s.id: vision_image_url(s) for s in scenes if s.id in processed},
        )

    # Map plan scene id -> real DB scene id via the preserved key.
    plan_to_db = {gs["id"]: gs["key"] for gs in graph_scenes}
    db_scene_by_id = {s.id: s for s in scenes}

    created_ids: list[str] = []
    for gs in graph_scenes:
        db_scene = db_scene_by_id.get(gs["key"])
        if db_scene is None:
            continue

        # Fill title, description, room type, and initial view from the analysis.
        if apply_to_scenes:
            if gs.get("title"):
                db_scene.title = gs["title"]
            if gs.get("description"):
                db_scene.description = gs["description"]
            updates: dict[str, Any] = {"room_type": gs.get("room_type")}
            if "initial_view" not in (db_scene.scene_metadata or {}):
                updates["initial_view"] = {
                    "yaw": gs.get("facing_yaw", 0.0),
                    "pitch": 0,
                    "zoom": 50,
                }
            db_scene.scene_metadata = merge_ai_scene_metadata(db_scene.scene_metadata, updates)

        existing_targets = {
            h.target_scene_id for h in (db_scene.hotspots or []) if h.type == HotspotType.navigation
        }
        # order_index is server-owned: new hotspots go after the scene's last one.
        next_order = max((h.order_index or 0 for h in db_scene.hotspots or []), default=-1) + 1

        for hs in gs.get("hotspots", []):
            target_db_id = plan_to_db.get(hs["target_scene_id"])
            if not target_db_id or target_db_id in existing_targets:
                continue
            existing_targets.add(target_db_id)
            hotspot_id = str(uuid4())
            hs_position = hs.get("position") or {}
            hotspot = Hotspot(
                id=hotspot_id,
                scene_id=db_scene.id,
                type=HotspotType.navigation,
                position=visible_marker(
                    coverage_of(db_scene.assets), hs_position.get("yaw"), hs_position.get("pitch")
                ),
                target_scene_id=target_db_id,
                title=hs.get("title") or "Go here",
                description=None,
                icon=None,
                icon_name=None,
                icon_color=None,
                icon_size=40,
                content=None,
                custom_data={"auto_generated": True, "spatial": True},
                order_index=next_order,
                is_active=True,
                auto_source=HotspotAutoSource.llm,
            )
            next_order += 1
            db.add(hotspot)
            created_ids.append(hotspot_id)

    tour_settings = dict(tour.settings or {})
    tour_settings.setdefault("initial_scene_id", next((s.id for s in scenes), None))
    tour.settings = tour_settings

    logger.info("spatial: created %d navigation hotspots for tour %s", len(created_ids), tour.id)
    return created_ids, summary


async def _apply_spatial_tour_plan(
    db: AsyncSession,
    tour: Tour,
    provider: Any,
    apply_to_scenes: bool = True,
    fallback_title: str = "Virtual Tour",
    fallback_description: str | None = None,
    relink_job_id: str | None = None,
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    """Generate one tour.json-style plan and save it to the current DB tour."""
    from uuid import uuid4

    scenes = sorted(ready_scenes(tour.scenes), key=lambda s: s.order_index)
    if not scenes:
        return [], [], {}

    media = await AssemblyMedia.for_tour(db, tour)
    panoramas: list[dict[str, Any]] = []
    for scene in scenes:
        try:
            image_base64, mime_type = await media.vision(
                vision_image_url(scene), _download_image_as_base64
            )
        except Exception as exc:  # noqa: BLE001 - keep generation resilient
            logger.warning("spatial: could not download %s: %s", scene.image_url, exc)
            continue
        panoramas.append(
            {
                "key": scene.id,
                "image_base64": image_base64,
                "mime_type": mime_type,
                "image_url": vision_image_url(scene),
                "filename_hint": scene.title or scene.image_url,
            }
        )

    if len(panoramas) < 2:
        if relink_job_id:
            raise ValueError("Spatial linking needs at least two readable panoramas.")
        return [], [], {}

    # Sandbox-only tour plan generation: the plan is produced by the Gemini agent
    # running inside an isolated Daytona sandbox. There is deliberately no
    # in-process fallback — when the sandbox is unavailable the job fails with a
    # clear message instead of silently degrading.
    if not settings.USE_DAYTONA_SANDBOX:
        raise AIProviderError(
            "Daytona sandbox tour generation requires USE_DAYTONA_SANDBOX=True",
            provider="gemini",
        )
    if not settings.DAYTONA_API_KEY:
        raise AIProviderError(
            "DAYTONA_API_KEY is missing; cannot run sandbox tour generation",
            provider="gemini",
        )

    from .daytona_service import generate_tour_in_sandbox

    try:
        plan = await generate_tour_in_sandbox(
            images_base64=panoramas,
            title=fallback_title,
        )
    except AIProviderError:
        # Surface quota / auth / provider / sandbox failures cleanly to the job.
        raise
    except Exception as exc:  # noqa: BLE001 - structural/parse failures only
        logger.error(
            "spatial: Daytona sandbox planner failed: %s",
            exc,
            exc_info=True,
        )
        raise AIProviderError(
            f"Daytona sandbox tour planner failed to produce a valid tour.json plan: {exc}",
            provider="gemini",
        ) from exc

    db_scene_by_id = {s.id: s for s in scenes}
    plan_to_db: dict[str, str] = {}
    for planned_scene in plan.get("scenes", []):
        image_key = planned_scene.get("image_key")
        if image_key in db_scene_by_id:
            plan_to_db[planned_scene["id"]] = image_key

    if not plan_to_db:
        raise AIProviderError(
            "spatial: generated plan did not map to uploaded scenes "
            f"({len(plan.get('scenes', []))} planned scenes, {len(scenes)} uploaded)",
            provider="gemini",
        )

    if relink_job_id:
        from .assembly_links import prepare_spatial_relink

        await prepare_spatial_relink(
            db,
            relink_job_id,
            tour.id,
            tour.user_id,
            {s.id: vision_image_url(s) for s in scenes if s.id in plan_to_db.values()},
        )

    if plan.get("title") and (
        tour.title == fallback_title or tour.title.startswith("AI Generated Tour")
    ):
        tour.title = str(plan["title"])

    initial_plan_id = plan.get("initial_scene_id")
    initial_db_id = plan_to_db.get(initial_plan_id) if isinstance(initial_plan_id, str) else None
    tour_settings = dict(tour.settings or {})
    if initial_db_id:
        tour_settings["initial_scene_id"] = initial_db_id
    tour.settings = tour_settings

    created_ids: list[str] = []
    generated: list[dict[str, Any]] = []

    for planned_scene in plan.get("scenes", []):
        db_scene_id = plan_to_db.get(planned_scene.get("id"))
        db_scene = db_scene_by_id.get(db_scene_id or "")
        if db_scene is None:
            continue

        if apply_to_scenes:
            if planned_scene.get("title"):
                db_scene.title = planned_scene["title"]
            if planned_scene.get("description"):
                db_scene.description = planned_scene["description"]
            plan_metadata = planned_scene.get("metadata")
            updates = dict(plan_metadata) if isinstance(plan_metadata, dict) else {}
            updates["room_type"] = planned_scene.get("room_type")
            if planned_scene.get("caption"):
                updates["caption"] = planned_scene["caption"]
            if planned_scene.get("narration_script"):
                updates["narration_script"] = planned_scene["narration_script"]
            db_scene.scene_metadata = merge_ai_scene_metadata(db_scene.scene_metadata, updates)
            # order_index is server-owned. The plan does not reorder scenes.

        generated.append(
            {
                "scene_id": db_scene.id,
                "plan_scene_id": planned_scene.get("id"),
                "room_type": planned_scene.get("room_type"),
                "title": planned_scene.get("title"),
                "description": planned_scene.get("description"),
                "caption": planned_scene.get("caption"),
                "narration_script": planned_scene.get("narration_script"),
            }
        )

        existing_targets = {
            h.target_scene_id for h in (db_scene.hotspots or []) if h.type == HotspotType.navigation
        }
        # order_index is server-owned: new hotspots go after the scene's last one.
        next_order = max((h.order_index or 0 for h in db_scene.hotspots or []), default=-1) + 1
        for hotspot_plan in planned_scene.get("hotspots") or []:
            target_db_id = plan_to_db.get(hotspot_plan.get("target_scene_id"))
            if not target_db_id or target_db_id in existing_targets:
                continue
            existing_targets.add(target_db_id)
            position = hotspot_plan.get("position") or {}
            hotspot_id = str(uuid4())
            db.add(
                Hotspot(
                    id=hotspot_id,
                    scene_id=db_scene.id,
                    type=HotspotType.navigation,
                    position=ai_hotspot_position(
                        position.get("yaw", 0), position.get("pitch", -28)
                    ),
                    target_scene_id=target_db_id,
                    title=hotspot_plan.get("title") or "Go here",
                    description=None,
                    icon=None,
                    icon_name=None,
                    icon_color=None,
                    icon_size=40,
                    content=None,
                    custom_data={
                        **(hotspot_plan.get("custom_data") or {}),
                        "auto_generated": True,
                        "spatial": True,
                    },
                    order_index=next_order,
                    is_active=True,
                    auto_source=HotspotAutoSource.llm,
                )
            )
            next_order += 1
            created_ids.append(hotspot_id)

    plan_scenes = [
        {
            "id": planned_scene.get("id"),
            "room_type": planned_scene.get("room_type"),
            "openings": [],
            "hotspots": [
                {"target_scene_id": hotspot_plan.get("target_scene_id")}
                for hotspot_plan in (planned_scene.get("hotspots") or [])
                if isinstance(hotspot_plan, dict)
            ],
        }
        for planned_scene in plan.get("scenes", [])
        if planned_scene.get("id")
    ]
    summary = graph_summary(plan_scenes) if plan_scenes else {}

    logger.info("spatial: saved sandbox tour plan for %s (%d hotspots)", tour.id, len(created_ids))
    return created_ids, generated, summary


# ====================
# Tour Optimization
# ====================


async def optimize_tour(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    options: dict[str, Any] | None = None,
) -> AIJob:
    """Optimize an existing tour using AI."""
    from app.services.tour import get_tour

    tour = await get_tour(db, tour_id, user_id, include_scenes=True)

    if tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    if not ready_scenes(tour.scenes):
        raise BadRequestException(detail="Tour has no ready scenes to optimize")

    # The worker runs _run_tour_optimization(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.optimize_tour,
        tour_id=tour_id,
        payload={"tour_id": tour.id, "user_id": user_id, "options": options or {}},
    )


async def _run_tour_optimization(
    job_id: str,
    tour_id: str,
    user_id: int,
    options: dict[str, Any],
) -> None:
    """Run AI optimization for a tour. The worker calls it (queue handler).

    Creates its own database session.
    """
    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            await update_job_status(db, job_id, "processing", 5, result={"tour_id": tour_id})
            from app.services.tour import get_tour

            tour = await get_tour(db, tour_id, user_id, include_scenes=True)
            if tour.user_id != user_id:
                raise ForbiddenException(detail="Only the owner can optimize a tour.")
            media = await AssemblyMedia.for_tour(db, tour)
            provider = await _get_ai_provider_safe()

            # Ready scenes only: the download of an empty image_url would fail the job.
            scenes = ready_scenes(tour.scenes)
            total_scenes = len(scenes)
            suggestions: list[dict[str, Any]] = []
            update_titles = bool(options.get("update_titles"))
            update_descriptions = bool(options.get("update_descriptions"))
            language = options.get("language") or "English"
            # Spatial linking reuses downloaded panoramas only for the
            # in-process navigation path and only when at least two scenes exist.
            retain_panoramas = (
                bool(options.get("spatial"))
                and total_scenes >= 2
                and not settings.USE_DAYTONA_SANDBOX
            )
            downloaded_panoramas: dict[str, tuple[str, str]] = {}

            for index, scene in enumerate(scenes):
                progress = int(5 + (70 * (index + 1) / max(total_scenes, 1)))

                image_base64, mime_type = await media.vision(
                    vision_image_url(scene), _download_image_as_base64
                )
                if retain_panoramas:
                    downloaded_panoramas[scene.id] = (image_base64, mime_type)
                vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
                del image_base64

                system_prompt = f"""You are a virtual tour optimization assistant.
Analyze this panorama and suggest improvements. Respond in JSON:
{{
  "scene_id": "{scene.id}",
  "quality_score": 0-100,
  "quality_issues": ["list of issues"],
  "suggested_title": "Improved title in {language}",
  "suggested_description": "Improved description in {language}",
  "recommendations": ["list of optimization ideas"]
}}"""

                messages = [
                    AIMessage(role=AIRole.SYSTEM, content=system_prompt),
                    AIMessage(role=AIRole.USER, content="Optimize this tour scene."),
                ]

                result = await _complete_json_with_retry(provider, messages, vision_input)
                del vision_input
                suggestions.append(result)

                if update_titles and result.get("suggested_title"):
                    scene.title = result["suggested_title"]
                if update_descriptions and result.get("suggested_description"):
                    scene.description = result["suggested_description"]

                await update_job_status(db, job_id, "processing", progress)

            created_hotspots: list[str] = []
            # Null unless spatial linking runs, so the client can tell "no report"
            # from "linked nothing".
            spatial_summary: dict[str, Any] | None = None
            if options.get("spatial"):
                if settings.USE_DAYTONA_SANDBOX:
                    created_hotspots, _, spatial_summary = await _apply_spatial_tour_plan(
                        db,
                        tour,
                        provider,
                        apply_to_scenes=True,
                        fallback_title=tour.title,
                        fallback_description=tour.description,
                    )
                else:
                    created_hotspots, spatial_summary = await _apply_spatial_navigation(
                        db,
                        tour,
                        provider,
                        apply_to_scenes=True,
                        downloaded_panoramas=downloaded_panoramas,
                    )
            elif options.get("suggest_hotspots"):
                created = await _ensure_navigation_hotspots(db, tour)
                created_hotspots = [hotspot.id for hotspot in created]

            overview = {
                "scene_count": len(scenes),
                "missing_titles": sum(1 for scene in scenes if not scene.title),
                "missing_descriptions": sum(1 for scene in scenes if not scene.description),
                "hotspot_count": sum(len(scene.hotspots or []) for scene in scenes),
            }

            try:
                prompt = (
                    "Provide concise optimization recommendations for this tour summary in JSON: "
                    '{"recommendations": ["..."]}'
                )
                messages = [
                    AIMessage(role=AIRole.SYSTEM, content=prompt),
                    AIMessage(
                        role=AIRole.USER,
                        content=f"Tour summary: {overview}. Focus areas: {options.get('focus_areas')}.",
                    ),
                ]
                overview_result = await _complete_json_with_retry(provider, messages)
            except Exception as e:
                logger.warning("Failed to generate overview recommendations: %s", e)
                overview_result = {"recommendations": []}

            await db.commit()
            await update_job_status(
                db,
                job_id,
                "completed",
                100,
                result={
                    "tour_id": tour_id,
                    "overview": overview,
                    "overview_recommendations": overview_result.get("recommendations", []),
                    "scene_suggestions": suggestions,
                    "created_hotspots": created_hotspots,
                    "spatial_summary": spatial_summary,
                },
            )
            await db.commit()
            logger.info("Tour optimization completed for tour %s", tour_id)

        except AIProviderError as e:
            logger.error("AI provider error during tour optimization: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
        except Exception as e:
            logger.error("Error during tour optimization: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


# ====================
# Spatial Connect (re-run spatial pipeline on existing tour)
# ====================


async def spatial_connect_existing_tour(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
) -> AIJob:
    """Re-run the spatial AI pipeline on an existing tour.

    Deletes all previously auto-generated spatial hotspots, then re-runs the
    vision + graph pipeline to detect doorways and place fresh navigation hotspots.
    """
    from app.services.tour import get_tour

    tour = await get_tour(db, tour_id, user_id, include_scenes=True)

    if tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    # The worker runs _run_spatial_connect(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.spatial_connect,
        tour_id=tour_id,
        payload={"tour_id": tour_id, "user_id": user_id},
    )


async def _run_spatial_connect(
    job_id: str,
    tour_id: str,
    user_id: int,
) -> None:
    """Queue runner: delete spatial hotspots then rebuild via spatial pipeline."""

    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            await update_job_status(db, job_id, "processing", 5)

            from app.services.tour import get_tour

            tour = await get_tour(db, tour_id, user_id, include_scenes=True)
            if tour.user_id != user_id:
                raise ForbiddenException(detail="Only the owner can link a tour.")
            if len(ready_scenes(tour.scenes)) < 2:
                raise ValueError("Spatial linking needs at least two ready panoramas.")

            await update_job_status(db, job_id, "processing", 15)
            provider = await _get_ai_provider_safe()
            spatial_summary: dict[str, Any] = {}
            if settings.USE_DAYTONA_SANDBOX:
                created_ids, _, spatial_summary = await _apply_spatial_tour_plan(
                    db,
                    tour,
                    provider,
                    apply_to_scenes=True,
                    fallback_title=tour.title,
                    fallback_description=tour.description,
                    relink_job_id=job_id,
                )
            else:
                created_ids, spatial_summary = await _apply_spatial_navigation(
                    db, tour, provider, apply_to_scenes=True, relink_job_id=job_id
                )
            await update_job_status(
                db,
                job_id,
                "completed",
                100,
                result={
                    "tour_id": tour_id,
                    "hotspots_created": len(created_ids),
                    "spatial_summary": spatial_summary,
                },
            )
            await db.commit()
            logger.info(
                "Spatial connect completed for tour %s (%d hotspots)", tour_id, len(created_ids)
            )

        except AIJobCancelledError:
            await db.rollback()
            raise
        except Exception as e:
            await db.rollback()
            logger.error("Error during spatial connect for tour %s: %s", tour_id, e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
