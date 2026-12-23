"""Estimate a single rectilinear floor from supported multi-view points.

Only measured phone tracks enter this path. No pose extrapolation, guessed
room labels or guessed door locations. Omit the estimate when the traversal
and the observed vertical surfaces do not support a connected partition.
"""

from __future__ import annotations

import math

import numpy as np


def _basis(points):
    # Search a quarter turn. A straight wall produces a peak on its normal
    # axis. Count neighbouring 5 cm bins together to reduce quantization bias.
    def score(angle):
        rotation = np.array(
            [[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]]
        )
        value = 0.0
        for column in (points @ rotation).T:
            bins = np.rint((column - column.min()) / 0.05).astype(int)
            counts = np.bincount(bins)
            value += np.sum(np.convolve(counts, [1, 1, 1]) ** 2)
        return value, rotation

    return max((score(math.radians(i)) for i in range(90)), key=lambda s: s[0])[1]


def _planes(points, heights, path, axis):
    normal = points[:, axis]
    offsets = points[:, 1 - axis]
    low, high = path[:, axis].min(), path[:, axis].max()
    start = math.floor(normal.min() / 0.1)
    bins = np.rint(normal / 0.1).astype(int) - start
    density = np.convolve(np.bincount(bins), [1, 1, 1], mode="same")
    peaks = []
    for k in np.argsort(-density):
        if density[k] < 18:
            break
        value = (k + start) * 0.1
        if any(abs(value - p) < 1.5 for p in peaks):
            continue
        support = np.abs(normal - value) < 0.16
        if np.ptp(heights[support]) < 1.0 or np.ptp(offsets[support]) < 1.2:
            continue
        # Reject small, dense furniture clusters. A wall spans several
        # horizontal bins with support both below and above eye level.
        if len(np.unique(np.rint(offsets[support] / 0.25))) < 6:
            continue
        if not np.any(heights[support] > 0.45) or not np.any(heights[support] < -0.35):
            continue
        peaks.append(float(np.median(normal[support])))
    left = [p for p in peaks if p < low - 0.25]
    right = [p for p in peaks if p > high + 0.25]
    if not left or not right:
        return []
    # Strongest enclosing faces and measured interior divisions only.
    return [left[0], *sorted(p for p in peaks if low + 0.25 < p < high - 0.25), right[0]]


def _crossings(path, axis, at):
    for a, b in zip(path, path[1:], strict=False):
        if (a[axis] < at) != (b[axis] < at):
            t = (at - a[axis]) / (b[axis] - a[axis])
            yield float((a + (b - a) * t)[1 - axis])


