"""Replay a capture log: align, compose, and write ``pano.jpg`` + ``report.json``."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.align import align_frames
from app.services.capture_stitch.compose import compose_equirect
from app.services.capture_stitch.geometry import arkit_to_cv, intrinsics_matrix, quat_to_matrix
from app.services.capture_stitch.log_format import CaptureLogError, Quat, load_capture_log
from app.services.capture_stitch.metrics import (
    pose_correction_deg,
    seam_residual_px,
    truth_error_deg,
)

REPORT_SCHEMA = "tours360.replay-report/1"
PANO_FILE = "pano.jpg"
REPORT_FILE = "report.json"
TRUTH_FILE = "truth.json"
JPEG_QUALITY = 92


def _pair(values: tuple[float, float] | None, first: str, second: str) -> dict[str, float] | None:
    if values is None:
        return None
    return {first: round(values[0], 4), second: round(values[1], 4)}


def _load_truth(path: Path, count: int) -> list[npt.NDArray[np.float64]]:
    """Truth rotations (OpenCV frame) of ``truth.json``. A bad file raises ``CaptureLogError``."""
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))["frames"]
        quats = [Quat.model_validate(row["orientation_quat"]) for row in rows]
    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise CaptureLogError(f"{TRUTH_FILE} is not valid: {exc}") from exc
    if len(quats) != count:
        raise CaptureLogError(f"{TRUTH_FILE} has {len(quats)} frames, the log has {count}")
    return [arkit_to_cv(quat_to_matrix(q)) for q in quats]


def replay_capture(capture: Path, out_dir: Path, width: int = 8192) -> dict[str, Any]:
    """Process one capture log (directory or zip) and return the report written to ``out_dir``."""
    t0 = time.perf_counter()
    loaded = load_capture_log(capture)
    frames = loaded.log.frames
    images: list[npt.NDArray[np.uint8]] = []
    for frame, path in zip(frames, loaded.frame_paths, strict=True):
        image = cv2.imread(str(path), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
        if image is None:
            raise CaptureLogError(f"cannot decode {frame.file}")
        if (image.shape[1], image.shape[0]) != frame.resolution:
            raise CaptureLogError(
                f"{frame.file} is {image.shape[1]}x{image.shape[0]}, the log says "
                f"{frame.resolution[0]}x{frame.resolution[1]}"
            )
        # IMREAD_COLOR always decodes to 8-bit, so this makes no copy.
        images.append(np.asarray(image, dtype=np.uint8))
    intrinsics = [intrinsics_matrix(f.intrinsics) for f in frames]
    distorted = sum(1 for f in frames if f.distortion is not None)
    seeds = [arkit_to_cv(quat_to_matrix(f.pose.orientation_quat)) for f in frames]
    truth_file = loaded.root / TRUTH_FILE
    truth = _load_truth(truth_file, len(frames)) if truth_file.is_file() else None
    t_load = time.perf_counter()

    alignment = align_frames(images, intrinsics, seeds)
    t_align = time.perf_counter()

    composed = compose_equirect(images, intrinsics, alignment.rotations_cv, width)
    t_compose = time.perf_counter()

    main_component = max(alignment.components, key=len)
    warnings = list(alignment.warnings)
    if distorted:
        warnings.append(f"distortion ignored for {distorted} frame(s): frames are treated as pinhole")
    truth_error = None
    if truth is not None:
        truth_error = _pair(truth_error_deg(alignment.rotations_cv, truth, main_component), "mean", "max_main")

    timestamps = [f.timestamp_s for f in frames]
    good = sum(1 for f in frames if f.pose.tracking_quality == "good")
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "session_id": loaded.log.session_id,
        "mode": loaded.log.mode,
        "frames": len(frames),
        "components": sorted((len(c) for c in alignment.components), reverse=True),
        "isolated": alignment.isolated,
        "main_component_fraction": round(len(main_component) / len(frames), 4),
        "pairs": {"kept": alignment.pairs_kept, "rejected": alignment.pairs_rejected},
        "pose_correction_deg": _pair(pose_correction_deg(alignment), "mean", "max"),
        "seam_residual_px_at_8192": _pair(seam_residual_px(alignment, intrinsics), "mean", "p95"),
        "overlap_diff_gray": None if composed.overlap_diff is None else round(composed.overlap_diff, 3),
        "coverage": round(composed.coverage, 4),
        "tracking_good_fraction": round(good / len(frames), 4) if frames else 0.0,
        "capture_duration_s": round(max(timestamps) - min(timestamps), 3) if timestamps else 0.0,
        "truth_error_deg": truth_error,
        "warnings": warnings,
        "output": {"file": PANO_FILE, "width": width},
        "timings_s": {
            "load": round(t_load - t0, 3),
            "align": round(t_align - t_load, 3),
            "compose": round(t_compose - t_align, 3),
        },
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    pano_path = out_dir / PANO_FILE
    if not cv2.imwrite(str(pano_path), np.ascontiguousarray(composed.pano), [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY]):
        raise OSError(f"cannot write {pano_path}")
    (out_dir / REPORT_FILE).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
