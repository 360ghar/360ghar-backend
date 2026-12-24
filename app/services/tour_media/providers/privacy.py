"""Detect faces and number plates on perspective views. Never persist the boxes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import cv2
import numpy as np

from app.config import settings
from app.services.capture_stitch.compose import ImageArray
from app.services.tour_media.providers.base import ProviderUnavailableError

FACE_THRESHOLD = 0.7
Kind = Literal["face", "plate"]
Box = tuple[int, int, int, int]


@dataclass(frozen=True)
class Detection:
    kind: Kind
    box: Box
    score: float


class PrivacyDetector(Protocol):
    name: str

    def detect(self, image_bgr: ImageArray) -> list[Detection]: ...


class FakePrivacyDetector:
    name = "fake"

    def __init__(self, boxes: list[Detection] | None = None):
        self.boxes = boxes or []
        self.calls = 0

    def detect(self, image_bgr: ImageArray) -> list[Detection]:
        self.calls += 1
        return list(self.boxes)


class EgoBlurDetector:
    name = "egoblur"

    def detect(self, image_bgr: ImageArray) -> list[Detection]:
        raise ProviderUnavailableError("EgoBlur needs a configured GPU model")


def _text_bands(gray: ImageArray) -> list[ImageArray]:
    # Adjacent letters have strong vertical edges. Join their strokes at two scales.
    edges = cv2.Sobel(gray, cv2.CV_16S, 1, 0, ksize=3)
    response = cv2.convertScaleAbs(edges)
    _, binary = cv2.threshold(response, 65, 255, cv2.THRESH_BINARY)
    layers = []
    for sx, sy in ((13, 3), (35, 5)):
        strokes = cv2.morphologyEx(
            binary, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (sx, sy))
        )
        layers.append(cv2.morphologyEx(strokes, cv2.MORPH_OPEN, np.ones((3, 5), np.uint8)))
    # The outline itself can be easier to detect for a small or coloured plate.
    layers.append(
        cv2.morphologyEx(cv2.Canny(gray, 50, 135), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    )
    return [np.asarray(layer, dtype=np.uint8) for layer in layers]


def _character_row(patch: ImageArray) -> bool:
    # Keep labels in front of a uniform background. Clutter and wall texture can
    # have many vertical edges too, but rarely form a row of aligned glyphs.
    h, w = patch.shape
    if w > 280:
        patch = np.asarray(
            cv2.resize(patch, (280, max(1, round(280 * h / w))), interpolation=cv2.INTER_AREA),
            dtype=np.uint8,
        )
        h, w = patch.shape
    _, binary = cv2.threshold(patch, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for plane in (binary, 255 - binary):
        _, _, stats, _ = cv2.connectedComponentsWithStats(plane, connectivity=8)
        glyphs = [
            (x, y, bw, bh)
            for x, y, bw, bh, area in stats[1:]
            if 0.25 * h <= bh <= 0.98 * h
            and 0.09 * bh <= bw <= 1.15 * bh
            and 0.1 * bw * bh <= area <= 0.94 * bw * bh
        ]
        for _, y, _, bh in glyphs:
            row = [
                x
                for x, top, _, height in glyphs
                if abs(height - bh) < 0.38 * bh and abs(top - y) < 0.28 * bh
            ]
            if 4 <= len(row) <= 16 and max(row) - min(row) >= 0.34 * w:
                return True
    return False


def detect_plates(image_bgr: ImageArray) -> list[Detection]:
    """Detect compact text bands and high-contrast rectangular plates without reading text."""
    gray = np.asarray(cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY), dtype=np.uint8)
    h, w = gray.shape
    candidates: list[Box] = []
    scores: list[float] = []
    for mask in _text_bands(gray):
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            if not (28 <= bw <= w * 0.9 and 8 <= bh <= h * 0.4 and 1.65 <= bw / bh <= 12.5):
                continue
            if cv2.contourArea(contour) < 0.3 * bw * bh:
                continue
            patch = gray[y + bh // 8 : y + bh - bh // 8, x + 2 : x + bw - 2]
            if np.ptp(patch) < 45:
                continue
            edge = np.abs(np.diff(patch.astype(np.int16), axis=1)) > 32
            # Reject blank rectangles and continuous horizontal edges.
            runs = np.count_nonzero(edge[:, 1:] & ~edge[:, :-1], axis=1)
            density = float((runs >= 6).mean())
            if density < 0.23 or edge.mean() > 0.52:
                continue
            pad = max(2, bh // 5)
            # A candidate can be the plate border or only the inner line of characters.
            if not _character_row(gray[y : y + bh, x : x + bw]) and not _character_row(
                gray[max(0, y - pad) : y + bh + pad, max(0, x - pad) : x + bw + pad]
            ):
                continue
            # Include a margin around the characters and keep partial plates at the edge.
            dx, dy = round(0.12 * bw), round(0.35 * bh)
            left, top = max(0, x - dx), max(0, y - dy)
            candidates.append((left, top, min(w, x + bw + dx) - left, min(h, y + bh + dy) - top))
            scores.append(min(0.99, 0.5 + 0.45 * density))
    if not candidates:
        return []
    found = cv2.dnn.NMSBoxes(candidates, scores, 0.5, 0.35)
    return [
        Detection("plate", candidates[int(i)], scores[int(i)])
        for i in np.asarray(found).reshape(-1)
    ]


class CpuPrivacyDetector:
    """Use one YuNet network per job. Run the plate detector on every view too."""

    name = "yunet+opencv"

    def __init__(self, model_path: str):
        self.model_path = model_path
        self._network: Any = None

    def detect(self, image_bgr: ImageArray) -> list[Detection]:
        height, width = image_bgr.shape[:2]
        if self._network is None and not Path(self.model_path).is_file():
            raise ProviderUnavailableError("YuNet face weights are missing")
        try:
            if self._network is None:
                self._network = cv2.FaceDetectorYN.create(
                    self.model_path, "", (width, height), FACE_THRESHOLD
                )
            self._network.setInputSize((width, height))
            _, faces = self._network.detect(image_bgr)
            result = detect_plates(image_bgr)
        except cv2.error as exc:
            raise ProviderUnavailableError("The CPU privacy detector could not run") from exc
        if faces is not None:
            for row in faces:
                if float(row[-1]) >= FACE_THRESHOLD:
                    x, y, w, h = (int(round(float(v))) for v in row[:4])
                    if w > 0 and h > 0:
                        result.append(Detection("face", (x, y, w, h), float(row[-1])))
        return result


_override: PrivacyDetector | None = None


def get_privacy_detector() -> PrivacyDetector:
    if _override is not None:
        return _override
    if settings.TOUR_PRIVACY_DETECTOR == "fake" and settings.ENVIRONMENT != "production":
        return FakePrivacyDetector()
    if settings.TOUR_PRIVACY_DETECTOR == "egoblur":
        return EgoBlurDetector()
    if settings.TOUR_PRIVACY_DETECTOR == "disabled":
        raise ProviderUnavailableError("Privacy detection is disabled on this worker")
    return CpuPrivacyDetector(settings.TOUR_FACE_DETECTOR_MODEL_PATH)


def set_privacy_detector(provider: PrivacyDetector | None) -> None:
    global _override
    _override = provider
