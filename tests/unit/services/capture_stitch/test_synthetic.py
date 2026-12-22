"""Synthetic captures: target plan parity with mobile, pinhole rendering, noise model."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from app.services.capture_stitch.geometry import (
    arkit_to_cv,
    quat_to_matrix,
    rotation_angle_deg,
    rotation_from_yaw_pitch,
)
from app.services.capture_stitch.log_format import Quat, load_capture_log
from app.services.capture_stitch.synthetic import (
    PHONE_MAIN,
    PHONE_ULTRAWIDE,
    NoiseModel,
    make_synthetic_capture,
    plan_targets,
    render_pinhole,
)

from ._pano import make_test_pano


def _red_block_pano(lon_deg: float, width: int = 720) -> np.ndarray:
    pano = np.zeros((width // 2, width, 3), dtype=np.uint8)
    cx = int(round((lon_deg + 180.0) / 360.0 * width - 0.5))
    cy = width // 4
    pano[cy - 4 : cy + 5, cx - 4 : cx + 5] = (0, 0, 255)
    return pano


def test_plan_matches_mobile_planner_main() -> None:
    targets = plan_targets(PHONE_MAIN)
    # Mobile CaptureTargetPlanner gives 24 targets for this FOV; we add the nadir.
    assert len(targets) == 25
    assert targets[-1] == (0.0, -90.0)
    assert targets[0] == (0.0, 0.0)


def test_plan_ultrawide_is_smaller() -> None:
    assert len(plan_targets(PHONE_ULTRAWIDE)) < len(plan_targets(PHONE_MAIN))


def test_render_centre_samples_forward_pixel() -> None:
    frame = render_pinhole(_red_block_pano(0.0), PHONE_MAIN, np.eye(3))
    assert frame.shape == (PHONE_MAIN.height, PHONE_MAIN.width, 3)
    assert tuple(frame[PHONE_MAIN.height // 2, PHONE_MAIN.width // 2]) == (0, 0, 255)


def test_render_yaw_90_samples_east() -> None:
    frame = render_pinhole(_red_block_pano(90.0), PHONE_MAIN, rotation_from_yaw_pitch(90, 0))
    assert tuple(frame[PHONE_MAIN.height // 2, PHONE_MAIN.width // 2]) == (0, 0, 255)


def test_synthetic_capture_is_loadable(tmp_path: Path) -> None:
    out = make_synthetic_capture(make_test_pano(512), tmp_path / "cap", source_name="test")
    loaded = load_capture_log(out)
    assert len(loaded.log.frames) == 25
    assert loaded.log.mode == "synthetic"
    assert loaded.log.frames[0].resolution == (PHONE_MAIN.width, PHONE_MAIN.height)
    truth = json.loads((out / "truth.json").read_text())
    assert truth["schema"] == "tours360.capture-truth/1"
    assert len(truth["frames"]) == 25


def _seed_vs_truth(out: Path) -> list[float]:
    loaded = load_capture_log(out)
    truth = json.loads((out / "truth.json").read_text())["frames"]
    errors = []
    for frame, t in zip(loaded.log.frames, truth, strict=True):
        seed = arkit_to_cv(quat_to_matrix(frame.pose.orientation_quat))
        true = arkit_to_cv(quat_to_matrix(Quat(**t["orientation_quat"])))
        errors.append(rotation_angle_deg(seed, true))
    return errors


def test_seed_noise_within_model(tmp_path: Path) -> None:
    errors = _seed_vs_truth(make_synthetic_capture(make_test_pano(256), tmp_path / "a"))
    assert max(errors) <= 3.0 + 1e-9
    assert max(errors) > 0.5  # the noise is applied


def test_outlier_noise(tmp_path: Path) -> None:
    noise = NoiseModel(outliers=(3,))
    errors = _seed_vs_truth(make_synthetic_capture(make_test_pano(256), tmp_path / "b", noise=noise))
    assert errors[3] >= 3.0
