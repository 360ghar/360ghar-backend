"""Metric ray distances in metres. Fake data is for repeatable local tests only."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np
import numpy.typing as npt

from app.config import settings
from app.services.capture_stitch.compose import ImageArray
from app.services.tour_media.providers.base import ProviderUnavailableError


@dataclass(frozen=True)
class DepthResult:
    depth_m: npt.NDArray[np.float32]
    metric: bool


class DepthProvider(Protocol):
    name: str

    def estimate(self, equirect_bgr: ImageArray) -> DepthResult: ...


class FakeDepthProvider:
    name = "fake"

    def estimate(self, equirect_bgr: ImageArray) -> DepthResult:
        h, w = equirect_bgr.shape[:2]
        pitch = (0.5 - (np.arange(h, dtype=np.float32) + 0.5) / h) * np.pi
        yaw = ((np.arange(w, dtype=np.float32) + 0.5) / w - 0.5) * (2 * np.pi)
        wall = np.minimum(
            2 / np.maximum(np.abs(np.sin(yaw)), 1e-6), 1.5 / np.maximum(np.abs(np.cos(yaw)), 1e-6)
        )
        vertical = np.where(pitch > 0, 1.3, 1.5) / np.maximum(np.abs(np.sin(pitch)), 1e-6)
        distance = np.minimum(
            wall[None, :] / np.maximum(np.cos(pitch[:, None]), 1e-6), vertical[:, None]
        )
        return DepthResult(distance.astype(np.float32), True)


class Da2DepthProvider:
    name = "da2"

    def estimate(self, equirect_bgr: ImageArray) -> DepthResult:
        raise ProviderUnavailableError("Depth Anything V2 needs a configured metric model")


_override: DepthProvider | None = None


def get_depth_provider() -> DepthProvider | None:
    if _override is not None:
        return _override
    if settings.TOUR_DEPTH_PROVIDER == "da2":
        return Da2DepthProvider()
    if settings.TOUR_DEPTH_PROVIDER == "fake" and settings.ENVIRONMENT != "production":
        return FakeDepthProvider()
    return None


def set_depth_provider(provider: DepthProvider | None) -> None:
    global _override
    _override = provider
