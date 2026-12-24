"""Scene analysis and description generation for tour AI operations.

Provides AI-powered scene analysis (room type, quality scoring) and
description generation for individual scenes and entire tours.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_bg_session_factory
from app.core.exceptions import BadRequestException, ForbiddenException, SceneNotReadyError
from app.core.logging import get_logger
from app.models.enums import AIJobType
from app.models.tours import AIJob, Scene
from app.services.ai import AIMessage, AIProviderError, AIRole, VisionInput
from app.services.tour.helpers import get_owned_live_tour

from .assembly_media import AssemblyMedia
from .helpers import (
    SCENE_ANALYSIS_PROMPT,
    _complete_json_with_retry,
    _download_image_as_base64,
    _get_ai_provider_safe,
    ready_scenes,
    scene_is_ready,
    vision_image_url,
)
from .jobs import enqueue_job, update_job_status

logger = get_logger(__name__)


# ====================
# Scene Analysis
# ====================


async def analyze_scene(db: AsyncSession, scene_id: str, user_id: int) -> AIJob:
    """Analyze a single scene using AI."""
    from app.services.tour import get_scene

    scene = await get_scene(db, scene_id, user_id)

    if scene.tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")
    if not scene_is_ready(scene):
        raise SceneNotReadyError()

    # The worker runs _run_scene_analysis(job.id, **payload). The payload holds IDs, not ORM objects.
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.analyze_scene,
        scene_id=scene_id,
        payload={"scene_id": scene_id, "image_url": vision_image_url(scene)},
    )


async def analyze_tour_scenes(db: AsyncSession, tour_id: str, user_id: int) -> AIJob:
    """Analyze all scenes in a tour using AI."""
    from app.services.tour import get_tour

    tour = await get_tour(db, tour_id, user_id, include_scenes=True)

    if tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    if not ready_scenes(tour.scenes):
        raise BadRequestException(detail="Tour has no ready scenes to analyze")

    # The worker runs _run_tour_analysis(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.analyze_scenes,
        tour_id=tour_id,
        payload={"tour_id": tour_id},
    )


async def _queued_image(
    db: AsyncSession, job: AIJob, scene_id: str, image_url: str
) -> tuple[str, str]:
    """Only process the same web rendition queued by the live tour's owner."""
    scene = await db.get(Scene, scene_id)
    if (
        not scene
        or scene.id != job.scene_id
        or not image_url
        or vision_image_url(scene) != image_url
    ):
        raise ValueError("The scene changed. Start a new analysis.")
    tour = await get_owned_live_tour(db, scene.tour_id, job.user_id)
    media = await AssemblyMedia.for_tour(db, tour)
    return await media.vision(image_url, _download_image_as_base64)


