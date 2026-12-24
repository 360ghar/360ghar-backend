"""Reconstruct a walkthrough using COLMAP, then optimise and deliver a bounded splat."""

from __future__ import annotations

import json
import math
import sys
import zipfile
from collections.abc import Callable, Iterable
from io import BytesIO
from pathlib import Path
from typing import Any

from tours360_gpu.contract import GpuJobRequest
from tours360_gpu.handlers import JobFailure
from tours360_gpu.pipeline import Tools, select_frames
from tours360_gpu.sparse import best_sparse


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


_TEXTURES = ("means_l.webp", "means_u.webp", "quats.webp", "scales.webp", "sh0.webp")
_MAX_PREVIEW = 2 * 1024 * 1024


def _canonical_sog(path: Path, count: int, preview: bytes | None = None) -> bytes:
    """Build a flat, stored SOG v2. Accept only the fixed local exporter profile."""
    limit = 64 * 1024 * 1024 if preview is not None else _MAX_PREVIEW
    if path.stat().st_size > limit:
        raise ValueError("Oversize SOG")
    buffer = BytesIO()
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(buffer, "w") as output:
        names = (*_TEXTURES, "meta.json")
        if (
            sorted(source.namelist()) != sorted(names)
            or any(
                entry.compress_type != zipfile.ZIP_STORED or entry.file_size != entry.compress_size
                for entry in source.infolist()
            )
            or sum(entry.file_size for entry in source.infolist()) > limit
        ):
            raise ValueError("Unexpected SOG archive")
        if source.getinfo("meta.json").file_size > 65536:
            raise ValueError("Oversize SOG metadata")
        meta = json.loads(source.read("meta.json"))
        if (
            meta["version"] != 2
            or meta["count"] != count
            or "shN" in meta
            or [f for key in ("means", "quats", "scales", "sh0") for f in meta[key]["files"]]
            != list(_TEXTURES)
        ):
            raise ValueError("Invalid SOG manifest")
        if preview is not None:
            output.writestr(zipfile.ZipInfo("preview.sog"), preview)
        for name in names:
            data = source.read(name)
            if name in _TEXTURES:
                if (
                    len(data) < 25
                    or data[:4] != b"RIFF"
                    or data[8:16] != b"WEBPVP8L"
                    or int.from_bytes(data[4:8], "little") + 8 != len(data)
                    or data[20] != 47
                ):
                    raise ValueError("Unexpected SOG texture")
                bits = int.from_bytes(data[21:25], "little")
                pixels = ((bits & 16383) + 1) * (((bits >> 14) & 16383) + 1)
                if not count <= pixels <= (1048576 if preview is not None else 131072):
                    raise ValueError("Invalid SOG texture dimensions")
            output.writestr(zipfile.ZipInfo(name), data)
    if buffer.tell() > limit:
        raise ValueError("Oversize SOG")
    return buffer.getvalue()


def export_sog(tools: Tools, splats: int) -> None:
    """One release-gated URL. Ordinary readers ignore the optional first member."""
    flags = ("splat-transform", "--gpu", "cpu", "--sog-version", "2")
    tools.run(*flags, "clean.ply", "world.sog")
    if splats < 32768:
        return
    target = splats // 8
    tools.run(
        "splat-transform", "--gpu", "cpu", "clean.ply", "--decimate", str(target), "preview.ply"
    )
    tools.run(*flags, "preview.ply", "preview.sog")
    path = tools.root / "world.sog"
    try:
        preview = _canonical_sog(tools.root / "preview.sog", target)
        combined = _canonical_sog(path, splats, preview)
    except (ValueError, KeyError, TypeError, zipfile.BadZipFile):
        raise JobFailure("internal", "Unexpected SOG export", retryable=False) from None
    path.write_bytes(combined)


def reconstruct(
    tools: Tools, request: GpuJobRequest, report: Callable[[int], None]
) -> dict[str, Any]:
    params = request.params
    root = tools.root
    mode = params["video_mode"]
    limit = min(request.limits.max_video_s, params["duration_s"] + 0.5)
    frame_times = None
    tracked_phone = mode == "phone" and bool(params.get("poses"))
    if tracked_phone:
        count = tools.extract(limit, tracked=True)
        frame_times = json.loads((root / "frame_times.json").read_text())
        if not isinstance(frame_times, list) or len(frame_times) != count:
            raise JobFailure("input_unavailable", "Missing camera timestamps", retryable=False)
    else:
        count = tools.extract(limit)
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
        # prepare() samples [-1, 1] inclusive at 640 pixel centres per cube face.
        # The 639 centre intervals span two focal lengths about (320, 320).
        *(["--ImageReader.camera_params", "319.5,319.5,320,320"] if mode == "360" else []),
        "--SiftExtraction.use_gpu",
        "0",
    )
    tools.run("colmap", "sequential_matcher", *db, "--SiftMatching.use_gpu", "0")
    layout = None
    if tracked_phone:
        from tours360_gpu.tracked_video import triangulate_tracked

        layout = triangulate_tracked(tools, params["poses"], frame_times)
    else:
        tools.run(
            "colmap",
            "mapper",
            *db,
            *images,
            "--output_path",
            "sparse",
            *(["--Mapper.ba_refine_focal_length", "0"] if mode == "360" else []),
        )
        tools.run(
            "colmap",
            "model_converter",
            "--input_path",
            best_sparse(root / "sparse", count, mode),
            "--output_path",
            ".",
            "--output_type",
            "TXT",
        )
    report(47)
    tools.run(sys.executable, script, "train", mode)
    track = json.loads((root / "estimated.json").read_text())
    poses = select_frames(track, count, frame_times)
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
    export_sog(tools, splats)
    for ext in ("spz", "glb"):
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
        **({"layout": layout} if layout else {}),
        "positions": positions,
        "headings": headings,
        "splat_count": splats,
        "metric_scale": metric,
        "ranges_mm": ranges,
    }
