"""Cloudinary scene variants made by derive_cloudinary_variants. Cloudinary is a mock."""

from __future__ import annotations

import io
from typing import Any
from unittest.mock import MagicMock

from PIL import Image

from app.services.storage.processing import derive_cloudinary_variants


def _jpeg(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (120, 80, 40)).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _cloudinary() -> MagicMock:
    service = MagicMock()

    def upload_file(file_bytes: bytes, *, public_id: str, folder: str, **_: Any) -> dict:
        return {
            "public_id": f"360ghar/{folder}/{public_id}",
            "secure_url": f"https://res.cloudinary.com/demo/image/upload/360ghar/{folder}/{public_id}",
            "bytes": len(file_bytes),
        }

    service.upload_file.side_effect = upload_file
    return service


def _size(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as img:
        return img.size


def test_derive_cloudinary_variants_uploads_web_and_thumbnail():
    cloudinary = _cloudinary()
    image = Image.new("RGB", (8192, 4096), (10, 20, 30))

    result = derive_cloudinary_variants(
        cloudinary, image=image, tour_id="tour-1", scene_id="scene-1", file_id="abc123def456"
    )

    calls = cloudinary.upload_file.call_args_list
    assert [(c.kwargs["folder"], c.kwargs["public_id"]) for c in calls] == [
        ("tours/tour-1/scenes/scene-1/thumbnail", "abc123def456_thumb"),
        ("tours/tour-1/scenes/scene-1/web", "abc123def456_web"),
    ]
    assert _size(calls[0].kwargs["file_bytes"]) == (512, 256)
    assert _size(calls[1].kwargs["file_bytes"]) == (4096, 2048)
    assert set(result) == {"web_url", "web_width", "web_height", "thumbnail_url"}
    assert (result["web_width"], result["web_height"]) == (4096, 2048)
    assert result["web_url"].endswith("/web/abc123def456_web")
    assert result["thumbnail_url"].endswith("/thumbnail/abc123def456_thumb")


def test_derive_cloudinary_variants_keeps_a_small_image_size():
    cloudinary = _cloudinary()
    image = Image.new("RGB", (2000, 1000), (10, 20, 30))

    result = derive_cloudinary_variants(
        cloudinary, image=image, tour_id="t", scene_id="s", file_id="f"
    )

    assert (result["web_width"], result["web_height"]) == (2000, 1000)
    assert _size(cloudinary.upload_file.call_args_list[1].kwargs["file_bytes"]) == (2000, 1000)
