"""Exercise measured camera validation with exact synthetic pinhole observations."""

import sqlite3
from contextlib import closing
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "workers/gpu/src"))
    from tours360_gpu import tracked_video

    return tracked_video


def observations(folder, focal, fault):
    rng = np.random.default_rng(487)
    points = rng.uniform([-2.5, -1.7, -6.5], [2.5, 1.7, -5.5], size=(180, 3))
    track = []
    names = {}
    with closing(sqlite3.connect(folder / "model.db")) as db:
        db.executescript("""
            CREATE TABLE cameras(camera_id,model,width,height,params,prior_focal_length);
            INSERT INTO cameras VALUES(1,1,800,450,NULL,0);
            CREATE TABLE images(image_id,name);
            CREATE TABLE keypoints(image_id,rows,cols,data);
            CREATE TABLE two_view_geometries(pair_id,rows,data);
        """)
        for i in range(12):
            # Reverse the IDs to ensure timestamps are keyed by filename.
            image = 12 - i
            names[image] = f"{i:05d}-0.jpg"
            yaw = 0.20 * np.sin(i * 1.7)
            c, s = np.cos(yaw), np.sin(yaw)
            rotation = np.array([[c, 0, -s], [0, -1, 0], [-s, 0, -c]])
            center = np.array([0.1 * (i - 5.5), 0.12 * np.cos(i), 0.6 * np.sin(0.6 * i)])
            track.append(
                {
                    "time_s": i * 0.5 + 0.006,
                    "x": center[0],
                    "y": center[1],
                    "z": center[2],
                    "qx": 0,
                    "qy": np.sin(yaw / 2),
                    "qz": 0,
                    "qw": np.cos(yaw / 2),
                }
            )
            cam = (points - center) @ rotation.T
            pixels = focal * cam[:, :2] / cam[:, 2:] + [400, 225]
            db.execute("INSERT INTO images VALUES(?,?)", (image, names[image]))
            db.execute(
                "INSERT INTO keypoints VALUES(?,?,2,?)",
                (image, len(points), pixels.astype("<f4").tobytes()),
            )
        idx = np.arange(len(points), dtype="<u4")
        for a, b in combinations(sorted(names), 2):
            if fault == "unmatched" and a == 1:
                continue
            db.execute(
                "INSERT INTO two_view_geometries VALUES(?,?,?)",
                (a * (2**31 - 1) + b, len(idx), np.column_stack((idx, idx)).tobytes()),
            )
        db.commit()

    def run(*args):
        if args[1] == "point_triangulator":
            assert "--refine_intrinsics" in args
            assert args[args.index("--Mapper.num_threads") + 1] == "1"
            return
        assert args[1] == "model_converter"
        with (folder / "triangulated" / "points3D.txt").open("w") as f:
            for j, pt in enumerate(points):
                observations = []
                for image in names:
                    if fault == "weak_frame" and image == 5 and j >= 10:
                        continue
                    if fault == "disconnected" and (image <= 6) != (j % 2 == 0):
                        continue
                    observations.extend([image, j])
                if fault == "false_point" or j == 0:
                    pt = pt + [0, 1, 0]
                print(j + 1, *pt, 255, 255, 255, 0, *observations, file=f)

    tools = SimpleNamespace(root=folder, run=run)
    times = [p["time_s"] for p in track]
    if fault == "static":
        track = [dict(p, x=0, y=0, z=0) for p in track]
    if fault == "timing":
        times[1] += 0.011
    if fault == "rotation":
        track = [dict(p, qy=0, qw=1) for p in track]
    if fault == "lag":
        track = [dict(p, time_s=t) for p, t in zip(track[1:] + track[:1], times, strict=True)]
    return tools, track, times


@pytest.mark.parametrize("focal", [320.0, 450.0])
def test_measured_camera_recovers_focal_and_filters_unsupported_points(
    worker, tmp_path, monkeypatch, focal
):
    from tours360_gpu.train_splat import model, register

    tools, track, times = observations(tmp_path, focal, None)
    worker.triangulate_tracked(tools, track, times)
    monkeypatch.chdir(tmp_path)
    frames, points, k, _, _ = model()
    assert len(points) == 179
    assert k[0, 0] == pytest.approx(focal, abs=0.1)
    _, poses, _, scale, _ = register(frames, track, times)
    assert len(poses) == 12
    assert scale == pytest.approx(1)
    for pose, measured in zip(poses, track, strict=True):
        for key in ("x", "y", "z", "time_s"):
            assert pose[key] == pytest.approx(measured[key], abs=1e-5)


@pytest.mark.parametrize(
    "fault",
    [
        "static",
        "timing",
        "rotation",
        "lag",
        "unmatched",
        "false_point",
        "disconnected",
        "weak_frame",
    ],
)
def test_reject_unsupported_track_before_training(worker, tmp_path, fault):
    tools, track, times = observations(tmp_path, 401.0, fault)
    with pytest.raises(worker.JobFailure) as raised:
        worker.triangulate_tracked(tools, track, times)
    assert raised.value.code == "input_unavailable"
    assert not raised.value.retryable
    for name in ["images.txt", "points3D.txt", "cameras.txt"]:
        assert not (tmp_path / name).exists()


@pytest.mark.parametrize("limit", ["_MAX_FEATURES", "_MAX_OBSERVATIONS"])
def test_tracked_resources_are_bounded(worker, tmp_path, monkeypatch, limit):
    tools, track, times = observations(tmp_path, 420.0, None)
    monkeypatch.setattr(worker, limit, 100)
    with pytest.raises(worker.JobFailure, match="features|observations"):
        worker.triangulate_tracked(tools, track, times)
    assert not (tmp_path / "points3D.txt").exists()
