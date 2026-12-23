"""Measured-trajectory wall extraction and release-safe camera derivation."""

import math
from pathlib import Path

import numpy as np
import pytest

from app.services.tour_ai.metric_plan import layout, tracked_layout


def capture(angle, *, solid=False):
    # Two rooms, 4 x 4 m each, joined by one passage at (4, 2).
    cloud = []
    for y in (0.6, 1.4, 2.2):
        for z in np.linspace(0.1, 3.9, 39):
            cloud.extend([(0, y, -z), (8, y, -z)])
            if solid or abs(z - 2) > 0.55:
                cloud.append((4, y, -z))
        for x in np.linspace(0.1, 7.9, 79):
            cloud.extend([(x, y, -4), (x, y, 0)])
    path = [(x, 1.5, -2) for x in np.linspace(1, 7, 13)]
    c, s = math.cos(angle), math.sin(angle)
    r = np.asarray([[c, 0, -s], [0, 1, 0], [s, 0, c]])
    return np.asarray(cloud) @ r, np.asarray(path) @ r, np.arange(len(path)) * 0.5


@pytest.fixture
def estimator(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "workers/gpu/src"))
    from tours360_gpu.video_layout import estimate

    return estimate


@pytest.mark.parametrize("angle", [0, math.radians(32)])
def test_shared_wall_and_supported_passage(estimator, angle):
    points, centers, times = capture(angle)
    raw = estimator(points, centers, times)
    track = [dict(zip("xyz", v, strict=True)) for v in centers]
    cameras = [{"x": x, "y": y, "z": -z} for x, y, z in centers]
    plan = tracked_layout(raw, track, cameras)
    assert len(plan.rooms) == 2 and len(plan.openings) == 1 and len(plan.walls) == 7
    assert plan.openings[0].kind == "door" and 0.8 < plan.openings[0].width_m <= 1.2
    plan.rooms[0].name = "private person"
    plan.rooms[0].id = "private-id"
    views, links = layout(plan)
    assert "private" not in str(views)
    assert len(links) == 1
    assert math.dist(links[0][2], (centers[6, 0], -centers[6, 2])) < 0.08
    with pytest.raises(ValueError, match="Unaligned"):
        tracked_layout(raw, track, [{"x": 100, "y": 2, "z": 2}])
    with pytest.raises(ValueError, match="Disconnected"):
        tracked_layout({**raw, "openings": []}, track, cameras)


def test_do_not_guess_from_missing_planes_teleports_or_solid_walls(estimator):
    points, centers, times = capture(0, solid=True)
    assert estimator(points, centers, times) is None
    points, centers, times = capture(0)
    assert estimator(points[:30], centers, times) is None
    assert estimator(points, centers * 0, times) is None
    assert estimator(points, centers, times * 3) is None
    centers[5, 1] += 1
    assert estimator(points, centers, times) is None


def test_tracked_layout_uses_recorded_views_without_placing_panorama_cameras(
    estimator, monkeypatch
):
    points, centers, times = capture(0)
    raw = estimator(points, centers, times)
    track = [dict(zip("xyz", v, strict=True)) for v in centers]
    cameras = [{"x": x, "y": y, "z": -z} for x, y, z in centers]

    def no_render_camera(*args):
        pytest.fail("Video connectivity must not depend on the plan renderer")

    monkeypatch.setattr("app.services.tour_ai.metric_plan._camera_position", no_render_camera)
    assert len(tracked_layout(raw, track, cameras).rooms) == 2
    with pytest.raises(ValueError, match="Disconnected"):
        tracked_layout({**raw, "openings": []}, track, cameras)
