"""Calibrate the decoded sensor grid without applying EXIF rotation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Literal

import cv2
import numpy as np

from app.services.capture_stitch.compose import ImageArray
from app.services.capture_stitch.geometry import FloatArray


def scale_intrinsics(
    k: FloatArray, from_wh: tuple[int, int], to_wh: tuple[int, int], *, resized: bool = False
) -> FloatArray:
    """Preserve the centre of each pixel when resizing. A crop needs new calibration."""
    if min(*from_wh, *to_wh) <= 0:
        raise ValueError("image dimensions must be positive")
    sx, sy = to_wh[0] / from_wh[0], to_wh[1] / from_wh[1]
    # Only a resize we performed ourselves can differ by rounding on small copies.
    if not resized and abs(sx / sy - 1) > 0.005:
        raise ValueError("image aspect differs from the calibration")
    scaled = np.array(k, dtype=np.float64, copy=True)
    if (
        scaled.shape != (3, 3)
        or not np.isfinite(scaled).all()
        or min(scaled[0, 0], scaled[1, 1]) <= 0
    ):
        raise ValueError("invalid intrinsics")
    for axis, factor in enumerate((sx, sy)):
        scaled[axis] *= factor
        scaled[axis, 2] += 0.5 * (factor - 1)
    return scaled


def undistort_image(
    image: ImageArray,
    k: FloatArray,
    *,
    model: Literal["opencv", "lookup_table"] | None,
    coeffs: Sequence[float] | None = None,
    center: tuple[float, float] | None = None,
    table: Sequence[float] | None = None,
) -> ImageArray:
    """Remap undistorted output coordinates to the original lens, keeping K."""
    if model is None:
        return image
    height, width = image.shape[:2]
    if model == "opencv":
        if coeffs is None or len(coeffs) not in (4, 5, 8) or not np.isfinite(coeffs).all():
            raise ValueError("OpenCV requires 4, 5 or 8 finite coefficients")
        mx, my = cv2.initUndistortRectifyMap(
            k, np.asarray(coeffs, dtype=np.float64), None, k, (width, height), cv2.CV_32FC1
        )
        return np.asarray(cv2.remap(image, mx, my, cv2.INTER_LINEAR), dtype=np.uint8)
    if model != "lookup_table" or center is None or table is None or not 2 <= len(table) <= 64:
        raise ValueError("invalid lens distortion table")
    cx, cy = center
    if not (0 <= cx <= width and 0 <= cy <= height and np.isfinite(table).all()):
        raise ValueError("invalid lens distortion calibration")
    radius = math.hypot(max(cx, width - cx), max(cy, height - cy))
    samples = np.linspace(0, radius, len(table))
    dx = np.arange(width, dtype=np.float32)[None, :] - cx
    output = np.empty_like(image)
    # Limit temporary maps for high-resolution camera frames.
    for y0 in range(0, height, 256):
        y1 = min(y0 + 256, height)
        dy = np.arange(y0, y1, dtype=np.float32)[:, None] - cy
        gain = 1 + np.interp(np.hypot(dx, dy), samples, table).astype(np.float32)
        output[y0:y1] = cv2.remap(image, cx + dx * gain, cy + dy * gain, cv2.INTER_LINEAR)
    return output
