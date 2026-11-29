"""Crop/yaw math for the spatial refine pass."""
import io

from PIL import Image

from app.services.tour_ai.spatial import crop_around_yaw, crop_fraction_to_yaw


def _pano() -> bytes:
    # 360 px wide: pixel x == yaw + 180. Red column at yaw 170 (x=350).
    img = Image.new("RGB", (360, 10), "white")
    for x in (349, 350, 351):  # 3 px so JPEG keeps the colour
        for y in range(10):
            img.putpixel((x, y), (255, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_fraction_maps_back_to_yaw_and_wraps():
    assert crop_fraction_to_yaw(0.0, 0.5) == 0.0
    assert crop_fraction_to_yaw(0.0, 0.75) == 30.0
    assert crop_fraction_to_yaw(170.0, 1.0) == -130.0  # 230 wraps to -130


def test_crop_across_seam_keeps_target_at_center():
    data, width = crop_around_yaw(_pano(), -170.0, window_deg=60)  # window spans the seam
    crop = Image.open(io.BytesIO(data)).convert("RGB")
    assert width == 60
    reds = [x for x in range(crop.width) if crop.getpixel((x, 5))[0] > 200 and crop.getpixel((x, 5))[1] < 100]
    # Red is at yaw 170, i.e. 20 deg left of -170 -> x = 30 - 20 = 10.
    mid = sum(reds) / len(reds)
    assert reds and abs(mid - 10) <= 1
    assert abs(crop_fraction_to_yaw(-170.0, mid / width, window_deg=60) - 170.0) <= 1