async def _run_scene_analysis(job_id: str, scene_id: str, image_url: str):
    """Run AI analysis on a single scene.

    The worker calls it (queue handler). Creates its own database session.
    """

    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            job = await update_job_status(db, job_id, "processing", 10)

            provider = await _get_ai_provider_safe()

            # Download and encode image
            image_base64, mime_type = await _queued_image(db, job, scene_id, image_url)
            vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
            del image_base64

            await update_job_status(db, job_id, "processing", 30)

            messages = [
                AIMessage(role=AIRole.SYSTEM, content=SCENE_ANALYSIS_PROMPT),
                AIMessage(role=AIRole.USER, content="Analyze this 360° panorama image."),
            ]

            await update_job_status(db, job_id, "processing", 50)

            # Use retry wrapper for AI call
            result = await _complete_json_with_retry(provider, messages, vision_input)
            del vision_input

            # Add scene_id to result
            result["scene_id"] = scene_id

            await update_job_status(db, job_id, "completed", 100, result={"analysis": [result]})
            await db.commit()
            logger.info("Scene analysis completed for scene %s", scene_id)

        except AIProviderError as e:
            logger.error(
                "AI provider error during scene analysis after retries: %s", e, exc_info=True
            )
            await update_job_status(
                db, job_id, "failed", error_message=str(e), increment_retry=True
            )
            await db.commit()
        except Exception as e:
            logger.error("Error during scene analysis: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


async def _run_tour_analysis(job_id: str, tour_id: str):
    """Run AI analysis on all scenes in a tour.

    The worker calls it (queue handler). Creates its own database session.
    """

    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            job = await update_job_status(db, job_id, "processing", 5)
            tour = await get_owned_live_tour(db, tour_id, job.user_id)
            media = await AssemblyMedia.for_tour(db, tour)

            # Fetch scenes
            scenes_result = await db.execute(
                select(Scene).where(Scene.tour_id == tour_id).order_by(Scene.order_index)
            )
            # Ready scenes only: a scene without an image waits for its derive job.
            scenes = ready_scenes(scenes_result.scalars().all())

            provider = await _get_ai_provider_safe()

            total_scenes = len(scenes)
            analysis_results = []

            for i, scene in enumerate(scenes):
                progress = int(5 + (90 * (i + 1) / total_scenes))

                try:
                    # Download and encode image
                    image_base64, mime_type = await media.vision(
                        vision_image_url(scene), _download_image_as_base64
                    )
                    vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
                    del image_base64

                    messages = [
                        AIMessage(role=AIRole.SYSTEM, content=SCENE_ANALYSIS_PROMPT),
                        AIMessage(role=AIRole.USER, content="Analyze this 360° panorama image."),
                    ]

                    result = await _complete_json_with_retry(provider, messages, vision_input)
                    del vision_input
                    result["scene_id"] = scene.id
                    analysis_results.append(result)

                except Exception as e:
                    logger.error("Error analyzing scene %s: %s", scene.id, e, exc_info=True)
                    analysis_results.append({"scene_id": scene.id, "error": str(e)})

                await update_job_status(db, job_id, "processing", progress)

            if not any("error" not in result for result in analysis_results):
                raise ValueError("No panorama could be analyzed.")
            await update_job_status(
                db, job_id, "completed", 100, result={"analysis": analysis_results}
            )
            await db.commit()
            logger.info("Tour analysis completed for tour %s", tour_id)

        except Exception as e:
            logger.error("Error during tour analysis: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


# ====================
# Description Generation
# ====================


async def generate_scene_description(
    db: AsyncSession, scene_id: str, user_id: int, options: dict[str, Any] | None = None
) -> AIJob:
    """Generate AI description for a scene."""
    from app.services.tour import get_scene

    scene = await get_scene(db, scene_id, user_id)

    if scene.tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")
    if not scene_is_ready(scene):
        raise SceneNotReadyError()

    # The worker runs _run_description_generation(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.generate_description,
        scene_id=scene_id,
        payload={
            "scene_id": scene_id,
            "image_url": vision_image_url(scene),
            "options": options or {},
        },
    )


async def generate_tour_descriptions(
    db: AsyncSession, tour_id: str, user_id: int, options: dict[str, Any] | None = None
) -> AIJob:
    """Generate AI descriptions for all scenes in a tour."""
    from app.services.tour import get_tour

    tour = await get_tour(db, tour_id, user_id, include_scenes=True)

    if tour.user_id != user_id:
        raise ForbiddenException(detail="Access denied")

    if not ready_scenes(tour.scenes):
        raise BadRequestException(detail="Tour has no ready scenes")

    # The worker runs _run_tour_description_generation(job.id, **payload).
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.generate_descriptions,
        tour_id=tour_id,
        payload={"tour_id": tour_id, "options": options or {}},
    )


