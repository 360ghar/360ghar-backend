"""Process a private panorama before the worker starts the first public upload."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

import cv2
import numpy as np
from PIL import Image

from app.config import settings
from app.schemas.tour_pipeline import (
    PreprocessDepth,
    PreprocessDetections,
    PreprocessLevel,
    PreprocessNadir,
    PreprocessPrivacy,
    ScenePreprocessOptions,
)
from app.services.capture_stitch.compose import ImageArray
from app.services.tour_ai.job_registry import NonRetryableJobError
from app.services.tour_media import preprocess_ops as ops
from app.services.tour_media.intake import IntakeInfo
from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.depth import get_depth_provider
from app.services.tour_media.providers.inpaint import OpenCvInpaintProvider, get_inpaint_provider
from app.services.tour_media.providers.privacy import (
    CpuPrivacyDetector,
    PrivacyDetector,
    get_privacy_detector,
)


@dataclass(frozen=True)
class Processed:
    image: Image.Image
    level: PreprocessLevel | None
    privacy: PreprocessPrivacy
    nadir: PreprocessNadir | None
    depth: PreprocessDepth | None
    depth_png: bytes | None = None
    fill_mask_png: bytes | None = None


def _level(
    image: ImageArray, info: IntakeInfo, enabled: bool
) -> tuple[ImageArray, PreprocessLevel]:
    if not enabled:
        return image, PreprocessLevel(source="none", applied=False)
    gp = info.gpano
    if gp and (gp.pitch is not None or gp.roll is not None):
        pitch, roll, confidence = gp.pitch or 0.0, gp.roll or 0.0, 1.0
        source = "gpano"
    else:
        tilt = ops.estimate_tilt(image)
        pitch, roll, confidence = tilt.pitch_deg, tilt.roll_deg, tilt.confidence
        source = "lines"
    if confidence == 0:
        return image, PreprocessLevel(source="none", applied=False)
    apply = 0.3 <= math.hypot(pitch, roll) <= 15 and confidence >= 0.6
    result = PreprocessLevel(
        applied=apply,
        source="gpano" if source == "gpano" else "lines",
        pitch_deg=pitch,
        roll_deg=roll,
        confidence=confidence,
    )
    return (ops.rotate_equirect(image, pitch, roll) if apply else image), result


def _privacy(
    image: ImageArray, enabled: bool, partial: bool
) -> tuple[ImageArray, PreprocessPrivacy]:
    if not enabled:
        return image, PreprocessPrivacy(
            detector="none",
            reason="disabled by owner",
            faces=PreprocessDetections(status="not_run"),
            plates=PreprocessDetections(status="not_run"),
        )
    detect = ops.detect_on_crop if partial else ops.detect_on_equirect
    reason = None
    detector: PrivacyDetector
    try:
        detector = get_privacy_detector()
        try:
            boxes = detect(image, detector)
        except ProviderUnavailableError:
            if detector.name != "egoblur":
                raise
            detector = CpuPrivacyDetector(settings.TOUR_FACE_DETECTOR_MODEL_PATH)
            reason = "EgoBlur unavailable. Used the CPU detector."
            boxes = detect(image, detector)
    except ProviderUnavailableError as exc:
        raise NonRetryableJobError(
            "PRIVACY_UNAVAILABLE: Cannot check faces and plates. No photo was published."
        ) from exc

    def summary(kind: str) -> PreprocessDetections:
        count = sum(b.kind == kind for b in boxes)
        return PreprocessDetections(count=count, status="blurred" if count else "none_found")

    return ops.blur_detections(image, boxes), PreprocessPrivacy(
        detector=detector.name, faces=summary("face"), plates=summary("plate"), reason=reason
    )


def _logo(data: bytes) -> ImageArray:
    try:
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 16_777_216:
                raise ValueError("Logo exceeds 16 megapixels")
            return np.asarray(
                cv2.cvtColor(np.asarray(image.convert("RGBA")), cv2.COLOR_RGBA2BGRA), dtype=np.uint8
            )
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise NonRetryableJobError(
            "INVALID_NADIR_LOGO: Use a JPEG, PNG or WebP logo up to 16 megapixels."
        ) from exc


def _patch(
    image: ImageArray, options: ScenePreprocessOptions, logo: bytes | None
) -> tuple[ImageArray, PreprocessNadir, bytes | None]:
    report = PreprocessNadir(mode=options.nadir, applied=False, radius_deg=options.nadir_radius_deg)
    if options.nadir == "none":
        return image, report, None
    mark = _logo(logo) if logo is not None else None
    try:
        patched, mask = ops.nadir_patch(
            image,
            mode=options.nadir,
            radius_deg=options.nadir_radius_deg,
            logo=mark,
            inpaint=get_inpaint_provider(),
        )
    except ProviderUnavailableError:
        patched, mask = ops.nadir_patch(
            image,
            mode=options.nadir,
            radius_deg=options.nadir_radius_deg,
            logo=mark,
            inpaint=OpenCvInpaintProvider(),
        )
    try:
        data = ops.fill_mask_png(mask)
    except (cv2.error, ValueError) as exc:
        raise NonRetryableJobError("NADIR_ENCODE_FAILED: Cannot encode the patch mask.") from exc
    report.applied = bool(np.any(mask))
    report.fill_fraction = float(np.count_nonzero(mask) / mask.size)
    return patched, report, data


def _depth(image: ImageArray, enabled: bool) -> tuple[PreprocessDepth, bytes | None]:
    provider = get_depth_provider() if enabled else None
    if not provider:
        reason = "disabled by owner" if not enabled else "No depth model configured"
        return PreprocessDepth(status="not_run", reason=reason), None
    method = cv2.INTER_AREA if image.shape[1] >= 1024 else cv2.INTER_LINEAR
    small = cv2.resize(image, (1024, 512), interpolation=method)
    try:
        result = provider.estimate(np.asarray(small, dtype=np.uint8))
    except ProviderUnavailableError as exc:
        return PreprocessDepth(status="not_run", reason=str(exc)[:200]), None
    depth = result.depth_m
    if depth.shape != small.shape[:2] or not np.any(np.isfinite(depth) & (depth > 0)):
        raise NonRetryableJobError("DEPTH_INVALID: The model returned an invalid depth map.")
    if not result.metric:
        scale = ops.floor_height_from_depth(depth)
        if not scale:
            return PreprocessDepth(status="not_run", reason="Depth has no usable scale"), None
        depth = depth * (settings.TOUR_CAMERA_HEIGHT_M / scale)
    return PreprocessDepth(status="written"), ops.depth_to_png16(depth)


def process_image(
    original: Image.Image, info: IntakeInfo, options: ScenePreprocessOptions, logo: bytes | None
) -> Processed:
    """CPU work runs off the event loop. Keep full source dimensions through privacy and patch."""
    image = np.asarray(cv2.cvtColor(np.asarray(original), cv2.COLOR_RGB2BGR), dtype=np.uint8)
    partial = info.kind == "partial"
    level = None
    if not partial:
        image, level = _level(image, info, options.level)
    image, privacy = _privacy(image, options.blur, partial)
    nadir = depth = mask_png = depth_png = None
    if not partial:
        image, nadir, mask_png = _patch(image, options, logo)
        depth, depth_png = _depth(image, options.depth)
    return Processed(
        Image.fromarray(cv2.cvtColor(image, cv2.COLOR_BGR2RGB)),
        level,
        privacy,
        nadir,
        depth,
        depth_png,
        mask_png,
    )
