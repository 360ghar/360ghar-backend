"""
Image Processing Service for 360 Tour panoramas.
Uses Pillow for thumbnail generation, format conversion, and EXIF extraction.
"""

from __future__ import annotations

import io
import math
from typing import TYPE_CHECKING, Any

from app.core.logging import get_logger

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

logger = get_logger(__name__)


def _normalize_image_mode(img: PILImage) -> tuple[PILImage, bool]:
    """Normalize image mode for web output.

    Returns (normalized_img, was_converted).  The caller must close
    *normalized_img* if *was_converted* is True.
    """
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        return img.convert("RGBA"), True
    if img.mode == "P":
        return img.convert("RGB"), True
    return img, False

# Default quality settings
WEBP_QUALITY = 85
JPEG_QUALITY = 85

# Threshold: skip optimization if input is already WebP and under this size
WEBP_SKIP_THRESHOLD = 100_000  # 100 KB


def generate_thumbnail(
    image_bytes: bytes,
    max_size: int = 512,
    format: str = "WEBP",
) -> bytes:
    """
    Generate a thumbnail from image bytes.

    Args:
        image_bytes: Raw image bytes
        max_size: Maximum dimension (width or height)
        format: Output format (WEBP, JPEG, PNG)

    Returns:
        Processed thumbnail as bytes
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            output_img, _ = _normalize_image_mode(img)

            try:
                width, height = output_img.size
                aspect_ratio = width / height

                if width > height:
                    new_width = min(max_size, width)
                    new_height = int(new_width / aspect_ratio)
                else:
                    new_height = min(max_size, height)
                    new_width = int(new_height * aspect_ratio)

                output_img.thumbnail((new_width, new_height), Image.Resampling.LANCZOS)

                # Save to bytes
                output = io.BytesIO()
                quality = WEBP_QUALITY if format.upper() == "WEBP" else JPEG_QUALITY
                output_img.save(output, format=format.upper(), quality=quality, optimize=True)
                output.seek(0)

                return output.getvalue()
            finally:
                if output_img is not img:
                    output_img.close()

    except Exception as e:
        logger.error("Thumbnail generation failed: %s", e, exc_info=True)
        raise


def optimize_for_web(
    image_bytes: bytes,
    *,
    max_dimension: int = 2048,
    quality: int = 85,
) -> tuple[bytes, str]:
    """Optimize an image for web delivery.

    Converts to WebP, optionally downscales, and returns the optimized
    bytes along with the content-type.

    Skips optimization if the input is already WebP and under
    ``WEBP_SKIP_THRESHOLD`` bytes.

    Args:
        image_bytes: Raw image bytes.
        max_dimension: Maximum dimension (width or height). Images larger
            than this are downscaled with LANCZOS resampling.
        quality: WebP quality (0-100).

    Returns:
        Tuple of (optimized_bytes, content_type).
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            # Skip if already WebP and small enough
            if img.format == "WEBP" and len(image_bytes) < WEBP_SKIP_THRESHOLD:
                return image_bytes, "image/webp"

            rgb_img, _ = _normalize_image_mode(img)

            output_img = rgb_img
            try:
                width, height = output_img.size
                if width > max_dimension or height > max_dimension:
                    aspect_ratio = width / height
                    if width >= height:
                        new_width = max_dimension
                        new_height = int(max_dimension / aspect_ratio)
                    else:
                        new_height = max_dimension
                        new_width = int(max_dimension * aspect_ratio)
                    output_img = output_img.resize(
                        (new_width, new_height),
                        Image.Resampling.LANCZOS,
                    )

                output = io.BytesIO()
                output_img.save(output, format="WEBP", quality=quality, optimize=True, method=6)
                output.seek(0)

                # If the WebP is larger than the original, return the original
                result = output.getvalue()
                if len(result) >= len(image_bytes):
                    return image_bytes, _infer_content_type(img.format)

                return result, "image/webp"
            finally:
                if output_img is not rgb_img:
                    output_img.close()
                if rgb_img is not img:
                    rgb_img.close()

    except Exception as e:
        logger.error("Web optimization failed: %s", e, exc_info=True)
        raise


