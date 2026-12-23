"""Reconstruct a walkthrough using COLMAP, then optimise and deliver a bounded splat."""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from tours360_gpu.contract import GpuJobRequest
from tours360_gpu.handlers import JobFailure
from tours360_gpu.pipeline import Tools, select_frames


def horizon_ranges(
    points: Iterable[tuple[float, float, float]], pose: dict[str, Any], *, metric: bool
) -> list[int]:
    """Nearest coherent surface at eye height, in the aligned world frame.

    A pixel on the horizontal centre line has yaw (k + .5) * 5 - 180.
    The track has already been registered, so a second rotation by heading
    would move the same wall to different directions on successive views.
    """
    distances = [0] * 72
    if not metric:
        return distances
    x, y, z = (float(pose[key]) for key in "xyz")
    if not all(map(math.isfinite, (x, y, z))):
        raise ValueError("Invalid camera position")
    bins: list[list[tuple[float, float]]] = [[] for _ in distances]
    seen = set()
    for px, py, pz in points:
        dy = py - y
        if not abs(dy) <= 0.25:
            continue
        dx, dz = px - x, pz - z
        radius = math.hypot(dx, dz)
        if not 0.20 <= radius <= 60 or abs(dy) > radius * 0.12:
            continue
        # Do not count jittered copies of a single seed as independent support.
        voxel = (round(dx * 25), round(dy * 25), round(dz * 25))
        if voxel in seen:
            continue
        seen.add(voxel)
        yaw = (math.degrees(math.atan2(dx, -dz)) + 180) % 360
        k = int(yaw / 5)
        bins[k].append((radius, yaw - (k + 0.5) * 5))
    for k, hits in enumerate(bins):
        hits.sort()
        # A coherent return needs three distinct nearby voxels straddling
        # the centre ray. Ignore single floaters and leave holes unknown.
        for a, b, c in zip(hits, hits[1:], hits[2:], strict=False):
            if c[0] - a[0] > min(0.25, max(0.08, 0.025 * b[0])):
                continue
            if min(a[1], b[1], c[1]) <= 0.15 and max(a[1], b[1], c[1]) >= -0.15:
                distances[k] = round(b[0] * 1000)
                break
    return distances


def _validated_ranges(pose: dict[str, Any], metric: bool) -> list[int]:
    if not metric or "ranges_mm" not in pose:
        return [0] * 72
    row = pose["ranges_mm"]
    if not (
        isinstance(row, list)
        and len(row) == 72
        and all(type(value) is int and 0 <= value <= 60000 for value in row)
    ):
        raise JobFailure("internal", "Invalid horizon measurements", retryable=False)
    return row


def reconstruct(
    tools: Tools, request: GpuJobRequest, report: Callable[[int], None]
) -> dict[str, Any]:
    params = request.params
    root = tools.root
    count = tools.extract(min(request.limits.max_video_s, params["duration_s"] + 0.5))
    mode = params["video_mode"]
    # The trainer receives only local paths. Remove faces and plates before feature matching.
    script = str(Path(__file__).with_name("train_splat.py").resolve())
    (root / "track.json").write_text(json.dumps(params.get("poses", [])))
    tools.run(sys.executable, script, "prepare", mode)
    report(22)
    (root / "sparse").mkdir()
    db = ["--database_path", "model.db"]
    images = ["--image_path", "images"]
    tools.run(
        "colmap",
        "feature_extractor",
        *db,
        *images,
        "--ImageReader.single_camera",
        "1",
        "--ImageReader.camera_model",
        "PINHOLE",
        "--SiftExtraction.use_gpu",
        "0",
    )
    tools.run("colmap", "sequential_matcher", *db, "--SiftMatching.use_gpu", "0")
    tools.run("colmap", "mapper", *db, *images, "--output_path", "sparse")
    tools.run(
        "colmap",
        "model_converter",
        "--input_path",
        "sparse/0",
        "--output_path",
        ".",
        "--output_type",
        "TXT",
    )
    report(47)
    tools.run(sys.executable, script, "train", mode)
    track = json.loads((root / "estimated.json").read_text())
    poses = select_frames(track, count)
    if not poses and mode != "drone":
        raise JobFailure("input_unavailable", "No usable camera track", retryable=False)
    report(71)
    tools.run(
        "splat-transform",
        "--gpu",
        "cpu",
        "raw.ply",
        "--filter-nan",
        "clean.ply",
    )
    with (root / "clean.ply").open("rb") as src:
        header = src.read(8192).split(b"end_header")[0]
    splats = int(
        next(
            line.split()[-1] for line in header.splitlines() if line.startswith(b"element vertex ")
        )
    )
    if not 0 < splats <= 500000:
        raise JobFailure("limit_exceeded", "Invalid splat budget", retryable=False)
    for ext in ("sog", "spz", "glb"):
        tools.run("splat-transform", "--gpu", "cpu", "clean.ply", f"world.{ext}")
    positions = []
    headings = []
    ranges = []
    metric = bool(params.get("poses"))
    for i, (idx, pose) in enumerate(poses if mode != "drone" else []):
        if mode == "360":
            tools.run(
                "ffmpeg",
                "-loglevel",
                "error",
                "-i",
                f"sanitized/{idx:05d}.jpg",
                "-vf",
                "scale=4096:2048",
                "-q:v",
                "2",
                f"web-{i}.jpg",
            )
        # Phone panoramas are rendered in the world frame. Native 360s retain their yaw.
        headings.append(pose["heading_deg"] if mode == "360" else 0.0)
        ranges.append(_validated_ranges(pose, metric))
        positions.append({**{k: pose[k] for k in "xyz"}, "estimated": True})
    return {
        "positions": positions,
        "headings": headings,
        "splat_count": splats,
        "metric_scale": metric,
        "ranges_mm": ranges,
    }
