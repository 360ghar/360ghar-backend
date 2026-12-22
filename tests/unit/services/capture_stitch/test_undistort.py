from __future__ import annotations

import cv2
import numpy as np
import pytest

from app.services.capture_stitch.undistort import scale_intrinsics, undistort_image


def test_scale_intrinsics_and_aspect_mismatch():
    k = np.array([[240, 0, 159.5], [0, 235, 119.5], [0, 0, 1.0]])
    shrunk = scale_intrinsics(k, (320, 240), (160, 120))
    np.testing.assert_allclose(shrunk, [[120, 0, 79.5], [0, 117.5, 59.5], [0, 0, 1]])
    assert k[0, 0] == 240
    with pytest.raises(ValueError, match="aspect"):
        scale_intrinsics(k, (320, 240), (240, 320))
    with pytest.raises(ValueError):
        scale_intrinsics(k, (0, 240), (160, 120))


@pytest.mark.parametrize("model", ["opencv", "lookup_table"])
def test_undistort_restores_pinhole(model):
    k = np.array([[320, 0, 160.0], [0, 320, 120.0], [0, 0, 1.0]])
    y, x = np.indices((240, 320), dtype=np.float32)
    source = np.stack([x % 256, y, (np.sin(x / 4) + 1) * 116], axis=2).astype(np.uint8)
    assert undistort_image(source, k, model=None) is source
    # Generate the distorted sensor grid independently using inverse points.
    coeffs = np.array([0.24, 0, 0, 0, 0])
    pinhole = cv2.undistortPoints(np.dstack([x, y]).reshape(-1, 1, 2), k, coeffs, P=k)
    distorted = cv2.remap(source, pinhole.reshape(240, 320, 2), None, cv2.INTER_LINEAR)
    options = (
        {"coeffs": coeffs.tolist()}
        if model == "opencv"
        else {
            "center": (160, 120),
            "table": (0.24 * (np.linspace(0, 200, 48) / 320) ** 2).tolist(),
        }
    )
    fixed = undistort_image(distorted, k, model=model, **options)
    assert fixed.shape == source.shape
    centre = np.s_[24:-24, 32:-32]
    assert cv2.absdiff(distorted, source)[centre].mean() > 4
    assert cv2.absdiff(fixed, source)[centre].mean() < 3


@pytest.mark.parametrize(
    "options",
    [
        {"model": "opencv", "coeffs": [0, 1]},
        {"model": "lookup_table", "table": [0]},
        {"model": "unknown"},
    ],
)
def test_invalid_calibration(options):
    with pytest.raises(ValueError):
        undistort_image(np.zeros((16, 24, 3), np.uint8), np.eye(3), **options)
