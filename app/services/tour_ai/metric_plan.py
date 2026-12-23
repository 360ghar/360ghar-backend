"""Validate metric rooms, put cameras inside them and join rooms at doors."""

from __future__ import annotations

import math
from typing import Any

from app.schemas.tour_assets import PlanFurniture, PlanModelData, PlanRoom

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


def _crosses_box(a: Point, b: Point, half: Point) -> bool:
    """Clip a room edge against the open footprint. Touching its boundary is fine."""
    lo, hi = 0.0, 1.0
    for axis in (0, 1):
        radius = half[axis] - 1e-5
        delta = b[axis] - a[axis]
        if abs(delta) < 1e-9:
            if abs(a[axis]) >= radius:
                return False
            continue
        ends = ((-radius - a[axis]) / delta, (radius - a[axis]) / delta)
        lo = max(lo, min(ends))
        hi = min(hi, max(ends))
    return lo < hi


def furniture_fits(item: PlanFurniture, polygon: list[Point]) -> bool:
    angle = math.radians(item.yaw_deg)
    c, s = math.cos(angle), math.sin(angle)
    local = [
        ((x - item.x) * c - (z - item.z) * s, (x - item.x) * s + (z - item.z) * c)
        for x, z in polygon
    ]
    boundary = edges(local)
    inside = (
        sum(
            1 for (x, z), (u, v) in boundary if (z > 0) != (v > 0) and x - z * (u - x) / (v - z) > 0
        )
        % 2
    )
    return bool(inside) and not any(
        _crosses_box(a, b, (item.width_m / 2, item.depth_m / 2)) for a, b in boundary
    )


def validate_layout(plan: PlanModelData) -> None:
    """Check editable contents, including concave rooms and rotated furniture."""
    if any(
        len({i.id for i in items}) != len(items)
        for items in (plan.rooms, plan.walls, plan.openings)
    ):
        raise ValueError("Repeated room, wall or opening identifier")
    rooms = {r.id: simple(r.polygon) for r in plan.rooms}
    for item in plan.furniture or []:
        if not furniture_fits(item, rooms[item.room_id]):
            raise ValueError("Furniture must fit inside its room")
    for wall in plan.walls:
        length = math.dist(wall.a, wall.b)
        if length < 0.01:
            raise ValueError("Empty wall")
        end = 0.0
        for op in sorted(
            (o for o in plan.openings if o.wall_id == wall.id), key=lambda o: o.offset_m
        ):
            if (
                op.offset_m < end - 0.001
                or op.offset_m + op.width_m > length + 0.001
                or (op.height_m or 0) + (op.sill_m or 0) > plan.ceiling_height_m + 0.001
                or (op.sill_m or 0) >= plan.ceiling_height_m
            ):
                raise ValueError("An opening is outside its wall or overlaps another")
            end = op.offset_m + op.width_m


def validate_plan(plan: PlanModelData, area: float | None = None) -> PlanModelData:
    if not plan.rooms or not plan.walls or plan.ceiling_height_m < 1.8:
        raise ValueError("A plan needs rooms, walls and headroom")
    validate_layout(plan)
    total = 0.0
    boundaries = set()
    for room in plan.rooms:
        # validate_layout already checked the polygon for intersections.
        p = room.polygon
        if p[-1] == p[0]:
            p = p[:-1]
        boundary = frozenset(p)
        if len(p) > 500 or boundary in boundaries:
            raise ValueError("Duplicate room or too many polygon corners")
        boundaries.add(boundary)
        value = abs(signed_area(p))
        if room.area_m2 is not None and abs(value - room.area_m2) > 0.10 * room.area_m2:
            raise ValueError("A room differs from its area by more than 10%")
        # The wire format accepts 500 points. At the limit, close the last
        # edge implicitly so the normalized plan can still round-trip.
        room.polygon = p if len(p) == 500 else p + [p[0]]
        room.area_m2 = value
        total += value
    expected = area or plan.declared_carpet_area_m2
    if expected and abs(total - expected) > 0.10 * expected:
        raise ValueError("The rooms differ from the declared area by more than 10%")
    plan.declared_carpet_area_m2 = expected
    return plan


