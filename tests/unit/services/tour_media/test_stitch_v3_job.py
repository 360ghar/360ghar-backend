"""Exercise the actual decoder with the image grid used by the phone."""

from __future__ import annotations

import io

import numpy as np
import pytest
from PIL import Image

from app.models.enums import AIJobQueue, AIJobType
from app.schemas.stitch_v3 import StitchV3FrameInput
from app.services.r2 import InMemoryObjectStore
from app.services.tour_ai import handlers
from app.services.tour_ai.job_registry import NonRetryableJobError, get_job_spec
from app.services.tour_media.stitch_frames import decode_frame, read_frames
from tests.unit.schemas.test_stitch_v3_schemas import FRAME


def _photo(size=(160, 120), orientation=6):
    data = io.BytesIO()
    im = Image.new("RGB", size, "navy")
    tags = im.getexif()
    tags[274] = orientation
    im.save(data, format="JPEG", exif=tags)
    return data.getvalue()


def _frame(**extra):
    return StitchV3FrameInput.model_validate(
        {
            **FRAME,
            "resolution": [320, 240],
            "intrinsics": {"fx": 200, "fy": 204, "cx": 159.5, "cy": 119.5},
            **extra,
        }
    )


def test_downscaled_frame_rescales_k_and_exif_orientation_ignored():
    decoded = decode_frame(_photo(), _frame(), 100000)
    assert decoded.image.shape == (120, 160, 3)
    np.testing.assert_allclose(decoded.k, [[100, 0, 79.5], [0, 102, 59.5], [0, 0, 1]])


@pytest.mark.parametrize(
    "image,budget", [(_photo((120, 160)), 100000), (_photo(), 500), (b"", 100000)]
)
def test_frame_aspect_mismatch_fails_nonretryable(image, budget):
    with pytest.raises(NonRetryableJobError, match="FRAME_GEOMETRY_MISMATCH:"):
        decode_frame(image, _frame(), budget)


@pytest.mark.asyncio
async def test_key_of_other_tour_fails_nonretryable():
    bad_key = "t/" + ("a" * 24) + "/frames/" + ("b" * 32) + ".jpg"
    with pytest.raises(NonRetryableJobError, match="FRAME_NOT_FOUND"):
        await read_frames(InMemoryObjectStore(), "b" * 24, [_frame(url=None, key=bad_key)])


def test_stitch_v3_spec_is_cpu():
    spec = get_job_spec(AIJobType.pano_stitch_v3)
    assert spec.queue == AIJobQueue.cpu
    assert spec.handler is handlers.handle_pano_stitch_v3
    assert spec.timeout_s == 1800 and spec.max_attempts == 2


def test_inpainted_pixels_do_not_count_toward_minimum_coverage(monkeypatch):
    from types import SimpleNamespace

    from app.services.tour_media import stitch_v3

    mask = np.zeros((100, 200), dtype=bool)
    mask[:59] = True
    result = SimpleNamespace(
        pano=np.zeros((100, 200, 3), dtype=np.uint8),
        coverage_mask=mask,
        fill_mask=~mask,
        quality={
            "width": 200,
            "height": 100,
            "frames": 10,
            "frames_used": 10,
            "main_component_fraction": 1,
            "coverage": 0.59,
            "passed": True,
        },
    )
    monkeypatch.setattr(stitch_v3, "stitch_v3", lambda *a, **kw: result)
    quality, data, fill = stitch_v3._stitch([], 200)
    assert not quality.passed and not data and not fill
    assert any("59.0%" in message for message in quality.problems)
