"""Camera layout provider boundary. The synthetic room layout is for local tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import numpy as np
import numpy.typing as npt

from app.config import settings
from app.services.tour_media.providers.base import ProviderUnavailableError

Position = tuple[float, float, float]


@dataclass(frozen=True)
class PosePanoInput:
    scene_id: str
    image_bgr: npt.NDArray[np.uint8]
    depth_m: npt.NDArray[np.float32] | None = None


@dataclass(frozen=True)
class PoseEstimate:
    method: str
    positions: dict[str, Position]
    headings_deg: dict[str, float]
    camera_height: dict[str, float] | None
    confidence: float


class PoseProvider(Protocol):
    name: str

    def estimate(self, inputs: list[PosePanoInput]) -> PoseEstimate | None: ...


class FakePoseProvider:
    name = "fake"

    def __init__(self, layout: dict[str, Position] | None = None, scale: float = 0.37):
        self.layout = layout or {}
        self.scale = scale

    def estimate(self, inputs: list[PosePanoInput]) -> PoseEstimate | None:
        positions = {}
        for i, item in enumerate(inputs):
            x, y, z = self.layout.get(item.scene_id, (i * 4.0, 0.0, 0.0))
            positions[item.scene_id] = (x * self.scale, y * self.scale, z * self.scale)
        return PoseEstimate(
            self.name,
            positions,
            dict.fromkeys(positions, 0.0),
            dict.fromkeys(positions, 1.5 * self.scale),
            1.0,
        )


class PanoVggtPoseProvider:
    name = "panovggt"

    def estimate(self, inputs: list[PosePanoInput]) -> PoseEstimate | None:
        raise ProviderUnavailableError("No licensed PanoVGGT deployment is configured.")


_override: PoseProvider | None = None


def set_pose_provider(provider: PoseProvider | None) -> None:
    global _override
    _override = provider


def get_pose_provider() -> PoseProvider | None:
    if _override is not None:
        return _override
    if settings.TOUR_POSE_PROVIDER == "fake" and settings.ENVIRONMENT != "production":
        return FakePoseProvider()
    if settings.TOUR_POSE_PROVIDER == "panovggt":
        return PanoVggtPoseProvider()
    return None
