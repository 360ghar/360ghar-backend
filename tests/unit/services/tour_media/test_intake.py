"""Header probes may defer a decision. The worker checks the complete image."""

import io

import pytest
from PIL import Image

from app.services.tour_media import intake as i
from tests.fixtures.intake import CROP, HEIC, panorama, xmp


@pytest.mark.parametrize("elements", [True, False])
def test_parse_gpano_attribute_and_element_forms(elements):
    packet = xmp(elements=elements, **CROP)
    assert i.find_xmp(panorama(metadata=packet)) == packet
    gp = i.parse_gpano(packet)
    assert gp.full_width == 800
    assert gp.top == 100
    assert gp.heading == 32.5


@pytest.mark.parametrize("size", [(400, 200), (202, 100), (198, 100), (16384, 8192)])
def test_classify_full_2_to_1(size):
    result = i.classify_panorama(*size, None)
    assert result.kind == "full" and result.coverage is None


def test_classify_partial_from_gpano_crop():
    info = i.classify_panorama(400, 100, i.parse_gpano(xmp(**CROP)))
    assert info.kind == "partial" and info.source == "gpano"
    assert info.coverage.model_dump() == {
        "yaw_min_deg": -90,
        "yaw_max_deg": 90,
        "pitch_min_deg": 0,
        "pitch_max_deg": 45,
        "estimated": False,
    }


def test_classify_wide_without_gpano_is_partial_estimated():
    coverage = i.classify_panorama(400, 100, None).coverage
    assert (coverage.yaw_min_deg, coverage.yaw_max_deg) == (-130, 130)
    assert (coverage.pitch_min_deg, coverage.pitch_max_deg) == (-32.5, 32.5)
    assert coverage.estimated


@pytest.mark.parametrize("size", [(400, 300), (0, 1), (3, 0), (16386, 8193)])
def test_classify_4_3_photo_not_a_panorama(size):
    with pytest.raises(i.IntakeError):
        i.classify_panorama(*size, None)


@pytest.mark.parametrize("name", ["x.iNsP", "dir/File.INSV "])
def test_insp_and_insv_names_rejected(name):
    with pytest.raises(i.IntakeError) as exc:
        i.classify_panorama(400, 200, None, filename=name)
    assert exc.value.code == "INSTA360_EXPORT_REQUIRED"


@pytest.mark.parametrize("dual", [True, False])
def test_dual_fisheye_detection(dual):
    with Image.open(io.BytesIO(panorama(dual=dual))) as image:
        assert i.looks_dual_fisheye(image) is dual
    assert not i.looks_dual_fisheye(Image.new("RGB", (200, 100), "black"))


def test_insta360_export_with_gpano_accepted():
    header = i.probe_header(panorama(make="Insta360", metadata=xmp()), "room.jpg")
    assert header.info.kind == "full"


def test_probe_reads_exif_gps():
    head = panorama(gps="NE", size=(6000, 3000))[: i.PROBE_BYTES]
    assert i.probe_header(head, None).gps == pytest.approx({"latitude": 28.6, "longitude": 77.2})


@pytest.mark.parametrize("fmt", ["PNG", "WEBP", "JPEG"])
def test_formats(fmt):
    assert i.probe_header(panorama(fmt=fmt), None).info.kind == "full"


def test_heic_probe():
    header = i.probe_header(HEIC.read_bytes(), "room.heic")
    assert header.info is None or header.info.kind == "full"


def test_bad_gpano_does_not_allocate_an_unbounded_canvas():
    fields = {**CROP, "CroppedAreaTopPixels": -1, "FullPanoWidthPixels": 10**14}
    with pytest.raises(i.IntakeError):
        i.probe_header(panorama((400, 100), metadata=xmp(**fields)), None)


def test_non_panorama_with_forged_full_gpano_is_refused():
    fields = {
        **CROP,
        "CroppedAreaLeftPixels": 0,
        "CroppedAreaTopPixels": 0,
        "CroppedAreaImageWidthPixels": 800,
        "CroppedAreaImageHeightPixels": 400,
    }
    with pytest.raises(i.IntakeError):
        i.probe_header(panorama((400, 300), metadata=xmp(**fields)), None)


def test_untrusted_xml_entities_do_not_expand():
    assert (
        i.parse_gpano(b'<!DOCTYPE doc [<!ENTITY value "42">]>' + xmp(PoseHeadingDegrees="&value;"))
        is None
    )


def test_wrapped_crop_paints_both_edges_only():
    from app.schemas.tour_assets import PanoCoverage
    from app.services.tour_media.tiles import make_partial_vr_texture

    coverage = PanoCoverage(
        yaw_min_deg=135, yaw_max_deg=225, pitch_min_deg=-45, pitch_max_deg=45, estimated=False
    )
    data, w, h = make_partial_vr_texture(Image.new("RGB", (200, 200), "white"), coverage)
    with Image.open(io.BytesIO(data)) as vr:
        assert w == h * 2
        assert vr.getpixel((w // 2, h // 2))[0] < 5
        assert min(vr.getpixel((x, h // 2))[0] for x in (0, w - 1)) > 245


def test_gpano_horizontal_crop_must_fit_its_declared_canvas():
    edge = {**CROP, "CroppedAreaLeftPixels": 400}
    assert i.classify_panorama(400, 100, i.parse_gpano(xmp(**edge))).coverage.yaw_max_deg == 180
    edge["CroppedAreaLeftPixels"] += 1
    with pytest.raises(i.IntakeError):
        i.classify_panorama(400, 100, i.parse_gpano(xmp(**edge)))
