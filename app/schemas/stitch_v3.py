"""Frame calibration shared by capture sessions, the stitch route and the CPU worker."""

from __future__ import annotations

import json
import math
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, TypeAdapter, field_validator, model_validator

from app.models.enums import CaptureTrackingBackend, SceneProvenance
from app.schemas.base import WriteModel
from app.schemas.tour_assets import ALLOWED_FRAME_HOSTS, CaptureMeta, Finite, PanoCoverage

STITCH_V3_MAX_FRAMES = 64
CaptureModeName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,32}$")]
CAPTURE_MODE = TypeAdapter(CaptureModeName)
LEGACY_FRAME_KEYS = {"url", "yaw", "pitch", "roll", "target_index", "low_quality"}
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Dimension = Annotated[int, Field(ge=1, le=32766)]
TrackingQuality = Literal["good", "limited", "unavailable"]


def allowed_frame_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ALLOWED_FRAME_HOSTS
        or parsed.username is not None
        or parsed.port not in (None, 443)
        or "\\" in value
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("frame URLs require HTTPS on an allowed host")
    return value


class FrameQuat(WriteModel):
    w: Finite
    x: Finite
    y: Finite
    z: Finite

    @model_validator(mode="after")
    def _unit(self) -> Self:
        if abs(math.hypot(self.w, self.x, self.y, self.z) - 1) > 1e-3:
            raise ValueError("expected a unit camera quaternion")
        return self


class FrameVec3(WriteModel):
    x: Finite
    y: Finite
    z: Finite


class FrameIntrinsics(WriteModel):
    fx: Positive
    fy: Positive
    cx: Finite
    cy: Finite


class FrameDistortionCenter(WriteModel):
    x: Finite
    y: Finite


class OpenCvDistortion(WriteModel):
    model: Literal["opencv"]
    coeffs: list[Finite] = Field(min_length=4, max_length=8)

    @field_validator("coeffs")
    @classmethod
    def _size(cls, values: list[float]) -> list[float]:
        if len(values) not in (4, 5, 8):
            raise ValueError("OpenCV requires 4, 5 or 8 coefficients")
        return values


class LookupDistortion(WriteModel):
    model: Literal["lookup_table"]
    center: FrameDistortionCenter
    table: list[Finite] = Field(min_length=2, max_length=64)


FrameDistortion = Annotated[OpenCvDistortion | LookupDistortion, Field(discriminator="model")]


class FrameExposure(WriteModel):
    duration_s: Positive
    iso: Positive
    locked: bool
    ev_bias: Finite | None = None


class FrameWhiteBalance(WriteModel):
    gains_rgb: tuple[Positive, Positive, Positive]
    locked: bool


class FrameTarget(WriteModel):
    index: int = Field(ge=0)
    yaw_deg: Finite
    pitch_deg: Finite


class FrameFields(WriteModel):
    key: str | None = Field(default=None, min_length=1, max_length=500)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    orientation_quat: FrameQuat | None = None
    position_m: FrameVec3 | None = None
    intrinsics: FrameIntrinsics | None = None
    resolution: tuple[Dimension, Dimension] | None = None
    distortion: FrameDistortion | None = None
    exposure: FrameExposure | None = None
    tracking_quality: TrackingQuality | None = None

    @field_validator("url")
    @classmethod
    def _allowed_url(cls, value: str | None) -> str | None:
        return allowed_frame_url(value) if value is not None else None

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.key is None) == (self.url is None):
            raise ValueError("a frame needs exactly one of key and url")
        return self


class StitchV3FrameInput(FrameFields):
    orientation_quat: FrameQuat
    intrinsics: FrameIntrinsics
    resolution: tuple[Dimension, Dimension]


class SceneFrameMetadata(FrameFields):
    """Optional calibrated pose plus the fields of the original blend request."""

    tracking_backend: CaptureTrackingBackend | None = None
    yaw: float = Field(default=0.0, ge=-360, le=360, description="Degrees, east-positive")
    pitch: float = Field(default=0.0, ge=-90, le=90)
    roll: float = Field(default=0.0, ge=-180, le=180)
    target_index: int | None = Field(default=None, ge=0, le=63)
    low_quality: bool = False

    @property
    def calibrated(self) -> bool:
        return (
            self.orientation_quat is not None
            and self.intrinsics is not None
            and self.resolution is not None
        )

    def as_stitch_frame(self) -> StitchV3FrameInput:
        return StitchV3FrameInput.model_validate(
            self.model_dump(include=set(StitchV3FrameInput.model_fields))
        )


class StitchV3Payload(WriteModel):
    scene_id: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z-]{0,35}$")
    tour_id: str = Field(min_length=1, max_length=36)
    frames: list[StitchV3FrameInput] = Field(min_length=2, max_length=STITCH_V3_MAX_FRAMES)
    capture_meta: CaptureMeta
    capture_session_id: str | None = None
    room_id: str | None = None
    waypoint_id: str | None = None
    expected_image_url: str | None = None
    width: int | None = Field(default=None, ge=512, le=16384, multiple_of=2)

    @field_validator("capture_meta")
    @classmethod
    def _bounded(cls, value: dict[str, Any]) -> dict[str, Any]:
        CAPTURE_MODE.validate_python(value.get("capture_mode"))
        if len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()) > 8192:
            raise ValueError("stitch capture_meta exceeds 8 KiB")
        return value


class DerivedAssetUpdates(WriteModel):
    fill_mask_url: str | None = Field(default=None, max_length=500)
    depth_url: str | None = Field(default=None, max_length=500)
    coverage: PanoCoverage | None = None


class SceneUpdates(WriteModel):
    provenance: SceneProvenance | None = None
    capture_meta: CaptureMeta | None = None
    heading_deg: float | None = Field(default=None, ge=0, lt=360)
    assets: DerivedAssetUpdates | None = None
