"""Shared fixtures for the GPU worker tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tours360_gpu.contract import GpuJobRequest

CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contract"


def load_golden(name: str) -> dict[str, Any]:
    return json.loads((CONTRACT_DIR / name).read_text())


@pytest.fixture
def golden_job() -> dict[str, Any]:
    return load_golden("gpu-job-v1.example.json")


@pytest.fixture
def job_request(golden_job: dict[str, Any]) -> GpuJobRequest:
    return GpuJobRequest.model_validate(golden_job)
