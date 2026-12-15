"""Equirect composition: coverage, fidelity to the source, dateline continuity, poles."""

from __future__ import annotations

import json
from dataclasses import dataclass

import cv2
import numpy as np
import pytest

from app.services.capture_stitch.compose import ComposeResult, compose_equirect
from app.services.capture_stitch.geometry import (
    FloatArray,
    arkit_to_cv,
    intrinsics_matrix,
    quat_to_matrix,
)
from app.services.capture_stitch.log_format import Quat, load_capture_log
from app.services.capture_stitch.synthetic import make_synthetic_capture

from ._pano import make_test_pano

WIDTH = 1024


@dataclass
class Composed:
    source: np.ndarray
    result: ComposeResult
    images: list[np.ndarray]
    intrinsics: list[FloatArray]
    truth: list[FloatArray]
    seeds: list[FloatArray]


@pytest.fixture(scope="module")
def composed(tmp_path_factory: pytest.TempPathFactory) -> Composed:
    out = tmp_path_factory.mktemp("compose")
    source = make_test_pano(WIDTH)
    make_synthetic_capture(source, out)
    loaded = load_capture_log(out)
    images = [cv2.imread(str(p)) for p in loaded.frame_paths]
    intrinsics = [intrinsics_matrix(f.intrinsics) for f in loaded.log.frames]
    truth_rows = json.loads((out / "truth.json").read_text())["frames"]
    truth = [arkit_to_cv(quat_to_matrix(Quat(**t["orientation_quat"]))) for t in truth_rows]
    seeds = [arkit_to_cv(quat_to_matrix(f.pose.orientation_quat)) for f in loaded.log.frames]
    result = compose_equirect(images, intrinsics, truth, WIDTH)
    return Composed(source, result, images, intrinsics, truth, seeds)


def test_compose_reproduces_source(composed: Composed) -> None:
    res = composed.result
    assert res.coverage >= 0.98
    rows = slice(int(WIDTH / 2 * 0.1), int(WIDTH / 2 * 0.9))
    mae = float(np.mean(np.abs(res.pano[rows].astype(np.int16) - composed.source[rows].astype(np.int16))))
    assert mae < 10.0, mae


def test_no_seam_gap_at_dateline(composed: Composed) -> None:
    # The test panorama is not periodic, so compare each edge band with the source,
    # not the two edges with each other.
    pano = composed.result.pano.astype(np.int16)
    source = composed.source.astype(np.int16)
    rows = slice(int(WIDTH / 2 * 0.1), int(WIDTH / 2 * 0.9))

    def mae(cols: slice) -> float:
        return float(np.mean(np.abs(pano[rows, cols] - source[rows, cols])))

    interior = mae(slice(64, WIDTH - 64))
    assert mae(slice(0, 8)) <= 1.5 * interior, (mae(slice(0, 8)), interior)
    assert mae(slice(WIDTH - 8, WIDTH)) <= 1.5 * interior, (mae(slice(WIDTH - 8, WIDTH)), interior)


def test_pole_frames_cover_poles(composed: Composed) -> None:
    mask = composed.result.mask
    band = max(1, int(mask.shape[0] * 0.02))
    assert float(np.mean(mask[:band] > 0)) >= 0.95
    assert float(np.mean(mask[-band:] > 0)) >= 0.95


def test_dateline_frames_are_placed_twice(composed: Composed) -> None:
    # 25 frames; yaw-180 frames spill past the dateline and get a second placement.
    assert composed.result.placements > len(composed.images)


def test_overlap_diff_sees_misplaced_frames(composed: Composed) -> None:
    # Seed poses (about 0.8 deg off) must look clearly worse than the truth, with no feature matches involved.
    at_truth = composed.result.overlap_diff
    at_seeds = compose_equirect(composed.images, composed.intrinsics, composed.seeds, WIDTH).overlap_diff
    assert at_truth is not None and at_seeds is not None
    assert at_seeds > 2.0 * at_truth, (at_truth, at_seeds)


def test_output_shape(composed: Composed) -> None:
    res = compose_equirect(composed.images, composed.intrinsics, composed.truth, 2048)
    assert res.pano.shape == (1024, 2048, 3)
    assert res.pano.dtype == np.uint8
    assert res.mask.shape == (1024, 2048)


def test_rejects_mismatched_lengths(composed: Composed) -> None:
    with pytest.raises(ValueError):
        compose_equirect(composed.images[:3], composed.intrinsics, composed.truth, WIDTH)


def test_rejects_odd_width(composed: Composed) -> None:
    with pytest.raises(ValueError):
        compose_equirect(composed.images, composed.intrinsics, composed.truth, 1023)