def _infer_content_type(pil_format: str | None) -> str:
    """Map PIL format string to MIME content-type."""
    mapping = {
        "JPEG": "image/jpeg",
        "PNG": "image/png",
        "WEBP": "image/webp",
        "GIF": "image/gif",
        "BMP": "image/bmp",
        "TIFF": "image/tiff",
    }
    if pil_format and pil_format.upper() in mapping:
        return mapping[pil_format.upper()]
    return "application/octet-stream"


def extract_exif(image_bytes: bytes) -> dict[str, Any]:
    """
    Extract EXIF metadata from image.

    Args:
        image_bytes: Raw image bytes

    Returns:
        Dictionary containing EXIF data (camera info, GPS, etc.)
    """
    exif_data: dict[str, Any] = {
        "camera": {},
        "gps": {},
        "datetime": None,
        "software": None,
    }

    try:
        from PIL import Image
        from PIL.ExifTags import TAGS

        with Image.open(io.BytesIO(image_bytes)) as img:
            raw_exif = img.getexif()

            if not raw_exif:
                return exif_data

            # Process standard EXIF tags
            for tag_id, value in raw_exif.items():
                tag_name = TAGS.get(tag_id, str(tag_id))

                # Camera information
                if tag_name == "Make":
                    exif_data["camera"]["make"] = str(value)
                elif tag_name == "Model":
                    exif_data["camera"]["model"] = str(value)
                elif tag_name == "LensModel":
                    exif_data["camera"]["lens"] = str(value)
                elif tag_name == "FocalLength":
                    exif_data["camera"]["focal_length"] = float(value) if value else None
                elif tag_name == "FNumber":
                    exif_data["camera"]["aperture"] = float(value) if value else None
                elif tag_name == "ISOSpeedRatings":
                    exif_data["camera"]["iso"] = int(value) if value else None
                elif tag_name == "ExposureTime":
                    exif_data["camera"]["exposure"] = str(value) if value else None

                # Datetime
                elif tag_name == "DateTimeOriginal":
                    exif_data["datetime"] = str(value)
                elif tag_name == "DateTime" and not exif_data["datetime"]:
                    exif_data["datetime"] = str(value)

                # Software
                elif tag_name == "Software":
                    exif_data["software"] = str(value)

                # GPS data
                elif tag_name == "GPSInfo":
                    exif_data["gps"] = _parse_gps_info(raw_exif.get_ifd(0x8825))

            return exif_data

    except Exception as e:
        logger.warning("EXIF extraction failed (non-critical): %s", e)
        return exif_data


def read_image_gps(img: PILImage) -> dict[str, float]:
    """Read GPS from an open image when its EXIF did not fit in a header probe."""
    try:
        return _parse_gps_info(img.getexif().get_ifd(0x8825))
    except (TypeError, ValueError, KeyError, OSError, IndexError, OverflowError):
        return {}


def _parse_gps_info(gps_info: dict) -> dict[str, Any]:
    """Parse GPS info from EXIF data into latitude/longitude."""
    from PIL.ExifTags import GPSTAGS

    gps_data: dict[str, Any] = {}

    try:
        # Get GPS tags
        gps_tags = {}
        for tag_id, value in gps_info.items():
            tag_name = GPSTAGS.get(tag_id, str(tag_id))
            gps_tags[tag_name] = value

        # Parse latitude
        if "GPSLatitude" in gps_tags and "GPSLatitudeRef" in gps_tags:
            lat = _convert_to_degrees(gps_tags["GPSLatitude"])
            if lat is not None and 0 <= lat <= 90 and gps_tags["GPSLatitudeRef"] in ("N", "S"):
                if gps_tags["GPSLatitudeRef"] == "S":
                    lat = -lat
                gps_data["latitude"] = lat

        # Parse longitude
        if "GPSLongitude" in gps_tags and "GPSLongitudeRef" in gps_tags:
            lon = _convert_to_degrees(gps_tags["GPSLongitude"])
            if lon is not None and 0 <= lon <= 180 and gps_tags["GPSLongitudeRef"] in ("E", "W"):
                if gps_tags["GPSLongitudeRef"] == "W":
                    lon = -lon
                gps_data["longitude"] = lon

        # Parse altitude
        if "GPSAltitude" in gps_tags:
            alt = float(gps_tags["GPSAltitude"])
            if gps_tags.get("GPSAltitudeRef", 0) in (1, b"\x01"):
                alt = -alt
            if math.isfinite(alt):
                gps_data["altitude"] = alt

    except Exception as e:
        logger.warning("GPS parsing failed (non-critical): %s", e)

    return gps_data if "latitude" in gps_data and "longitude" in gps_data else {}


