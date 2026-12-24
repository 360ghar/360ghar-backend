"""Make private test frames from the device replay format."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from app.models.enums import TourUploadKind
from app.schemas.stitch_v3 import StitchV3FrameInput
from app.services.capture_stitch.log_format import load_capture_log
from app.services.capture_stitch.synthetic import NoiseModel, make_synthetic_capture
from app.services.r2 import InMemoryObjectStore, keys
from tests.unit.services.capture_stitch._pano import make_test_pano


async def put_frames(store: InMemoryObjectStore, dest: Path, prefix: str, *, flat=False):
    make_synthetic_capture(make_test_pano(2048), dest, noise=NoiseModel(outliers=(3, 12)))
    loaded = load_capture_log(dest)
    frames = []
    for f, path in zip(loaded.log.frames, loaded.frame_paths, strict=True):
        key = keys.upload_key(prefix, TourUploadKind.capture_frame, uuid4().hex, "jpg")
        data = path.read_bytes()
        if flat:
            data = cv2.imencode(".jpg", np.full((640, 480, 3), 126, np.uint8))[1].tobytes()
        await store.put_bytes(store.private_bucket, key, data, content_type="image/jpeg")
        frames.append(
            StitchV3FrameInput(
                key=key,
                resolution=f.resolution,
                intrinsics=f.intrinsics.model_dump(),
                orientation_quat=f.pose.orientation_quat.model_dump(),
                tracking_quality="good",
            )
        )
        if flat and len(frames) == 3:
            break
    return frames
