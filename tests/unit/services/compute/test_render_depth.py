"""Use the worker's actual PNG path in the environment that supplies OpenCV."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest


@pytest.fixture
def pipeline(monkeypatch):
    root = Path(__file__).resolve().parents[4] / "workers/gpu/src"
    monkeypatch.syspath_prepend(str(root))
    from tours360_gpu import pipeline

    return pipeline


def test_render_keeps_metric_depth_within_viewer_bounds(tmp_path, pipeline, monkeypatch):
    image = tmp_path / "depth-0.png"

    def render_stub(*args):
        if args[0] == "blender":
            depth = np.full((4096, 8192), 1500, dtype=np.uint16)
            depth[2, 2] = 0
            depth[2, 6] = 45678
            depth[-2, -2] = 32767
            assert cv2.imwrite(str(image), depth)
        elif args[0] == "gltf-transform":
            (tmp_path / "world.glb").write_bytes(b"KHR_draco_mesh_compression")

    tools = pipeline.Tools(tmp_path, 30)
    monkeypatch.setattr(tools, "run", render_stub)
    tools.render({"cameras": [{}]})
    assert image.stat().st_size < 12 * 1024 * 1024
    assert image.read_bytes()[24:26] == bytes([16, 0])
    result = cv2.imread(str(image), cv2.IMREAD_UNCHANGED)
    assert result.shape == (1024, 2048)
    assert result.dtype == np.uint16
    assert list(result[0, :3]) == [0, 45678, 1500]
    assert result[-1, -1] == 32767


def test_invalid_depth_stops_before_upload(tmp_path, pipeline):
    path = tmp_path / "depth-0.png"
    assert cv2.imwrite(str(path), np.zeros((4096, 8192), dtype=np.uint8))
    with pytest.raises(pipeline.JobFailure, match="Unexpected radial depth map"):
        pipeline.viewer_depth(path)
