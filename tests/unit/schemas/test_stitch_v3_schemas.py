from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.stitch_v3 import StitchV3FrameInput, StitchV3Payload
from app.schemas.tour import SceneStitchRequest

FRAME = {
    "url": "https://res.cloudinary.com/t/f.jpg",
    "orientation_quat": {"w": 1, "x": 0, "y": 0, "z": 0},
    "intrinsics": {"fx": 250, "fy": 250, "cx": 240, "cy": 320},
    "resolution": [480, 640],
}
URLS = [FRAME["url"]] * 2


def test_legacy_stitch_request_still_valid():
    assert not SceneStitchRequest(frame_urls=URLS).uses_v3
    assert not SceneStitchRequest(frame_urls=URLS, frames=[{"url": URLS[0]}] * 2).uses_v3


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": None},
        {"key": "other"},
        {"url": "http://res.cloudinary.com/f.jpg"},
        {"url": "https://res.cloudinary.com.evil.invalid/f.jpg"},
        {"url": "https://x@res.cloudinary.com/f.jpg"},
        {"url": "https://res.cloudinary.com:99/f.jpg"},
        {"resolution": [0, 2]},
        {"exposure": {"duration_s": 0, "iso": 100, "locked": True}},
        {"orientation_quat": {"x": 0, "y": 0, "z": 0, "w": 0.5}},
        {"position_m": {"x": float("nan"), "y": 0, "z": 0}},
        {"distortion": {"model": "opencv", "coeffs": [1.0, 0, 0]}},
        {"distortion": {"model": "lookup_table", "center": {"x": 50, "y": 0}, "table": [0]}},
    ],
)
def test_v3_frame_rejects_invalid_input(overrides):
    with pytest.raises(ValidationError):
        StitchV3FrameInput.model_validate({**FRAME, **overrides})
    with pytest.raises(ValidationError):
        SceneStitchRequest(frames=[FRAME, {**FRAME, **overrides}], capture_mode="arkit_main")


@pytest.mark.parametrize(
    "distortion",
    [
        {"model": "opencv", "coeffs": [0.1, 0, 0, 0, -0.01]},
        {"model": "lookup_table", "center": {"x": 50, "y": 60}, "table": [0, 0.01]},
    ],
)
def test_distortion_models(distortion):
    assert (
        StitchV3FrameInput(**FRAME, distortion=distortion).distortion.model == distortion["model"]
    )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"frames": [{"url": URLS[0]}] * 2},
        {"frame_urls": URLS, "frames": [{"key": "other"}] * 2},
        {"frame_urls": URLS * 17},
        {"frames": [FRAME] * 65},
        {"frames": [FRAME]},
        {"frame_urls": URLS, "frames": [{"url": URLS[0]}] * 33},
    ],
)
def test_legacy_and_new_frame_limits(data):
    with pytest.raises(ValidationError):
        SceneStitchRequest.model_validate(data)


def test_v3_request_accepts_64_frames_legacy_caps_32():
    assert SceneStitchRequest(
        frames=[FRAME] * 64, capture_mode="arkit_main", pose_source="game_rotation_vector"
    ).uses_v3
    with pytest.raises(ValidationError):
        StitchV3Payload(
            scene_id="scene",
            tour_id="tour",
            frames=[FRAME] * 2,
            width=521,
            capture_meta={"capture_mode": "quick"},
        )
    with pytest.raises(ValidationError):
        StitchV3Payload(
            scene_id="scene",
            tour_id="tour",
            frames=[FRAME] * 2,
            capture_meta={"capture_mode": "quick", "huge": "अ" * 3000},
        )


@pytest.mark.parametrize(
    "meta", [{}, {"capture_mode": ""}, {"capture_mode": "  "}, {"capture_mode": True}]
)
def test_v3_rejects_missing_or_invalid_capture_mode(meta):
    from app.schemas.capture import CaptureSessionCreate

    assert CaptureSessionCreate(title="Legacy").capture_meta is None
    with pytest.raises(ValidationError):
        CaptureSessionCreate(title="New", capture_meta=meta)
    with pytest.raises(ValidationError):
        SceneStitchRequest(frames=[FRAME] * 2, **meta)
    with pytest.raises(ValidationError):
        StitchV3Payload(scene_id="scene", tour_id="tour", frames=[FRAME] * 2, capture_meta=meta)


def test_invalid_guided_mode_never_clears_previous_metadata():
    from app.models.tours import Scene
    from app.services.tour_ai.job_registry import NonRetryableJobError
    from app.services.tour_media.media_target import apply_scene_updates

    scene = Scene(capture_meta={"capture_mode": "original"}, scene_metadata={"gps": "private"})
    with pytest.raises(NonRetryableJobError):
        apply_scene_updates(
            scene, {"provenance": "phone_stitch", "capture_meta": {"method": "phone_stitch_v3"}}
        )
    assert scene.capture_meta == {"capture_mode": "original"}
    assert scene.scene_metadata == {"gps": "private"}
