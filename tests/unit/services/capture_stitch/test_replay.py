"""Replay pipeline: capture log in, panorama + report out; metrics; CLI exit codes."""

from __future__ import annotations

import dataclasses
import json
import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services.capture_stitch.align import align_frames
from app.services.capture_stitch.geometry import arkit_to_cv, intrinsics_matrix, quat_to_matrix
from app.services.capture_stitch.log_format import CaptureLogError, Quat, load_capture_log
from app.services.capture_stitch.metrics import pose_correction_deg, seam_residual_px
from app.services.capture_stitch.replay import REPORT_SCHEMA, replay_capture
from app.services.capture_stitch.synthetic import CameraModel, make_synthetic_capture

from ._pano import make_test_pano

BACKEND_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture(scope="module")
def capture_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("cap") / "session"
    make_synthetic_capture(make_test_pano(2048), out)
    return out


def test_replay_synthetic_end_to_end(capture_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    report = replay_capture(capture_dir, out, width=1024)
    on_disk = json.loads((out / "report.json").read_text())
    assert on_disk == report
    assert report["schema"] == REPORT_SCHEMA == "tours360.replay-report/1"
    assert (out / "pano.jpg").is_file()
    assert cv2.imread(str(out / "pano.jpg")).shape == (512, 1024, 3)
    assert report["frames"] == 25
    assert report["truth_error_deg"]["max_main"] < 0.5
    assert sum(report["components"]) == 25
    assert report["coverage"] >= 0.98
    assert report["seam_residual_px_at_8192"]["mean"] < 2.5
    assert report["tracking_good_fraction"] == 1.0
    assert report["capture_duration_s"] == pytest.approx(36.0)
    assert report["output"] == {"file": "pano.jpg", "width": 1024}
    assert report["main_component_fraction"] == pytest.approx(report["components"][0] / 25, abs=1e-4)
    assert report["overlap_diff_gray"] is not None and report["overlap_diff_gray"] < 8.0
    assert report["warnings"] == []


def test_replay_mode_a_shape(tmp_path: Path) -> None:
    # Landscape sensor grid, phone held in portrait (90 deg roll), off-centre principal point.
    camera = CameraModel(width=640, height=480, fx=470.0, cx=331.5, cy=236.25)
    capture = make_synthetic_capture(make_test_pano(2048), tmp_path / "cap", camera=camera, roll_deg=90.0)
    report = replay_capture(capture, tmp_path / "out", width=1024)
    assert report["frames"] == 25
    assert report["components"][0] >= 20
    assert report["truth_error_deg"]["mean"] < 0.3
    assert report["truth_error_deg"]["max_main"] < 0.5
    assert report["coverage"] >= 0.98


def test_replay_accepts_zip(capture_dir: Path, tmp_path: Path) -> None:
    archive = shutil.make_archive(str(tmp_path / "capture"), "zip", root_dir=capture_dir.parent, base_dir="session")
    report = replay_capture(Path(archive), tmp_path / "out", width=512)
    assert report["frames"] == 25
    assert report["truth_error_deg"] is not None
    assert report["components"][0] >= 20


def test_seam_residual_small_for_truth(capture_dir: Path) -> None:
    loaded = load_capture_log(capture_dir)
    images = [cv2.imread(str(p)) for p in loaded.frame_paths]
    intrinsics = [intrinsics_matrix(f.intrinsics) for f in loaded.log.frames]
    seeds = [arkit_to_cv(quat_to_matrix(f.pose.orientation_quat)) for f in loaded.log.frames]
    truth_rows = json.loads((capture_dir / "truth.json").read_text())["frames"]
    truth = [arkit_to_cv(quat_to_matrix(Quat(**t["orientation_quat"]))) for t in truth_rows]
    result = align_frames(images, intrinsics, seeds)
    residual = seam_residual_px(dataclasses.replace(result, rotations_cv=truth), intrinsics)
    assert residual is not None
    # 1 px of a 480x640, f=470 frame is about 2.8 px at 8192, so this sits near keypoint noise.
    assert residual[0] < 2.0, residual
    seed_residual = seam_residual_px(dataclasses.replace(result, rotations_cv=seeds), intrinsics)
    assert seed_residual is not None and seed_residual[0] > residual[0]
    correction = pose_correction_deg(result)
    assert correction is not None and 0.0 < correction[0] < 3.0


def test_distortion_is_reported_as_ignored(capture_dir: Path, tmp_path: Path) -> None:
    session = tmp_path / "session"
    shutil.copytree(capture_dir, session)
    data = json.loads((session / "session.json").read_text())
    data["frames"][0]["distortion"] = {"model": "apple_lut", "lookup_table": [0.0, 0.001, 0.003], "center": [240.0, 320.0]}
    (session / "session.json").write_text(json.dumps(data))
    report = replay_capture(session, tmp_path / "out", width=512)
    assert any("distortion ignored for 1 frame" in w for w in report["warnings"])


def test_frame_size_mismatch_is_named(capture_dir: Path, tmp_path: Path) -> None:
    broken = tmp_path / "session"
    shutil.copytree(capture_dir, broken)
    frame = cv2.imread(str(broken / "frames" / "0004.jpg"))
    cv2.imwrite(str(broken / "frames" / "0004.jpg"), np.ascontiguousarray(np.rot90(frame)))
    with pytest.raises(CaptureLogError, match="frames/0004.jpg"):
        replay_capture(broken, tmp_path / "out", width=512)


def test_cli_bad_log_exit_code(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    (session / "session.json").write_text(json.dumps({"schema": "tours360.capture-log/2"}))
    proc = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "scripts" / "replay_capture.py"), str(session), "--out", str(tmp_path / "o")],
        capture_output=True,
        text=True,
        cwd=BACKEND_ROOT,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2
    assert "schema" in proc.stderr


@pytest.mark.parametrize(
    "truth",
    ['{"frames": [{"orientation_quat": {"w": 1}}]}', "not json", '{"frames": []}'],
    ids=["bad_quat", "not_json", "wrong_count"],
)
def test_bad_truth_file_is_a_capture_log_error(capture_dir: Path, tmp_path: Path, truth: str) -> None:
    session = tmp_path / "session"
    shutil.copytree(capture_dir, session)
    (session / "truth.json").write_text(truth)
    with pytest.raises(CaptureLogError, match="truth.json"):
        replay_capture(session, tmp_path / "out", width=512)


def test_failed_panorama_write_raises(capture_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cv2, "imwrite", lambda *args, **kwargs: False)
    with pytest.raises(OSError, match="pano.jpg"):
        replay_capture(capture_dir, tmp_path / "out", width=512)
    assert not (tmp_path / "out" / "report.json").exists()


@pytest.mark.parametrize("width", ["63", "7", "1023"])
def test_cli_refuses_a_bad_width(tmp_path: Path, width: str) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(BACKEND_ROOT / "scripts" / "replay_capture.py"),
            str(tmp_path),
            "--out",
            str(tmp_path / "o"),
            "--width",
            width,
        ],
        capture_output=True,
        text=True,
        cwd=BACKEND_ROOT,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2
    assert "--width" in proc.stderr


def test_eval_cli_refuses_a_negative_limit(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, str(BACKEND_ROOT / "scripts" / "eval_capture_stitch.py"), "--limit", "-1", "--out", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=BACKEND_ROOT,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 2
    assert "--limit" in proc.stderr
