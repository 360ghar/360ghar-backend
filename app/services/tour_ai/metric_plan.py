"""Validate metric rooms, put cameras inside them and join rooms at doors."""

from __future__ import annotations

import math
from typing import Any

from app.schemas.tour_assets import PlanModelData

Point = tuple[float, float]


def edges(points: list[Point]) -> list[tuple[Point, Point]]:
    return list(zip(points, points[1:] + points[:1], strict=True))


def signed_area(poly: list[Point]) -> float:
    return 0.5 * sum(a[0] * b[1] - b[0] * a[1] for a, b in edges(poly))


def cross(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def simple(poly: list[Point]) -> list[Point]:
    if poly and poly[-1] == poly[0]:
        poly = poly[:-1]
    if len(set(poly)) != len(poly) or abs(signed_area(poly)) < 0.1:
        raise ValueError("Invalid room or building polygon")
    pairs = edges(poly)
    for i, (a, b) in enumerate(pairs):
        for c, d in pairs[i + 2 :]:
            if a == d:
                continue
            if any(
                max(a[k], b[k]) < min(c[k], d[k]) or max(c[k], d[k]) < min(a[k], b[k])
                for k in (0, 1)
            ):
                continue
            if cross(a, b, c) * cross(a, b, d) <= 0 and cross(c, d, a) * cross(c, d, b) <= 0:
                raise ValueError("Polygon intersects itself")
    return poly


def centre(poly: list[Point]) -> Point:
    # The widest interior interval along a horizontal scan line stays in a concave room.
    levels = sorted({p[1] for p in poly})
    best = (-1.0, 0.0, 0.0)
    for a, b in zip(levels, levels[1:], strict=False):
        z = (a + b) * 0.5
        xs = sorted(
            x + (z - y) * (u - x) / (v - y) for (x, y), (u, v) in edges(poly) if (y > z) != (v > z)
        )
        for lft, rgt in zip(xs[::2], xs[1::2], strict=True):
            best = max(best, ((rgt - lft) * (b - a), (lft + rgt) * 0.5, z))
    return best[1], best[2]


def validate_plan(plan: PlanModelData, area: float | None = None) -> PlanModelData:
    if not plan.rooms or not plan.walls or plan.ceiling_height_m < 1.8:
        raise ValueError("A plan needs rooms, walls and headroom")
    if any(
        len({i.id for i in items}) != len(items)
        for items in (plan.rooms, plan.walls, plan.openings)
    ):
        raise ValueError("Repeated room, wall or opening identifier")
    total = 0.0
    boundaries = set()
    for room in plan.rooms:
        p = simple(room.polygon)
        boundary = frozenset(p)
        if len(p) >= 500 or boundary in boundaries:
            raise ValueError("Duplicate room or too many polygon corners")
        boundaries.add(boundary)
        value = abs(signed_area(p))
        if room.area_m2 is not None and abs(value - room.area_m2) > 0.10 * room.area_m2:
            raise ValueError("A room differs from its area by more than 10%")
        room.polygon = p + [p[0]]
        room.area_m2 = value
        total += value
    expected = area or plan.declared_carpet_area_m2
    if expected and abs(total - expected) > 0.10 * expected:
        raise ValueError("The rooms differ from the declared area by more than 10%")
    plan.declared_carpet_area_m2 = expected
    for wall in plan.walls:
        length = math.dist(wall.a, wall.b)
        if length < 0.01:
            raise ValueError("Empty wall")
        end = 0.0
        for o in sorted(
            (o for o in plan.openings if o.wall_id == wall.id), key=lambda o: o.offset_m
        ):
            if (
                o.offset_m < end - 0.001
                or o.offset_m + o.width_m > length + 0.001
                or (o.height_m or 0) + (o.sill_m or 0) > plan.ceiling_height_m + 0.001
            ):
                raise ValueError("An opening is outside its wall or overlaps another")
            end = o.offset_m + o.width_m
    return plan


def layout(plan: PlanModelData) -> tuple[list[dict[str, Any]], list[tuple[int, int, Point]]]:
    cameras = []
    for i, room in enumerate(plan.rooms):
        x, z = centre(room.polygon)
        cameras.append(
            {
                "x": x,
                "y": 1.5,
                "z": z,
                "estimated": False,
                "title": room.name or room.room_type or f"Room {i + 1}",
                "key": room.id,
            }
        )
    walls = {w.id: w for w in plan.walls}
    links = []
    for o in plan.openings:
        if o.kind == "window":
            continue
        w = walls[o.wall_id]
        t = (o.offset_m + o.width_m * 0.5) / math.dist(w.a, w.b)
        p = (w.a[0] + (w.b[0] - w.a[0]) * t, w.a[1] + (w.b[1] - w.a[1]) * t)
        adjacent = []
        for i, r in enumerate(plan.rooms):
            for a, b in edges(r.polygon):
                size = math.dist(a, b)
                if not size:
                    continue
                along = sum((p[k] - a[k]) * (b[k] - a[k]) for k in (0, 1)) / size
                if (
                    abs(cross(a, b, p)) / size <= w.thickness_m / 2 + 0.04
                    and -0.05 <= along <= size + 0.05
                ):
                    adjacent.append(i)
                    break
        if len(adjacent) == 2:
            links.append((adjacent[0], adjacent[1], p))
    return cameras, links


def video_plan(cameras: list[dict[str, Any]], ranges: list[list[int]]) -> PlanModelData | None:
    """Estimate boundaries only from well-supported, scale-aligned horizon samples."""
    import cv2
    import numpy as np

    from app.schemas.tour_assets import PlanRoom
    from app.services.tour_ai.geometry_links import room_polygon_from_depth

    if not isinstance(ranges, list) or len(ranges) != len(cameras):
        raise ValueError("Invalid range set")
    rooms = []
    outlines: list[np.ndarray[Any, Any]] = []
    for camera, distances in zip(cameras, ranges, strict=True):
        if (
            not isinstance(distances, list)
            or len(distances) != 72
            or not all(type(v) is int and 0 <= v <= 60000 for v in distances)
        ):
            raise ValueError("Invalid horizon range")
        x, z = camera["x"], camera["z"]
        if any(cv2.pointPolygonTest(p, (x, z), False) >= 0 for p in outlines):
            continue
        radial = np.array([distances], dtype=np.float32) * 0.001
        points = room_polygon_from_depth(radial, (x, 0.0, -z), 0.0)
        if not points:
            continue
        try:
            p = simple([(float(px), float(-pz)) for px, pz in points])
        except ValueError:
            continue
        if any(abs(c) > 1000 for pt in p for c in pt):
            continue
        contour = np.asarray(p, dtype=np.float32)
        if cv2.pointPolygonTest(contour, (x, z), False) < 0:
            continue
        outlines.append(contour)
        rooms.append(
            PlanRoom(
                id=camera["key"],
                name=camera["title"],
                polygon=p + [p[0]],
                area_m2=abs(signed_area(p)),
            )
        )
    return PlanModelData(schema="tours360.plan-model/1", units="m", rooms=rooms) if rooms else None
