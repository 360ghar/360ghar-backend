"""Synthetic capture logs with known truth, rendered from an equirect panorama.

The target plan ports the mobile ``CaptureTargetPlanner.createPlan``
(``360-tours/mobile/app/lib/features/capture/domain/capture_targets.dart``)
and adds one nadir target. Seed poses follow a drift + jitter noise model,
because phone gyro error is mostly slow drift, not independent jumps.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.geometry import (
    FloatArray,
    axis_angle,
    cv_to_arkit,
    matrix_to_quat,
    rays_to_lonlat,
    rotation_from_yaw_pitch,
)
from app.services.capture_stitch.log_format import (
    CaptureFrame,
    CaptureLog,
    DeviceInfo,
    FramePose,
    FrameTarget,
    Intrinsics,
    write_capture_log,
)

TRUTH_SCHEMA = "tours360.capture-truth/1"
NADIR_TARGET = (0.0, -90.0)
SECONDS_PER_FRAME = 1.5

ImageArray = npt.NDArray[np.uint8]


@dataclass(frozen=True)
class CameraModel:
    """Pinhole camera with square pixels; the principal point defaults to the image centre."""

    width: int
    height: int
    fx: float
    cx: float | None = None
    cy: float | None = None

    @property
    def principal_point(self) -> tuple[float, float]:
        return (
            self.width / 2 if self.cx is None else self.cx,
            self.height / 2 if self.cy is None else self.cy,
        )

    @property
    def hfov_deg(self) -> float:
        return math.degrees(2 * math.atan(self.width / 2 / self.fx))

    @property
    def vfov_deg(self) -> float:
        return math.degrees(2 * math.atan(self.height / 2 / self.fx))

    def matrix(self) -> FloatArray:
        cx, cy = self.principal_point
        return np.array([[self.fx, 0.0, cx], [0.0, self.fx, cy], [0.0, 0.0, 1.0]])


PHONE_MAIN = CameraModel(width=480, height=640, fx=470.0)
PHONE_ULTRAWIDE = CameraModel(width=480, height=640, fx=250.0)


@dataclass(frozen=True)
class NoiseModel:
    """Seed pose error: random jitter per frame, linear yaw drift, optional outliers."""

    jitter_deg: float = 1.0
    drift_deg: float = 2.0
    outliers: tuple[int, ...] = ()
    outlier_deg: float = 5.0
    seed: int = 7


def plan_targets(camera: CameraModel, overlap: float = 0.30) -> list[tuple[float, float]]:
    """(yaw, pitch) targets in degrees: the mobile planner's rings, then the nadir."""
    h, v = camera.hfov_deg, camera.vfov_deg
    ov = min(max(overlap, 0.0), 0.8)
    max_pitch = max(0.0, 90 - v / 2)
    up_levels = [0.0]
    pole_band_bottom = max_pitch - v / 2
    if v / 2 < pole_band_bottom:
        delta = v * (1 - ov)
        p = delta
        while p + v / 2 < pole_band_bottom:
            up_levels.append(p)
            p += delta
        up_levels.append(p)
    if up_levels[-1] < max_pitch:
        up_levels.append(max_pitch)
    ring_order = [0.0, *[p for p in up_levels if p > 0], *[-p for p in reversed(up_levels) if p > 0]]

    targets: list[tuple[float, float]] = []
    for pitch in ring_order:
        az_half = math.degrees(math.atan(math.tan(math.radians(h / 2)) / math.cos(math.radians(pitch))))
        spacing = 2 * az_half * (1 - ov)
        count = max(1, math.ceil(360 / spacing))
        targets.extend((i * 360 / count, pitch) for i in range(count))
    targets.append(NADIR_TARGET)
    return targets


