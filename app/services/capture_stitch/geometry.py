"""Frame conventions and equirect maths for capture stitching.

CV frame (all internal maths): camera +x right, +y down, +z forward; world
gravity-aligned with +y down. Capture logs use ARKit axes (camera +y up, looks
along -z; world +y up). ``R_cv = C @ R_arkit @ C`` with ``C = diag(1, -1, -1)``.

Equirect: column x -> lon = ((x + 0.5) / W) * 2pi - pi; row y ->
lat = pi/2 - ((y + 0.5) / H) * pi; H = W / 2. For a CV ray d:
lon = atan2(d.x, d.z), lat = asin(-d.y / |d|).
"""

from __future__ import annotations

import math

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.log_format import Intrinsics, Quat

FloatArray = npt.NDArray[np.float64]

ARKIT_TO_CV: FloatArray = np.diag([1.0, -1.0, -1.0])


def quat_to_matrix(q: Quat) -> FloatArray:
    """Rotation matrix of a unit quaternion (normalised first)."""
    w, x, y, z = q.w, q.x, q.y, q.z
    n = math.sqrt(w * w + x * x + y * y + z * z)
    w, x, y, z = w / n, x / n, y / n, z / n
    return np.array(
        [
            [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
            [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
            [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)],
        ],
        dtype=np.float64,
    )


def matrix_to_quat(r: FloatArray) -> Quat:
    """Unit quaternion (w >= 0) of a rotation matrix (Shepperd's method)."""
    m = np.asarray(r, dtype=np.float64)
    trace = float(m[0, 0] + m[1, 1] + m[2, 2])
    if trace > 0:
        s = math.sqrt(trace + 1.0) * 2
        w = 0.25 * s
        x = (m[2, 1] - m[1, 2]) / s
        y = (m[0, 2] - m[2, 0]) / s
        z = (m[1, 0] - m[0, 1]) / s
    elif m[0, 0] > m[1, 1] and m[0, 0] > m[2, 2]:
        s = math.sqrt(1.0 + m[0, 0] - m[1, 1] - m[2, 2]) * 2
        w = (m[2, 1] - m[1, 2]) / s
        x = 0.25 * s
        y = (m[0, 1] + m[1, 0]) / s
        z = (m[0, 2] + m[2, 0]) / s
    elif m[1, 1] > m[2, 2]:
        s = math.sqrt(1.0 + m[1, 1] - m[0, 0] - m[2, 2]) * 2
        w = (m[0, 2] - m[2, 0]) / s
        x = (m[0, 1] + m[1, 0]) / s
        y = 0.25 * s
        z = (m[1, 2] + m[2, 1]) / s
    else:
        s = math.sqrt(1.0 + m[2, 2] - m[0, 0] - m[1, 1]) * 2
        w = (m[1, 0] - m[0, 1]) / s
        x = (m[0, 2] + m[2, 0]) / s
        y = (m[1, 2] + m[2, 1]) / s
        z = 0.25 * s
    if w < 0:
        w, x, y, z = -w, -x, -y, -z
    n = math.sqrt(w * w + x * x + y * y + z * z)
    return Quat(w=float(w / n), x=float(x / n), y=float(y / n), z=float(z / n))


def arkit_to_cv(r: FloatArray) -> FloatArray:
    """Convert a camera-to-world rotation from ARKit axes to CV axes."""
    return ARKIT_TO_CV @ np.asarray(r, dtype=np.float64) @ ARKIT_TO_CV


def cv_to_arkit(r: FloatArray) -> FloatArray:
    """Convert a camera-to-world rotation from CV axes to ARKit axes."""
    return ARKIT_TO_CV @ np.asarray(r, dtype=np.float64) @ ARKIT_TO_CV


def _rot_y(angle: float) -> FloatArray:
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])


def _rot_x(angle: float) -> FloatArray:
    c, s = math.cos(angle), math.sin(angle)
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])


