"""Frame, scale and depth checks with no model or network."""

from collections import Counter

import cv2
import numpy as np
import pytest

from app.services.r2.keys import public_key_from_url
from app.services.tour_ai.geometry_links import (
    hotspot_yaw_pitch,
    link_pairs,
    room_polygon_from_depth,
    umeyama_2d,
)
from app.services.tour_media.providers.depth import FakeDepthProvider


@pytest.mark.parametrize(
    "target,yaw",
    [
        ((0, 0, 2), 0),
        ((2, 0, 0), 90),
        ((0, 0, -2), -180),
        ((-2, 0, 0), -90),
    ],
)
def test_yaw_pitch_from_positions_and_heading(target, yaw):
    assert hotspot_yaw_pitch((0, 0, 0), 0, target, 1.5) == pytest.approx((yaw, -36.86989765))
    assert hotspot_yaw_pitch((0, 0, 0), 90, target, 1.5)[0] == (yaw + 90) % 360 - 180


def test_links_mst_plus_near_connected_and_capped():
    layout = {str(i): (i % 3, 0, i // 3) for i in range(15)}
    layout["far"] = (40, 0, 40)
    edges = link_pairs(layout)
    degrees = Counter(i for edge in edges for i in edge)
    assert len(edges) > len(layout) - 1
    assert len(set(map(frozenset, edges))) == len(edges)
    assert set(degrees) == layout.keys() and max(degrees.values()) <= 4
    seen = {"far"}
    for _ in layout:
        for a, b in edges:
            if a in seen or b in seen:
                seen.update((a, b))
    assert seen == layout.keys()
    assert len(link_pairs(layout, near_m=0)) == len(layout) - 1


def test_umeyama_aligns_to_confirmed():
    # Clockwise rotation of 90 deg carries local +z to plan +x.
    scale, angle, offset = umeyama_2d([(0, 0), (0, 1), (1, 0)], [(4, -3), (6, -3), (4, -5)])
    assert scale == pytest.approx(2)
    assert angle == pytest.approx(90)
    assert offset == pytest.approx((4, -3))


def test_room_polygon_from_box_depth_area():
    depth = FakeDepthProvider().estimate(np.zeros((512, 1024, 3), np.uint8)).depth_m
    for heading in (0, 90, 120):
        poly = room_polygon_from_depth(depth, (5, 0, -2), heading)
        assert cv2.contourArea(np.asarray(poly, np.float32)) == pytest.approx(12, rel=0.05)
        # Simplification can keep more vertices on one wall. Use the area centroid.
        moments = cv2.moments(np.asarray(poly, np.float32))
        center = (moments["m10"] / moments["m00"], moments["m01"] / moments["m00"])
        assert center == pytest.approx((5, -2), abs=0.15)
    depth[:] = 0
    assert not room_polygon_from_depth(depth, (0, 0, 0), 0)


def test_public_key_requires_the_media_origin_and_exact_tour_path():
    base = "https://media.test/base"
    key = "t/0123456789abcdef01234567/scenes/sc/rev/depth.png"
    assert public_key_from_url(f"{base}/{key}", base) == key
    for bad in (
        "https://media.test.evil/base/",
        "https://a@media.test/base/",
        "https://media.test/base2/",
        "http://media.test/base/",
        "https://media.test/base/../",
    ):
        assert public_key_from_url(bad + key, base) is None
    for tail in ("?other=1", "#fragment", "/../x", "/%2e%2e/x", "\\x"):
        assert public_key_from_url(f"{base}/{key}{tail}", base) is None


def test_public_media_keys_need_a_resource_below_the_revision_or_world():
    base = "https://media.test/base"
    root = "t/0123456789abcdef01234567/"
    for path in ("worlds/model", "scenes/s1", "scenes/s1/rev"):
        assert public_key_from_url(f"{base}/{root}{path}", base) is None
    for path in ("worlds/model/room.sog", "scenes/s1/r/tiles", "scenes/s1/r/vr.jpg"):
        assert public_key_from_url(f"{base}/{root}{path}", base) == root + path
