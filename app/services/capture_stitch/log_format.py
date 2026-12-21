"""Capture log v1: typed models, loader for a session directory or zip, and writer.

The JSON key order of :func:`write_capture_log` is the model field order, which
matches the golden example ``tests/fixtures/capture_log/v1_example.json``.
"""

from __future__ import annotations

import json
import math
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

SCHEMA_ID = "tours360.capture-log/1"
SESSION_FILE = "session.json"
_QUAT_TOLERANCE = 1e-3


class CaptureLogError(ValueError):
    """The capture log is missing, malformed, or references missing files."""


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Quat(_Model):
    w: float
    x: float
    y: float
    z: float


class Vec3(_Model):
    x: float
    y: float
    z: float


class Intrinsics(_Model):
    fx: float = Field(gt=0)
    fy: float = Field(gt=0)
    cx: float
    cy: float


class Distortion(_Model):
    model: Literal["apple_lut"]
    lookup_table: list[float]
    center: tuple[float, float]


class FrameTarget(_Model):
    index: int = Field(ge=0)
    yaw_deg: float
    pitch_deg: float


class FramePose(_Model):
    orientation_quat: Quat
    position_m: Vec3 | None
    tracking_quality: Literal["good", "limited", "unavailable"]
    tracking_backend: Literal["arkit", "coremotion", "game_rotation_vector", "synthetic"]

    @field_validator("orientation_quat")
    @classmethod
    def _unit_quaternion(cls, q: Quat) -> Quat:
        norm = math.sqrt(q.w * q.w + q.x * q.x + q.y * q.y + q.z * q.z)
        if not math.isfinite(norm) or abs(norm - 1.0) > _QUAT_TOLERANCE:
            raise ValueError(f"orientation_quat must be a unit quaternion (norm {norm:.6f})")
        return q


class Exposure(_Model):
    duration_s: float = Field(gt=0)
    iso: float = Field(gt=0)
    locked: bool


class WhiteBalance(_Model):
    gains_rgb: tuple[float, float, float]
    locked: bool


class DeviceInfo(_Model):
    platform: Literal["ios", "android", "synthetic"]
    model: str
    os_version: str
    app_version: str


class CaptureFrame(_Model):
    index: int = Field(ge=0)
    file: str
    target: FrameTarget | None
    timestamp_s: float = Field(ge=0)
    resolution: tuple[int, int]
    intrinsics: Intrinsics
    distortion: Distortion | None
    pose: FramePose
    exposure: Exposure | None
    white_balance: WhiteBalance | None

    @field_validator("resolution")
    @classmethod
    def _positive_resolution(cls, value: tuple[int, int]) -> tuple[int, int]:
        if value[0] <= 0 or value[1] <= 0:
            raise ValueError("resolution must be positive")
        return value


class CaptureLog(_Model):
    schema_id: str = Field(alias="schema")
    session_id: str = Field(min_length=1)
    created_at: str
    mode: Literal["arkit_main", "motion_ultrawide", "tripod_reference", "synthetic"]
    device: DeviceInfo
    frames: list[CaptureFrame] = Field(min_length=1)


@dataclass(frozen=True)
class LoadedCapture:
    """A validated capture log with absolute frame paths."""

    log: CaptureLog
    root: Path
    frame_paths: list[Path]


def _format_validation_error(err: ValidationError) -> str:
    parts = []
    for item in err.errors():
        location = ".".join(str(p) for p in item["loc"])
        parts.append(f"{location}: {item['msg']}")
    return "; ".join(parts)


def _extract_zip(path: Path) -> Path:
    target = Path(tempfile.mkdtemp(prefix="capture_log_"))
    try:
        with zipfile.ZipFile(path) as zf:
            for member in zf.namelist():
                resolved = (target / member).resolve()
                if not resolved.is_relative_to(target.resolve()):
                    raise CaptureLogError(f"zip entry escapes the archive: {member}")
            zf.extractall(target)
    except zipfile.BadZipFile as exc:
        raise CaptureLogError(f"{path.name} is not a valid zip: {exc}") from exc
    matches = sorted(target.rglob(SESSION_FILE), key=lambda p: len(p.parts))
    if not matches:
        raise CaptureLogError(f"{SESSION_FILE} not found in {path.name}")
    return matches[0].parent


def load_capture_log(path: Path) -> LoadedCapture:
    """Load a capture log from a session directory or a ``.zip`` of one."""
    root = _extract_zip(path) if path.is_file() and path.suffix == ".zip" else path
    session_file = root / SESSION_FILE
    if not session_file.is_file():
        raise CaptureLogError(f"{SESSION_FILE} not found in {root}")
    try:
        raw = json.loads(session_file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CaptureLogError(f"{SESSION_FILE} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA_ID:
        found = raw.get("schema") if isinstance(raw, dict) else None
        raise CaptureLogError(f"schema must be {SCHEMA_ID!r}, found {found!r}")
    try:
        log = CaptureLog.model_validate(raw)
    except ValidationError as exc:
        raise CaptureLogError(_format_validation_error(exc)) from exc

    frame_paths: list[Path] = []
    for frame in log.frames:
        frame_path = (root / frame.file).resolve()
        if not frame_path.is_relative_to(root.resolve()):
            raise CaptureLogError(f"frame file escapes the session directory: {frame.file}")
        if not frame_path.is_file():
            raise CaptureLogError(f"frame file missing: {frame.file}")
        frame_paths.append(frame_path)
    return LoadedCapture(log=log, root=root, frame_paths=frame_paths)


def write_capture_log(log: CaptureLog, root: Path) -> Path:
    """Write ``root/session.json`` in contract key order and return its path."""
    root.mkdir(parents=True, exist_ok=True)
    out = root / SESSION_FILE
    payload = log.model_dump(mode="json", by_alias=True)
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out
