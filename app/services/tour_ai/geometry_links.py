"""Plan coordinates in metres, +y up. Headings turn clockwise from +z."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import combinations
from math import atan2, cos, degrees, hypot, radians, sin

import cv2
import numpy as np
import numpy.typing as npt

Point = tuple[float, float, float]
Pair = tuple[str, str]


def hotspot_yaw_pitch(
    p_from: Point, heading_from: float, p_to: Point, camera_height: float
) -> tuple[float, float]:
    """Aim a floor marker at the destination in the source panorama's frame."""
    dx, dz = p_to[0] - p_from[0], p_to[2] - p_from[2]
    yaw = (degrees(atan2(dx, dz)) - heading_from + 180) % 360 - 180
    return yaw, -degrees(atan2(camera_height, hypot(dx, dz)))


def link_pairs(
    positions: Mapping[str, Point], *, max_links: int = 4, near_m: float = 8.0
) -> list[Pair]:
    """Build a degree-limited spanning tree, then add the closest unused neighbours."""
    if max_links < 2:
        raise ValueError("Use a link budget of at least two.")
    edges = []
    for a, b in combinations(positions, 2):
        x, _, z = positions[a]
        u, _, v = positions[b]
        edges.append((hypot(x - u, z - v), a, b))
    edges.sort()
    parent = {k: k for k in positions}

    def root(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    degree: Counter[str] = Counter()
    tree: list[Pair] = []
    extras: list[Pair] = []
    for distance, a, b in edges:
        if max(degree[a], degree[b]) >= max_links:
            continue
        left, right = root(a), root(b)
        if left != right:
            parent[left] = right
            tree.append((a, b))
            degree.update((a, b))
        elif distance < near_m:
            extras.append((a, b))
    for a, b in extras:
        if max(degree[a], degree[b]) < max_links:
            tree.append((a, b))
            degree.update((a, b))
    return tree


def umeyama_2d(
    src: Sequence[Sequence[float]], dst: Sequence[Sequence[float]]
) -> tuple[float, float, tuple[float, float]]:
    """Least-squares positive scale and clockwise rotation, with no reflection."""
    a, b = np.asarray(src, dtype=float), np.asarray(dst, dtype=float)
    if a.shape != b.shape or a.ndim != 2 or a.shape[1] != 2 or not len(a):
        raise ValueError("Expected matching nonempty [x, z] anchors.")
    ca, cb = a.mean(axis=0), b.mean(axis=0)
    p, q = a - ca, b - cb
    dot = float(np.sum(p * q))
    cross = float(np.sum(p[:, 1] * q[:, 0] - p[:, 0] * q[:, 1]))
    norm = float(np.sum(p * p))
    # Coincident anchors constrain translation only.
    if norm < 1e-10 or hypot(dot, cross) < 1e-10:
        return 1.0, 0.0, (float(cb[0] - ca[0]), float(cb[1] - ca[1]))
    angle = atan2(cross, dot)
    scale = hypot(dot, cross) / norm
    tx = cb[0] - scale * (cos(angle) * ca[0] + sin(angle) * ca[1])
    tz = cb[1] - scale * (-sin(angle) * ca[0] + cos(angle) * ca[1])
    return scale, degrees(angle), (float(tx), float(tz))


def room_polygon_from_depth(
    depth_m: npt.NDArray[np.float32], position: Point, heading_deg: float
) -> list[list[float]]:
    """Estimate the wall contour from horizontal distances within 5° of the horizon."""
    h, w = depth_m.shape
    pitch = (0.5 - (np.arange(h) + 0.5) / h) * np.pi
    band = np.abs(pitch) <= radians(5)
    horizontal = depth_m[band] * np.cos(pitch[band, None])
    points = []
    for k, part in enumerate(np.array_split(horizontal, 72, axis=1)):
        samples = part[np.isfinite(part) & (part > 0)]
        if not samples.size:
            continue
        distance = float(np.median(samples))
        bearing = radians(heading_deg + (k + 0.5) * 5 - 180)
        points.append(
            [position[0] + sin(bearing) * distance, position[2] + cos(bearing) * distance]
        )
    if len(points) < 54:
        return []
    contour = cv2.approxPolyDP(np.asarray(points, dtype=np.float32), 0.10, True)
    if len(contour) < 3 or cv2.contourArea(contour) < 0.1:
        return []
    return [[float(x), float(z)] for x, z in contour.reshape(-1, 2)]
