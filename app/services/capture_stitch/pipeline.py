"""Pose-guided stitch v3. All I/O and the final delivery gate belong to the worker."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from app.services.capture_stitch.align import GATE_DEG, AlignmentResult, align_frames
from app.services.capture_stitch.compose import ImageArray, compose_equirect
from app.services.capture_stitch.geometry import FloatArray, arkit_to_cv, quat_to_matrix
from app.services.capture_stitch.log_format import Quat
from app.services.capture_stitch.metrics import pose_correction_deg, seam_residual_px
from app.services.capture_stitch.nadir import BoolMask, Inpainter, NadirFill, fill_nadir
from app.services.capture_stitch.undistort import scale_intrinsics

FEATURE_LONG_SIDE = 1600
COMPOSE_FX_FACTOR = 1.25
MIN_MAIN_COMPONENT_FRACTION = 0.5


@dataclass
class StitchV3Frame:
    image: ImageArray
    k: FloatArray
    seed_cv: FloatArray
    tracking_quality: str | None = None


@dataclass
class StitchV3Output:
    pano: ImageArray
    coverage_mask: BoolMask
    fill_mask: ImageArray
    quality: dict[str, Any]
    alignment: AlignmentResult


def seed_from_capture_quat(q: Mapping[str, float]) -> FloatArray:
    """Convert the capture log's camera-to-world pose to the OpenCV frame."""
    values = Quat.model_validate(q)
    norm = math.hypot(values.w, values.x, values.y, values.z)
    if not math.isfinite(norm) or abs(norm - 1) > 1e-3:
        raise ValueError("expected a unit camera quaternion")
    return arkit_to_cv(quat_to_matrix(values))


def _scaled(
    frames: list[StitchV3Frame], width: int | None
) -> tuple[list[ImageArray], list[FloatArray]]:
    """Scale features by long side and composition by the panorama's angular resolution."""
    images: list[ImageArray] = []
    intrinsics: list[FloatArray] = []
    for frame in frames:
        h, w = frame.image.shape[:2]
        scale = (
            FEATURE_LONG_SIDE / max(w, h)
            if width is None
            else COMPOSE_FX_FACTOR * width / (2 * math.pi * frame.k[0, 0])
        )
        if scale >= 1:
            images.append(frame.image)
            intrinsics.append(frame.k)
            continue
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        intrinsics.append(scale_intrinsics(frame.k, (w, h), size, resized=True))
        images.append(
            np.asarray(cv2.resize(frame.image, size, interpolation=cv2.INTER_AREA), dtype=np.uint8)
        )
    return images, intrinsics


def _align(
    frames: list[StitchV3Frame], gate_deg: float
) -> tuple[AlignmentResult, list[FloatArray]]:
    # Let the feature images go before allocating the multiband blender.
    images, intrinsics = _scaled(frames, None)
    alignment = align_frames(images, intrinsics, [f.seed_cv for f in frames], gate_deg)
    return alignment, intrinsics


def stitch_v3(
    frames: list[StitchV3Frame],
    *,
    width: int,
    inpaint: Inpainter | None,
    inpaint_name: str = "none",
    gate_deg: float = GATE_DEG,
) -> StitchV3Output:
    """Stitch calibrated BGR frames. Preserve each unmatched frame at its measured pose."""
    if not 2 <= len(frames) <= 64 or width < 512 or width > 16384 or width % 2:
        raise ValueError("invalid stitch size or frame count")
    start = time.monotonic()
    alignment, features_k = _align(frames, gate_deg)
    correction = pose_correction_deg(alignment)
    residual = seam_residual_px(alignment, features_k, ref_width=8192)
    aligned = time.monotonic()
    images, intrinsics = _scaled(frames, width)
    composed = compose_equirect(images, intrinsics, alignment.rotations_cv, width)
    coverage = composed.mask > 0
    blended = time.monotonic()
    nadir = (
        fill_nadir(composed.pano, coverage, inpaint)
        if inpaint is not None
        else NadirFill(composed.pano, np.zeros_like(composed.mask), 0)
    )
    sizes = sorted((len(component) for component in alignment.components), reverse=True)
    fraction = sizes[0] / len(frames)
    problems = []
    if fraction < MIN_MAIN_COMPONENT_FRACTION:
        problems.append("The main component contains fewer than half of the frames.")
    flags = []
    if alignment.isolated:
        flags.append("isolated_frames")
    if alignment.warnings:
        flags.append("adjustment_fallback")
    if fraction < 0.8:
        flags.append("low_main_component")
    if residual is not None and residual[0] > 6:
        flags.append("high_seam_residual")
    if composed.coverage < 0.98:
        flags.append("coverage_below_98")
    if nadir.filled_fraction:
        flags.append("nadir_filled")
    if any(f.tracking_quality in ("limited", "unavailable") for f in frames):
        flags.append("tracking_limited")
    quality = {
        "schema": "tours360.stitch-quality/1",
        "width": width,
        "height": width // 2,
        "frames": len(frames),
        "frames_used": len(frames),
        "components": sizes,
        "main_component_fraction": fraction,
        "isolated": alignment.isolated,
        "pairs_kept": alignment.pairs_kept,
        "pairs_rejected": alignment.pairs_rejected,
        "pose_correction_deg": {"mean": correction[0], "max": correction[1]}
        if correction
        else None,
        "seam_residual_px_at_8192": {"mean": residual[0], "p95": residual[1]} if residual else None,
        "overlap_diff_gray": composed.overlap_diff,
        "coverage": composed.coverage,
        "nadir_fill_fraction": nadir.filled_fraction,
        "inpaint": inpaint_name if nadir.filled_fraction else "none",
        "flags": flags,
        "problems": problems,
        "passed": not problems,
        "timings_s": {
            "fetch": 0.0,
            "align": aligned - start,
            "compose": blended - aligned,
            "fill": time.monotonic() - blended,
            "encode": 0.0,
        },
    }
    return StitchV3Output(nadir.pano, coverage, nadir.fill_mask, quality, alignment)
