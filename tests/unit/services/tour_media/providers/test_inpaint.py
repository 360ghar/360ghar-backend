from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from app.config import settings
from app.core.config import Settings
from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.inpaint import (
    LamaInpaintProvider,
    OpenCvInpaintProvider,
    get_inpaint_provider,
    set_inpaint_provider,
)


def test_opencv_inpaint_fills_hole():
    bgr = np.full((128, 128, 3), 120, np.uint8)
    mask = np.zeros((128, 128), np.uint8)
    mask[50:80, 50:80] = 255
    bgr[mask > 0] = 0
    image = OpenCvInpaintProvider().inpaint(bgr, mask)
    assert image[mask > 0].mean() > 110
    np.testing.assert_array_equal(image[mask == 0], bgr[mask == 0])


def test_lama_slot_unavailable():
    with pytest.raises(ProviderUnavailableError):
        LamaInpaintProvider().inpaint(np.zeros((20, 20, 3), np.uint8), np.zeros((20, 20), np.uint8))


def test_get_inpaint_provider_from_settings(monkeypatch):
    monkeypatch.setattr(settings, "TOUR_INPAINT_PROVIDER", "opencv")
    assert get_inpaint_provider().name == "opencv"
    monkeypatch.setattr(settings, "TOUR_INPAINT_PROVIDER", "lama")
    assert get_inpaint_provider().name == "lama"
    custom = OpenCvInpaintProvider()
    try:
        set_inpaint_provider(custom)
        assert get_inpaint_provider() is custom
    finally:
        set_inpaint_provider(None)


@pytest.mark.parametrize(
    "options",
    [
        {"TOUR_STITCH_V3_WIDTH": 511},
        {"TOUR_STITCH_V3_WIDTH": 1025},
        {"TOUR_STITCH_V3_MAX_FRAMES": 65},
    ],
)
def test_reject_unsupported_stitch_limits(options):
    with pytest.raises(ValidationError):
        Settings(**options)
