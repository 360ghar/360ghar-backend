"""Mapped roads add local context. They cannot become a building or set its height."""

import json
import math
import struct
from unittest.mock import AsyncMock

import httpx
import pytest

from app.schemas.tour_builds import Massing
from app.services.tour_ai import massing

SHAPE = Massing(kind="massing", lat=0, lng=0, floors=4, unit_floor=2)


def way(points, **tags):
    return {
        "geometry": [{"lon": x / 111320, "lat": -z / 111320} for x, z in points],
        "tags": tags,
    }


@pytest.mark.asyncio
async def test_mapped_roads_draw_separately_without_changing_highlight(monkeypatch):
    ring = [(-4, -4), (4, -4), (4, 4), (-4, 4), (-4, -4)]
    roundabout = way(ring, highway="residential")
    data = {"elements": [roundabout]}
    assert massing.footprints(data, SHAPE) == []
    data["elements"].extend(
        [
            way(ring, building="yes", height="14 m"),
            way([(-8, 12), (20, 12)], highway="primary"),
            way([(13, 4), (13, 40)], highway="service", tunnel="yes"),
        ]
    )
    client = AsyncMock()
    client.post.return_value = httpx.Response(
        200, request=httpx.Request("POST", "https://mock.invalid/"), json=data
    )
    monkeypatch.setattr(massing, "get_general_client", lambda: client)
    buf = await massing.build(SHAPE)
    assert client.post.await_count == 1
    query = client.post.await_args.kwargs["data"]["data"]
    assert 'way["highway"' in query and 'way["building"]' in query
    doc = json.loads(buf[20 : 20 + struct.unpack_from("<I", buf, 12)[0]])
    assert doc["asset"]["copyright"] == "© OpenStreetMap contributors"
    assert doc["accessors"][1]["min"][1] == 7 and doc["accessors"][1]["max"][1] == 10.5
    anchor = doc["nodes"][0]["extras"]["tours360Building"]
    assert anchor["floor"] == 2 and anchor["source"] == "osm"
    assert anchor["base_m"] == 7 and anchor["level_m"] == 3.5
    assert len(anchor["footprint"]) == 4 and anchor["height_m"] == 14
    assert [p["material"] for p in doc["meshes"][0]["primitives"]] == [0, 1, 3]
    assert doc["accessors"][-1]["count"] == 30


def test_road_context_clips_crossing_segments_and_bounds_output():
    crossing = way([(-600, 0), (600, 0)], highway="primary")
    bad = [
        way([(9, 9), (9, 9)], highway="primary"),
        way([(0, 320), (600, 320)], highway="secondary"),
        way([(0, 0), (30, 0)], highway="construction"),
        way([(0, 0), (math.nan, 1)], highway="tertiary"),
        {"tags": {"highway": "primary"}, "geometry": [None, None]},
        {"tags": None},
        None,
    ]
    strips = massing.road_strips({"elements": [*bad, crossing]}, SHAPE)
    assert len(strips) == 1
    assert all(math.hypot(x, z) <= 300.0001 for x, z in strips[0])
    assert max(x for x, z in strips[0]) > 290
    assert min(x for x, z in strips[0]) < -290
    many = way([(i % 30, 0) for i in range(130)], highway="residential")
    assert len(massing.road_strips({"elements": [many] * 300}, SHAPE)) == 2048


def test_select_nearest_wall_even_if_the_pin_is_far_from_every_corner():
    tower = way([(1, -16), (10, -16), (10, 16), (1, 16), (1, -16)], building="yes", height=27)
    smaller = way([(-8, -2), (-14, -2), (-14, 2), (-8, 2), (-8, -2)], building="yes", height=9)
    inner = way([(-1, -1), (0.5, -1), (0.5, 1), (-1, 1), (-1, -1)], building="yes", height=6)
    for ways, heights in [
        ([tower], [27]),
        ([smaller, tower], [27, 9]),
        ([tower, smaller, inner], [6, 27, 9]),
    ]:
        assert [h for _, h in massing.footprints({"elements": ways}, SHAPE)] == heights


def test_distance_uses_the_segment_and_not_its_extension():
    remote = way([(1, 13), (12, 13), (12, 30), (1, 30), (1, 13)], building="yes")
    diagonal = way([(14, -6), (-6, 14), (-4, 16), (16, -4), (14, -6)], building="yes", height=21)
    assert massing.footprints({"elements": [remote]}, SHAPE) == []
    assert [h for _, h in massing.footprints({"elements": [remote, diagonal]}, SHAPE)] == [21, None]
