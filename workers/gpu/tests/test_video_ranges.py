"""CPU-only, synthetic metric point evidence. No CUDA, tools or network."""

import json
import math
import sys
from types import SimpleNamespace

import pytest

from tours360_gpu.handlers import JobFailure
from tours360_gpu.video import _validated_ranges, horizon_ranges, reconstruct


def wall(pose, index, radius):
    return [
        (pose["x"] + radius * math.sin(angle), pose["y"] + dy, pose["z"] - radius * math.cos(angle))
        for offset, dy in [(-0.7, -0.05), (0, 0), (0.7, 0.05)]
        for angle in [math.radians((index + 0.5) * 5 - 180 + offset)]
    ]


def test_world_frame_half_bin_seam_all_directions_and_nearest_support():
    pose = {"x": -11.0, "y": 1.56, "z": 9.0, "heading_deg": 183.0}
    points = [p for k in range(72) for p in wall(pose, k, 2 + k / 100)]
    points.extend(wall(pose, 36, 1.25))
    points.extend(wall(pose, 0, 0.8)[:2])
    expected = [2000 + 10 * k for k in range(72)]
    expected[36] = 1250
    assert horizon_ranges(points, pose, metric=True) == expected
    assert horizon_ranges(points, {**pose, "heading_deg": 0}, metric=True) == expected
    assert horizon_ranges(points, pose, metric=False) == [0] * 72


def test_absent_or_unsupported_points_do_not_create_walls():
    pose = {"x": 0.0, "y": 1.6, "z": 0.0}
    points = wall(pose, 0, 65) + wall(pose, 37, 1)[:1] * 10
    points.extend([(math.inf, 0, 0), (math.nan, 1, 0), (0, 0, 0), (0, 1.6, 0)])
    points.extend([(x, 5, z) for x, _, z in wall(pose, 25, 3)])
    points.extend([wall(pose, 31, i)[1] for i in range(1, 8)])
    assert horizon_ranges(points, pose, metric=True) == [0] * 72
    assert horizon_ranges([], pose, metric=True) == [0] * 72
    with pytest.raises(ValueError):
        horizon_ranges(points, {**pose, "x": math.nan}, metric=True)


@pytest.mark.parametrize(
    "mode,tracked", [("phone", True), ("360", True), ("phone", False), ("drone", True)]
)
def test_result_tracks_selected_cameras_in_order(tmp_path, mode, tracked, monkeypatch):
    poses = [
        {
            "time_s": i / 2,
            "x": x,
            "y": 1.5,
            "z": 0,
            "heading_deg": 120,
            "ranges_mm": [i + 1000] * 72,
        }
        for i, x in enumerate((0, 0.5, 2.2))
    ]
    (tmp_path / "estimated.json").write_text(json.dumps(poses))
    (tmp_path / "clean.ply").write_bytes(b"ply\nelement vertex 20\nend_header\n")
    (tmp_path / "frame_times.json").write_text(json.dumps([0, 0.5, 1]))
    commands = []
    from .test_sparse import mapped

    def record(*cmd):
        commands.append(cmd)
        if cmd[1] == "mapper":
            mapped(tmp_path / "sparse", 0, 3, 0)
            mapped(tmp_path / "sparse", 1, 3, 2)

    tools = SimpleNamespace(root=tmp_path, extract=lambda *_, **kw: 3, run=record)
    request = SimpleNamespace(
        params={"duration_s": 1, "video_mode": mode, "poses": poses if tracked else []},
        limits=SimpleNamespace(max_video_s=5),
    )
    from unittest.mock import Mock

    triangulate = Mock(return_value={"rooms": []})
    monkeypatch.setitem(
        sys.modules,
        "tours360_gpu.tracked_video",
        SimpleNamespace(triangulate_tracked=triangulate),
    )
    result = reconstruct(tools, request, lambda _: None)
    if tracked and mode == "phone":
        assert result["layout"] == {"rooms": []}
        triangulate.assert_called_once_with(tools, poses, [0, 0.5, 1])
        assert all(cmd[1] not in ("mapper", "model_converter") for cmd in commands)
    else:
        assert "layout" not in result
        triangulate.assert_not_called()
        assert any(cmd[1] == "mapper" for cmd in commands)
        converter = next(cmd for cmd in commands if cmd[1] == "model_converter")
        assert converter[converter.index("--input_path") + 1] == "sparse/1"
    features = next(cmd for cmd in commands if cmd[1] == "feature_extractor")
    if mode == "360":
        assert features[features.index("--ImageReader.camera_params") + 1] == "319.5,319.5,320,320"
        mapper = next(cmd for cmd in commands if cmd[1] == "mapper")
        assert mapper[mapper.index("--Mapper.ba_refine_focal_length") + 1] == "0"
    else:
        assert "--ImageReader.camera_params" not in features
        assert all("--Mapper.ba_refine_focal_length" not in cmd for cmd in commands)
    if mode == "drone":
        assert result["positions"] == []
        assert not result.get("ranges_mm")
    else:
        assert [p["x"] for p in result["positions"]] == [0, 2.2]
        expected = [[1000] * 72, [1002] * 72] if tracked else [[0] * 72, [0] * 72]
        assert result["ranges_mm"] == expected


@pytest.mark.parametrize("row", [[0] * 71, [False] * 72, [1.0] * 72, [-1] * 72, [60001] * 72])
def test_reject_malformed_training_evidence(row):
    with pytest.raises(JobFailure, match="Invalid horizon"):
        _validated_ranges({"ranges_mm": row}, True)
    assert _validated_ranges({}, True) == [0] * 72


@pytest.mark.parametrize("times", [None, [0.0, 0.5]])
def test_tracked_phone_never_falls_back_on_missing_timestamps(tmp_path, times):
    (tmp_path / "frame_times.json").write_text(json.dumps(times))
    tools = SimpleNamespace(root=tmp_path, extract=lambda *_, **kw: 3)
    request = SimpleNamespace(
        params={"duration_s": 1, "video_mode": "phone", "poses": [{"time_s": 0}]},
        limits=SimpleNamespace(max_video_s=5),
    )
    with pytest.raises(JobFailure, match="Missing camera timestamps"):
        reconstruct(tools, request, lambda _: None)
