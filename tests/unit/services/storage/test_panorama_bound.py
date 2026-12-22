"""upload_with_path keeps 2:1 panoramas at 4096 px in the tour folders and in GENERIC_UPLOAD.

Before this change every image in a folder without its own setting was cut to
2048 px, so the AI wizard (GENERIC_UPLOAD) stored panoramas at 2048x1024.
Cloudinary is a mock; the test reads the size of the bytes that were sent.
"""

from __future__ import annotations

import io
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import UploadFile
from PIL import Image
from starlette.datastructures import Headers

from app.services.storage import StorageService
from app.services.storage.service import (
    OPTIMIZE_SETTINGS,
    PANORAMA_FOLDERS,
    PANORAMA_MAX_DIMENSION,
)
from app.services.storage_paths import StorageFolder

pytestmark = pytest.mark.asyncio


def _jpeg(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (90, 140, 200)).save(buf, format="JPEG", quality=70)
    return buf.getvalue()


def _service() -> StorageService:
    service = StorageService()
    cloudinary = MagicMock()

    def upload_file(file_bytes: bytes, *, public_id: str, folder: str, **_: Any) -> dict:
        return {
            "public_id": f"360ghar/{folder}/{public_id}",
            "secure_url": f"https://res.cloudinary.com/demo/image/upload/{folder}/{public_id}",
            "bytes": len(file_bytes),
        }

    cloudinary.upload_file.side_effect = upload_file
    service._cloudinary = cloudinary
    return service


async def _stored_size(folder: StorageFolder, width: int, height: int) -> tuple[int, int]:
    service = _service()
    upload = UploadFile(
        filename="pano.jpg",
        file=io.BytesIO(_jpeg(width, height)),
        headers=Headers({"content-type": "image/jpeg"}),
    )
    await service.upload_with_path(
        upload, user_id=1, folder=folder, property_id=1, tour_id="tour-1", scene_id="scene-1"
    )
    sent = service.cloudinary.upload_file.call_args.kwargs["file_bytes"]
    with Image.open(io.BytesIO(sent)) as img:
        return img.size


def test_settings():
    assert PANORAMA_MAX_DIMENSION == 4096
    assert PANORAMA_FOLDERS == frozenset(
        {
            StorageFolder.TOUR_ORIGINAL,
            StorageFolder.SCENE_ORIGINAL,
            StorageFolder.SCENE_WEB,
            StorageFolder.GENERIC_UPLOAD,
        }
    )
    for folder in (
        StorageFolder.SCENE_ORIGINAL,
        StorageFolder.SCENE_WEB,
        StorageFolder.TOUR_ORIGINAL,
    ):
        assert OPTIMIZE_SETTINGS[folder] == (4096, 85)


async def test_panorama_upload_not_cut_to_2048():
    assert await _stored_size(StorageFolder.GENERIC_UPLOAD, 6000, 3000) == (4096, 2048)
    # 2:1 within 0.02 still counts as a panorama.
    assert await _stored_size(StorageFolder.GENERIC_UPLOAD, 6000, 2980) == (4096, 2034)
    # Not 2:1: the folder bound (2048) stays.
    width, height = await _stored_size(StorageFolder.GENERIC_UPLOAD, 4000, 3000)
    assert max(width, height) == 2048


async def test_tour_folders_keep_4096():
    for folder in (
        StorageFolder.TOUR_ORIGINAL,
        StorageFolder.SCENE_ORIGINAL,
        StorageFolder.SCENE_WEB,
    ):
        assert await _stored_size(folder, 6000, 3000) == (4096, 2048)


async def test_panorama_bound_only_in_tour_folders():
    assert await _stored_size(StorageFolder.PROPERTY_IMAGE, 6000, 3000) == (2048, 1024)
    assert await _stored_size(StorageFolder.BLOG_COVER, 6000, 3000) == (2048, 1024)
    width, height = await _stored_size(StorageFolder.AVATAR, 2000, 1000)
    assert max(width, height) == 512