def rotation_from_yaw_pitch(yaw_deg: float, pitch_deg: float) -> FloatArray:
    """CV camera-to-world rotation: yaw turns right, pitch looks up."""
    return _rot_y(math.radians(yaw_deg)) @ _rot_x(math.radians(pitch_deg))


def yaw_pitch_from_rotation(r_cv: FloatArray) -> tuple[float, float]:
    """Yaw and pitch (degrees) of the optical axis of a CV rotation."""
    f = np.asarray(r_cv, dtype=np.float64)[:, 2]
    yaw = math.degrees(math.atan2(f[0], f[2]))
    pitch = math.degrees(math.atan2(-f[1], math.hypot(f[0], f[2])))
    return yaw, pitch


def rotation_angle_deg(a: FloatArray, b: FloatArray) -> float:
    """Angle of the rotation that takes ``a`` to ``b`` (degrees, 0..180)."""
    rel = np.asarray(a, dtype=np.float64).T @ np.asarray(b, dtype=np.float64)
    skew = np.array([rel[2, 1] - rel[1, 2], rel[0, 2] - rel[2, 0], rel[1, 0] - rel[0, 1]])
    sin_part = float(np.linalg.norm(skew)) / 2
    cos_part = (float(np.trace(rel)) - 1) / 2
    return math.degrees(math.atan2(sin_part, cos_part))


def axis_angle(axis: FloatArray, angle_deg: float) -> FloatArray:
    """Rotation of ``angle_deg`` about ``axis`` (any non-zero length)."""
    unit = np.asarray(axis, dtype=np.float64)
    unit = unit / np.linalg.norm(unit)
    matrix, _ = cv2.Rodrigues(unit * math.radians(angle_deg))
    return np.asarray(matrix, dtype=np.float64)


def best_fit_rotation(targets: list[FloatArray], sources: list[FloatArray]) -> FloatArray:
    """Rotation G that minimises sum ||G @ s_i - t_i|| over rotation matrices."""
    acc = np.zeros((3, 3))
    for t, s in zip(targets, sources, strict=True):
        acc += np.asarray(t, dtype=np.float64) @ np.asarray(s, dtype=np.float64).T
    u, _, vt = np.linalg.svd(acc)
    fix = np.diag([1.0, 1.0, float(np.linalg.det(u @ vt))])
    return np.asarray(u @ fix @ vt, dtype=np.float64)


def intrinsics_matrix(i: Intrinsics) -> FloatArray:
    """3x3 camera matrix K."""
    return np.array([[i.fx, 0.0, i.cx], [0.0, i.fy, i.cy], [0.0, 0.0, 1.0]])


def equirect_lonlat(width: int) -> tuple[FloatArray, FloatArray]:
    """Per-pixel (lon, lat) grids of a W x W/2 equirect, shape (W/2, W)."""
    height = width // 2
    lon = (np.arange(width, dtype=np.float64) + 0.5) / width * 2 * math.pi - math.pi
    lat = math.pi / 2 - (np.arange(height, dtype=np.float64) + 0.5) / height * math.pi
    lon_grid, lat_grid = np.meshgrid(lon, lat)
    return lon_grid, lat_grid


def lonlat_to_rays(lon: FloatArray, lat: FloatArray) -> FloatArray:
    """Unit CV rays (shape ... x 3) for lon/lat arrays."""
    cos_lat = np.cos(lat)
    return np.stack([cos_lat * np.sin(lon), -np.sin(lat), cos_lat * np.cos(lon)], axis=-1)


def rays_to_lonlat(rays: FloatArray) -> tuple[FloatArray, FloatArray]:
    """(lon, lat) of CV rays (shape ... x 3, any length)."""
    d = np.asarray(rays, dtype=np.float64)
    x, y, z = d[..., 0], d[..., 1], d[..., 2]
    return np.arctan2(x, z), np.arctan2(-y, np.hypot(x, z))