async def _run_description_generation(
    job_id: str, scene_id: str, image_url: str, options: dict[str, Any]
):
    """Generate description for a scene.

    The worker calls it (queue handler). Creates its own database session.
    """
    session_factory = get_bg_session_factory()
    async with session_factory() as db:
        try:
            job = await update_job_status(db, job_id, "processing", 10)

            provider = await _get_ai_provider_safe()

            # Download and encode image
            image_base64, mime_type = await _queued_image(db, job, scene_id, image_url)
            vision_input = VisionInput(image_base64=image_base64, mime_type=mime_type)
            del image_base64

            await update_job_status(db, job_id, "processing", 30)

            # Build prompt based on options
            tone = options.get("tone", "professional")
            length = options.get("length", "medium")
            include_features = options.get("include_features", True)
            target_audience = options.get("target_audience", "home buyers")

            length_guide = {
                "short": "1-2 sentences",
                "medium": "2-4 sentences",
                "long": "4-6 sentences",
            }

            system_prompt = f"""You are a professional real estate copywriter.
Write a compelling description for this room/space in a {tone} tone.
Target audience: {target_audience}
Length: {length_guide.get(length, "2-4 sentences")}
{"Include specific features you observe." if include_features else "Focus on the atmosphere and feel."}

Respond in JSON format:
{{
    "description": "your description here"
}}"""

            messages = [
                AIMessage(role=AIRole.SYSTEM, content=system_prompt),
                AIMessage(role=AIRole.USER, content="Write a description for this 360° panorama."),
            ]

            await update_job_status(db, job_id, "processing", 60)

            result = await _complete_json_with_retry(provider, messages, vision_input)
            del vision_input

            descriptions = {scene_id: result.get("description", "")}

            if not any(descriptions.values()):
                raise ValueError("No panorama descriptions could be generated.")
            await update_job_status(
                db, job_id, "completed", 100, result={"descriptions": descriptions}
            )
            await db.commit()
            logger.info("Description generated for scene %s", scene_id)

        except AIProviderError as e:
            logger.error("AI provider error during description generation: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()
        except Exception as e:
            logger.error("Error during description generation: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


async def _run_tour_description_generation(job_id: str, tour_id: str, options: dict[str, Any]):
    """Generate descriptions for all scenes in a tour.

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

            descriptions = {}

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

                    tone = options.get("tone", "professional")
                    length = options.get("length", "medium")

                    length_guide = {
                        "short": "1-2 sentences",
                        "medium": "2-4 sentences",
                        "long": "4-6 sentences",
                    }

                    system_prompt = f"""You are a professional real estate copywriter.
Write a compelling description in a {tone} tone.
Length: {length_guide.get(length, "2-4 sentences")}

Respond in JSON format:
{{
    "description": "your description here"
}}"""

                    messages = [
                        AIMessage(role=AIRole.SYSTEM, content=system_prompt),
                        AIMessage(
                            role=AIRole.USER, content="Write a description for this 360° panorama."
                        ),
                    ]

                    result = await _complete_json_with_retry(provider, messages, vision_input)
                    del vision_input
                    descriptions[scene.id] = result.get("description", "")

                except Exception as e:
                    logger.error(
                        "Error generating description for scene %s: %s", scene.id, e, exc_info=True
                    )
                    descriptions[scene.id] = ""

                await update_job_status(db, job_id, "processing", progress)

            if not any(descriptions.values()):
                raise ValueError("No panorama descriptions could be generated.")
            await update_job_status(
                db, job_id, "completed", 100, result={"descriptions": descriptions}
            )
            await db.commit()
            logger.info("Tour descriptions generated for tour %s", tour_id)

        except Exception as e:
            logger.error("Error during tour description generation: %s", e, exc_info=True)
            await update_job_status(db, job_id, "failed", error_message=str(e))
            await db.commit()


async def analyze_room(
    provider: Any, image_base64: str, mime_type: str, language: str | None = None
) -> dict[str, Any]:
    """Use the scene analysis prompt for both generation and the offline evaluation."""
    from .helpers import ROOM_TYPES

    task = "Analyze this 360° panorama image. Use English room type identifiers."
    if language:
        task += f" Write the title and description in {language}."
    raw = await _complete_json_with_retry(
        provider,
        [
            AIMessage(role=AIRole.SYSTEM, content=SCENE_ANALYSIS_PROMPT),
            AIMessage(role=AIRole.USER, content=task),
        ],
        VisionInput(image_base64=image_base64, mime_type=mime_type),
    )
    category = str(raw.get("room_type") or "other").strip().lower().replace(" ", "_")
    if category not in ROOM_TYPES:
        category = "other"

    def text(name: str, limit: int) -> str:
        value = raw.get(name)
        return value.strip()[:limit] if isinstance(value, str) else ""

    return {
        "room_type": category,
        "suggested_title": text("suggested_title", 255) or category.replace("_", " ").title(),
        "suggested_description": text("suggested_description", 2000),
    }
