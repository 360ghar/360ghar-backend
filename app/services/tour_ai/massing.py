"""Build compact Y-up GLBs from a local outline or nearby OpenStreetMap ways."""

from __future__ import annotations

import json
import math
import struct
from typing import Any

from app.core.http import get_general_client
from app.schemas.tour_builds import Massing
from app.services.tour_ai.metric_plan import Point, cross, edges, signed_area, simple


def triangulate(poly: list[Point]) -> list[Point]:
    ring = list(poly if signed_area(poly) > 0 else reversed(poly))
    out = []
    while len(ring) > 2:
        for i, b in enumerate(ring):
            a, c = ring[i - 1], ring[(i + 1) % len(ring)]
            if cross(a, b, c) <= 0:
                continue
            if any(
                min(cross(a, b, p), cross(b, c, p), cross(c, a, p)) >= 0
                for p in ring
                if p not in (a, b, c)
            ):
                continue
            out.extend([a, c, b])
            ring.pop(i)
            break
        else:
            raise ValueError("Could not triangulate footprint")
    return out


def glb(
    outline: list[Point],
    floors: int,
    unit: int,
    height: float,
    nearby: list[tuple[list[Point], float]],
    *,
    osm: bool = False,
    roads: list[list[Point]] | None = None,
) -> bytes:
    groups: list[list[tuple[float, float, float]]] = [[], [], [], []]

    def shell(points: list[Point], bottom: float, top: float, material: int) -> None:
        if top <= bottom:
            return
        dst = groups[material]
        for (x, z), (u, v) in edges(points):
            a, b, c, d = (x, bottom, z), (x, top, z), (u, bottom, v), (u, top, v)
            dst.extend((a, b, c, c, b, d))
        dst.extend((x, top, z) for x, z in triangulate(points))

    p = simple(outline)
    step = height / floors
    shell(p, 0, step * unit, 0)
    shell(p, step * unit, step * (unit + 1), 1)
    shell(p, step * (unit + 1), height, 0)
    for points, h in nearby:
        shell(points, 0, h, 2)
    for a, b, c, d in roads or ():
        groups[3].extend((x, 0.015, z) for x, z in (a, b, c, a, c, d))
    buf = bytearray()
    primitives = []
    views: list[dict[str, int]] = []
    accessors = []
    for i, vertices in enumerate(groups):
        if not vertices:
            continue
        index = len(views)
        primitives.append({"attributes": {"POSITION": index}, "material": i})
        views.append(
            {"buffer": 0, "byteOffset": len(buf), "byteLength": len(vertices) * 12, "target": 34962}
        )
        accessors.append(
            {
                "bufferView": index,
                "componentType": 5126,
                "count": len(vertices),
                "type": "VEC3",
                "min": list(map(min, zip(*vertices, strict=False))),
                "max": list(map(max, zip(*vertices, strict=False))),
            }
        )
        for vertex in vertices:
            buf.extend(struct.pack("<fff", *vertex))
    colors = [
        [0.67, 0.69, 0.72, 1],
        [1, 0.32, 0.05, 1],
        [0.32, 0.39, 0.46, 1],
        [0.16, 0.19, 0.21, 1],
    ]
    materials = [
        {
            "doubleSided": True,
            "pbrMetallicRoughness": {
                "baseColorFactor": color,
                "metallicFactor": 0,
                "roughnessFactor": 0.9,
            },
        }
        for color in colors
    ]
    doc = {
        "asset": {
            "version": "2.0",
            "copyright": "© OpenStreetMap contributors" if osm else "360Ghar",
        },
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [
            {
                "mesh": 0,
                # Keep the selected storey independent of the surrounding buildings.
                # Local axes are east, up and south, all in metres.
                "extras": {
                    "tours360Building": {
                        "version": 1,
                        "footprint": p,
                        "floor": unit,
                        "base_m": step * unit,
                        "level_m": step,
                        "height_m": height,
                        "source": "osm" if osm else "owner",
                    }
                },
            }
        ],
        "meshes": [{"primitives": primitives}],
        "materials": materials,
        "buffers": [{"byteLength": len(buf)}],
        "bufferViews": views,
        "accessors": accessors,
    }
    meta = json.dumps(doc, separators=(",", ":")).encode()
    meta += b" " * (-len(meta) % 4)
    return (
        struct.pack("<4sIIII", b"glTF", 2, 28 + len(meta) + len(buf), len(meta), 0x4E4F534A)
        + meta
        + struct.pack("<II", len(buf), 0x004E4942)
        + buf
    )


# Half-widths in metres for the context mesh. These are illustrative classes,
# not a survey of lanes, setbacks or access rights.
_ROADS = {
    "motorway": 5.0,
    "trunk": 5.0,
    "primary": 4.5,
    "secondary": 4.0,
    "tertiary": 3.5,
    "residential": 2.75,
    "unclassified": 2.5,
    "service": 1.8,
}


