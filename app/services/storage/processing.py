from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger
from app.services import image_processing

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

    from app.services.cloudinary.service import CloudinaryService

logger = get_logger(__name__)


def _folder_for_scene(tour_id: str, scene_id: str, user_id: int | None = None) -> str:
    """Cloudinary folder of a scene. ``user_id`` is not part of the path."""
    return f"tours/{tour_id}/scenes/{scene_id}"


SCENE_WEB_MAX_DIMENSION = 4096
SCENE_THUMBNAIL_MAX_SIZE = 512


@dataclass(frozen=True)
class SceneVariantBytes:
    """The encoded Cloudinary variants of one scene image (WebP)."""

    thumbnail: bytes
    web: bytes
    web_width: int
    web_height: int


def encode_scene_variants(image: PILImage) -> SceneVariantBytes:
    """Encode the 512 px thumbnail and the 4096 px web variant. CPU only; no network."""
    web_width, web_height = fit_within(*image.size, SCENE_WEB_MAX_DIMENSION)
    return SceneVariantBytes(
        thumbnail=_thumbnail_from_image(image, max_size=SCENE_THUMBNAIL_MAX_SIZE),
        web=_webp_from_image(image, max_dimension=SCENE_WEB_MAX_DIMENSION),
        web_width=web_width,
        web_height=web_height,
    )


def upload_scene_variants(
    cloudinary: CloudinaryService,
    variants: SceneVariantBytes,
    *,
    tour_id: str,
    scene_id: str,
    file_id: str,
) -> dict[str, Any]:
    """Upload the thumbnail and the web variant to the scene folder. Blocking network calls.

    The public ids are ``{file_id}_thumb`` and ``{file_id}_web``. Cloudinary does
    not overwrite an existing public id, so a repeat call with the same
    ``file_id`` gives the stored assets again.
    """
    base_folder = _folder_for_scene(tour_id, scene_id)
    thumbnail_result = cloudinary.upload_file(
        file_bytes=variants.thumbnail,
        public_id=f"{file_id}_thumb",
        folder=f"{base_folder}/thumbnail",
        content_type="image/webp",
        is_image=True,
    )
    web_result = cloudinary.upload_file(
        file_bytes=variants.web,
        public_id=f"{file_id}_web",
        folder=f"{base_folder}/web",
        content_type="image/webp",
        is_image=True,
    )
    return {
        "web_url": web_result["secure_url"],
        "web_width": variants.web_width,
        "web_height": variants.web_height,
        "thumbnail_url": thumbnail_result["secure_url"],
    }


def derive_cloudinary_variants(
    cloudinary: CloudinaryService,
    *,
    image: PILImage,
    tour_id: str,
    scene_id: str,
    file_id: str,
) -> dict[str, Any]:
    """Make and upload the 4096 px web variant and the 512 px thumbnail of a scene image.

    ``image`` must be in a mode that WebP can store (RGB or RGBA). Returns
    ``web_url``, ``web_width``, ``web_height`` and ``thumbnail_url``. The
    function is synchronous: it encodes and uploads in the calling thread, so
    async callers run it with ``asyncio.to_thread``.
    """
    variants = encode_scene_variants(image)
    return upload_scene_variants(
        cloudinary, variants, tour_id=tour_id, scene_id=scene_id, file_id=file_id
    )


def fit_within(width: int, height: int, max_dimension: int) -> tuple[int, int]:
    """The size of an image scaled down so that its long side is at most ``max_dimension``."""
    if width <= max_dimension and height <= max_dimension:
        return width, height
    ratio = width / height
    if width > height:
        return max_dimension, int(max_dimension / ratio)
    return int(max_dimension * ratio), max_dimension


def _thumbnail_from_image(img: PILImage, max_size: int = 512) -> bytes:
    import io as _io

    from PIL import Image

    thumb = img.copy()
    try:
        w, h = thumb.size
        aspect_ratio = w / h
        if w > h:
            new_w = min(max_size, w)
            new_h = int(new_w / aspect_ratio)
        else:
            new_h = min(max_size, h)
            new_w = int(new_h * aspect_ratio)
        thumb.thumbnail((new_w, new_h), Image.Resampling.LANCZOS)
        buf = _io.BytesIO()
        thumb.save(buf, format="WEBP", quality=image_processing.WEBP_QUALITY, optimize=True)
        return buf.getvalue()
    finally:
        thumb.close()


def _webp_from_image(
    img: PILImage,
    max_dimension: int = 4096,
    quality: int = image_processing.WEBP_QUALITY,
) -> bytes:
    import io as _io

    from PIL import Image

    web_img = img.copy()
    w, h = web_img.size
    if w > max_dimension or h > max_dimension:
        web_img = web_img.resize(fit_within(w, h, max_dimension), Image.Resampling.LANCZOS)
    try:
        buf = _io.BytesIO()
        web_img.save(buf, format="WEBP", quality=quality, optimize=True)
        return buf.getvalue()
    finally:
        if web_img is not img:
            web_img.close()


async def process_existing_scene_image(
    cloudinary: CloudinaryService,
    image_url: str,
    tour_id: str,
    scene_id: str,
    user_id: int,
) -> dict[str, Any]:
    from app.core.http import get_general_client

    try:
        client = get_general_client()
        response = await client.get(image_url, timeout=60.0)
        response.raise_for_status()
        file_content = response.content

        image_info = image_processing.get_image_info(file_content)

        file_id = str(uuid.uuid4())[:8]
        base_folder = _folder_for_scene(tour_id, scene_id, user_id)

        thumbnail_bytes = image_processing.generate_thumbnail(file_content, max_size=512)

        result = cloudinary.upload_file(
            file_bytes=thumbnail_bytes,
            public_id=f"{file_id}_thumb",
            folder=f"{base_folder}/thumbnail",
            content_type="image/webp",
            is_image=True,
        )
        thumbnail_url = result["secure_url"]

        return {
            "thumbnail_url": thumbnail_url,
            "width": image_info["width"],
            "height": image_info["height"],
            "is_panorama": image_info.get("is_360_panorama", False),
            "exif": image_info.get("exif"),
        }

    except Exception as e:
        logger.error("Failed to process existing scene image: %s", e)
        return {"thumbnail_url": None, "error": str(e)}
