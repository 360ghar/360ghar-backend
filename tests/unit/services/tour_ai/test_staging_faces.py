"""Synthetic directional field. Never contact the image service or a database."""

import base64
from io import BytesIO
from unittest.mock import AsyncMock

import numpy as np
import pytest
from PIL import Image

from app.services.ai.image_gen.schemas import ImageGenMode, ImageGenResponse
from app.services.tour_ai import staging_faces as faces


def jpeg(image: Image.Image) -> bytes:
    stream = BytesIO()
    image.save(stream, "JPEG", quality=96, subsampling=0)
    return stream.getvalue()


@pytest.fixture(scope="module")
def panorama():
    lon = ((np.arange(4096, dtype=np.float32) + 0.5) / 4096 - 0.5) * 2 * np.pi
    lat = ((np.arange(2048, dtype=np.float32)[:, None] + 0.5) / 2048 - 0.5) * np.pi
    data = np.empty((2048, 4096, 3), np.uint8)
    data[:, :, 0] = 128 + 110 * np.sin(lon) * np.cos(lat)
    data[:, :, 1] = 128 + 110 * np.sin(lat)
    data[:, :, 2] = 128 + 110 * np.cos(lon) * np.cos(lat)
    return jpeg(Image.fromarray(data))


@pytest.mark.asyncio
async def test_identity_preserves_axes_seams_poles_and_one_style(monkeypatch, panorama):
    centres = []
    prompts = set()

    async def identity(request, **kwargs):
        assert request.mode == ImageGenMode.IMAGE_TO_IMAGE
        assert request.ratio == "1:1" and request.mime_type == "image/jpeg"
        prompts.add(request.prompt)
        face = Image.open(BytesIO(base64.b64decode(request.image)))
        assert face.size == (1024, 1024)
        centres.append(face.getpixel((512, 512)))
        return ImageGenResponse(success=True, image="data:image/jpeg;base64," + request.image)

    monkeypatch.setattr(faces, "generate_image", identity)
    result = await faces.stage(panorama, "stage", "modern")
    np.testing.assert_allclose(
        centres,
        [
            [128, 128, 238],
            [238, 128, 128],
            [128, 128, 18],
            [18, 128, 128],
            [128, 18, 128],
            [128, 238, 128],
        ],
        atol=4,
    )
    assert len(prompts) == 1
    prompt = prompts.pop().lower()
    assert all(
        word in prompt for word in ("modern", "windows", "doors", "furniture", "camera", "people")
    )
    decoded = np.asarray(Image.open(BytesIO(result)), dtype=np.int16)
    difference = np.abs(decoded - np.asarray(Image.open(BytesIO(panorama))))
    assert difference.mean() < 2
    assert difference.max() < 15
    assert np.abs(decoded[:, 0] - decoded[:, -1]).max() < 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("secret token"),
        ImageGenResponse(success=False, error="secret token"),
        ImageGenResponse(success=True, image="https://fake.invalid/secret"),
        ImageGenResponse(success=True, image="data:image/png;base64,invalid"),
    ],
)
async def test_provider_denial_never_returns_a_partial_face_or_secret(monkeypatch, panorama, error):
    mock = AsyncMock(side_effect=[error])
    monkeypatch.setattr(faces, "generate_image", mock)
    with pytest.raises(RuntimeError, match="unavailable") as captured:
        await faces.stage(panorama, "declutter", "minimal")
    assert "secret" not in str(captured.value)
    assert mock.await_count == 1
    assert "remove" in mock.await_args.args[0].prompt.lower()


@pytest.mark.asyncio
async def test_unsupported_inputs_never_reach_the_provider(monkeypatch, panorama):
    mock = AsyncMock()
    monkeypatch.setattr(faces, "generate_image", mock)
    for data, mode, style in [
        (panorama, "stage", "modern; inject a prompt"),
        (panorama, "replace", "premium"),
        (b"bad", "stage", "premium"),
        (jpeg(Image.new("RGB", (400, 200))), "stage", "minimal"),
        (jpeg(Image.new("L", (4096, 2048))), "stage", "modern"),
    ]:
        with pytest.raises(ValueError):
            await faces.stage(data, mode, style)
    mock.assert_not_awaited()


def test_disagreeing_faces_blend_smoothly_without_dark_edges(monkeypatch):
    # A constant green channel detects both holes and unnormalized weights.
    monkeypatch.setattr(faces, "_W", 512)
    monkeypatch.setattr(faces, "_H", 256)
    monkeypatch.setattr(faces, "_SIDE", 64)
    colours = [(240, 100, 0), (0, 100, 240)] * 3
    result = faces._merge([np.full((64, 64, 3), rgb, np.uint8) for rgb in colours])
    pixels = np.asarray(Image.open(BytesIO(result)), dtype=np.int16)
    assert np.max(abs(pixels[:, :, 1] - 100)) < 8
    # Forward (red) meets right (blue) at longitude +45 degrees.
    crossing = pixels[128, 305:335, 0]
    assert crossing[0] > 225 and crossing[-1] < 15
    # The slope of smoothstep at the midpoint is 1.5. The perspective
    # coordinate tan(lon) has derivative 2 at 45 degrees. Allow JPEG rounding.
    slope = 240 * 1.5 * 2 * (2 * np.pi / 512) / (faces._EXTENT - 1 / faces._EXTENT)
    assert 90 < crossing[15] < 150
    assert abs(np.max(abs(np.diff(crossing))) - slope) < 5


@pytest.mark.asyncio
async def test_wrong_sized_second_face_stops_the_job(monkeypatch, panorama):
    async def fake(request, **kwargs):
        image = (
            request.image
            if provider.await_count == 1
            else base64.b64encode(jpeg(Image.new("RGB", (200, 100)))).decode()
        )
        return ImageGenResponse(success=True, image="data:image/jpeg;base64," + image)

    provider = AsyncMock(side_effect=fake)
    monkeypatch.setattr(faces, "generate_image", provider)
    with pytest.raises(RuntimeError, match="unavailable"):
        await faces.stage(panorama, "stage", "premium")
    assert provider.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("permitted", [0, 1])
async def test_ownership_check_precedes_each_paid_request(monkeypatch, panorama, permitted):
    events = []

    async def current():
        events.append("check")
        if events.count("check") > permitted:
            raise PermissionError("Source changed")

    async def identity(request, **kwargs):
        events.append("paid")
        return ImageGenResponse(success=True, image="data:image/jpeg;base64," + request.image)

    monkeypatch.setattr(faces, "generate_image", identity)
    with pytest.raises(PermissionError, match="Source changed"):
        await faces.stage(panorama, "stage", "modern", before_face=current)
    assert events == ["check", "paid"] * permitted + ["check"]
