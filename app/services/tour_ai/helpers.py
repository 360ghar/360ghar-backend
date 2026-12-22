"""
Shared helpers for tour AI operations.

Contains retry configuration, AI provider wrappers, prompt templates, image
download utilities, and navigation hotspot helpers. The worker process runs
the tour AI jobs (``app/services/tour_ai/handlers.py``); its
``WORKER_CONCURRENCY`` limits how many run at the same time.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

from app.core.constants import DEFAULT_VISION_PROVIDER
from app.core.exceptions import ServiceUnavailableException
from app.core.logging import get_logger
from app.models.enums import HotspotAutoSource, HotspotType
from app.models.tours import Hotspot, Scene, Tour
from app.schemas.tour import ai_hotspot_position
from app.services.ai import (
    AIMessage,
    AIProvider,
    AIProviderError,
    AIProviderType,
    VisionInput,
    get_ai_provider,
)

logger = get_logger(__name__)


def scene_is_ready(scene: Scene) -> bool:
    """True when the scene has an image.

    A scene from an uploaded original (POST /tours/{id}/scenes/from-upload) has
    image_url "" until its pano_derive job ends. AI jobs do not use it before then.
    """
    return bool(scene.image_url)


def vision_image_url(scene: Scene) -> str:
    """Use the derived web image. A legacy scene has only its delivery URL."""
    assets = scene.assets if isinstance(scene.assets, dict) else {}
    web = assets.get("web")
    if isinstance(web, dict) and isinstance(web.get("url"), str) and web["url"]:
        return str(web["url"])
    return scene.image_url


def ready_scenes(scenes: Iterable[Scene] | None) -> list[Scene]:
    """The scenes that have an image (``scene_is_ready``), in their given order."""
    return [scene for scene in scenes or () if scene_is_ready(scene)]


# Retry configuration — keep short to avoid 429 cascade storms on free-tier quota.
MAX_RETRIES = 3
MIN_WAIT_SECONDS = 2
MAX_WAIT_SECONDS = 20


def _is_retryable_ai_provider_error(exc: BaseException) -> bool:
    """Retry only failures without an HTTP status (e.g. unparseable JSON).

    HTTP errors (429/5xx/network) are already retried with backoff inside
    ``AIProvider._make_request``; retrying them again here would multiply attempts.
    """
    return (
        isinstance(exc, AIProviderError) and exc.status_code is None and exc.retryable is not False
    )


def _create_retry_decorator():
    """Create a retry decorator for AI provider calls."""
    return retry(
        stop=stop_after_attempt(MAX_RETRIES),
        wait=wait_exponential(multiplier=1, min=MIN_WAIT_SECONDS, max=MAX_WAIT_SECONDS),
        retry=retry_if_exception(_is_retryable_ai_provider_error),
        before_sleep=before_sleep_log(logger, log_level=30),  # WARNING level
        reraise=True,
    )


@_create_retry_decorator()
async def _complete_json_with_retry(
    ai_provider,
    messages: list[AIMessage],
    vision_input: VisionInput | None = None,
) -> dict[str, Any]:
    """
    Call AI provider's complete_json with automatic retry on AIProviderError.

    Args:
        ai_provider: The primary AI provider instance
        messages: List of AI messages
        vision_input: Optional vision input for image analysis

    Returns:
        The parsed JSON response

    Raises:
        AIProviderError: After all retries are exhausted
    """
    return dict(await ai_provider.complete_json(messages, vision_input))


@_create_retry_decorator()
async def _call_ai_with_retry(
    ai_provider: AIProvider,
    messages: list[AIMessage],
    vision_inputs: list[VisionInput] | None = None,
) -> str:
    """
    Call AI provider with automatic retry on AIProviderError.

    Args:
        ai_provider: The AI provider instance
        messages: List of AI messages
        vision_inputs: Optional vision inputs for image analysis

    Returns:
        The AI response content

    Raises:
        AIProviderError: After all retries are exhausted
    """
    return str(
        await ai_provider.complete(
            messages=messages,
            vision_input=vision_inputs[0] if vision_inputs else None,
        )
    )


# Room type mappings for scene analysis
ROOM_TYPES = [
    "living_room",
    "bedroom",
    "bathroom",
    "kitchen",
    "dining_room",
    "home_office",
    "hallway",
    "entrance",
    "balcony",
    "terrace",
    "garden",
    "garage",
    "basement",
    "attic",
    "pool_area",
    "gym",
    "laundry_room",
    "storage",
    "exterior",
    "other",
]

# Scene analysis prompt template
SCENE_ANALYSIS_PROMPT = """You are an expert real estate photographer and interior designer.
Analyze this 360° panorama image and provide detailed information about the room.
Respond in JSON format with the following structure:
{
    "room_type": "one of: living_room, bedroom, bathroom, kitchen, dining_room, home_office, hallway, entrance, balcony, terrace, garden, garage, basement, attic, pool_area, gym, laundry_room, storage, exterior, other",
    "room_confidence": 0.0 to 1.0,
    "suggested_title": "A descriptive title for this scene (e.g., 'Spacious Master Bedroom')",
    "suggested_description": "A 2-3 sentence description highlighting key features",
    "quality_score": 0 to 100 (integer, based on image quality, lighting, composition),
    "quality_issues": ["list of any quality issues found"],
    "features_detected": ["list of notable features like 'hardwood floors', 'large windows', 'fireplace']
}"""


def _build_hotspot_suggestion_prompt(scene_context: str, full_format: bool = True) -> str:
    """Build the system prompt for hotspot suggestions."""
    if full_format:
        return f"""You are an expert virtual tour designer.
Analyze this 360° panorama and suggest optimal hotspot placements.
Hotspots can be navigation points to other rooms or information points for notable features.

Available scenes to link to:
{scene_context}

Respond in JSON format with an array of hotspot suggestions:
{{
    "hotspots": [
        {{
            "type": "navigation" or "info",
            "yaw": horizontal angle in degrees (-180 to 180, where 0 is center of view),
            "pitch": vertical angle in degrees (-90 to 90, where 0 is horizon),
            "target_scene_id": "scene ID if type is navigation, null otherwise",
            "suggested_title": "title for the hotspot",
            "reasoning": "brief explanation of why this hotspot is suggested",
            "confidence": 0.0 to 1.0
        }}
    ]
}}

Focus on:
1. Doorways and passages that likely lead to other rooms
2. Notable features worth highlighting (fireplaces, views, art, furniture)
3. Logical flow between connected spaces"""
    else:
        return f"""You are an expert virtual tour designer.
Analyze this 360° panorama and suggest optimal hotspot placements.

Available scenes to link to:
{scene_context}

Respond in JSON format:
{{
    "hotspots": [
        {{
            "type": "navigation" or "info",
            "yaw": -180 to 180,
            "pitch": -90 to 90,
            "target_scene_id": "scene ID if navigation",
            "suggested_title": "title",
            "reasoning": "why this hotspot",
            "confidence": 0.0 to 1.0
        }}
    ]
}}"""


async def _ensure_navigation_hotspots(
    db: AsyncSession,
    tour: Tour,
) -> list[Hotspot]:
    """Create basic navigation hotspots for ready scenes lacking them.

    The links go from each ready scene to the next ready scene by order_index.
    """
    from uuid import uuid4

    scenes = sorted(ready_scenes(tour.scenes), key=lambda s: s.order_index)
    if len(scenes) < 2:
        return []

    created: list[Hotspot] = []
    for index, scene in enumerate(scenes[:-1]):
        next_scene = scenes[index + 1]
        # Skip if navigation hotspot already exists for this target.
        existing = any(
            hotspot.type == HotspotType.navigation and hotspot.target_scene_id == next_scene.id
            for hotspot in (scene.hotspots or [])
        )
        if existing:
            continue

        # order_index is server-owned: the new hotspot goes after the scene's last one.
        next_order = max((h.order_index or 0 for h in scene.hotspots or []), default=-1) + 1
        hotspot = Hotspot(
            id=str(uuid4()),
            scene_id=scene.id,
            type=HotspotType.navigation,
            position=ai_hotspot_position(0, 0),
            target_scene_id=next_scene.id,
            title=next_scene.title or "Next",
            description=None,
            icon=None,
            icon_name=None,
            icon_color=None,
            icon_size=32,
            content=None,
            custom_data={"auto_generated": True},
            order_index=next_order,
            is_active=True,
            # Sequential fallback link at yaw 0: placed by a rule, not by a person.
            auto_source=HotspotAutoSource.geometry,
        )
        db.add(hotspot)
        created.append(hotspot)

    if created:
        await db.commit()
        for hotspot in created:
            await db.refresh(hotspot)

    return created


# Cap outbound image downloads to bound memory/DoS from oversized assets.
MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024


async def _download_image_bytes(url: str, timeout: float = 60.0) -> bytes:
    """Download an image (or any asset) and return the raw bytes."""
    from app.core.http import get_general_client

    client = get_general_client()
    async with client.stream("GET", url, timeout=timeout, follow_redirects=False) as response:
        if response.is_redirect or 300 <= response.status_code < 400:
            raise ValueError(
                f"Refusing to follow redirect for {url} (status {response.status_code})"
            )
        response.raise_for_status()
        buffer = bytearray()
        async for chunk in response.aiter_bytes():
            buffer.extend(chunk)
            if len(buffer) > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Download exceeded {MAX_DOWNLOAD_BYTES} bytes: {url}")
        return bytes(buffer)


async def _download_image_as_base64(url: str) -> tuple[str, str]:
    """Download an image and convert to base64."""
    from app.core.http import get_general_client
    from app.services.image_processing import validate_image_decodes

    client = get_general_client()
    response = await client.get(url, timeout=60.0)
    response.raise_for_status()

    # The content-type header alone is not reliable evidence of a decodable
    # image (redirects, stale/corrupted stored files, transcoding failures).
    try:
        validate_image_decodes(response.content)
    except Exception as exc:
        raise ValueError(f"Downloaded image at {url} is not a valid image: {exc}") from exc

    content_type = response.headers.get("content-type", "image/jpeg")
    if ";" in content_type:
        content_type = content_type.split(";")[0].strip()

    image_base64 = base64.b64encode(response.content).decode("utf-8")
    return image_base64, content_type


async def _get_ai_provider_safe():
    """Get AI provider with error handling."""
    try:
        return get_ai_provider(AIProviderType(DEFAULT_VISION_PROVIDER))
    except ValueError as e:
        logger.error("Failed to get AI provider: %s", e)
        raise ServiceUnavailableException(detail="AI service is not configured.") from e
