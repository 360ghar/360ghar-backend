"""
Pydantic schemas for guided capture sessions.

Write contracts for private upload metadata and idempotent completion.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.constants.limits import PG_INT4_MAX
from app.models.enums import (
    AIJobStatus,
    CaptureMode,
    CaptureSessionStatus,
    CaptureTrackingBackend,
    DevicePlatform,
)
from app.schemas.base import NotNullable, PatchModel, UtcDateTime, WriteModel
from app.schemas.stitch_v3 import (
    CaptureModeName,
    FrameDistortion,
    FrameExposure,
    FrameTarget,
    FrameWhiteBalance,
)
from app.schemas.tour_assets import CaptureMeta, Finite
from app.schemas.tour_geo import CaptureLocation, Heading, LinkedPropertyId

# ---------------------------------------------------------------------------
# Nested plan / metadata (write bodies: unknown keys give 422)
# ---------------------------------------------------------------------------


class CaptureWaypointPlan(WriteModel):
    """Planned standing position inside a room."""

    id: str
    index: int = 0
    label: str | None = None
    # Local session coordinates in meters (origin = room start / calibration)
    x_m: float = 0.0
    y_m: float = 0.0
    z_m: float = 0.0
    kind: Literal["center", "mid_wall", "doorway", "grid"] = "center"


class CaptureRoomPlan(WriteModel):
    """Room in the capture checklist."""

    id: str
    label: str
    size: Literal["small", "medium", "large"] = "medium"
    order_index: int = 0
    waypoints: list[CaptureWaypointPlan] = Field(default_factory=list)


class CapturePlan(WriteModel):
    """Full session plan stored on CaptureSession.plan."""

    template: str | None = None  # e.g. "1bhk", "2bhk", "custom"
    rooms: list[CaptureRoomPlan] = Field(default_factory=list)


class CaptureDeviceInfo(WriteModel):
    platform: DevicePlatform | None = None
    model: str | None = None
    os_version: str | None = None
    app_version: str | None = None


class CapturePose(WriteModel):
    position_m: dict[str, float] | None = None  # {x,y,z}
    position_frame: str = "session_local"
    orientation_quat: dict[str, float] | None = None
    yaw_deg: float | None = None
    pitch_deg: float | None = None
    roll_deg: float | None = None
    tracking_quality: Literal["good", "limited", "unavailable"] | None = None
    tracking_backend: CaptureTrackingBackend = CaptureTrackingBackend.imu_pdr


class CaptureCameraInfo(WriteModel):
    intrinsics: dict[str, float] | None = None
    fov_h_deg: float | None = None
    resolution: list[int] | None = None
    distortion: FrameDistortion | None = None


class CaptureQuality(WriteModel):
    blur_score: float | None = None
    exposure_ok: bool | None = None


class CaptureFrameMetadata(WriteModel):
    """Per-frame metadata attached when registering an uploaded image."""

    capture_mode: CaptureMode = CaptureMode.multi_yaw
    timestamp_iso: str | None = None
    device: CaptureDeviceInfo | None = None
    pose: CapturePose | None = None
    camera: CaptureCameraInfo | None = None
    quality: CaptureQuality | None = None
    exposure: FrameExposure | None = None
    white_balance: FrameWhiteBalance | None = None
    timestamp_s: Finite | None = Field(default=None, ge=0)
    target: FrameTarget | None = None
    compass_heading_deg: Heading | None = None
    extra: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Session request / response
# ---------------------------------------------------------------------------


class _CaptureSessionFields(WriteModel):
    lens: str | None = Field(default=None, min_length=1, max_length=64)
    pose_source: CaptureTrackingBackend | None = None
    extra: CaptureMeta | None = None

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        if len(self.model_dump_json(exclude_none=True).encode()) > 8192:
            raise ValueError("capture metadata exceeds 8 KiB")
        return self


class CaptureSessionMeta(_CaptureSessionFields):
    """New metadata must name the actual capture mode."""

    capture_mode: CaptureModeName


class CaptureSessionMetaResponse(_CaptureSessionFields):
    """Historical sessions can predate explicit mode selection."""

    capture_mode: CaptureModeName | None = None


class CaptureReplace(WriteModel):
    room_id: str = Field(min_length=1, max_length=64)
    waypoint_id: str = Field(min_length=1, max_length=64)
    scene_id: str = Field(min_length=1, max_length=36)


class CaptureSessionComplete(WriteModel):
    capture_mode: CaptureModeName | None = Field(
        default=None, description="Supply the actual mode if the session was created without one."
    )
    replace: list[CaptureReplace] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def _distinct_targets(self) -> Self:
        groups = {(r.room_id, r.waypoint_id) for r in self.replace}
        if len(groups) != len(self.replace) or len({r.scene_id for r in self.replace}) != len(
            self.replace
        ):
            raise ValueError("each replacement needs its own waypoint and scene")
        return self


class CaptureProcessingItem(BaseModel):
    room_id: str
    waypoint_id: str
    scene_id: str
    job_id: str
    frame_count: int
    replaced: bool
    status: AIJobStatus
    next_job_id: str | None = None


class CaptureSkipped(BaseModel):
    room_id: str
    waypoint_id: str
    reason: Literal[
        "too_few_frames", "too_many_frames", "missing_source", "missing_pose", "missing_intrinsics"
    ]


class CaptureProcessing(BaseModel):
    items: list[CaptureProcessingItem]
    skipped: list[CaptureSkipped]
    started_at: UtcDateTime


class CaptureSessionCreate(WriteModel):
    tour_id: str | None = Field(default=None, min_length=1, max_length=36)
    property_id: LinkedPropertyId | None = None
    capture_meta: CaptureSessionMeta | None = None
    location: CaptureLocation | None = None
    title: str = Field(..., min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    plan: CapturePlan | None = None
    device_info: CaptureDeviceInfo | None = None

    @model_validator(mode="after")
    def _metadata_size(self) -> Self:
        values = self.model_dump(
            mode="json", include={"capture_meta", "device_info"}, exclude_none=True
        )
        if len(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()) > 7800:
            raise ValueError("leave room for compass and waypoint metadata")
        return self


class CaptureSessionUpdate(PatchModel):
    """PATCH body. status moves only along the transitions in services.capture.sessions.

    error_message is stored only with a transition to status "failed". In any other
    request it is ignored, not rejected.
    """

    title: Annotated[str | None, NotNullable] = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    status: Annotated[CaptureSessionStatus | None, NotNullable] = None
    progress: Annotated[int | None, NotNullable] = Field(default=None, ge=0, le=100)
    plan: CapturePlan | None = None
    device_info: CaptureDeviceInfo | None = None
    error_message: str | None = Field(default=None, max_length=2000)


class CaptureFrameCreate(WriteModel):
    """Register a frame that was already uploaded via /upload or presigned."""

    room_id: str = Field(..., min_length=1, max_length=64)
    room_label: str | None = Field(default=None, max_length=255)
    waypoint_id: str = Field(..., min_length=1, max_length=64)
    waypoint_index: int = Field(default=0, ge=0, le=PG_INT4_MAX)
    frame_index: int = Field(default=0, ge=0, le=PG_INT4_MAX)
    r2_key: str | None = Field(default=None, min_length=1, max_length=500)
    media_file_id: str | None = Field(default=None, min_length=1, max_length=36)
    image_url: str | None = Field(default=None, max_length=500)
    metadata: CaptureFrameMetadata | None = None

    @field_validator("image_url")
    @classmethod
    def _image_url_must_be_http(cls, value: str | None) -> str | None:
        """Reject javascript:, data:, and arbitrary non-URL values.

        http(s) is accepted so local-dev / LAN capture servers keep working;
        every other scheme (or a string that is not a URL at all) is refused
        before the frame is stored.
        """
        if value is None:
            return None
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("image_url must be an absolute http(s) URL")
        return value


class CaptureFrameResponse(BaseModel):
    id: str
    session_id: str
    room_id: str
    room_label: str | None = None
    waypoint_id: str
    waypoint_index: int
    frame_index: int
    r2_key: str | None = Field(default=None, min_length=1, max_length=500)
    media_file_id: str | None = Field(default=None, min_length=1, max_length=36)
    image_url: str | None = None
    metadata: dict[str, Any] | None = Field(
        default=None,
        validation_alias="frame_metadata",
    )
    created_at: UtcDateTime

    model_config = ConfigDict(
        from_attributes=True,
        validate_by_name=True,
        validate_by_alias=True,
    )


class CaptureSessionResponse(BaseModel):
    capture_meta: CaptureSessionMetaResponse | None = None
    processing: CaptureProcessing | None = None
    created_tour: bool = False
    id: str
    user_id: int
    title: str
    description: str | None = None
    status: CaptureSessionStatus
    progress: int
    plan: dict[str, Any] | None = None
    device_info: dict[str, Any] | None = None
    tour_id: str | None = None
    error_message: str | None = None
    frame_count: int = 0
    created_at: UtcDateTime
    updated_at: UtcDateTime

    model_config = ConfigDict(from_attributes=True)


class CaptureSessionDetail(CaptureSessionResponse):
    frames: list[CaptureFrameResponse] = Field(default_factory=list)
