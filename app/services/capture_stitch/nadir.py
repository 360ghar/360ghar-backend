"""Fill missing nadir pixels in one undistorted, downward 90 degree view."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.compose import ImageArray

Inpainter = Callable[[ImageArray, ImageArray], ImageArray]
BoolMask = npt.NDArray[np.bool_]
Map = npt.NDArray[np.float32]
Inverse = Callable[[int, int], tuple[Map, Map, BoolMask]]


@dataclass
class NadirFill:
    pano: ImageArray
    fill_mask: ImageArray
    filled_fraction: float


def nadir_face_maps(width: int, face_size: int) -> tuple[Map, Map, Inverse]:
    """Map (right, down, front) = (u, 1, v) to the sphere and back in row strips."""
    if width < 2 or width % 2 or face_size < 2:
        raise ValueError("invalid nadir dimensions")
    height = width // 2
    u = (np.arange(face_size, dtype=np.float32) + 0.5) * (2 / face_size) - 1
    v = -u[:, None]
    x = (np.arctan2(u, v) / (2 * math.pi) + 0.5) * width - 0.5
    y = height - 0.5 - np.arctan(np.hypot(u, v)) * (height / math.pi)
    lon = (np.arange(width, dtype=np.float32) + 0.5) * (2 * math.pi / width) - math.pi
    right, front = np.sin(lon), np.cos(lon)

    def inverse(start: int, stop: int) -> tuple[Map, Map, BoolMask]:
        theta = (height - 0.5 - np.arange(start, stop, dtype=np.float32)) * (math.pi / height)
        r = np.tan(theta)[:, None]
        a, b = r * right, r * front
        inside = (r >= 0) & (np.abs(a) <= 1) & (np.abs(b) <= 1)
        return (a + 1) * (face_size / 2) - 0.5, (1 - b) * (face_size / 2) - 0.5, inside

    return x, y, inverse


def fill_nadir(
    pano: ImageArray, coverage_mask: BoolMask, inpaint: Inpainter, *, face_size: int | None = None
) -> NadirFill:
    height, width = pano.shape[:2]
    if width != height * 2 or coverage_mask.shape != (height, width):
        raise ValueError("expected a 2:1 panorama with a matching coverage mask")
    filled = np.zeros((height, width), dtype=np.uint8)
    # A cube corner is asin(1/sqrt(3)) below the horizon.
    start = int(height * (0.5 + math.asin(1 / math.sqrt(3)) / math.pi))
    if coverage_mask[start:].all() or not coverage_mask[start:].any():
        return NadirFill(pano, filled, 0)
    size = face_size or width // 4
    x, y, inverse = nadir_face_maps(width, size)
    # Wrap longitude only. A sample below the south pole cannot use the north pole.
    np.minimum(y, height - 1, out=y)
    face = cv2.remap(pano, x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    missing = (~coverage_mask).astype(np.uint8) * 255
    mask = cv2.remap(missing, x, y, cv2.INTER_NEAREST, borderMode=cv2.BORDER_WRAP)
    # A one-pixel hole near the pole can disappear on the face. Mark its closest sample.
    for row in range(start, height, 128):
        end = min(row + 128, height)
        if coverage_mask[row:end].all():
            continue
        u, v, inside = inverse(row, end)
        holes = inside & ~coverage_mask[row:end]
        filled[row:end][holes] = 255
        i, j = (np.clip(np.rint(coord[holes]), 0, size - 1).astype(np.int32) for coord in (v, u))
        mask[i, j] = 255
    if not filled.any() or mask.all():
        return NadirFill(pano, np.zeros_like(filled), 0)
    patched = inpaint(np.asarray(face, dtype=np.uint8), np.asarray(mask, dtype=np.uint8))
    if patched.shape != face.shape or patched.dtype != np.uint8:
        raise ValueError("invalid inpaint output")
    output = pano.copy()
    for row in range(start, height, 128):
        end = min(row + 128, height)
        selected = filled[row:end] > 0
        if not selected.any():
            continue
        u, v, _ = inverse(row, end)
        mapped = cv2.remap(patched, u, v, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        output[row:end][selected] = mapped[selected]
    return NadirFill(output, filled, float(np.count_nonzero(filled) / filled.size))