def _camera_position(room: PlanRoom, plan: PlanModelData) -> Point:
    """Move a blocked panorama camera to the nearest clear interior sample."""
    origin = centre(room.polygon)
    blockers = [i for i in plan.furniture or [] if i.room_id == room.id and i.height_m >= 1.4]
    # Blender clips the nearest 10 cm. Door trim and ledges can extend
    # another 3.5 cm past the wall, including at the end of a partition.
    wall_margin = 0.14

    def clear(x: float, z: float) -> bool:
        # A divider may cross a room polygon. Check its finite extent, even
        # at openings, so a panorama never starts inside a passage.
        for wall in plan.walls:
            dx, dz = wall.b[0] - wall.a[0], wall.b[1] - wall.a[1]
            length = math.hypot(dx, dz)
            px, pz = x - wall.a[0], z - wall.a[1]
            along = px * dx + pz * dz
            if (
                -wall_margin * length <= along <= (length + wall_margin) * length
                and abs(px * dz - pz * dx) <= (wall.thickness_m / 2 + wall_margin) * length
            ):
                return False
        for item in blockers:
            dx, dz = x - item.x, z - item.z
            angle = math.radians(item.yaw_deg)
            c, s = math.cos(angle), math.sin(angle)
            if (
                abs(c * dx - s * dz) < item.width_m / 2 + 0.1
                and abs(s * dx + c * dz) < item.depth_m / 2 + 0.1
            ):
                return False
        return True

    if clear(*origin):
        return origin
    xx, zz = zip(*room.polygon, strict=True)
    candidates = [
        (min(xx) + (max(xx) - min(xx)) * i / 10, min(zz) + (max(zz) - min(zz)) * j / 10)
        for i in range(1, 10)
        for j in range(1, 10)
    ]
    boundary = edges(room.polygon)
    for x, z in sorted(candidates, key=lambda p: math.dist(origin, p)):
        if (
            clear(x, z)
            and sum(
                1
                for (a, b), (u, v) in boundary
                if (b > z) != (v > z) and x < a + (z - b) * (u - a) / (v - b)
            )
            % 2
        ):
            return x, z
    raise ValueError("No clear panorama camera location. Check walls and tall furniture.")


def layout(plan: PlanModelData) -> tuple[list[dict[str, Any]], list[tuple[int, int, Point]]]:
    from app.services.tour.delivery import render_room_key

    cameras = []
    for i, room in enumerate(plan.rooms):
        x, z = _camera_position(room, plan)
        cameras.append(
            {
                "x": x,
                "y": 1.5,
                "z": z,
                "estimated": False,
                # Scene metadata is public after release. Never copy a private
                # floor label, an arbitrary type, or an owner-provided identifier.
                "title": f"Room {i + 1}",
                "key": render_room_key(room.id),
            }
        )
    return cameras, _door_links(plan)


def _door_links(plan: PlanModelData) -> list[tuple[int, int, Point]]:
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
    return links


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
        points = room_polygon_from_depth(radial, (x, 0.0, z), 0.0)
        if not points:
            continue
        try:
            p = simple([(float(px), float(pz)) for px, pz in points])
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
    if not rooms:
        return None
    result = PlanModelData(schema="tours360.plan-model/1", units="m", rooms=rooms)
    # Independent radial fits can overlap. Only close an unambiguous single
    # envelope; never extrapolate partitions or passages between contours.
    if len(rooms) == 1:
        from app.schemas.tour_assets import PlanWall

        result.walls = [
            PlanWall(id=f"edge-{i}", a=a, b=b, thickness_m=0.12)
            for i, (a, b) in enumerate(edges(rooms[0].polygon[:-1]))
            if math.dist(a, b) >= 0.01
        ]
    return result


def tracked_layout(
    raw: Any, poses: list[dict[str, Any]], cameras: list[dict[str, Any]]
) -> PlanModelData:
    """Only accept measured unlabelled geometry in the same frame as the source."""
    import cv2
    import numpy as np

    plan = PlanModelData.model_validate(raw)
    if (
        len(poses) < 8
        or len(plan.rooms) > 15
        or len(plan.walls) > 100
        or len(plan.openings) > 100
        or plan.furniture is not None
        or any(r.name or r.room_type or len(r.polygon) != 5 for r in plan.rooms)
    ):
        raise ValueError("Unexpected tracked layout")
    validate_plan(plan)
    track = np.asarray([[p["x"], p["y"], p["z"]] for p in poses], dtype=float)
    for camera in cameras:
        actual = np.asarray([camera["x"], camera["y"], -camera["z"]])
        if np.min(np.linalg.norm(track - actual, axis=1)) > 0.10:
            raise ValueError("Unaligned camera")
    points = track[:, [0, 2]] * [1, -1]
    for room in plan.rooms:
        polygon = np.asarray(room.polygon, dtype=np.float32)
        if not any(
            cv2.pointPolygonTest(polygon, (float(x), float(z)), False) >= 0 for x, z in points
        ):
            raise ValueError("Unvisited area")
    # Every room must be reachable through a shared, non-window opening.
    seen = {0}
    links = _door_links(plan)
    for _ in plan.rooms:
        for a, b, _ in links:
            if a in seen or b in seen:
                seen.update((a, b))
    if len(seen) != len(plan.rooms):
        raise ValueError("Disconnected floor")
    return plan
