"""The GPU contract copy of the API (``app/services/compute/contract.py``).

The golden files and the signing vector are the ones of the GPU worker
(``workers/gpu/contract``). The worker copy of the contract is loaded from its
source file, so a change on one side only fails here.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.services.compute import contract
from app.services.compute.contract import (
    EVENT_SCHEMA,
    JOB_SCHEMA,
    GpuEvent,
    GpuJobRequest,
    GpuLimits,
    find_limit_violation,
    parse_signature_header,
    sign_body,
    verify_signature,
)
from app.services.compute.gpu import GpuLimitExceededError, check_gpu_limits

ROOT = Path(__file__).resolve().parents[4]
WORKER = ROOT / "workers" / "gpu"
GOLDEN = WORKER / "contract"


def _golden(name: str) -> dict[str, Any]:
    return json.loads((GOLDEN / name).read_text())


def _worker_module(name: str) -> ModuleType:
    path = WORKER / "src" / "tours360_gpu" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_worker_copy_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # pydantic resolves annotations through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def worker_contract() -> ModuleType:
    return _worker_module("contract")


@pytest.fixture(scope="module")
def worker_signing() -> ModuleType:
    return _worker_module("signing")


def test_golden_job_and_event_validate():
    job = GpuJobRequest.model_validate(_golden("gpu-job-v1.example.json"))
    event = GpuEvent.model_validate(_golden("gpu-event-v1.example.json"))

    assert job.schema_id == JOB_SCHEMA
    assert job.job_type == "video_to_world"
    assert job.limits.timeout_s == 3600
    assert event.schema_id == EVENT_SCHEMA
    assert event.job_id == job.job_id
    assert event.event == "completed"
    assert event.result is not None and set(event.result.outputs) == {"world.sog"}
    # The wire name of the schema field is "schema".
    dumped = json.loads(job.model_dump_json(by_alias=True))
    assert dumped["schema"] == JOB_SCHEMA and "schema_id" not in dumped


def test_contract_copies_match_the_worker(worker_contract):
    for name in ("GpuJobRequest", "GpuEvent"):
        api = getattr(contract, name).model_json_schema(by_alias=True)
        worker = getattr(worker_contract, name).model_json_schema(by_alias=True)
        assert api == worker, name
    for name in (
        "JOB_SCHEMA",
        "EVENT_SCHEMA",
        "SIGNATURE_HEADER",
        "GPU_JOB_TYPES",
        "VIDEO_JOB_TYPES",
        "PLAN_JOB_TYPES",
        "ERROR_CODES",
        "MAX_TIMEOUT_S",
        "MAX_VIDEO_S",
        "MAX_INPUT_BYTES",
        "MAX_PLAN_ROOMS",
    ):
        assert getattr(contract, name) == getattr(worker_contract, name), name


def test_event_rules():
    base = _golden("gpu-event-v1.example.json")
    with pytest.raises(ValidationError):
        GpuEvent.model_validate({**base, "event": "failed"})  # a failed event needs an error
    with pytest.raises(ValidationError):
        GpuEvent.model_validate({**base, "schema": "tours360.gpu-event/2"})
    with pytest.raises(ValidationError):
        GpuEvent.model_validate({**base, "unknown": 1})
    with pytest.raises(ValidationError):
        GpuEvent.model_validate({**base, "sent_at": "2026-12-17T10:00:00"})  # no time zone


def test_signing_vector_matches(worker_signing):
    vector = _golden("signing-vector.json")
    body = vector["body"].encode("utf-8")

    assert sign_body(vector["secret"], body, timestamp=vector["t"]) == vector["expected"]
    assert (
        worker_signing.sign_body(vector["secret"], body, timestamp=vector["t"])
        == (vector["expected"])
    )
    assert verify_signature(vector["secret"], body, vector["expected"], now=vector["t"] + 299)
    # The vector body is a valid event.
    assert GpuEvent.model_validate_json(body).progress == 40


def test_verify_rejects_stale_and_tampered():
    vector = _golden("signing-vector.json")
    secret, t, header = vector["secret"], vector["t"], vector["expected"]
    body = vector["body"].encode("utf-8")

    assert verify_signature(secret, body, header, now=t)
    assert not verify_signature(secret, body, header, now=t + 301)
    assert not verify_signature(secret, body, header, now=t - 301)
    assert not verify_signature(secret, body.replace(b"40", b"41"), header, now=t)
    assert not verify_signature("other-secret", body, header, now=t)
    assert not verify_signature("", body, header, now=t)
    assert not verify_signature(secret, body, None, now=t)
    assert not verify_signature(secret, body, "v1=abc", now=t)
    assert not verify_signature(secret, body, f"t={t},v1=", now=t)
    assert not verify_signature(secret, body, header.replace(f"t={t}", f"t={t + 1}"), now=t)
    # Key rotation: any matching v1 passes.
    rotated = f"{header},v1={'0' * 64}"
    assert verify_signature(secret, body, rotated, now=t)
    assert parse_signature_header("t=abc,v1=00") is None
    with pytest.raises(ValueError):
        sign_body("", body, timestamp=t)


def test_limits():
    limits = GpuLimits(timeout_s=3600)

    assert find_limit_violation("video_to_world", {"video_duration_s": 600}, [], limits) is None
    long_video = find_limit_violation("video_to_world", {"video_duration_s": 601}, [], limits)
    assert long_video is not None and long_video.limit == "max_video_s"

    assert find_limit_violation("depth", {}, [4 * 1024**3], limits) is None
    big = find_limit_violation("depth", {}, [None, 4 * 1024**3 + 1], limits)
    assert big is not None and big.limit == "max_input_bytes"

    rooms = {"plan": {"rooms": [{"name": f"room-{i}"} for i in range(15)]}}
    assert find_limit_violation("floorplan_build", rooms, [], limits) is None
    rooms["plan"]["rooms"].append({"name": "room-15"})
    too_many = find_limit_violation("floorplan_build", rooms, [], limits)
    assert too_many is not None and too_many.limit == "max_plan_rooms"

    with pytest.raises(GpuLimitExceededError) as raised:
        check_gpu_limits("video_to_tour", {"video_duration_s": 601}, [])
    assert raised.value.status_code == 422
    assert raised.value.error_code == "GPU_LIMIT_EXCEEDED"
    with pytest.raises(GpuLimitExceededError):
        check_gpu_limits("pano_stitch_v3", {}, [4 * 1024**3 + 1])
    with pytest.raises(GpuLimitExceededError):
        check_gpu_limits("floorplan_render", rooms, [])
    check_gpu_limits("depth", {"video_duration_s": 9999}, [1024])  # video rule: video types only


@pytest.mark.parametrize(
    "header",
    [
        "t=1000,v1=\u00e9\u00e9",  # non-ASCII v1: compare_digest would raise TypeError
        "t=\u00b2,v1=00",  # a digit for str.isdigit(), not for int()
        "t=" + "9" * 5000 + ",v1=00",  # past int()'s digit limit
    ],
    ids=["non_ascii_v1", "non_ascii_digit_t", "huge_t"],
)
def test_malformed_header_parts_are_refused_without_an_error(header, worker_signing):
    assert parse_signature_header(header) is None
    assert not verify_signature("s3cret", b"{}", header, now=1000)
    assert worker_signing.parse_signature_header(header) is None


def test_limits_are_hard_caps_and_a_huge_duration_is_a_violation(worker_contract):
    for field, value in (
        ("max_video_s", 601),
        ("max_input_bytes", 4 * 1024**3 + 1),
        ("max_plan_rooms", 16),
    ):
        with pytest.raises(ValidationError):
            GpuLimits(timeout_s=3600, **{field: value})
    huge = {"video_duration_s": 10**400}  # float() overflows
    violation = find_limit_violation("video_to_tour", huge, [], GpuLimits(timeout_s=3600))
    assert violation is not None and violation.limit == "max_video_s"
    with pytest.raises(GpuLimitExceededError):
        check_gpu_limits("video_to_tour", huge, [])


@given(body=st.binary(max_size=30), signed_at=st.integers(0, 2**40), age=st.integers(-900, 900))
def test_a_signature_holds_for_five_minutes_around_its_time(body, signed_at, age) -> None:
    header = sign_body("k", body, timestamp=signed_at)
    assert verify_signature("k", body, header, now=signed_at + age) is (abs(age) <= 300)
    assert not verify_signature("other", body, header, now=signed_at)
    assert not verify_signature("k", body + b"x", header, now=signed_at)


@given(header=st.text(max_size=60) | st.from_regex(r"t=\S{0,9},v1=\S{0,70}", fullmatch=True))
def test_no_made_up_signature_header_passes_or_raises(header) -> None:
    assert verify_signature("k", b"body", header, now=1000) is False
