"""Provider slots and licence-safe local detection tests. No model downloads."""

from unittest.mock import patch

import cv2
import numpy as np
import pytest

from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.depth import Da2DepthProvider, FakeDepthProvider
from app.services.tour_media.providers.privacy import (
    CpuPrivacyDetector,
    EgoBlurDetector,
    detect_plates,
)

IMAGE = np.zeros((256, 512, 3), np.uint8)


def test_fake_depth_box_room():
    output = FakeDepthProvider().estimate(IMAGE)
    assert (
        output.metric
        and output.depth_m.shape == IMAGE.shape[:2]
        and output.depth_m.dtype == np.float32
    )
    assert output.depth_m[128, 256] == pytest.approx(1.5, abs=0.01)
    assert output.depth_m[128, 384] == pytest.approx(2, abs=0.01)
    assert output.depth_m[0, 256] == pytest.approx(1.3, abs=0.01)


def test_da2_slot_unavailable():
    with pytest.raises(ProviderUnavailableError):
        Da2DepthProvider().estimate(IMAGE)


def test_cpu_detector_with_default_settings():
    with pytest.raises(ProviderUnavailableError):
        CpuPrivacyDetector("").detect(IMAGE)


def test_yunet_adapter_maps_boxes(tmp_path):
    model = tmp_path / "mock.onnx"
    model.write_bytes(b"test")
    boxes = np.zeros((2, 15), np.float32)
    boxes[0, :4] = (22, 14, 32, 50)
    boxes[:, 14] = (0.91, 0.05)
    with patch("app.services.tour_media.providers.privacy.cv2.FaceDetectorYN") as backend:
        backend.create.return_value.detect.return_value = (1, boxes)
        detected = CpuPrivacyDetector(str(model)).detect(IMAGE)
        backend.create.return_value.setInputSize.assert_called_with((512, 256))
    assert len(detected) == 1
    assert detected[0].kind == "face" and detected[0].box == (22, 14, 32, 50)


def test_plate_detector_finds_contrast_text_inside_rectangle():
    street = np.full((512, 1024, 3), 65, np.uint8)
    cv2.rectangle(street, (320, 280), (620, 350), (242, 242, 242), -1)
    assert not detect_plates(street)
    cv2.putText(street, "HR 00 AA 0000", (330, 326), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (8, 9, 7), 3)
    detections = detect_plates(street)
    assert any(
        d.kind == "plate" and x <= 370 and x + w >= 560 and y < 315 < y + h
        for d in detections
        for x, y, w, h in [d.box]
    )


def test_egoblur_slot_unavailable():
    with pytest.raises(ProviderUnavailableError):
        EgoBlurDetector().detect(IMAGE)


def test_plate_detector_covers_characters_on_both_sides_of_seam():
    from app.services.tour_media import preprocess_ops as ops

    class PlateDetector:
        name = "opencv"
        detect = staticmethod(detect_plates)

    street = np.full((1024, 2048, 3), 75, np.uint8)
    street[460:560, 1361:1711] = 248
    cv2.putText(
        street, "HR 00 AA 0000", (1381, 525), cv2.FONT_HERSHEY_SIMPLEX, 1.3, (10, 10, 10), 3
    )
    pano = np.roll(street, 512, axis=1)
    boxes = ops.detect_on_equirect(pano, PlateDetector())
    blurred = ops.blur_detections(pano, boxes)
    for side in (slice(0, 130), slice(-150, None)):
        before = cv2.Laplacian(pano[480:542, side], cv2.CV_64F).var()
        after = cv2.Laplacian(blurred[480:542, side], cv2.CV_64F).var()
        assert 0 < before and after < before * 0.10
    assert np.array_equal(blurred[:100], pano[:100])
