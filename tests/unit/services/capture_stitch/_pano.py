"""Deterministic, feature-rich equirect panorama for capture-stitch tests (not a test module).

Blurred noise alone gives SIFT only ~100 keypoints per frame and splits the
match graph into small components, so the panorama also carries many small
sharp shapes (about 3 per column of width).
"""

from __future__ import annotations

import cv2
import numpy as np
import numpy.typing as npt


def make_test_pano(width: int = 1024, seed: int = 0) -> npt.NDArray[np.uint8]:
    """Return a ``(width/2, width, 3)`` uint8 BGR panorama with texture at every scale."""
    height = width // 2
    rng = np.random.default_rng(seed)
    acc = np.zeros((height, width, 3), dtype=np.float32)
    for cells in (8, 32, 128):
        grid = rng.uniform(0.0, 1.0, (max(2, cells // 2), cells, 3)).astype(np.float32)
        acc += cv2.resize(grid, (width, height), interpolation=cv2.INTER_CUBIC)
    acc -= acc.min()
    acc *= 255.0 / max(float(acc.max()), 1e-6)
    pano = acc.astype(np.uint8)
    max_size = max(6, width // 60)
    for _ in range(width * 3):
        color = tuple(int(c) for c in rng.integers(0, 256, 3))
        x, y = int(rng.integers(0, width)), int(rng.integers(0, height))
        size = int(rng.integers(3, max_size))
        kind = rng.uniform()
        if kind < 0.4:
            cv2.rectangle(pano, (x, y), (x + size, y + int(rng.integers(2, size + 1))), color, -1)
        elif kind < 0.8:
            cv2.circle(pano, (x, y), max(1, size // 2), color, -1)
        else:
            end = (x + int(rng.integers(-size, size)), y + int(rng.integers(-size, size)))
            cv2.line(pano, (x, y), end, color, 1)
    return pano
