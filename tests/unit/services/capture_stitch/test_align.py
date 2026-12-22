"""Pose-seeded alignment: gate, per-component bundle adjustment, isolated frames keep seeds."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.capture_stitch.align import (
    GATE_DEG,
    _gate_pairs,
    align_frames,
    relative_rotation_from_homography,
)
from app.services.capture_stitch.geometry import (
    FloatArray,
    arkit_to_cv,
    axis_angle,
    best_fit_rotation,
    intrinsics_matrix,
    quat_to_matrix,
    rotation_angle_deg,
    rotation_from_yaw_pitch,
)
from app.services.capture_stitch.log_format import Quat, load_capture_log
from app.services.capture_stitch.synthetic import NoiseModel, make_synthetic_capture

from ._pano import make_test_pano


@dataclass
class Capture:
    images: list[np.ndarray]
    intrinsics: list[FloatArray]
    seeds: list[FloatArray]
    truth: list[FloatArray]


def _capture(out: Path, noise: NoiseModel) -> Capture:
    make_synthetic_capture(make_test_pano(2048), out, noise=noise)
    loaded = load_capture_log(out)
    truth_rows = json.loads((out / "truth.json").read_text())["frames"]
    return Capture(
        images=[cv2.imread(str(p)) for p in loaded.frame_paths],
        intrinsics=[intrinsics_matrix(f.intrinsics) for f in loaded.log.frames],
        seeds=[arkit_to_cv(quat_to_matrix(f.pose.orientation_quat)) for f in loaded.log.frames],
        truth=[arkit_to_cv(quat_to_matrix(Quat(**t["orientation_quat"]))) for t in truth_rows],
    )


def _errors(rotations: list[FloatArray], truth: list[FloatArray]) -> list[float]:
    g = best_fit_rotation(truth, rotations)
    return [rotation_angle_deg(g @ r, t) for r, t in zip(rotations, truth, strict=True)]


@pytest.fixture(scope="module")
def drift_capture(tmp_path_factory: pytest.TempPathFactory) -> Capture:
    return _capture(tmp_path_factory.mktemp("drift"), NoiseModel(jitter_deg=1.0, drift_deg=2.0))


def test_relative_rotation_from_exact_homography() -> None:
    k = np.array([[470.0, 0.0, 240.0], [0.0, 470.0, 320.0], [0.0, 0.0, 1.0]])
    r_i = rotation_from_yaw_pitch(10, 5)
    r_j = rotation_from_yaw_pitch(40, -3) @ axis_angle(np.array([0.0, 0.0, 1.0]), 2.0)
    kc = np.diag([470.0, 470.0, 1.0])  # principal point at the image centre
    h = kc @ r_j.T @ r_i @ np.linalg.inv(kc)
    rel = relative_rotation_from_homography(h * 3.7, k, k, (480, 640), (480, 640))
    assert rotation_angle_deg(rel, r_j.T @ r_i) < 1e-6


def test_recovers_rotations_under_drift_noise(drift_capture: Capture) -> None:
    c = drift_capture
    res = align_frames(c.images, c.intrinsics, c.seeds)
    errors = _errors(res.rotations_cv, c.truth)
    connected = [e for i, e in enumerate(errors) if i not in res.isolated]
    seed_errors = _errors(c.seeds, c.truth)
    assert len(connected) >= 20
    assert max(connected) < 0.5, errors
    assert float(np.mean(errors)) < 0.3, errors
    assert float(np.mean(errors)) < float(np.mean(seed_errors))
    assert res.pairs_kept > 0


def test_outlier_frames_are_isolated(tmp_path: Path) -> None:
    c = _capture(tmp_path / "cap", NoiseModel(outliers=(3, 12)))
    res = align_frames(c.images, c.intrinsics, c.seeds)
    assert {3, 12} <= set(res.isolated)
    for k in (3, 12):
        assert np.allclose(res.rotations_cv[k], res.seeds_cv[k])
    assert res.pairs_rejected > 0


def test_textureless_frame_keeps_seed_pose(drift_capture: Capture) -> None:
    c = drift_capture
    images = list(c.images)
    images[5] = np.full_like(images[5], 128)
    res = align_frames(images, c.intrinsics, c.seeds)
    assert 5 in res.isolated
    assert np.allclose(res.rotations_cv[5], res.seeds_cv[5])
    errors = _errors(res.rotations_cv, c.truth)
    assert max(e for i, e in enumerate(errors) if i not in res.isolated) < 0.5


def test_alignment_is_repeatable(drift_capture: Capture) -> None:
    c = drift_capture
    cv2.setRNGSeed(12345)
    first = align_frames(c.images, c.intrinsics, c.seeds)
    cv2.randu(np.zeros((64, 64), np.float32), 0, 1)  # move the global RNG
    cv2.setRNGSeed(999)
    second = align_frames(c.images, c.intrinsics, c.seeds)
    assert first.components == second.components
    assert (first.pairs_kept, first.pairs_rejected) == (second.pairs_kept, second.pairs_rejected)
    for a, b in zip(first.rotations_cv, second.rotations_cv, strict=True):
        assert np.array_equal(a, b)


def test_components_partition_frames(drift_capture: Capture) -> None:
    c = drift_capture
    res = align_frames(c.images, c.intrinsics, c.seeds)
    members = sorted(i for comp in res.components for i in comp)
    assert members == list(range(len(c.images)))
    assert res.isolated == sorted(comp[0] for comp in res.components if len(comp) == 1)


K_TEST = np.array([[470.0, 0.0, 240.0], [0.0, 470.0, 320.0], [0.0, 0.0, 1.0]])
SIZE_TEST = (480, 640)


def _pair_matches(h: np.ndarray | None) -> list[cv2.detail.MatchesInfo]:
    """Two-frame pairwise list in OpenCV order (i * n + j); ``h`` maps frame 0 to frame 1."""
    out = []
    for i in range(2):
        for j in range(2):
            m = cv2.detail.MatchesInfo()
            m.src_img_idx, m.dst_img_idx = (i, j) if i != j else (-1, -1)
            if i != j:
                m.confidence = 1.5
                m.num_inliers = 40
                if h is not None:
                    m.H = h if i == 0 else np.linalg.inv(h)
            out.append(m)
    return out


def _homography(r_i: FloatArray, r_j: FloatArray) -> np.ndarray:
    kc = np.diag([470.0, 470.0, 1.0])
    return np.asarray(kc @ r_j.T @ r_i @ np.linalg.inv(kc))


def test_gate_rejects_confident_pair_without_homography() -> None:
    # OpenCV can return confidence > 1 with an empty H when the inlier refit fails.
    seeds = [rotation_from_yaw_pitch(0, 0), rotation_from_yaw_pitch(30, 0)]
    matches = _pair_matches(None)
    kept, rejected = _gate_pairs(matches, [K_TEST, K_TEST], seeds, [SIZE_TEST, SIZE_TEST], GATE_DEG)
    assert (kept, rejected) == (0, 1)
    assert matches[1].confidence == 0.0 and matches[2].confidence == 0.0
    assert matches[1].num_inliers == 0 and matches[2].num_inliers == 0


def test_gate_decides_both_directions_together() -> None:
    seeds = [rotation_from_yaw_pitch(0, 0), rotation_from_yaw_pitch(30, 0)]
    sizes = [SIZE_TEST, SIZE_TEST]
    agree = _pair_matches(_homography(seeds[0], rotation_from_yaw_pitch(31, 0)))
    assert _gate_pairs(agree, [K_TEST, K_TEST], seeds, sizes, GATE_DEG) == (1, 0)
    assert agree[1].confidence == 1.5 and agree[2].confidence == 1.5

    disagree = _pair_matches(_homography(seeds[0], rotation_from_yaw_pitch(36, 0)))
    assert _gate_pairs(disagree, [K_TEST, K_TEST], seeds, sizes, GATE_DEG) == (0, 1)
    assert disagree[1].confidence == 0.0 and disagree[2].confidence == 0.0
