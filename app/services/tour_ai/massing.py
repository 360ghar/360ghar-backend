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
) -> bytes:
    groups: list[list[tuple[float, float, float]]] = [[], [], []]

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
    colors = [[0.67, 0.69, 0.72, 1], [1, 0.32, 0.05, 1], [0.32, 0.39, 0.46, 1]]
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
        "nodes": [{"mesh": 0}],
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


def footprints(data: dict[str, Any], body: Massing) -> list[tuple[list[Point], float | None]]:
    buildings: list[tuple[list[Point], float | None]] = []
    for way in data.get("elements", [])[:200]:
        try:
            geometry = way["geometry"]
            if len(geometry) > 150 or geometry[0] != geometry[-1]:
                continue
            points = simple(
                [
                    (
                        (pt["lon"] - body.lng) * 111320 * math.cos(math.radians(body.lat)),
                        (body.lat - pt["lat"]) * 111320,
                    )
                    for pt in geometry
                ]
            )
            if any(math.hypot(*p) > 600 for p in points):
                continue
            tags = way.get("tags", {})
            height = float(str(tags.get("height", "0")).removesuffix("m")) or 3 * float(
                tags.get("building:levels", 0)
            )
            buildings.append((points, height if 1 < height < 1000 else None))
        except (TypeError, KeyError, IndexError, ValueError):
            continue

    def dist(item: tuple[list[Point], float | None]) -> float:
        poly = item[0]
        hits = sum(
            1
            for (x, y), (u, v) in edges(poly)
            if (y > 0) != (v > 0) and x - y * (u - x) / (v - y) > 0
        )
        return 0.0 if hits % 2 else min(math.hypot(*p) for p in poly)

    ordered = sorted(buildings, key=dist)
    return ordered if ordered and dist(ordered[0]) <= 12 else []


async def build(body: Massing) -> bytes:
    if body.footprint:
        return glb(body.footprint, body.floors, body.unit_floor, body.floors * 3.0, [])
    query = f'[out:json][timeout:12][maxsize:4000000];way["building"](around:300,{body.lat:.7f},{body.lng:.7f});out geom 200;'
    response = await get_general_client().post(
        "https://overpass-api.de/api/interpreter", data={"data": query}, timeout=18.0
    )
    response.raise_for_status()
    if len(response.content) > 8 * 1024**2:
        raise ValueError("Map data too large")
    ways = footprints(response.json(), body)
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
    )
