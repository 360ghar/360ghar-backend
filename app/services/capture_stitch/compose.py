"""Compose aligned frames into an equirect panorama.

Each frame is warped into its lon/lat footprint on an extended canvas
(``W + 2 * pad`` wide). A footprint that crosses lon +-180 degrees is placed a
second time, shifted by one panorama width, so that frames which overlap
across the dateline also overlap on the canvas. Block gains and graph-cut
seams are estimated on a 1024 px wide working copy (as OpenCV's stitching
pipeline does; full-resolution gain estimation took 50 s and 3 GB for 12 MP
frames at 4096 px), then applied to the full-resolution placements, which a
5-band multiband blend joins. The output is the crop ``[:, pad : pad + W]``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.geometry import FloatArray, rays_to_lonlat

ImageArray = npt.NDArray[np.uint8]

BORDER_STEP_PX = 8
POLE_GROW_PX = 2.0
FULL_WIDTH_LON_DEG = 300.0
PAD_MULTIPLE = 64
SEAM_WORK_WIDTH = 1024
OVERLAP_WORK_WIDTH = 2048
BLEND_BANDS = 5
REMAP_ROW_CHUNK = 512
_DILATE_KERNEL = np.ones((3, 3), np.uint8)


def _umat(array: npt.NDArray[Any]) -> cv2.UMat:
    """``cv2.UMat`` of a NumPy array."""
    # The OpenCV 5.0 stubs list no UMat(ndarray) constructor; the binding has one.
    umat: cv2.UMat = cv2.UMat(array)  # type: ignore[call-overload]
    return umat


def _as_umats(arrays: Sequence[npt.NDArray[Any]]) -> Sequence[cv2.UMat]:
    """Static type only: the OpenCV 5.0 stubs type the image lists of the ``cv2.detail``
    seam finder and exposure compensator as ``UMat``, but the binding also takes NumPy
    arrays (it converts them). The arrays are passed as they are."""
    return cast("Sequence[cv2.UMat]", arrays)


@dataclass
class ComposeResult:
    pano: ImageArray
    mask: ImageArray
    coverage: float
    placements: int
    # Mean absolute grey difference (0-255) where two different frames overlap,
    # after gain compensation, at a 2048 px wide working scale. It needs no
    # feature matches, so it also sees frames outside the match graph.
    overlap_diff: float | None


@dataclass(frozen=True)
class _Footprint:
    x0: int  # equirect columns [x0, x1); may extend past [0, W)
    x1: int
    y0: int
    y1: int
    full_width: bool


@dataclass
class _Placement:
    frame: int
    corner: tuple[int, int]  # canvas (x, y)
    image: ImageArray
    mask: ImageArray


def _border_pixels(width: int, height: int) -> FloatArray:
    xs = np.arange(0, width, BORDER_STEP_PX, dtype=np.float64)
    ys = np.arange(0, height, BORDER_STEP_PX, dtype=np.float64)
    pts = [np.stack([xs, np.zeros_like(xs)], axis=1), np.stack([xs, np.full_like(xs, height - 1)], axis=1)]
    pts += [np.stack([np.zeros_like(ys), ys], axis=1), np.stack([np.full_like(ys, width - 1), ys], axis=1)]
    pts.append(np.array([[width / 2, height / 2]]))
    return np.concatenate(pts, axis=0)


def _contains_ray(k: FloatArray, r: FloatArray, size: tuple[int, int], ray: FloatArray) -> bool:
    cam = r.T @ ray
    if cam[2] <= 1e-9:
        return False
    u = k[0, 0] * cam[0] / cam[2] + k[0, 2]
    v = k[1, 1] * cam[1] / cam[2] + k[1, 2]
    width, height = size
    inside_u = -POLE_GROW_PX <= float(u) <= width - 1 + POLE_GROW_PX
    return inside_u and -POLE_GROW_PX <= float(v) <= height - 1 + POLE_GROW_PX


def _footprint(k: FloatArray, r: FloatArray, size: tuple[int, int], width: int) -> _Footprint:
    height = width // 2
    pix = _border_pixels(*size)
    rays = np.concatenate([pix, np.ones((len(pix), 1))], axis=1) @ np.linalg.inv(k).T @ r.T
    lon, lat = rays_to_lonlat(rays)
    lon_c = float(lon[-1])
    dl = (lon - lon_c + math.pi) % (2 * math.pi) - math.pi
    lon_min, lon_max = lon_c + float(dl.min()), lon_c + float(dl.max())
    lat_min, lat_max = float(lat.min()), float(lat.max())

    has_zenith = _contains_ray(k, r, size, np.array([0.0, -1.0, 0.0]))
    has_nadir = _contains_ray(k, r, size, np.array([0.0, 1.0, 0.0]))
    full = has_zenith or has_nadir or math.degrees(lon_max - lon_min) >= FULL_WIDTH_LON_DEG
    if has_zenith:
        lat_max = math.pi / 2
    if has_nadir:
        lat_min = -math.pi / 2

    def col(lon_value: float) -> float:
        return (lon_value + math.pi) / (2 * math.pi) * width - 0.5

    def row(lat_value: float) -> float:
        return (math.pi / 2 - lat_value) / math.pi * height - 0.5

    y0 = max(0, math.floor(row(lat_max)) - 1)
    y1 = min(height, math.ceil(row(lat_min)) + 2)
    if full:
        return _Footprint(0, width, y0, y1, True)
    return _Footprint(math.floor(col(lon_min)) - 1, math.ceil(col(lon_max)) + 2, y0, y1, False)


def _warp(
    image: ImageArray, k: FloatArray, r: FloatArray, width: int, pad: int, c0: int, c1: int, y0: int, y1: int
) -> tuple[ImageArray, ImageArray]:
    """Warp ``image`` into canvas columns [c0, c1) and rows [y0, y1)."""
    height = width // 2
    img_h, img_w = image.shape[:2]
    out_w, out_h = c1 - c0, y1 - y0
    xs = (np.arange(c0, c1, dtype=np.float64) - pad + 0.5) / width * 2 * math.pi - math.pi
    map_x = np.empty((out_h, out_w), dtype=np.float32)
    map_y = np.empty((out_h, out_w), dtype=np.float32)
    rt = np.asarray(r, dtype=np.float64)
    for start in range(0, out_h, REMAP_ROW_CHUNK):
        stop = min(out_h, start + REMAP_ROW_CHUNK)
        lat = math.pi / 2 - (np.arange(y0 + start, y0 + stop, dtype=np.float64) + 0.5) / height * math.pi
        lon_g, lat_g = np.meshgrid(xs, lat)
        cos_lat = np.cos(lat_g)
        rays = np.stack([cos_lat * np.sin(lon_g), -np.sin(lat_g), cos_lat * np.cos(lon_g)], axis=-1)
        cam = rays @ rt  # each row: R.T @ ray
        z = cam[..., 2]
        safe_z = np.where(z > 1e-9, z, 1.0)
        u = k[0, 0] * cam[..., 0] / safe_z + k[0, 2]
        v = k[1, 1] * cam[..., 1] / safe_z + k[1, 2]
        valid = (z > 1e-9) & (u >= 0) & (u <= img_w - 1) & (v >= 0) & (v <= img_h - 1)
        map_x[start:stop] = np.where(valid, u, -1.0)
        map_y[start:stop] = np.where(valid, v, -1.0)
    warped = cv2.remap(image, map_x, map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT)
    mask = ((map_x >= 0) & (map_y >= 0)).astype(np.uint8) * 255
    return np.asarray(warped, dtype=np.uint8), mask


def _placements(
    images: list[ImageArray], intrinsics: list[FloatArray], rotations: list[FloatArray], width: int
) -> tuple[list[_Placement], int]:
    feet = [
        _footprint(np.asarray(k, dtype=np.float64), np.asarray(r, dtype=np.float64), (img.shape[1], img.shape[0]), width)
        for img, k, r in zip(images, intrinsics, rotations, strict=True)
    ]
    overhang = max([0] + [max(-f.x0, f.x1 - width) for f in feet if not f.full_width])
    pad = max(PAD_MULTIPLE, math.ceil(overhang / PAD_MULTIPLE) * PAD_MULTIPLE)
    canvas_w = width + 2 * pad

    out: list[_Placement] = []
    for i, f in enumerate(feet):
        shifts = [0]
        if not f.full_width and f.x0 < 0:
            shifts.append(width)
        if not f.full_width and f.x1 > width:
            shifts.append(-width)
        for shift in shifts:
            c0 = max(0, f.x0 + shift + pad)
            c1 = min(canvas_w, f.x1 + shift + pad)
            if c1 - c0 < 2 or f.y1 - f.y0 < 2:
                continue
            warped, mask = _warp(images[i], intrinsics[i], rotations[i], width, pad, c0, c1, f.y0, f.y1)
            if not mask.any():
                continue
            out.append(_Placement(i, (c0, f.y0), warped, mask))
    return out, pad


@dataclass
class _Small:
    images: list[ImageArray]
    masks: list[ImageArray]
    corners: list[tuple[int, int]]


def _downscale(placements: list[_Placement], scale: float) -> _Small:
    small = _Small([], [], [])
    for p in placements:
        h, w = p.mask.shape
        sw, sh = max(1, round(w * scale)), max(1, round(h * scale))
        small.images.append(np.asarray(cv2.resize(p.image, (sw, sh), interpolation=cv2.INTER_AREA), dtype=np.uint8))
        small.masks.append(np.asarray(cv2.resize(p.mask, (sw, sh), interpolation=cv2.INTER_NEAREST), dtype=np.uint8))
        small.corners.append((round(p.corner[0] * scale), round(p.corner[1] * scale)))
    return small


def _seam_masks(placements: list[_Placement], small: _Small) -> list[ImageArray]:
    seam_finder = cv2.detail.GraphCutSeamFinder("COST_COLOR")
    found = seam_finder.find(
        _as_umats([img.astype(np.float32) for img in small.images]),
        small.corners,
        [_umat(m) for m in small.masks],
    )
    out = []
    for p, seam in zip(placements, found, strict=True):
        seam_np = seam.get() if isinstance(seam, cv2.UMat) else np.asarray(seam)
        # The 3x3 rectangle is the kernel that cv2.dilate uses for an empty kernel.
        dilated = cv2.dilate(seam_np, _DILATE_KERNEL)
        h, w = p.mask.shape
        full = cv2.resize(dilated, (w, h), interpolation=cv2.INTER_LINEAR_EXACT)
        out.append(np.asarray(cv2.bitwise_and(full, p.mask), dtype=np.uint8))
    return out


def _overlap_diff(placements: list[_Placement], canvas_w: int) -> float | None:
    small = _downscale(placements, min(1.0, OVERLAP_WORK_WIDTH / canvas_w))
    grays = [cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.int16) for img in small.images]
    masks = [cv2.erode(m, np.ones((3, 3), np.uint8)) > 0 for m in small.masks]
    total, count = 0.0, 0
    for a in range(len(placements)):
        for b in range(a + 1, len(placements)):
            if placements[a].frame == placements[b].frame:
                continue
            (xa, ya), (xb, yb) = small.corners[a], small.corners[b]
            x0, y0 = max(xa, xb), max(ya, yb)
            x1 = min(xa + grays[a].shape[1], xb + grays[b].shape[1])
            y1 = min(ya + grays[a].shape[0], yb + grays[b].shape[0])
            if x1 <= x0 or y1 <= y0:
                continue
            sa = (slice(y0 - ya, y1 - ya), slice(x0 - xa, x1 - xa))
            sb = (slice(y0 - yb, y1 - yb), slice(x0 - xb, x1 - xb))
            both = masks[a][sa] & masks[b][sb]
            n = int(both.sum())
            if n:
                total += float(np.abs(grays[a][sa][both] - grays[b][sb][both]).sum())
                count += n
    return total / count if count else None


def compose_equirect(
    images: list[ImageArray], intrinsics: list[FloatArray], rotations_cv: list[FloatArray], width: int
) -> ComposeResult:
    """Blend ``images`` (CV camera-to-world ``rotations_cv``) into a ``width x width/2`` equirect."""
    if not (len(images) == len(intrinsics) == len(rotations_cv)) or not images:
        raise ValueError("images, intrinsics and rotations_cv must be non-empty and the same length")
    if width < 64 or width % 2:
        raise ValueError("width must be an even number >= 64")
    height = width // 2

    placements, pad = _placements(images, intrinsics, rotations_cv, width)
    if not placements:
        raise ValueError("no frame projects into the panorama")
    canvas_w = width + 2 * pad
    small = _downscale(placements, min(1.0, SEAM_WORK_WIDTH / canvas_w))

    compensator = cv2.detail.BlocksGainCompensator()
    compensator.feed(
        corners=small.corners, images=_as_umats(small.images), masks=_as_umats(small.masks)
    )
    seams = _seam_masks(placements, small)
    for idx, p in enumerate(placements):
        # Blocks gains are per block; apply() resizes the gain map to the full-resolution placement.
        compensated = compensator.apply(idx, p.corner, p.image, p.mask)
        p.image = np.asarray(compensated.get() if isinstance(compensated, cv2.UMat) else compensated, dtype=np.uint8)
    overlap_diff = _overlap_diff(placements, canvas_w)

    blender = cv2.detail.MultiBandBlender(0, BLEND_BANDS)
    blender.prepare((0, 0, canvas_w, height))
    for p, seam in zip(placements, seams, strict=True):
        # The stubs want the image and the mask of one type; the binding takes a UMat
        # image with a NumPy mask.
        blender.feed(_umat(p.image.astype(np.int16)), cast("cv2.UMat", seam), p.corner)
    # The stubs type the two output arrays as required; None lets OpenCV allocate them.
    result, result_mask = blender.blend(None, None)  # type: ignore[call-overload]
    result_np = result.get() if isinstance(result, cv2.UMat) else np.asarray(result)
    mask_np = result_mask.get() if isinstance(result_mask, cv2.UMat) else np.asarray(result_mask)

    pano = np.clip(result_np[:, pad : pad + width], 0, 255).astype(np.uint8)
    mask = (mask_np[:, pad : pad + width] > 0).astype(np.uint8) * 255
    coverage = float(np.mean(mask > 0))
    return ComposeResult(
        pano=pano, mask=mask, coverage=coverage, placements=len(placements), overlap_diff=overlap_diff
    )
