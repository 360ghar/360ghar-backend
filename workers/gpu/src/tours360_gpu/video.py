"""Reconstruct a walkthrough using COLMAP, then optimise and deliver a bounded splat."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tours360_gpu.contract import GpuJobRequest
from tours360_gpu.handlers import JobFailure
from tours360_gpu.pipeline import Tools, select_frames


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
        positions.append({**{k: pose[k] for k in "xyz"}, "estimated": True})
    return {
        "positions": positions,
        "headings": headings,
        "splat_count": splats,
        "metric_scale": bool(params.get("poses")),
    }