def render_pinhole(pano: ImageArray, camera: CameraModel, r_cv: FloatArray) -> ImageArray:
    """Render the pinhole view of ``pano`` for a CV camera-to-world rotation."""
    pano_h, pano_w = pano.shape[:2]
    u, v = np.meshgrid(np.arange(camera.width, dtype=np.float64), np.arange(camera.height, dtype=np.float64))
    pix = np.stack([u, v, np.ones_like(u)], axis=-1)
    rays = pix @ np.linalg.inv(camera.matrix()).T @ np.asarray(r_cv, dtype=np.float64).T
    lon, lat = rays_to_lonlat(rays)
    map_x = ((lon + math.pi) / (2 * math.pi) * pano_w - 0.5).astype(np.float32)
    map_y = ((math.pi / 2 - lat) / math.pi * pano_h - 0.5).astype(np.float32)
    out = cv2.remap(pano, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    return np.asarray(out, dtype=np.uint8)


def _seed_rotations(truth: list[FloatArray], noise: NoiseModel) -> list[FloatArray]:
    rng = np.random.default_rng(noise.seed)
    n = len(truth)
    seeds: list[FloatArray] = []
    for k, r_true in enumerate(truth):
        drift = rotation_from_yaw_pitch(noise.drift_deg * k / max(n - 1, 1), 0.0)
        jitter = axis_angle(rng.normal(size=3), float(rng.uniform(0.0, noise.jitter_deg)))
        seed = drift @ r_true @ jitter
        if k in noise.outliers:
            seed = seed @ axis_angle(rng.normal(size=3), noise.outlier_deg)
        seeds.append(seed)
    return seeds


def make_synthetic_capture(
    pano: ImageArray,
    out_dir: Path,
    camera: CameraModel = PHONE_MAIN,
    noise: NoiseModel = NoiseModel(),
    source_name: str = "synthetic",
    roll_deg: float = 0.0,
) -> Path:
    """Write a capture log v1 (frames, ``session.json``) plus ``truth.json``; return ``out_dir``.

    ``roll_deg`` rolls every frame about its optical axis. A landscape sensor
    grid with ``roll_deg=90`` is a phone held in portrait (ARKit mode A); the
    target plan then uses the held (swapped) frame size.
    """
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    held = camera
    if math.isclose(abs(roll_deg) % 180.0, 90.0):
        held = CameraModel(width=camera.height, height=camera.width, fx=camera.fx)
    targets = plan_targets(held)
    roll = axis_angle(np.array([0.0, 0.0, 1.0]), roll_deg)
    truth = [rotation_from_yaw_pitch(yaw, pitch) @ roll for yaw, pitch in targets]
    seeds = _seed_rotations(truth, noise)

    frames: list[CaptureFrame] = []
    for k, ((yaw, pitch), r_true, r_seed) in enumerate(zip(targets, truth, seeds, strict=True)):
        name = f"frames/{k:04d}.jpg"
        cv2.imwrite(str(out_dir / name), render_pinhole(pano, camera, r_true), [cv2.IMWRITE_JPEG_QUALITY, 95])
        frames.append(
            CaptureFrame(
                index=k,
                file=name,
                target=FrameTarget(index=k, yaw_deg=yaw, pitch_deg=pitch),
                timestamp_s=SECONDS_PER_FRAME * k,
                resolution=(camera.width, camera.height),
                intrinsics=Intrinsics(
                    fx=camera.fx, fy=camera.fx, cx=camera.principal_point[0], cy=camera.principal_point[1]
                ),
                distortion=None,
                pose=FramePose(
                    orientation_quat=matrix_to_quat(cv_to_arkit(r_seed)),
                    position_m=None,
                    tracking_quality="good",
                    tracking_backend="synthetic",
                ),
                exposure=None,
                white_balance=None,
            )
        )

    log = CaptureLog(
        schema="tours360.capture-log/1",
        session_id=f"synthetic-{source_name}-{noise.seed}",
        created_at="2026-01-01T00:00:00Z",
        mode="synthetic",
        device=DeviceInfo(platform="synthetic", model="synthetic", os_version="n/a", app_version="capture_stitch"),
        frames=frames,
    )
    write_capture_log(log, out_dir)
    truth_payload = {
        "schema": TRUTH_SCHEMA,
        "source": source_name,
        "frames": [
            {"index": k, "orientation_quat": matrix_to_quat(cv_to_arkit(r)).model_dump()} for k, r in enumerate(truth)
        ],
    }
    (out_dir / "truth.json").write_text(json.dumps(truth_payload, indent=2) + "\n", encoding="utf-8")
    return out_dir
