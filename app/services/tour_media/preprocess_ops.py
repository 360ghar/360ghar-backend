"""Image operations for the panorama worker. This module has no storage or database access."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

import cv2
import numpy as np

from app.services.capture_stitch.compose import ImageArray
from app.services.capture_stitch.nadir import fill_nadir
from app.services.tour_media.projection import (
    CUBE_VIEWS,
    HORIZON_VIEWS,
    VIEW_SIZE,
    FloatArray,
    camera_axes,
    pano_coords,
    rays,
    view,
)
from app.services.tour_media.projection import estimate_tilt as estimate_tilt
from app.services.tour_media.projection import rotate_equirect as rotate_equirect
from app.services.tour_media.providers.inpaint import InpaintProvider
from app.services.tour_media.providers.privacy import Box, Detection, Kind, PrivacyDetector
from app.services.tour_media.tiles import VR_MAX_WIDTH


@dataclass(frozen=True)
class EquirectDetection:
    kind: Kind
    box: Box
    score: float


def _back_project(detection: Detection, axes: FloatArray, w: int, h: int) -> EquirectDetection:
    """Sample the whole box, not just corners, to include extrema near a pole."""
    x, y, bw, bh = detection.box
    cols = np.linspace(x - bw * 0.13, x + bw * 1.13, 11, dtype=np.float32)
    rows = np.linspace(y - bh * 0.13, y + bh * 1.13, 11, dtype=np.float32)
    u, v = pano_coords(rays(cols[None, :], rows[:, None], axes, VIEW_SIZE), w, h)
    centre = u[5, 5]
    linear = centre + (u - centre + w / 2) % w - w / 2
    left, right = math.floor(linear.min()), math.ceil(linear.max() + 1)
    top, bottom = math.floor(v.min()), min(h, math.ceil(v.max() + 1))
    if (
        abs(axes[2, 1]) > 0.99
        and cols[0] <= VIEW_SIZE / 2 <= cols[-1]
        and rows[0] <= VIEW_SIZE / 2 <= rows[-1]
    ):
        left, right = 0, w
        if axes[2, 1] > 0:
            top = 0
        else:
            bottom = h
    return EquirectDetection(
        detection.kind, (left, top, min(w, right - left), bottom - top), detection.score
    )


def _combine(found: list[EquirectDetection], width: int, wrap: bool) -> list[EquirectDetection]:
    """Merge repeated views of one face or plate while retaining their union."""
    kept: list[EquirectDetection] = []
    for detection in sorted(found, key=lambda item: -item.score):
        x, y, w, h = detection.box
        if w < 1 or h < 1:
            continue
        for index, other in enumerate(kept):
            if other.kind != detection.kind:
                continue
            a, b, c, d = other.box
            start = x + round((a + c / 2 - x - w / 2) / width) * width if wrap else x
            dx = max(0, min(a + c, start + w) - max(a, start))
            dy = max(0, min(b + d, y + h) - max(b, y))
            gap = max(start - (a + c), a - (start + w), 0)
            row = (
                detection.kind == "plate"
                and dy >= 0.65 * max(d, h)
                and gap < 0.9 * min(h, d)
                and max(a + c, start + w) - min(a, start) < 7 * max(h, d)
            )
            if not row and dx * dy < 0.55 * min(w * h, c * d):
                continue
            left, top = min(a, start), min(b, y)
            box = (left, top, min(width, max(a + c, start + w) - left), max(b + d, y + h) - top)
            kept[index] = EquirectDetection(other.kind, box, other.score)
            break
        else:
            kept.append(detection)
    # A perspective view may detect only a few characters at the end of a plate.
    result = []
    for item in kept:
        x, y, bw, bh = item.box
        if item.kind == "plate":
            pad = round(bh * 0.95)
            start = x - pad if wrap else max(0, x - pad)
            bw = min(width, bw + pad + x - start) if wrap else min(width, x + bw + pad) - start
            item = EquirectDetection(item.kind, (start, y, bw, bh), item.score)
        result.append(item)
    return result


def detect_on_equirect(image: ImageArray, detector: PrivacyDetector) -> list[EquirectDetection]:
    h, w = image.shape[:2]
    found = []
    for yaw, pitch in (*CUBE_VIEWS, *HORIZON_VIEWS):
        axes = camera_axes(yaw, pitch)
        for detection in detector.detect(view(image, axes)):
            found.append(_back_project(detection, axes, w, h))
    return _combine(found, w, True)


def detect_on_crop(image: ImageArray, detector: PrivacyDetector) -> list[EquirectDetection]:
    """Scan overlapping squares. A partial photo has no wrap at the crop boundary."""
    h, w = image.shape[:2]
    size = max(min(w, h), math.ceil(max(w, h) / 32))
    if size > min(w, h):
        image = np.asarray(
            cv2.copyMakeBorder(
                image, 0, max(0, size - h), 0, max(0, size - w), cv2.BORDER_REPLICATE
            ),
            dtype=np.uint8,
        )
    step = max(1, round(size * 0.75))
    found = []
    for yy in range(0, max(1, h - size + step), step):
        y = max(0, min(yy, h - size))
        for xx in range(0, max(1, w - size + step), step):
            x = max(0, min(xx, w - size))
            crop = cv2.resize(image[y : y + size, x : x + size], (VIEW_SIZE, VIEW_SIZE))
            for hit in detector.detect(np.asarray(crop, dtype=np.uint8)):
                a, b, c, d = hit.box
                k = size / VIEW_SIZE
                left = max(0, x + math.floor((a - 0.13 * c) * k))
                top = max(0, y + math.floor((b - 0.13 * d) * k))
                right = min(w, x + math.ceil((a + 1.13 * c) * k))
                bottom = min(h, y + math.ceil((b + 1.13 * d) * k))
                found.append(
                    EquirectDetection(hit.kind, (left, top, right - left, bottom - top), hit.score)
                )
    return _combine(found, w, False)


def blur_detections(image: ImageArray, detections: list[EquirectDetection]) -> ImageArray:
    """Reduce detail before Gaussian blur. Join the two halves of a seam box first."""
    if not detections:
        return image
    result = image.copy()
    h, w = image.shape[:2]
    for detection in detections:
        x, y, bw, bh = detection.box
        rows = slice(max(0, y), min(h, y + bh))
        cols = np.arange(x, x + min(w, bw)) % w
        region = result[rows, cols]
        if not region.size:
            continue
        rh, rw = region.shape[:2]
        reduced = cv2.resize(
            region,
            (max(1, min(12, rw // 8)), max(1, min(10, rh // 8))),
            interpolation=cv2.INTER_AREA,
        )
        softened = cv2.GaussianBlur(reduced, (5, 5), 1.5)
        result[rows, cols] = cv2.resize(softened, (rw, rh), interpolation=cv2.INTER_LINEAR)
    return result


def nadir_patch(
    image: ImageArray,
    *,
    mode: str,
    radius_deg: float,
    logo: ImageArray | None,
    inpaint: InpaintProvider,
) -> tuple[ImageArray, ImageArray]:
    """Use a cube face to avoid stretching the patch at the south pole."""
    height, width = image.shape[:2]
    if mode == "none":
        return image, np.zeros((height, width), np.uint8)
    normalized = image if width == 2 * height else cv2.resize(image, (2 * height, height))
    coverage = np.ones(normalized.shape[:2], bool)
    coverage[-max(1, round(height * radius_deg / 180)) :] = False

    def patch(face: ImageArray, mask: ImageArray) -> ImageArray:
        if mode == "inpaint":
            return inpaint.inpaint(face, mask)
        if logo is None or mode != "logo":
            raise ValueError("A logo patch needs an image")
        x, y, w, h = cv2.boundingRect(mask)
        base = face.copy()
        base[mask > 0] = (245, 245, 245)
        scale = min(w / logo.shape[1], h / logo.shape[0]) * 0.7
        size = (max(1, round(scale * logo.shape[1])), max(1, round(scale * logo.shape[0])))
        resized = cv2.resize(logo, size, interpolation=cv2.INTER_AREA)
        a, b = x + (w - size[0]) // 2, y + (h - size[1]) // 2
        area = base[b : b + size[1], a : a + size[0]]
        if resized.shape[2] == 4:
            alpha = resized[:, :, 3:4].astype(np.float32) / 255
            area[:] = resized[:, :, :3] * alpha + area * (1 - alpha)
        else:
            area[:] = resized
        return base

    filled = fill_nadir(
        np.asarray(normalized, dtype=np.uint8),
        coverage,
        patch,
        face_size=max(64, min(1024, width // 4)),
    )
    result = filled.pano
    mask = filled.fill_mask
    if width != 2 * height:
        result = np.asarray(cv2.resize(result, (width, height)), dtype=np.uint8)
        mask = np.asarray(
            cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST), dtype=np.uint8
        )
        result[mask == 0] = image[mask == 0]
    return result, mask


def fill_mask_png(mask: ImageArray) -> bytes:
    """One binary channel, a quarter of the VR dimensions even for a 16K original."""
    width = min(VR_MAX_WIDTH, mask.shape[1])
    size = (max(1, width // 4), max(1, width // 8))
    # Keep a pixel when any of the full-resolution source pixels was filled.
    scaled = cv2.resize(mask, size, interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".png", np.asarray(scaled > 0, dtype=np.uint8) * 255)
    if not ok:
        raise ValueError("Cannot encode the fill mask")
    return data.tobytes()


def depth_to_png16(depth_m: FloatArray) -> bytes:
    """Encode millimetres. Zero means there is no valid measurement at this pixel."""
    if depth_m.ndim != 2:
        raise ValueError("Expected one depth channel")
    mm = np.rint(depth_m * 1000)
    valid = np.isfinite(mm) & (mm > 0) & (mm <= 65535)
    ok, data = cv2.imencode(".png", np.where(valid, mm, 0).astype(np.uint16))
    if not ok:
        raise ValueError("Cannot encode depth")
    return data.tobytes()


def png16_to_depth(data: bytes) -> FloatArray:
    if (
        len(data) < 29
        or data[:8] != b"\x89PNG\r\n\x1a\n"
        or data[12:16] != b"IHDR"
        or data[24:26] != bytes([16, 0])
    ):
        raise ValueError("Expected a 16-bit grayscale PNG")
    w, h = struct.unpack(">II", data[16:24])
    if not 0 < w <= 16384 or not 0 < h <= 8192:
        raise ValueError("Invalid depth dimensions")
    depth = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if depth is None or depth.dtype != np.uint16 or depth.shape != (h, w):
        raise ValueError("Invalid depth map")
    return np.asarray(depth, dtype=np.float32) * np.float32(0.001)


def floor_height_from_depth(depth_m: FloatArray) -> float | None:
    """Find camera height from downward ray ranges within 25 degrees of the nadir."""
    h = depth_m.shape[0]
    start = int(h * (1 - 25 / 180))
    phi = ((np.arange(start, h) + 0.5) / h - 0.5) * np.pi
    heights = depth_m[start:] * np.sin(phi[:, None])
    valid = heights[np.isfinite(heights) & (heights > 0)]
    return float(np.median(valid)) if valid.size else None
