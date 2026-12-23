"""Synthetic CPU media checks. FFmpeg and OpenCV run in the worker image."""

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from tours360_gpu.handlers import JobFailure
from tours360_gpu.pipeline import Tools, select_frames


@pytest.mark.parametrize("gap", [False, True])
def test_15fps_source_timing_and_images(tmp_path, gap):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("Requires the FFmpeg worker binaries")
    # Remove the whole second bin and part of the next without retiming.
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=duration=2:size=160x120:rate=15",
            "-threads",
            "1",
            "-vf",
            "select='not(between(n,8,16))'" if gap else "null",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "mpeg4",
            "video.mp4",
        ],
        check=True,
        cwd=tmp_path,
        timeout=10,
    )
    tools = Tools(tmp_path, 20)
    expected = [0, 17, 23] if gap else [0, 8, 15, 23]
    assert tools.extract(2.1, tracked=True) == len(expected)
    times = json.loads((tmp_path / "frame_times.json").read_text())
    assert times == pytest.approx([i / 15 for i in expected], abs=1e-6)
    images = sorted((tmp_path / "frames").glob("*.jpg"))
    assert [p.name for p in images] == [f"{i:05d}.jpg" for i in range(len(times))]
    # Compare to a separate extraction by source frame number, not timestamp.
    selected = [0, 8, 14] if gap else expected
    tools.run(
        "ffmpeg",
        "-v",
        "error",
        "-threads",
        "2",
        "-filter_threads",
        "2",
        "-i",
        "video.mp4",
        "-vf",
        "select='" + "+".join(f"eq(n,{i})" for i in selected) + "',scale=160:120",
        "-fps_mode",
        "passthrough",
        "-q:v",
        "2",
        "ref%d.jpg",
    )
    for i, path in enumerate(images, 1):
        assert path.read_bytes() == (tmp_path / f"ref{i}.jpg").read_bytes()


def test_reject_rotated_grid_only_for_sensor_poses(tmp_path, monkeypatch):
    tools = Tools(tmp_path, 10)
    stream = {"width": 320, "height": 240, "side_data_list": [{"rotation": 90}]}

    def run(*cmd):
        if cmd[0] == "ffprobe":
            return json.dumps({"streams": [stream], "format": {"duration": 1}})
        assert "-noautorotate" not in cmd
        (tmp_path / "frames" / "00000.jpg").touch()

    monkeypatch.setattr(tools, "run", run)
    with pytest.raises(JobFailure, match="rotation"):
        tools.extract(1, tracked=True)
    assert tools.extract(1) == 1


def test_measured_poses_across_gap_and_missing_colmap_image():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from tours360_gpu.train_splat import register

    times = [0, 0.533333, 2.001, 2.55]
    frames, track = [], []
    for i in (0, 2, 3):
        view = np.diag([1.0, -1.0, -1.0, 1.0])
        view[0, 3] = -i
        frames.append((f"{i:05d}-0.jpg", view))
        track.append(
            {"time_s": times[i], "x": 2 * i, "y": 0, "z": 0, "qx": 0, "qy": 0, "qz": 0, "qw": 1}
        )
    _, poses, _, scale, _ = register(frames, track, times)
    assert scale == pytest.approx(2)
    assert [p["time_s"] for p in poses] == [0, 2.001, 2.55]
    assert [i for i, _ in select_frames(poses, len(times), times)] == [0, 2, 3]
    track[-1]["time_s"] += 0.1
    with pytest.raises(ValueError, match="timing"):
        register(frames, track, times)


def test_sideways_redaction_preserves_native_grid():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    from tours360_gpu.train_splat import redact

    seen = []

    def detect(image, *args):
        seen.append(image.shape)
        return [(8, 8, 16, 16)] if len(seen) == 2 else []

    raw = np.random.default_rng(13).integers(0, 256, (96, 160, 3), dtype=np.uint8)
    frame = raw.copy()
    redact(frame, [SimpleNamespace(detectMultiScale=detect)], sideways=True)
    assert seen == [(96, 160), (160, 96)] * 2
    changed = np.any(raw != frame, axis=2)
    assert changed[:32, -32:].any()
    assert not changed[:, :-32].any() and not changed[32:, :].any()