def estimate(points, centers, times):
    """XYZ in ARKit space. The editable plan uses +Z forward."""
    if len(points) < 120 or len(centers) < 8 or len(times) != len(centers):
        return None
    if (
        not np.isfinite(centers).all()
        or not np.isfinite(times).all()
        or np.any(np.diff(times) <= 0)
    ):
        return None
    if np.ptp(centers[:, 1]) > 0.65 or np.max(np.diff(times)) > 1.1:
        return None
    path = centers[:, [0, 2]] * [1, -1]
    steps = np.linalg.norm(np.diff(path, axis=0), axis=1)
    if steps.max() > 1.6 or steps.sum() < 3 or np.ptp(path, axis=0).max() > 80:
        return None
    height = points[:, 1] - np.median(centers[:, 1])
    xy = points[:, [0, 2]] * [1, -1]
    keep = (np.abs(height) < 1.12) & np.all((xy > path.min(0) - 8) & (xy < path.max(0) + 8), axis=1)
    xy, height = xy[keep], height[keep]
    if len(xy) < 120:
        return None
    # Bound the orientation search for long clips.
    sample = np.linspace(0, len(xy) - 1, min(12000, len(xy)), dtype=int)
    xy, height = xy[sample], height[sample]
    basis = _basis(xy)
    xy, path = xy @ basis, path @ basis
    axes = [_planes(xy, height, path, axis) for axis in range(2)]
    if any(len(levels) < 2 for levels in axes):
        return None
    nx, nz = (len(levels) - 1 for levels in axes)
    if nx * nz > 30:
        return None

    def world(x, z):
        return np.round(np.array([x, z]) @ basis.T, 3).tolist()

    if any(abs(c) > 1000 for x in axes[0] for z in axes[1] for c in world(x, z)):
        return None

    def cell(i, j):
        return j * nx + i

    groups = [{(i, j)} for j in range(nz) for i in range(nx)]
    walls = []
    openings = []
    links = []
    for axis, levels in enumerate(axes):
        other = axes[1 - axis]
        for k, at in enumerate(levels):
            border = k in (0, len(levels) - 1)
            normal = np.abs(xy[:, axis] - at) < 0.20
            for t, (lo, hi) in enumerate(zip(other, other[1:], strict=False)):

                def point(v, axis=axis, at=at):
                    return world(at, v) if axis == 0 else world(v, at)

                hits = normal & (xy[:, 1 - axis] > lo + 0.10) & (xy[:, 1 - axis] < hi - 0.10)
                pair = ((k - 1, t), (k, t)) if axis == 0 else ((t, k - 1), (t, k))
                if not border and (hits.sum() < 6 or np.ptp(height[hits]) < 0.65):
                    # An axis found in another room is not a wall here.
                    a, b = (groups[cell(*index)] for index in pair)
                    for i, j in a | b:
                        groups[cell(i, j)] = a | b
                    continue
                wall = f"edge-{len(walls)}"
                walls.append({"id": wall, "a": point(lo), "b": point(hi), "thickness_m": 0.12})
                if border:
                    continue
                surfaces = xy[hits & (height < 0.4), 1 - axis]
                found = []
                for crossing in _crossings(path, axis, at):
                    if not lo < crossing < hi or any(abs(crossing - p) < 0.6 for p in found):
                        continue
                    before = surfaces[surfaces < crossing]
                    after = surfaces[surfaces >= crossing]
                    if not len(before) or not len(after):
                        return None
                    clearance = min(crossing - before.max(), after.min() - crossing)
                    if (
                        clearance < 0.32
                        or crossing - before.max() > 1.4
                        or after.min() - crossing > 1.4
                    ):
                        return None
                    width = round(min(1.2, 2 * clearance - 0.02), 2)
                    start = round(crossing - lo - width / 2, 3)
                    if (
                        start < 0.005
                        or start + width > hi - lo - 0.005
                        or any(abs(crossing - p) < 1.21 for p in found)
                    ):
                        return None
                    openings.append(
                        {
                            "id": f"passage-{len(openings)}",
                            "wall_id": wall,
                            "kind": "door",
                            "offset_m": start,
                            "width_m": width,
                        }
                    )
                    found.append(crossing)
                    links.append(pair)

    rooms = []
    parts = []
    for group in groups:
        if group in parts:
            continue
        x, z = zip(*group, strict=True)
        if len(group) != (max(x) - min(x) + 1) * (max(z) - min(z) + 1):
            return None
        a, b = axes[0][min(x)], axes[0][max(x) + 1]
        c, d = axes[1][min(z)], axes[1][max(z) + 1]
        if not np.any(
            (path[:, 0] >= a) & (path[:, 0] <= b) & (path[:, 1] >= c) & (path[:, 1] <= d)
        ):
            return None
        parts.append(group)
        rooms.append(
            {
                "id": f"area-{len(rooms)}",
                "polygon": [world(a, c), world(b, c), world(b, d), world(a, d), world(a, c)],
            }
        )
    visited = set(parts[0])
    for _ in parts:
        for a, b in links:
            if a in visited or b in visited:
                visited.update(groups[cell(*a)] | groups[cell(*b)])
    if len(visited) != nx * nz or len(parts) > 15:
        return None
    return {
        "schema": "tours360.plan-model/1",
        "units": "m",
        "rooms": rooms,
        "walls": walls,
        "openings": openings,
    }