def _convert_to_degrees(value) -> float | None:
    """Convert GPS coordinates to degrees."""
    try:
        d, m, s = map(float, value)
        if d < 0 or not (0 <= m < 60 and 0 <= s < 60):
            return None
        return d + m / 60 + s / 3600
    except (TypeError, ValueError):
        return None


def get_image_dimensions(image_bytes: bytes) -> tuple[int, int]:
    """
    Get image dimensions (width, height).

    Args:
        image_bytes: Raw image bytes

    Returns:
        Tuple of (width, height)
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as img:
            return img.size
    except Exception as e:
        logger.error("Failed to get image dimensions: %s", e, exc_info=True)
        raise


def validate_image_decodes(image_bytes: bytes) -> None:
    """
    Raise if the bytes are not a fully decodable image.

    Unlike ``get_image_dimensions``, this forces PIL to decode pixel data
    (``img.load()``), not just parse the header. ``Image.open().size``
    succeeds on a truncated file with an intact header — this catches that.

    Raises:
        Exception: if the image cannot be fully decoded.
    """
    from PIL import Image

    with Image.open(io.BytesIO(image_bytes)) as img:
        img.load()


def get_image_info(
    image_bytes: bytes | None = None,
    *,
    img: PILImage | None = None,
    file_size: int = 0,
) -> dict[str, Any]:
    """
    Get comprehensive image information.

    Accepts either raw bytes (opens once internally) or an already-opened
    Pillow Image to avoid redundant Image.open calls.

    Args:
        image_bytes: Raw image bytes (mutually exclusive with ``img``)
        img: Already-opened Pillow Image (avoids re-opening)
        file_size: Original file size in bytes (used when ``img`` is provided)

    Returns:
        Dictionary with dimensions, format, mode, and EXIF data
    """
    try:
        from PIL import Image
        from PIL.ExifTags import TAGS

        if image_bytes is None and img is None:
            raise ValueError("Either image_bytes or img must be provided")

        if img is not None:
            width, height = img.size
            aspect_ratio = width / height if height > 0 else 0
            expected_ratio = 2.0
            is_360 = abs(aspect_ratio - expected_ratio) <= 0.1
            raw_exif = img.getexif()

            exif_data: dict[str, Any] = {
                "camera": {},
                "gps": {},
                "datetime": None,
                "software": None,
            }
            if raw_exif:
                for tag_id, value in raw_exif.items():
                    tag_name = TAGS.get(tag_id, str(tag_id))
                    if tag_name == "Make":
                        exif_data["camera"]["make"] = str(value)
                    elif tag_name == "Model":
                        exif_data["camera"]["model"] = str(value)
                    elif tag_name == "LensModel":
                        exif_data["camera"]["lens"] = str(value)
                    elif tag_name == "FocalLength":
                        exif_data["camera"]["focal_length"] = float(value) if value else None
                    elif tag_name == "FNumber":
                        exif_data["camera"]["aperture"] = float(value) if value else None
                    elif tag_name == "ISOSpeedRatings":
                        exif_data["camera"]["iso"] = int(value) if value else None
                    elif tag_name == "ExposureTime":
                        exif_data["camera"]["exposure"] = str(value) if value else None
                    elif tag_name == "DateTimeOriginal":
                        exif_data["datetime"] = str(value)
                    elif tag_name == "DateTime" and not exif_data["datetime"]:
                        exif_data["datetime"] = str(value)
                    elif tag_name == "Software":
                        exif_data["software"] = str(value)
                    elif tag_name == "GPSInfo":
                        exif_data["gps"] = _parse_gps_info(raw_exif.get_ifd(0x8825))

            return {
                "width": width,
                "height": height,
                "aspect_ratio": aspect_ratio,
                "format": img.format,
                "mode": img.mode,
                "is_360_panorama": is_360,
                "exif": exif_data,
                "file_size": file_size,
            }

        # Legacy path: open from bytes (single open)
        with Image.open(io.BytesIO(image_bytes)) as opened:  # type: ignore[arg-type]
            return get_image_info(img=opened, file_size=len(image_bytes))  # type: ignore[arg-type]

    except Exception as e:
        logger.error("Failed to get image info: %s", e, exc_info=True)
        raise
