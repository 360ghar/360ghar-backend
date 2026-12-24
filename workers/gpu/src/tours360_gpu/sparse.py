"""Select a complete COLMAP binary component before converting it for training.

This reads the fixed single-camera PINHOLE profile emitted by our local mapper.
Seek over feature observations and point tracks instead of loading the cloud.
"""

from __future__ import annotations

import math
import os
import re
import struct
from pathlib import Path

from tours360_gpu.handlers import JobFailure

_CAMERA = struct.Struct("<QIiQQ4d")
_IMAGE = struct.Struct("<I7dI12sQ")
_POINT = struct.Struct("<Q3d3BdQ")
_MAX_BYTES = 512 * 1024**2
_MAX_POINTS = 2_000_000


def _component(folder: Path, count: int, faces: int) -> tuple[int, int, int]:
    camera, images, cloud = (
        folder / name for name in ("cameras.bin", "images.bin", "points3D.bin")
    )
    for file in (camera, images, cloud):
        if file.is_symlink() or not file.is_file() or file.stat().st_size > _MAX_BYTES:
            raise ValueError
    with camera.open("rb") as f:
        n, camera_id, model, width, height, fx, fy, cx, cy = _CAMERA.unpack(f.read(_CAMERA.size))
        if (
            f.read(1)
            or n != 1
            or model != 1
            or not 0 < width <= 800
            or not 0 < height <= 800
            or fx <= 0
            or fy <= 0
            or not all(map(math.isfinite, (fx, fy, cx, cy)))
        ):
            raise ValueError
    names = set()
    ids = set()
    forward = 0
    observations = 0
    with images.open("rb") as f:
        (views,) = struct.unpack("<Q", f.read(8))
        if not 3 <= views <= count * faces:
            raise ValueError
        for _ in range(views):
            image_id, *pose, cam, name, features = _IMAGE.unpack(f.read(_IMAGE.size))
            if (
                cam != camera_id
                or image_id in ids
                or name in names
                or features > 65536
                or not all(map(math.isfinite, pose))
                or not re.fullmatch(rb"[0-9]{5}-[0-5]\.jpg\x00", name)
                or int(name[:5]) >= count
                or int(name[6:7]) >= faces
            ):
                raise ValueError
            ids.add(image_id)
            names.add(name)
            forward += name[6:7] == b"0"
            observations += features
            f.seek(features * 24, os.SEEK_CUR)
        if forward < 3 or f.tell() != images.stat().st_size:
            raise ValueError
    with cloud.open("rb") as f:
        (points,) = struct.unpack("<Q", f.read(8))
        if not 1 <= points <= _MAX_POINTS:
            raise ValueError
        for _ in range(points):
            _, x, y, z, _, _, _, error, track = _POINT.unpack(f.read(_POINT.size))
            # COLMAP can merge multiple observations from the same image.
            if not 2 <= track <= observations or not all(map(math.isfinite, (x, y, z, error))):
                raise ValueError
            observations -= track
            f.seek(track * 8, os.SEEK_CUR)
        if f.tell() != cloud.stat().st_size:
            raise ValueError
    return forward, views, points


def best_sparse(root: Path, count: int, mode: str) -> str:
    """Prefer camera coverage, then all views, point count and lowest numeric ID."""
    failure = JobFailure("input_unavailable", "Insufficient camera coverage", retryable=False)
    if not 3 <= count <= 1200:
        raise failure
    best = None
    # New temporary directory per job. Bound both discovery and total scanning work.
    budget = 2 * _MAX_BYTES
    with os.scandir(root) as folders:
        for i, folder in enumerate(folders):
            if i >= 128:
                raise failure
            if not folder.is_dir(follow_symlinks=False) or not re.fullmatch(
                r"0|[1-9][0-9]{0,4}", folder.name
            ):
                continue
            path = Path(folder.path)
            try:
                sizes = [
                    (path / name).lstat().st_size
                    for name in ("cameras.bin", "images.bin", "points3D.bin")
                ]
                if max(sizes) > _MAX_BYTES:
                    continue
                budget -= sum(sizes)
                if budget < 0:
                    raise failure
                rank = (*_component(path, count, 6 if mode == "360" else 1), -int(folder.name))
            except (OSError, ValueError, struct.error):
                continue
            if best is None or rank > best:
                best = rank
    if best is None:
        raise failure
    return f"sparse/{-best[-1]}"
