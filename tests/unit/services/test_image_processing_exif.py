import pytest

from app.services.image_processing import extract_exif, get_image_info
from tests.fixtures.intake import panorama


@pytest.mark.parametrize(("refs", "sign"), [("NE", 1), ("SW", -1)])
def test_extract_exif_reads_gps_written_by_pillow(refs, sign):
    assert extract_exif(panorama(gps=refs))["gps"] == pytest.approx(
        {"latitude": 28.6 * sign, "longitude": 77.2 * sign}, abs=1e-6
    )


def test_get_image_info_reads_gps():
    assert get_image_info(panorama(gps="NE"))["exif"]["gps"] == pytest.approx(
        {"latitude": 28.6, "longitude": 77.2}
    )


def test_extract_exif_without_gps_is_empty():
    assert extract_exif(panorama())["gps"] == {}
    assert extract_exif(panorama(gps="XY"))["gps"] == {}
