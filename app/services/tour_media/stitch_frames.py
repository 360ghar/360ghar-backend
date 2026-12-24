"""Bound private frame input, decode the sensor grid and apply lens calibration."""

from __future__ import annotations

import asyncio
import io
from collections.abc import Sequence

import cv2
import numpy as np
from PIL import Image

from app.models.enums import TourUploadKind
from app.schemas.stitch_v3 import LookupDistortion, OpenCvDistortion, StitchV3FrameInput
from app.services.capture_stitch.pipeline import StitchV3Frame, seed_from_capture_quat
from app.services.capture_stitch.undistort import scale_intrinsics, undistort_image
from app.services.r2 import ObjectNotFoundError, ObjectStore, ObjectTooLargeError, keys
from app.services.tour_ai.helpers import _download_image_bytes
from app.services.tour_ai.job_registry import NonRetryableJobError
from app.services.tour_media.uploads import UPLOAD_RULES

MAX_FRAME_PIXELS = 50_000_000
MAX_BATCH_PIXELS = 800_000_000


def decode_frame(data: bytes, frame: StitchV3FrameInput, remaining: int) -> StitchV3Frame:
    """Read dimensions before OpenCV allocates the full uncompressed image."""
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "WEBP", "PNG")) as header:
            w, h = header.size
        if min(w, h) < 16 or max(w, h) >= 32767 or w * h > min(remaining, MAX_FRAME_PIXELS):
            raise ValueError("frame pixel budget exceeded")
        raw = cv2.imdecode(
            np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION
        )
        if raw is None or raw.shape[:2] != (h, w):
            raise ValueError("cannot decode the sensor grid")
        calib = frame.intrinsics
        k = scale_intrinsics(
            np.array([[calib.fx, 0, calib.cx], [0, calib.fy, calib.cy], [0, 0, 1.0]]),
            frame.resolution,
            (w, h),
        )
        distortion = frame.distortion
        bgr = np.asarray(raw, dtype=np.uint8)
        if isinstance(distortion, LookupDistortion):
            sx, sy = w / frame.resolution[0], h / frame.resolution[1]
            centre = (
                (distortion.center.x + 0.5) * sx - 0.5,
                (distortion.center.y + 0.5) * sy - 0.5,
            )
            bgr = undistort_image(
                bgr, k, model="lookup_table", center=centre, table=distortion.table
            )
        elif isinstance(distortion, OpenCvDistortion):
            bgr = undistort_image(bgr, k, model="opencv", coeffs=distortion.coeffs)
        return StitchV3Frame(
            bgr,
            k,
            seed_from_capture_quat(frame.orientation_quat.model_dump()),
            frame.tracking_quality,
        )
    except (OSError, ValueError, Image.DecompressionBombError, cv2.error) as exc:
        raise NonRetryableJobError(
            "FRAME_GEOMETRY_MISMATCH: Check the image size, pose and lens data."
        ) from exc


async def read_frames(
    store: ObjectStore, prefix: str, frames: Sequence[StitchV3FrameInput]
) -> list[StitchV3Frame]:
    remaining = MAX_BATCH_PIXELS
    decoded = []
    for frame in frames:
        try:
            if frame.key is not None:
                if keys.parse_upload_key(frame.key) != (prefix, TourUploadKind.capture_frame):
                    raise NonRetryableJobError(
                        "FRAME_NOT_FOUND: This frame does not belong to the tour."
                    )
                raw = await store.get_bytes(
                    store.private_bucket,
                    frame.key,
                    max_bytes=UPLOAD_RULES[TourUploadKind.capture_frame].max_bytes,
                )
            elif frame.url:
                raw = await _download_image_bytes(frame.url)
            else:
                raise ValueError("missing source")
        except (ObjectNotFoundError, ObjectTooLargeError, ValueError) as exc:
            raise NonRetryableJobError("FRAME_NOT_FOUND: Check the uploaded frame.") from exc
        item = await asyncio.to_thread(decode_frame, raw, frame, remaining)
        remaining -= item.image.shape[0] * item.image.shape[1]
        decoded.append(item)
    return decoded
