"""Inpaint only the missing part of a cube face."""

from __future__ import annotations

from typing import Protocol

import cv2
import numpy as np

from app.config import settings
from app.services.capture_stitch.compose import ImageArray
from app.services.tour_media.providers.base import ProviderUnavailableError


class InpaintProvider(Protocol):
    name: str

    def inpaint(self, image_bgr: ImageArray, mask_u8: ImageArray) -> ImageArray: ...


class OpenCvInpaintProvider:
    name = "opencv"

    def inpaint(self, image_bgr: ImageArray, mask_u8: ImageArray) -> ImageArray:
        return np.asarray(cv2.inpaint(image_bgr, mask_u8, 5, cv2.INPAINT_TELEA), dtype=np.uint8)


class LamaInpaintProvider:
    name = "lama"

    def inpaint(self, image_bgr: ImageArray, mask_u8: ImageArray) -> ImageArray:
        raise ProviderUnavailableError("LaMa needs the GPU worker and model weights")


_override: InpaintProvider | None = None


def get_inpaint_provider() -> InpaintProvider:
    if _override is not None:
        return _override
    if settings.TOUR_INPAINT_PROVIDER == "lama":
        return LamaInpaintProvider()
    return OpenCvInpaintProvider()


def set_inpaint_provider(provider: InpaintProvider | None) -> None:
    global _override
    _override = provider
