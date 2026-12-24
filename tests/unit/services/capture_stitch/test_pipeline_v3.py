"""Replay real synthetic camera logs against the v3 quality contract."""

from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.schemas.tour_pipeline import StitchV3Quality
from app.services.capture_stitch import geometry as geo
from app.services.capture_stitch.log_format import load_capture_log
from app.services.capture_stitch.metrics import truth_error_deg
from app.services.capture_stitch.pipeline import StitchV3Frame, seed_from_capture_quat, stitch_v3
from app.services.capture_stitch.replay import _load_truth
from app.services.capture_stitch.synthetic import PHONE_MAIN, NoiseModel, make_synthetic_capture

from ._pano import make_test_pano

PIXEL_MAE_LIMIT = 12.0


def capture_frames(path: Path, noise: NoiseModel):
    source = make_test_pano(2048)
    make_synthetic_capture(source, path, PHONE_MAIN, noise)
    log = load_capture_log(path)
    frames = [
        StitchV3Frame(
            cv2.imread(str(file), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION),
            geo.intrinsics_matrix(frame.intrinsics),
            seed_from_capture_quat(frame.pose.orientation_quat.model_dump()),
            "good",
        )
        for frame, file in zip(log.log.frames, log.frame_paths, strict=True)
    ]
    return source, frames, _load_truth(path / "truth.json", len(frames))


@pytest.fixture(scope="module", params=(7, 11, 23))
def noisy_capture(tmp_path_factory, request):
    seed = request.param
    source, frames, truth = capture_frames(
        tmp_path_factory.mktemp("noisy") / "cap",
        NoiseModel(jitter_deg=2.0, drift_deg=0.0, seed=seed),
    )
    return seed, source, truth, stitch_v3(frames, width=1024, inpaint=None)


def test_two_degree_noise_recovers_within_half_degree(noisy_capture):
    seed, _, truth, result = noisy_capture
    a = result.alignment
    _, maximum = truth_error_deg(a.rotations_cv, truth, max(a.components, key=len))
    q = StitchV3Quality.model_validate(result.quality)
    print(f"seed={seed} angle={maximum:.5f} coverage={q.coverage:.6f}")
    assert maximum < 0.5
    assert q.coverage == pytest.approx(result.coverage_mask.mean())
    assert q.coverage >= 0.98
    assert q.passed and q.frames == q.frames_used == len(truth)
    assert q.pose_correction_deg is not None
    assert q.seam_residual_px_at_8192 is not None
    assert q.timings_s.align > 0 and q.timings_s.compose > 0


def test_two_degree_noise_pixel_error_below_limit(noisy_capture):
    seed, source, truth, result = noisy_capture
    a = result.alignment
    main = max(a.components, key=len)
    gauge = geo.best_fit_rotation([truth[i] for i in main], [a.rotations_cv[i] for i in main])
    rays = geo.lonlat_to_rays(*geo.equirect_lonlat(1024))
    lon, lat = geo.rays_to_lonlat(rays @ gauge.T)
    h, w = source.shape[:2]
    reference = cv2.remap(
        source,
        ((0.5 + lon / (2 * math.pi)) * w - 0.5).astype(np.float32),
        ((0.5 - lat / math.pi) * h - 0.5).astype(np.float32),
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_WRAP,
    )
    covered = result.coverage_mask.copy()
    covered[: int(len(covered) * 0.1)] = False
    covered[int(len(covered) * 0.9) :] = False
    mae = cv2.absdiff(result.pano, reference)[covered].mean()
    print(f"seed={seed} pixel_mae={mae:.5f}")
    assert 0 < mae <= PIXEL_MAE_LIMIT


def test_five_degree_outliers_isolated_and_flagged(tmp_path):
    _, frames, _ = capture_frames(
        tmp_path / "outliers", NoiseModel(outliers=(3, 12), outlier_deg=5.0)
    )
    result = stitch_v3(frames, width=1024, inpaint=None)
    q = StitchV3Quality.model_validate(result.quality)
    assert {3, 12} <= set(q.isolated)
    assert "isolated_frames" in q.flags
    assert q.pairs_rejected > 0
    for i in (3, 12):
        np.testing.assert_array_equal(result.alignment.rotations_cv[i], frames[i].seed_cv)


def test_low_main_component_fails_gate(tmp_path):
    _, frames, _ = capture_frames(tmp_path / "flat", NoiseModel())
    for frame in frames[2:]:
        frame.image.fill(128)
    frames[1] = StitchV3Frame(frames[1].image, frames[1].k, frames[1].seed_cv, "limited")
    result = stitch_v3(frames, width=1024, inpaint=None)
    q = StitchV3Quality.model_validate(result.quality)
    assert not q.passed and q.main_component_fraction < 0.5
    assert any("main component" in msg.lower() for msg in q.problems)
    assert {"tracking_limited", "low_main_component"} <= set(q.flags)


@pytest.mark.parametrize("yaw", (0, 90))
def test_seed_from_capture_quat_matches_geometry(yaw):
    rotation = geo.rotation_from_yaw_pitch(yaw, 0)
    quat = geo.matrix_to_quat(geo.cv_to_arkit(rotation))
    np.testing.assert_allclose(seed_from_capture_quat(quat.model_dump()), rotation, atol=1e-10)


@pytest.mark.parametrize("w", (0.0, 1.1, math.nan, math.inf))
def test_reject_non_unit_seed(w):
    with pytest.raises(ValueError):
        seed_from_capture_quat({"w": w, "x": 0, "y": 0, "z": 0})
