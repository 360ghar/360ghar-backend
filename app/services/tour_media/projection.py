"""Perspective views for privacy detection, levelling and cube-face editing.

A unit ray points right, up and forward. The middle pixel faces +z. Longitude
increases to the right. Every pixel coordinate refers to a sample centre.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import cos, radians, sin

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.compose import ImageArray

FloatArray = npt.NDArray[np.float32]
VIEW_SIZE = 1024
CUBE_VIEWS = ((0, 0), (90, 0), (180, 0), (-90, 0), (0, 90), (0, -90))
HORIZON_VIEWS = tuple((22.5 + 45 * i, 0) for i in range(8))


def camera_axes(yaw_deg: float, pitch_deg: float) -> FloatArray:
    yaw, pitch = radians(yaw_deg), radians(pitch_deg)
    right = [cos(yaw), 0, -sin(yaw)]
    up = [-sin(yaw) * sin(pitch), cos(pitch), -cos(yaw) * sin(pitch)]
    forward = [sin(yaw) * cos(pitch), sin(pitch), cos(yaw) * cos(pitch)]
    return np.asarray([right, up, forward], dtype=np.float32)


def rays(x: FloatArray, y: FloatArray, axes: FloatArray, size: int) -> FloatArray:
    u = (x + 0.5) * (2 / size) - 1
    v = 1 - (y + 0.5) * (2 / size)
    return np.asarray(axes[2] + u[..., None] * axes[0] + v[..., None] * axes[1], dtype=np.float32)


def pano_coords(directions: FloatArray, w: int, h: int) -> tuple[FloatArray, FloatArray]:
    right, up, front = np.moveaxis(directions, -1, 0)
    yaw = np.arctan2(right, front)
    pitch = np.arctan2(up, np.hypot(right, front))
    return ((yaw / (2 * np.pi) + 0.5) * w - 0.5, np.clip((0.5 - pitch / np.pi) * h - 0.5, 0, h - 1))


def view(image: ImageArray, axes: FloatArray, size: int = VIEW_SIZE) -> ImageArray:
    h, w = image.shape[:2]
    samples = np.arange(size, dtype=np.float32)
    x, y = pano_coords(rays(samples[None, :], samples[:, None], axes, size), w, h)
    return np.asarray(
        cv2.remap(image, x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP), dtype=np.uint8
    )


def rotate_equirect(image: ImageArray, pitch_deg: float, roll_deg: float) -> ImageArray:
    """Rotate camera rays into a level frame. Use narrow strips for 16K originals."""
    p, r = radians(pitch_deg), radians(roll_deg)
    h, w = image.shape[:2]
    output = np.empty_like(image)
    yaw = ((np.arange(w, dtype=np.float32) + 0.5) / w - 0.5) * (2 * np.pi)
    right, front = np.sin(yaw)[None, :], np.cos(yaw)[None, :]
    for start in range(0, h, 64):
        end = min(start + 64, h)
        lat = (0.5 - (np.arange(start, end, dtype=np.float32) + 0.5) / h) * np.pi
        scale = np.cos(lat)[:, None]
        x, y, z = right * scale, np.sin(lat)[:, None], front * scale
        # Sample the original with the inverse attitude.
        uy, uz = cos(p) * y - sin(p) * z, sin(p) * y + cos(p) * z
        vectors = np.stack([cos(r) * x + sin(r) * uy, -sin(r) * x + cos(r) * uy, uz], axis=-1)
        a, b = pano_coords(vectors, w, h)
        output[start:end] = cv2.remap(image, a, b, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP)
    return output


@dataclass(frozen=True)
class TiltEstimate:
    pitch_deg: float = 0.0
    roll_deg: float = 0.0
    confidence: float = 0.0


def estimate_tilt(image: ImageArray) -> TiltEstimate:
    """Fit the common vertical to great circles through near-vertical line segments."""
    size = 512
    detector = cv2.createLineSegmentDetector()
    normals = []
    lengths = []
    for yaw, pitch in CUBE_VIEWS[:4]:
        axes = camera_axes(yaw, pitch)
        gray = cv2.cvtColor(view(image, axes, size), cv2.COLOR_BGR2GRAY)
        # Smooth stair steps on resampled edges before fitting long verticals.
        # Otherwise an upscaled doorway can split into many short, upright lines.
        gray = cv2.GaussianBlur(gray, (0, 0), 1.8)
        lines = detector.detect(gray)[0]
        if lines is None:
            continue
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            height = abs(y2 - y1)
            if height < size * 0.07 or abs(x2 - x1) > height * 0.5:
                continue
            a, b = rays(np.array([x1, x2]), np.array([y1, y2]), axes, size)
            n = np.cross(a, b)
            normals.append(n / np.linalg.norm(n))
            lengths.append(height)
    if len(normals) < 5:
        return TiltEstimate()
    points = np.asarray(normals, dtype=np.float64)
    scale = np.asarray(lengths, dtype=np.float64)
    vertical = np.array([0.0, 1.0, 0.0])
    # Reduce the influence of furniture edges and slanted walls each round.
    for sigma in (0.30, 0.15, 0.07, 0.035, 0.018):
        weights = scale / (1 + (points @ vertical / sigma) ** 2)
        values, basis = np.linalg.eigh((points.T * weights) @ points)
        if values[1] < 0.03 * values[2]:
            return TiltEstimate()
        vertical = basis[:, 0] * np.sign(basis[1, 0])
    inliers = np.abs(points @ vertical) < 0.035
    confidence = float(scale[inliers].sum() / scale.sum())
    return TiltEstimate(
        float(np.degrees(np.arcsin(vertical[2]))),
        float(np.degrees(np.arctan2(vertical[0], vertical[1]))),
        confidence,
    )
