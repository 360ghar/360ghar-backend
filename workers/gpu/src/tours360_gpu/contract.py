"""The GPU job contract: ``tours360.gpu-job/1`` (API to worker) and ``tours360.gpu-event/1``.

The API keeps a copy of this module in ``app/services/compute/contract.py``.
Both copies must give the same JSON schema; the backend test
``test_contract_models_match_worker_copy`` compares them. Both test suites
validate the golden files in ``contract/``.

- A job request has signed GET URLs for its inputs and signed PUT URLs for
  its outputs. The worker never gets storage keys or secrets.
- An event reports progress, the result (output keys and data) or an error.
  The worker sends it to ``callback.url`` with the ``X-Tours-GPU-Signature``
  header (``signing.py``).
- Error codes are lower case, because they belong to this JSON contract and
  not to the API error envelope.

This module imports only the standard library and pydantic, so the backend
test can load it from its file path.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

JOB_SCHEMA = "tours360.gpu-job/1"
EVENT_SCHEMA = "tours360.gpu-event/1"
SIGNATURE_HEADER: Final = "X-Tours-GPU-Signature"

GPU_JOB_TYPES = (
    "pano_stitch_v3",
    "floorplan_build",
    "floorplan_render",
    "video_to_tour",
    "video_to_world",
    "depth",
    "blur",
    "inpaint",
)
VIDEO_JOB_TYPES = frozenset({"video_to_tour", "video_to_world"})
PLAN_JOB_TYPES = frozenset({"floorplan_build", "floorplan_render"})
ERROR_CODES = ("not_implemented", "limit_exceeded", "input_unavailable", "timeout", "internal")

# Hard limits of one job (WS0 design item 2).
MAX_TIMEOUT_S = 14400
MAX_VIDEO_S = 600
MAX_INPUT_BYTES = 4 * 1024**3
MAX_PLAN_ROOMS = 15

GpuJobType = Literal[
    "pano_stitch_v3",
    "floorplan_build",
    "floorplan_render",
    "video_to_tour",
    "video_to_world",
    "depth",
    "blur",
    "inpaint",
]
GpuErrorCode = Literal[
    "not_implemented", "limit_exceeded", "input_unavailable", "timeout", "internal"
]
GpuEventKind = Literal["progress", "completed", "failed"]

# A file name inside the job folder. Same rule as the API key layout (app/services/r2/keys.py).
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
HTTP_URL_PATTERN = r"^https?://"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GpuInput(_Model):
    """One input file. ``url`` is a signed GET URL."""

    name: str = Field(pattern=NAME_PATTERN)
    url: str = Field(min_length=1, max_length=4096)
    content_type: str = Field(min_length=1, max_length=255)
    size_bytes: int | None = Field(default=None, ge=0)


class GpuOutput(_Model):
    """One output file. The worker sends a PUT to ``url`` with ``Content-Type: content_type``.

    ``key`` is the storage key of the file, for the result (``GpuResult.outputs``).
    """

    name: str = Field(pattern=NAME_PATTERN)
    url: str = Field(min_length=1, max_length=4096)
    content_type: str = Field(min_length=1, max_length=255)
    key: str = Field(min_length=1, max_length=1024)


class GpuLimits(_Model):
    timeout_s: int = Field(ge=1, le=MAX_TIMEOUT_S)
    max_video_s: int = Field(default=MAX_VIDEO_S, ge=1, le=MAX_VIDEO_S)
    max_input_bytes: int = Field(default=MAX_INPUT_BYTES, ge=1, le=MAX_INPUT_BYTES)
    max_plan_rooms: int = Field(default=MAX_PLAN_ROOMS, ge=1, le=MAX_PLAN_ROOMS)


class GpuCallback(_Model):
    url: str = Field(pattern=HTTP_URL_PATTERN, max_length=2048)
    signature_header: Literal["X-Tours-GPU-Signature"] = SIGNATURE_HEADER


class GpuJobRequest(_Model):
    """``tours360.gpu-job/1``. The wire key of ``schema_id`` is ``schema``.

    A field named ``schema`` would shadow ``BaseModel.schema``, so the Python
    name is ``schema_id``. Input accepts only ``schema``; output writes ``schema``.
    """

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    schema_id: Literal["tours360.gpu-job/1"] = Field(alias="schema")
    job_id: str = Field(min_length=1, max_length=64)
    job_type: GpuJobType
    params: dict[str, Any] = Field(default_factory=dict)
    inputs: list[GpuInput] = Field(default_factory=list, max_length=64)
    outputs: list[GpuOutput] = Field(default_factory=list, max_length=64)
    limits: GpuLimits
    callback: GpuCallback
    submitted_at: AwareDatetime


class GpuError(_Model):
    code: GpuErrorCode
    message: str = Field(max_length=2000)
    retryable: bool


class GpuMetrics(_Model):
    gpu_seconds: float = Field(ge=0)
    gpu_type: str | None = Field(default=None, max_length=64)
    cost_usd: float | None = Field(default=None, ge=0)


class GpuResult(_Model):
    """The result of a completed job.

    ``outputs`` maps an output name to the storage key that the worker wrote
    (one of ``GpuJobRequest.outputs``). ``data`` holds small JSON values of the
    job type (for example a splat count).
    """

    outputs: dict[str, str] = Field(default_factory=dict)
    data: dict[str, Any] = Field(default_factory=dict)


class GpuEvent(_Model):
    """``tours360.gpu-event/1``.

    - ``progress``: no result and no error;
    - ``completed``: a result may be set, no error;
    - ``failed``: an error is set, no result.
    """

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    schema_id: Literal["tours360.gpu-event/1"] = Field(alias="schema")
    job_id: str = Field(min_length=1, max_length=64)
    external_id: str | None = Field(default=None, min_length=1, max_length=128)
    event: GpuEventKind
    progress: int = Field(ge=0, le=100)
    result: GpuResult | None = None
    error: GpuError | None = None
    metrics: GpuMetrics | None = None
    sent_at: AwareDatetime

    @model_validator(mode="after")
    def _fields_match_the_event(self) -> GpuEvent:
        if self.event == "failed":
            if self.error is None or self.result is not None:
                raise ValueError("a failed event has an error and no result")
        elif self.error is not None:
            raise ValueError(f"a {self.event} event has no error")
        if self.event == "progress" and self.result is not None:
            raise ValueError("a progress event has no result")
        return self


@dataclass(frozen=True)
class LimitViolation:
    """One broken job limit. ``limit`` names the ``GpuLimits`` field."""

    limit: str
    value: Any
    message: str


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an int too large for a float
        return None
    return number if math.isfinite(number) else None


def find_limit_violation(
    job_type: str,
    params: dict[str, Any],
    input_sizes: list[int | None],
    limits: GpuLimits,
) -> LimitViolation | None:
    """The first job limit that the job breaks, or ``None``.

    - every input: ``size_bytes <= max_input_bytes`` (an unknown size passes);
    - video job types: ``params.video_duration_s`` is a number ``<= max_video_s``
      when it is set;
    - floor plan job types: ``params.plan.rooms`` has at most ``max_plan_rooms`` rooms.
    """
    for size in input_sizes:
        if size is not None and size > limits.max_input_bytes:
            return LimitViolation(
                "max_input_bytes",
                size,
                f"An input has {size} bytes. The limit is {limits.max_input_bytes} bytes.",
            )
    if job_type in VIDEO_JOB_TYPES and params.get("video_duration_s") is not None:
        raw = params["video_duration_s"]
        duration = _number(raw)
        if duration is None or duration < 0:
            return LimitViolation(
                "max_video_s", raw, "video_duration_s must be a number of seconds, 0 or more."
            )
        if duration > limits.max_video_s:
            return LimitViolation(
                "max_video_s",
                raw,
                f"The video is {duration:g} s long. The limit is {limits.max_video_s} s.",
            )
    if job_type in PLAN_JOB_TYPES:
        plan = params.get("plan")
        rooms = plan.get("rooms") if isinstance(plan, dict) else None
        if isinstance(rooms, list) and len(rooms) > limits.max_plan_rooms:
            return LimitViolation(
                "max_plan_rooms",
                len(rooms),
                f"The plan has {len(rooms)} rooms. The limit is {limits.max_plan_rooms} rooms.",
            )
    return None
