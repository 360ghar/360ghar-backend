"""The golden contract files and the contract rules."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from pydantic import ValidationError

from tests.conftest import load_golden
from tours360_gpu.contract import (
    GPU_JOB_TYPES,
    MAX_INPUT_BYTES,
    GpuEvent,
    GpuJobRequest,
    GpuLimits,
    find_limit_violation,
)


def test_golden_job_and_event_validate_and_round_trip():
    job = load_golden("gpu-job-v1.example.json")
    event = load_golden("gpu-event-v1.example.json")

    parsed_job = GpuJobRequest.model_validate(job)
    parsed_event = GpuEvent.model_validate(event)

    assert parsed_job.job_type in GPU_JOB_TYPES
    assert parsed_event.event == "completed"
    assert json.loads(parsed_job.model_dump_json()) == job
    assert json.loads(parsed_event.model_dump_json()) == event


def test_wire_key_is_schema_not_schema_id(golden_job):
    renamed = dict(golden_job)
    renamed["schema_id"] = renamed.pop("schema")
    with pytest.raises(ValidationError):
        GpuJobRequest.model_validate(renamed)


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("job_type",), "unknown_type"),
        (("schema",), "tours360.gpu-job/2"),
        (("limits", "timeout_s"), 14401),
        (("limits", "max_video_s"), 601),
        (("limits", "max_input_bytes"), MAX_INPUT_BYTES + 1),
        (("limits", "max_plan_rooms"), 16),
        (("outputs", 0, "name"), "../escape"),
        (("callback", "url"), "ftp://example.com/x"),
        (("submitted_at",), "2026-12-17T10:00:00"),
    ],
)
def test_job_rejects_bad_values(golden_job, path, value):
    job = copy.deepcopy(golden_job)
    target: Any = job
    for part in path[:-1]:
        target = target[part]
    target[path[-1]] = value
    with pytest.raises(ValidationError):
        GpuJobRequest.model_validate(job)


def test_job_rejects_extra_keys(golden_job):
    with pytest.raises(ValidationError):
        GpuJobRequest.model_validate({**golden_job, "secret": "x"})


def _event(**overrides: Any) -> dict[str, Any]:
    base = load_golden("gpu-event-v1.example.json")
    base.update(overrides)
    return base


@pytest.mark.parametrize(
    "overrides",
    [
        {"event": "failed", "result": None, "error": None},
        {
            "event": "failed",
            "error": {"code": "internal", "message": "x", "retryable": True},
        },
        {"error": {"code": "internal", "message": "x", "retryable": True}},
        {"event": "progress", "progress": 10},
        {"progress": 101},
        {"error": None, "event": "failed", "result": None, "extra": 1},
    ],
)
def test_event_rules(overrides):
    with pytest.raises(ValidationError):
        GpuEvent.model_validate(_event(**overrides))


def test_failed_and_progress_events_validate():
    failed = GpuEvent.model_validate(
        _event(
            event="failed",
            progress=0,
            result=None,
            error={"code": "not_implemented", "message": "later", "retryable": False},
        )
    )
    progress = GpuEvent.model_validate(_event(event="progress", progress=40, result=None))
    assert failed.error is not None and failed.error.code == "not_implemented"
    assert progress.progress == 40


LIMITS = GpuLimits(timeout_s=3600)


@pytest.mark.parametrize(
    ("job_type", "params", "sizes", "limit"),
    [
        ("video_to_world", {"video_duration_s": 601}, [], "max_video_s"),
        ("video_to_tour", {"video_duration_s": "long"}, [], "max_video_s"),
        ("video_to_tour", {"video_duration_s": True}, [], "max_video_s"),
        ("video_to_tour", {"video_duration_s": 10**400}, [], "max_video_s"),  # float() overflows
        ("depth", {}, [MAX_INPUT_BYTES + 1], "max_input_bytes"),
        ("floorplan_build", {"plan": {"rooms": [{}] * 16}}, [], "max_plan_rooms"),
        ("floorplan_render", {"plan": {"rooms": [{}] * 16}}, [], "max_plan_rooms"),
    ],
)
def test_limit_violations(job_type, params, sizes, limit):
    violation = find_limit_violation(job_type, params, sizes, LIMITS)
    assert violation is not None
    assert violation.limit == limit


@pytest.mark.parametrize(
    ("job_type", "params", "sizes"),
    [
        ("video_to_world", {"video_duration_s": 600}, [MAX_INPUT_BYTES]),
        ("video_to_world", {}, [None]),
        ("floorplan_build", {"plan": {"rooms": [{}] * 15}}, []),
        ("depth", {"video_duration_s": 9999}, []),
        ("inpaint", {"plan": {"rooms": [{}] * 40}}, []),
    ],
)
def test_values_at_or_inside_the_limits_pass(job_type, params, sizes):
    assert find_limit_violation(job_type, params, sizes, LIMITS) is None
