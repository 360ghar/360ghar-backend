"""Map model fractions on the web crop into the viewer's full-sphere coordinate system."""

from __future__ import annotations

from typing import Any

from app.schemas.tour import ai_hotspot_position
from app.schemas.tour_assets import PanoCoverage


def coverage_of(assets: dict[str, Any] | None) -> PanoCoverage | None:
    raw = (assets or {}).get("coverage")
    return PanoCoverage.model_validate(raw) if raw else None


def yaw_from_crop(crop: PanoCoverage, x: float) -> float:
    yaw = crop.yaw_min_deg + min(1.0, max(0.0, x)) * (crop.yaw_max_deg - crop.yaw_min_deg)
    return (yaw + 180) % 360 - 180


def pitch_from_crop(
    crop: PanoCoverage, y: float | None, *, default: float, low: float, high: float
) -> float:
    pitch = default
    if y is not None:
        pitch = crop.pitch_max_deg - min(1.0, max(0.0, y)) * (
            crop.pitch_max_deg - crop.pitch_min_deg
        )
    # Prefer a floor marker. If the crop stops above or below this band,
    # use its nearest visible point instead.
    return min(crop.pitch_max_deg, max(crop.pitch_min_deg, min(high, max(low, pitch))))


def visible_marker(crop: PanoCoverage | None, yaw: Any, pitch: Any) -> dict[str, float | None]:
    """Graph repair can spread adjacent links or add a fallback after model analysis."""
    marker = ai_hotspot_position(yaw, pitch)
    if crop is not None:
        middle = (crop.yaw_min_deg + crop.yaw_max_deg) / 2
        unwrapped = middle + ((marker["yaw"] or 0) - middle + 180) % 360 - 180
        angle = min(crop.yaw_max_deg, max(crop.yaw_min_deg, unwrapped))
        marker["yaw"] = (angle + 180) % 360 - 180
        marker["pitch"] = min(crop.pitch_max_deg, max(crop.pitch_min_deg, marker["pitch"] or 0))
    return marker
