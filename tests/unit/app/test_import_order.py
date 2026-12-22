"""Load each side of the media and worker import graph in a cold interpreter."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module",
    [
        "app.schemas.stitch_v3",
        "app.services.capture.completion",
        "app.schemas.tour_pipeline",
        "app.services.tour_media.preprocess",
        "app.services.tour_media.preprocess_ops",
        "app.services.tour_ai.assembly",
        "app.services.tour_ai.geometry_links",
        "app.services.tour.positions",
        "app.services.tour_media.providers.pose",
        "app.services.tour_media.intake",
        "app.services.tour_media.intake_service",
        "app.services.tour_media.stitch_v3",
        "app.services.capture_stitch.pipeline",
        "app.services.tour_ai.handlers",
    ],
)
def test_import_first(module: str) -> None:
    subprocess.run([sys.executable, "-c", f"import {module}"], check=True, timeout=120)
