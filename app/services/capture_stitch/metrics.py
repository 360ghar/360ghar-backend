"""Quality metrics for an aligned capture."""

from __future__ import annotations

import math

import numpy as np

from app.services.capture_stitch.align import AlignmentResult
from app.services.capture_stitch.geometry import FloatArray, best_fit_rotation, rotation_angle_deg

REFERENCE_WIDTH = 8192


def seam_residual_px(
    result: AlignmentResult, intrinsics: list[FloatArray], ref_width: int = REFERENCE_WIDTH
) -> tuple[float, float] | None:
    """(mean, p95) angle between matched rays of every inlier, in pixels of a ``ref_width`` equirect.

    Uses ``result.rotations_cv``. Returns ``None`` when no confident pair has inliers.
    """
    px_per_rad = ref_width / (2 * math.pi)
    k_inv = [np.linalg.inv(np.asarray(k, dtype=np.float64)) for k in intrinsics]
    angles: list[float] = []
    for m in result.matches:
        src, dst = m.src_img_idx, m.dst_img_idx
        if not result.is_confident(m) or src >= dst:
            continue
        inliers = np.asarray(m.inliers_mask).astype(bool).ravel()
        kp_src, kp_dst = result.features[src].keypoints, result.features[dst].keypoints
        pts_src, pts_dst = [], []
        for dm, keep in zip(m.matches, inliers, strict=True):
            if keep:
                pts_src.append(kp_src[dm.queryIdx].pt)
                pts_dst.append(kp_dst[dm.trainIdx].pt)
        if not pts_src:
            continue
        rays_src = _rays(np.asarray(pts_src), k_inv[src], result.rotations_cv[src])
        rays_dst = _rays(np.asarray(pts_dst), k_inv[dst], result.rotations_cv[dst])
        cross = np.linalg.norm(np.cross(rays_src, rays_dst), axis=1)
        dot = np.sum(rays_src * rays_dst, axis=1)
        angles.extend(np.arctan2(cross, dot).tolist())
    if not angles:
        return None
    values = np.asarray(angles) * px_per_rad
    return float(np.mean(values)), float(np.percentile(values, 95))


def _rays(points: FloatArray, k_inv: FloatArray, r: FloatArray) -> FloatArray:
    homogeneous = np.concatenate([points, np.ones((len(points), 1))], axis=1)
    rays = homogeneous @ k_inv.T @ np.asarray(r, dtype=np.float64).T
    return np.asarray(rays / np.linalg.norm(rays, axis=1, keepdims=True), dtype=np.float64)


def pose_correction_deg(result: AlignmentResult) -> tuple[float, float] | None:
    """(mean, max) angle between seed and refined pose over non-isolated frames: how wrong the phone was."""
    isolated = set(result.isolated)
    values = [
        rotation_angle_deg(seed, refined)
        for i, (seed, refined) in enumerate(zip(result.seeds_cv, result.rotations_cv, strict=True))
        if i not in isolated
    ]
    if not values:
        return None
    return float(np.mean(values)), float(np.max(values))


def truth_error_deg(
    rotations_cv: list[FloatArray], truth_cv: list[FloatArray], main_component: list[int]
) -> tuple[float, float]:
    """(mean over all frames, max over ``main_component``), in the gauge of ``main_component``.

    The global rotation is unobservable, so it is fitted on the largest
    component: that is the frame the composer places every other frame in.
    Fitting it on all frames lets isolated seed poses skew the main component.
    """
    gauge = best_fit_rotation([truth_cv[i] for i in main_component], [rotations_cv[i] for i in main_component])
    errors = [rotation_angle_deg(gauge @ r, t) for r, t in zip(rotations_cv, truth_cv, strict=True)]
    return float(np.mean(errors)), float(max(errors[i] for i in main_component))
