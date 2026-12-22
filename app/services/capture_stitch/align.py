"""Pose-seeded alignment of capture frames with OpenCV's ray bundle adjuster.

Algorithm (validated by the 2026-12-15 spike, see the M1.0 ExecPlan):

1. SIFT features per frame; frames with too few keypoints take no part.
2. Match only pairs whose seed optical axes are closer than the frame FOV.
3. Gate: drop a match when the rotation implied by its homography differs
   from the seed prior by more than ``gate_deg``.
4. Bundle adjustment per connected component of confident matches. Running it
   over all frames at once moves frames that have no confident pair by tens
   of degrees and skews every other frame.
5. Gauge: rotate each adjusted component to best fit its seed poses.
6. Frames alone in their component keep their seed pose and are "isolated".
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import cast

import cv2
import numpy as np
import numpy.typing as npt

from app.services.capture_stitch.geometry import FloatArray, best_fit_rotation, rotation_angle_deg

GATE_DEG = 3.0
CONF_THRESH = 1.0
MIN_KEYPOINTS = 20
SIFT_FEATURES = 2000
MATCH_CONF = 0.3
# OpenCV's matcher draws from the global RNG, which parallel_for_ hands to its
# worker threads; without a fixed seed the same capture can keep different
# pairs from run to run (seen on seed panorama 00103 living room).
RNG_SEED = 0


@dataclass
class AlignmentResult:
    rotations_cv: list[FloatArray]
    seeds_cv: list[FloatArray]
    components: list[list[int]]
    isolated: list[int]
    pairs_kept: int
    pairs_rejected: int
    features: list[cv2.detail.ImageFeatures]
    matches: list[cv2.detail.MatchesInfo]
    warnings: list[str] = field(default_factory=list)

    def is_confident(self, match: cv2.detail.MatchesInfo) -> bool:
        return bool(match.src_img_idx >= 0 and match.confidence > CONF_THRESH)


def _orthonormalize(m: FloatArray) -> FloatArray:
    u, _, vt = np.linalg.svd(m)
    r = u @ vt
    if np.linalg.det(r) < 0:
        r = u @ np.diag([1.0, 1.0, -1.0]) @ vt
    return np.asarray(r, dtype=np.float64)


def _centred_k(k: FloatArray, size: tuple[int, int]) -> FloatArray:
    width, height = size
    kc = np.asarray(k, dtype=np.float64).copy()
    kc[0, 2] -= width / 2
    kc[1, 2] -= height / 2
    return kc


def relative_rotation_from_homography(
    h: npt.ArrayLike,
    k_i: FloatArray,
    k_j: FloatArray,
    size_i: tuple[int, int],
    size_j: tuple[int, int],
) -> FloatArray:
    """Rotation ``R_j.T @ R_i`` implied by an OpenCV matcher homography (centred coordinates, i -> j)."""
    m = np.linalg.inv(_centred_k(k_j, size_j)) @ np.asarray(h, dtype=np.float64) @ _centred_k(k_i, size_i)
    return _orthonormalize(m)


def _fov_deg(k: FloatArray, size: tuple[int, int]) -> float:
    width, height = size
    hfov = 2 * math.degrees(math.atan(width / 2 / k[0, 0]))
    vfov = 2 * math.degrees(math.atan(height / 2 / k[1, 1]))
    return max(hfov, vfov)


def _pair_mask(seeds: list[FloatArray], intrinsics: list[FloatArray], sizes: list[tuple[int, int]], usable: list[bool]) -> npt.NDArray[np.uint8]:
    n = len(seeds)
    mask = np.zeros((n, n), dtype=np.uint8)
    for i in range(n):
        for j in range(n):
            if i == j or not (usable[i] and usable[j]):
                continue
            cos_axis = float(np.clip(seeds[i][:, 2] @ seeds[j][:, 2], -1.0, 1.0))
            if math.degrees(math.acos(cos_axis)) < _fov_deg(intrinsics[i], sizes[i]):
                mask[i, j] = 1
    return mask


def _components(n: int, matches: list[cv2.detail.MatchesInfo]) -> list[list[int]]:
    adjacency: dict[int, set[int]] = {i: set() for i in range(n)}
    for m in matches:
        if m.src_img_idx >= 0 and m.confidence > CONF_THRESH:
            adjacency[m.src_img_idx].add(m.dst_img_idx)
            adjacency[m.dst_img_idx].add(m.src_img_idx)
    seen: set[int] = set()
    comps: list[list[int]] = []
    for start in range(n):
        if start in seen:
            continue
        stack, comp = [start], []
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            comp.append(node)
            stack.extend(adjacency[node] - seen)
        comps.append(sorted(comp))
    return comps


def _copy_match(m: cv2.detail.MatchesInfo, src: int, dst: int) -> cv2.detail.MatchesInfo:
    out = cv2.detail.MatchesInfo()
    out.src_img_idx = src
    out.dst_img_idx = dst
    out.matches = m.matches
    out.inliers_mask = m.inliers_mask
    out.num_inliers = m.num_inliers
    out.H = m.H
    out.confidence = m.confidence
    return out


def _camera(k: FloatArray, r: FloatArray) -> cv2.detail.CameraParams:
    cam = cv2.detail.CameraParams()
    cam.focal = float(k[0, 0])
    cam.aspect = float(k[1, 1] / k[0, 0])
    cam.ppx = float(k[0, 2])
    cam.ppy = float(k[1, 2])
    cam.R = np.asarray(r, dtype=np.float32)
    return cam


def _make_adjuster() -> cv2.detail.BundleAdjusterBase:
    # Reproj, not Ray: BundleAdjusterRay refines focal length whatever the
    # refinement mask says, and the composer uses the logged intrinsics. A zero
    # mask keeps focal, aspect and principal point fixed; only rotations move.
    adjuster = cv2.detail.BundleAdjusterReproj()
    adjuster.setConfThresh(CONF_THRESH)
    adjuster.setRefinementMask(np.zeros((3, 3), dtype=np.uint8))
    return adjuster


def _gate_pairs(
    matches: list[cv2.detail.MatchesInfo],
    intrinsics: list[FloatArray],
    seeds: list[FloatArray],
    sizes: list[tuple[int, int]],
    gate_deg: float,
) -> tuple[int, int]:
    """Zero the confidence of both directions of every pair that fails the pose prior; return (kept, rejected).

    A pair is decided once, from its ``i < j`` entry. A match without a 3x3
    homography cannot be checked (OpenCV can return one when the refit on
    inliers fails), so it is rejected.
    """
    n = len(seeds)
    kept = rejected = 0
    for i in range(n):
        for j in range(i + 1, n):
            fwd, bwd = matches[i * n + j], matches[j * n + i]
            if fwd.src_img_idx < 0 or fwd.confidence <= 0:
                continue
            h = fwd.H
            passes = h is not None and np.shape(h) == (3, 3)
            if passes:
                rel = relative_rotation_from_homography(h, intrinsics[i], intrinsics[j], sizes[i], sizes[j])
                passes = rotation_angle_deg(rel, seeds[j].T @ seeds[i]) <= gate_deg
            if passes:
                kept += 1
                continue
            rejected += 1
            for m in (fwd, bwd):
                m.confidence = 0.0
                m.num_inliers = 0
    return kept, rejected


def _adjust_component(
    comp: list[int],
    features: list[cv2.detail.ImageFeatures],
    matches: list[cv2.detail.MatchesInfo],
    intrinsics: list[FloatArray],
    seeds: list[FloatArray],
) -> list[FloatArray]:
    n_all = len(features)
    local = {g: k for k, g in enumerate(comp)}
    sub_features = []
    for g in comp:
        f = cv2.detail.ImageFeatures()
        f.img_idx = local[g]
        f.img_size = features[g].img_size
        f.keypoints = features[g].keypoints
        f.descriptors = features[g].descriptors
        sub_features.append(f)
    sub_matches = []
    for a in comp:
        for b in comp:
            m = matches[a * n_all + b]
            if m.src_img_idx >= 0:
                sub_matches.append(_copy_match(m, local[a], local[b]))
            else:
                sub_matches.append(_copy_match(m, -1, -1))
    cameras = [_camera(intrinsics[g], seeds[g]) for g in comp]
    ok, refined = _make_adjuster().apply(sub_features, sub_matches, cameras)
    if not ok:
        raise RuntimeError("bundle adjustment did not converge")
    adjusted = [np.asarray(c.R, dtype=np.float64) for c in refined]
    gauge = best_fit_rotation([seeds[g] for g in comp], adjusted)
    return [gauge @ r for r in adjusted]


def align_frames(
    images: list[npt.NDArray[np.uint8]],
    intrinsics: list[FloatArray],
    seeds_cv: list[FloatArray],
    gate_deg: float = GATE_DEG,
) -> AlignmentResult:
    """Refine CV camera-to-world rotations of ``images`` starting from ``seeds_cv``."""
    n = len(images)
    if not (len(intrinsics) == len(seeds_cv) == n):
        raise ValueError("images, intrinsics and seeds_cv must have the same length")
    seeds = [np.asarray(s, dtype=np.float64) for s in seeds_cv]
    sizes = [(img.shape[1], img.shape[0]) for img in images]
    cv2.setRNGSeed(RNG_SEED)

    sift = cv2.SIFT.create(nfeatures=SIFT_FEATURES)
    features = []
    for i, img in enumerate(images):
        f = cv2.detail.computeImageFeatures2(sift, img)
        f.img_idx = i
        features.append(f)
    usable = [len(f.keypoints) >= MIN_KEYPOINTS for f in features]

    mask = _pair_mask(seeds, intrinsics, sizes, usable)
    matcher = cv2.detail.BestOf2NearestMatcher(False, MATCH_CONF)
    # The OpenCV 5.0 stubs type the mask as UMat only; the binding takes the NumPy array.
    matches = list(matcher.apply2(features, cast("cv2.UMat", mask)))
    matcher.collectGarbage()

    kept, rejected = _gate_pairs(matches, intrinsics, seeds, sizes, gate_deg)

    rotations = [s.copy() for s in seeds]
    components = _components(n, matches)
    warnings: list[str] = []
    for comp in components:
        if len(comp) < 2:
            continue
        try:
            for g, r in zip(comp, _adjust_component(comp, features, matches, intrinsics, seeds), strict=True):
                rotations[g] = r
        except (cv2.error, RuntimeError) as exc:
            warnings.append(f"component {comp}: kept seed poses ({exc})")

    return AlignmentResult(
        rotations_cv=rotations,
        seeds_cv=seeds,
        components=components,
        isolated=sorted(comp[0] for comp in components if len(comp) == 1),
        pairs_kept=kept,
        pairs_rejected=rejected,
        features=features,
        matches=matches,
        warnings=warnings,
    )
