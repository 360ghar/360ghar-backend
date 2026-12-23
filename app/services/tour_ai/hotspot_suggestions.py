"""AI hotspot suggestion functions for tour operations.

Provides AI-powered hotspot placement suggestions for individual scenes
and entire tours, including navigation and information hotspot generation.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_bg_session_factory
from app.core.exceptions import BadRequestException, ForbiddenException, SceneNotReadyError
from app.core.logging import get_logger
from app.models.enums import AIJobType
from app.models.tours import AIJob, Scene
from app.schemas.tour import HotspotSuggestionDraft
from app.services.ai import AIMessage, AIProviderError, AIRole, VisionInput
from app.services.tour.helpers import get_owned_live_tour

from .assembly_media import AssemblyMedia
from .helpers import (
    _build_hotspot_suggestion_prompt,
    _complete_json_with_retry,
    _download_image_as_base64,
    _get_ai_provider_safe,
    ready_scenes,
    scene_is_ready,
    vision_image_url,
)
from .jobs import enqueue_job, update_job_status

logger = get_logger(__name__)


def _accepted_suggestions(
    raw_items: Any, source_scene_id: str, tour_scene_ids: set[str]
) -> list[dict[str, Any]]:
    """Keep the AI suggestions the apply path can store. Drop the rest, so no item fails later."""
    if not isinstance(raw_items, list):
        return []
    accepted: list[dict[str, Any]] = []
    for raw in raw_items:
        try:
            draft = HotspotSuggestionDraft.model_validate(
                raw,
                context={"scene_ids": tour_scene_ids, "source_scene_id": source_scene_id},
            )
        except ValidationError:
            logger.info("Dropped an invalid hotspot suggestion for scene %s", source_scene_id)
            continue
        accepted.append(
            {
                "id": str(uuid4()),
                "scene_id": source_scene_id,
                "type": draft.type,
                "position": {"yaw": draft.yaw, "pitch": draft.pitch},
                "target_scene_id": draft.target_scene_id,
                "suggested_title": draft.suggested_title,
                "reasoning": draft.reasoning,
                "confidence": draft.confidence,
            }
        )
    return accepted


async def suggest_scene_hotspots(db: AsyncSession, scene_id: str, user_id: int) -> AIJob:
    """Suggest hotspots for a scene using AI."""
    from app.services.tour import get_scene, get_scenes

    scene = await get_scene(db, scene_id, user_id)

    if scene.tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")
    if not scene_is_ready(scene):
        raise SceneNotReadyError()

    # Get all scenes in the tour for navigation suggestions
    await get_scenes(db, scene.tour_id, user_id)

    # The worker runs _run_hotspot_suggestions(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.suggest_hotspots,
        scene_id=scene_id,
        payload={"scene_id": scene_id, "tour_id": scene.tour_id},
    )


async def suggest_tour_hotspots(db: AsyncSession, tour_id: str, user_id: int) -> AIJob:
    """Suggest hotspots for all scenes in a tour using AI."""
    from app.services.tour import get_tour

    tour = await get_tour(db, tour_id, user_id, include_scenes=True)

    if tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    if len(ready_scenes(tour.scenes)) < 2:
        raise BadRequestException(
            detail="Tour needs at least 2 ready scenes for hotspot suggestions"
        )

    # The worker runs _run_tour_hotspot_suggestions(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.suggest_tour_hotspots,
        tour_id=tour_id,
        payload={"tour_id": tour_id},
    )


async def _run_hotspot_suggestions(job_id: str, scene_id: str, tour_id: str):
    """Generate hotspot suggestions for a scene.

    The worker calls it (queue handler). Creates its own database session.
    """

    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            job = await update_job_status(db, job_id, "processing", 10)

            tour = await get_owned_live_tour(db, tour_id, job.user_id)
            scene_result = await db.execute(
                select(Scene).where(Scene.id == scene_id, Scene.tour_id == tour.id)
            )
            scene = scene_result.scalar_one_or_none()
            if not scene:
                await update_job_status(db, job_id, "failed", error_message="Scene not found")
                await db.commit()
                return

            # Fetch all scenes in the tour
            scenes_result = await db.execute(
                select(Scene).where(Scene.tour_id == tour_id).order_by(Scene.order_index)
            )
            # Ready scenes only: a scene without an image is no link target yet.
            all_scenes = ready_scenes(scenes_result.scalars().all())

            provider = await _get_ai_provider_safe()

            # Download and encode image
            media = await AssemblyMedia.for_tour(db, tour)
            image_base64, mime_type = await media.vision(
                vision_image_url(scene), _download_image_as_base64
            )
            vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
            del image_base64

            await update_job_status(db, job_id, "processing", 30)

            # Build scene context
            other_scenes = [s for s in all_scenes if s.id != scene.id]
            scene_context = "\n".join(
                [
                    f"- {s.title or f'Scene {i + 1}'} (ID: {s.id})"
                    for i, s in enumerate(other_scenes)
                ]
            )

            system_prompt = _build_hotspot_suggestion_prompt(scene_context, full_format=True)

            messages = [
                AIMessage(role=AIRole.SYSTEM, content=system_prompt),
                AIMessage(
                    role=AIRole.USER, content="Suggest hotspot placements for this 360° panorama."
                ),
            ]

            await update_job_status(db, job_id, "processing", 60)

            result = await _complete_json_with_retry(provider, messages, vision_input)
            del vision_input

            # Process hotspots and add IDs
            hotspots = _accepted_suggestions(
                result.get("hotspots", []), scene.id, {s.id for s in all_scenes}
            )

            await update_job_status(db, job_id, "completed", 100, result={"hotspots": hotspots})
            await db.commit()
            logger.info("Hotspot suggestions completed for scene %s", scene_id)

        except AIProviderError as e:
            logger.error("AI provider error during hotspot suggestions: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
        except Exception as e:
            logger.error("Error during hotspot suggestions: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


async def _run_tour_hotspot_suggestions(job_id: str, tour_id: str):
    """Generate hotspot suggestions for all scenes in a tour.

    The worker calls it (queue handler). Creates its own database session.
    """

    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            job = await update_job_status(db, job_id, "processing", 5)
            tour = await get_owned_live_tour(db, tour_id, job.user_id)
            media = await AssemblyMedia.for_tour(db, tour)

            # Fetch scenes in this session
            scenes_result = await db.execute(
                select(Scene).where(Scene.tour_id == tour_id).order_by(Scene.order_index)
            )
            # Ready scenes only: a scene without an image waits for its derive job.
            scenes = ready_scenes(scenes_result.scalars().all())

            all_hotspots = []
            inspected = False

            for i, scene in enumerate(scenes):
                progress = int(5 + (90 * (i + 1) / len(scenes)))

                try:
                    provider = await _get_ai_provider_safe()

                    # Download and encode image
                    image_base64, mime_type = await media.vision(
                        vision_image_url(scene), _download_image_as_base64
                    )
                    vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
                    del image_base64

                    # Build scene context
                    other_scenes = [s for s in scenes if s.id != scene.id]
                    scene_context = "\n".join(
                        [
                            f"- {s.title or f'Scene {j + 1}'} (ID: {s.id})"
                            for j, s in enumerate(other_scenes)
                        ]
                    )

                    system_prompt = _build_hotspot_suggestion_prompt(
                        scene_context, full_format=False
                    )

                    messages = [
                        AIMessage(role=AIRole.SYSTEM, content=system_prompt),
                        AIMessage(
                            role=AIRole.USER,
                            content="Suggest hotspot placements for this 360° panorama.",
                        ),
                    ]

                    result = await _complete_json_with_retry(provider, messages, vision_input)
                    del vision_input

                    all_hotspots.extend(
                        _accepted_suggestions(
                            result.get("hotspots", []), scene.id, {s.id for s in scenes}
                        )
                    )

                    # An inspected scene can legitimately have no suggested links.
                    inspected = True
                except Exception as e:
                    logger.error(
                        "Error suggesting hotspots for scene %s: %s", scene.id, e, exc_info=True
                    )

                await update_job_status(db, job_id, "processing", progress)

            if not inspected:
                raise ValueError("No panorama could be inspected for hotspots.")
            await update_job_status(db, job_id, "completed", 100, result={"hotspots": all_hotspots})
            await db.commit()
            logger.info("Tour hotspot suggestions completed for tour %s", tour_id)

        except Exception as e:
            logger.error("Error during tour hotspot suggestions: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
