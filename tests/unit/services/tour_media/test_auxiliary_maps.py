"""Decode the wire formats. The fill map follows VR resolution, not source resolution."""

from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from app.schemas.tour_pipeline import ScenePreprocessOptions
from app.services.tour_media import preprocess_image, preprocess_ops, stitch_v3
from app.services.tour_media.providers.depth import FakeDepthProvider


def decode(data):
    return cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_UNCHANGED)


@pytest.mark.parametrize("width", [512, 8192])
def test_depth_map_is_metric_png16_at_1024(width, monkeypatch):
    monkeypatch.setattr(preprocess_image, "get_depth_provider", FakeDepthProvider)
    image = np.zeros((width // 2, width, 3), dtype=np.uint8)
    report, data = preprocess_image._depth(image, True)
    assert report.status == "written"
    depth = decode(data)
    assert depth.shape == (512, 1024)
    assert depth.dtype == np.uint16 and 1499 <= depth[-1, 512] <= 1501


def mask_at(width):
    mask = np.zeros((width // 2, width), dtype=np.uint8)
    mask[-16:, :64] = 255
    return mask


def assert_mask(data):
    saved = decode(data)
    assert saved.shape == (1024, 2048)
    assert saved.dtype == np.uint8
    assert set(np.unique(saved)) == {0, 255}
    assert saved[-1, 0] == 255


def test_uploaded_8k_uses_quarter_vr_width_mask(monkeypatch):
    image = np.zeros((4096, 8192, 3), dtype=np.uint8)
    monkeypatch.setattr(
        preprocess_ops, "nadir_patch", lambda *args, **kwargs: (image, mask_at(8192))
    )
    _, report, data = preprocess_image._patch(image, ScenePreprocessOptions(nadir="inpaint"), None)
    assert report.applied
    assert_mask(data)


def test_stitch_mask_respects_the_vr_cap_at_16k(monkeypatch):
    width = 16384
    mask = mask_at(width)
    result = SimpleNamespace(
        quality={
            "frames": 3,
            "frames_used": 3,
            "width": width,
            "height": width // 2,
            "main_component_fraction": 1,
            "coverage": 1,
            "passed": True,
        },
        # Pixel synthesis is tested separately. Keep only the mask at 16K.
        pano=np.zeros((128, 256, 3), dtype=np.uint8),
        coverage_mask=True,
        fill_mask=mask,
    )
    monkeypatch.setattr(stitch_v3, "stitch_v3", lambda *args, **kwargs: result)
    monkeypatch.setattr(stitch_v3, "validate_equirect", lambda *args: [])
    _, _, data = stitch_v3._stitch([], width)
    assert_mask(data)
