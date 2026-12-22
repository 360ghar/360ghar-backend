"""Geometry and privacy for full and cropped panoramas."""

import numpy as np
import pytest

from app.services.tour_media import preprocess_ops as ops
from app.services.tour_media.providers.depth import FakeDepthProvider
from app.services.tour_media.providers.inpaint import OpenCvInpaintProvider
from app.services.tour_media.providers.privacy import Detection, FakePrivacyDetector
from tests.unit.services.tour_media._room import box_room


@pytest.mark.parametrize(("pitch", "roll"), [(4, -3), (-5, 6), (0, 0)])
def test_tilt_estimate_recovers_known_tilt(pitch, roll):
    tilted = box_room(1536, pitch, roll)
    estimate = ops.estimate_tilt(tilted)
    assert estimate.confidence >= 0.6
    assert estimate.pitch_deg == pytest.approx(pitch, abs=0.5)
    assert estimate.roll_deg == pytest.approx(roll, abs=0.5)
    level = ops.rotate_equirect(tilted, estimate.pitch_deg, estimate.roll_deg)
    reference = box_room(1536)
    assert np.mean(np.abs(level.astype(float) - reference)) < 6


def test_rotate_equirect_round_trip():
    image = box_room()
    tilted = ops.rotate_equirect(image, 7, 0)
    recovered = ops.rotate_equirect(tilted, -7, 0)
    assert np.mean(np.abs(recovered.astype(float) - image)) < 5
    assert ops.estimate_tilt(np.zeros_like(image)).confidence == 0


def test_blur_changes_only_detected_regions():
    image = np.random.default_rng(7).integers(0, 256, (256, 512, 3), dtype=np.uint8)
    result = ops.blur_detections(image, [ops.EquirectDetection("plate", (145, 64, 80, 40), 0.9)])
    assert (result[:40] == image[:40]).all()
    assert np.std(result[70:100, 160:215]) < 25
    assert not np.array_equal(result, image)


def test_blur_box_across_dateline():
    image = np.random.default_rng(3).integers(0, 256, (256, 512, 3), dtype=np.uint8)
    result = ops.blur_detections(image, [ops.EquirectDetection("face", (-30, 104, 60, 40), 0.9)])
    assert np.std(result[108:135, :23]) < 25
    assert np.std(result[108:135, -23:]) < 25
    assert np.array_equal(image[:, 100:400], result[:, 100:400])


def test_detector_sees_all_fourteen_views_and_back_seam():
    image = box_room()
    fake = FakePrivacyDetector([Detection("face", (460, 460, 104, 104), 0.95)])
    boxes = ops.detect_on_equirect(image, fake)
    assert fake.calls == 14
    assert any(x < 0 or x + w > image.shape[1] for x, y, w, h in (d.box for d in boxes))
    assert any(d.box[0] < 512 < d.box[0] + d.box[2] for d in boxes)


@pytest.mark.parametrize("mode", ["inpaint", "logo"])
def test_nadir_mask_and_patch(mode):
    image = box_room()
    image[-25:] = 255
    logo = np.zeros((24, 32, 4), np.uint8)
    logo[:, :, 2:] = 255
    result, mask = ops.nadir_patch(
        image,
        mode=mode,
        radius_deg=20,
        logo=logo if mode == "logo" else None,
        inpaint=OpenCvInpaintProvider(),
    )
    assert mask.dtype == np.uint8
    assert np.count_nonzero(mask) / mask.size == pytest.approx(20 / 180, abs=0.005)
    assert np.array_equal(image[mask == 0], result[mask == 0])
    assert result[-1, :, 0].mean() < 200
    if mode == "logo":
        assert result[-1, :, 2].mean() > 245


def test_depth_png_round_trip_mm():
    depth = np.array([[1.545, 0, 1.2124], [12.732, 45, 65.535]], np.float32)
    encoded = ops.depth_to_png16(depth)
    assert encoded.startswith(b"\x89PNG")
    assert np.allclose(ops.png16_to_depth(encoded), depth, atol=0.0006)
    with pytest.raises(ValueError):
        ops.png16_to_depth(b"garbage")


def test_floor_height_from_fake_depth():
    depth = FakeDepthProvider().estimate(box_room())
    assert ops.floor_height_from_depth(depth.depth_m) == pytest.approx(1.5, abs=0.02)
    assert ops.floor_height_from_depth(np.zeros_like(depth.depth_m)) is None


def test_tilt_estimate_remains_accurate_after_upscaling():
    import cv2

    image = cv2.resize(box_room(1024, 4, -3), (4096, 2048))
    estimate = ops.estimate_tilt(image)
    assert estimate.pitch_deg == pytest.approx(4, abs=0.5)
    assert estimate.roll_deg == pytest.approx(-3, abs=0.5)