def _local(point: dict[str, Any], body: Massing) -> Point:
    lng, lat = float(point["lon"]), float(point["lat"])
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        raise ValueError("Invalid map coordinates")
    return (
        (lng - body.lng) * 111320 * math.cos(math.radians(body.lat)),
        (body.lat - lat) * 111320,
    )


def _strip(a: Point, b: Point, radius: float) -> list[Point] | None:
    """Clip the centre line to the context circle before expanding its width."""
    dx, dz = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dz)
    if length < 0.1 or length > 10000:
        return None
    ux, uz = dx / length, dz / length
    # Project the origin onto the segment's infinite line. Even a road whose
    # endpoints are outside the query radius can cross the neighbourhood.
    centre = -(a[0] * ux + a[1] * uz)
    reach_sq = (300 - radius) ** 2 - (a[0] * uz - a[1] * ux) ** 2
    if reach_sq <= 0:
        return None
    reach = math.sqrt(reach_sq)
    start, end = max(0.0, centre - reach), min(length, centre + reach)
    if end - start < 0.1:
        return None
    return [
        (a[0] + t * ux - w * uz, a[1] + t * uz + w * ux)
        for t, w in ((start, radius), (end, radius), (end, -radius), (start, -radius))
    ]


def road_strips(data: dict[str, Any], body: Massing) -> list[list[Point]]:
    strips: list[list[Point]] = []
    for way in data.get("elements", [])[:320]:
        if not isinstance(way, dict) or not isinstance(way.get("tags"), dict):
            continue
        tags = way["tags"]
        radius = _ROADS.get(str(tags.get("highway")))
        if not radius or tags.get("tunnel") not in (None, "no") or tags.get("area") == "yes":
            continue
        geometry = way.get("geometry")
        if not isinstance(geometry, list) or len(geometry) > 500:
            continue
        try:
            points = [_local(p, body) for p in geometry]
        except (TypeError, KeyError, IndexError, ValueError, OverflowError):
            continue
        for a, b in zip(points, points[1:], strict=False):
            strip = _strip(a, b, radius)
            if strip is not None:
                strips.append(strip)
                if len(strips) >= 2048:
                    return strips
    return strips


def _pin_distance(a: Point, b: Point) -> float:
    """Distance from the pin at the local origin to the nearest point on a wall."""
    x, z = a
    dx, dz = b[0] - x, b[1] - z
    length_sq = dx * dx + dz * dz
    if not length_sq:
        return math.hypot(x, z)
    t = max(0.0, min(1.0, -(x * dx + z * dz) / length_sq))
    return math.hypot(x + t * dx, z + t * dz)


def footprints(data: dict[str, Any], body: Massing) -> list[tuple[list[Point], float | None]]:
    buildings: list[tuple[list[Point], float | None]] = []
    for way in data.get("elements", [])[:200]:
        if not isinstance(way, dict):
            continue
        tags = way.get("tags", {})
        if not isinstance(tags, dict) or "highway" in tags:
            continue
        try:
            geometry = way["geometry"]
            if (
                not isinstance(geometry, list)
                or not 4 <= len(geometry) <= 150
                or geometry[0] != geometry[-1]
            ):
                continue
            points = simple([_local(pt, body) for pt in geometry])
            if any(math.hypot(*p) > 600 for p in points):
                continue
            height = float(str(tags.get("height", "0")).removesuffix("m")) or 3 * float(
                tags.get("building:levels", 0)
            )
            buildings.append((points, height if 1 < height < 1000 else None))
        except (TypeError, KeyError, IndexError, ValueError, OverflowError):
            continue

    def dist(item: tuple[list[Point], float | None]) -> float:
        poly = item[0]
        hits = sum(
            1
            for (x, y), (u, v) in edges(poly)
            if (y > 0) != (v > 0) and x - y * (u - x) / (v - y) > 0
        )
        return 0.0 if hits % 2 else min(_pin_distance(a, b) for a, b in edges(poly))

    ordered = sorted(buildings, key=dist)
    return ordered if ordered and dist(ordered[0]) <= 12 else []


async def build(body: Massing) -> bytes:
    if body.footprint:
        return glb(body.footprint, body.floors, body.unit_floor, body.floors * 3.0, [])
    around = f"(around:300,{body.lat:.7f},{body.lng:.7f})"
    highway = "|".join(_ROADS)
    query = (
        f'[out:json][timeout:12][maxsize:4000000];way["building"]{around};out geom 200;'
        f'way["highway"~"^({highway})$"]{around};out geom 120;'
    )
    response = await get_general_client().post(
        "https://overpass-api.de/api/interpreter", data={"data": query}, timeout=18.0
    )
    response.raise_for_status()
    if len(response.content) > 8 * 1024**2:
        raise ValueError("Map data too large")
    data = response.json()
    ways = footprints(data, body)
    if not ways:
        raise ValueError("Draw the outline. No mapped building was found.")
    selected, height = ways[0]
    return glb(
        selected,
        body.floors,
        body.unit_floor,
        height or body.floors * 3.0,
        [(p, h or 9.0) for p, h in ways[1:101]],
        osm=True,
        roads=road_strips(data, body),
    )
