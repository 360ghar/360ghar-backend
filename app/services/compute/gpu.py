"""GPU job adapter: send GPU jobs to a GPU backend and apply the events of the GPU worker.

Flow of one job on the ``gpu`` queue:

1. The API enqueues the row (``enqueue_job``). Its payload is
   ``{inputs: [{name, key}], outputs: [{name, content_type}], params}``.
2. The API worker claims it and runs ``dispatch_gpu_job``: the request gets
   signed GET URLs for the inputs and signed PUT URLs for the outputs
   (``t/{prefix}/jobs/{job_id}/{name}`` in the private bucket), and the backend
   gets it. The row then waits for the external job (``AwaitingExternal``):
   it stays ``processing`` with ``locked_by = NULL`` and ``lease_until`` at the
   GPU deadline.
3. The GPU worker (``workers/gpu``) sends signed events to
   ``POST /api/v1/webhooks/gpu/events``; ``apply_gpu_event`` writes them.
4. ``sweep_gpu_jobs`` (on the worker recovery tick) polls the backend for rows
   past their deadline or without a change for ``GPU_POLL_STALE_S``. It
   applies a final event that the webhook missed, or ends the row.

Backends: ``LocalFakeGpuBackend`` (tests and local runs) and
``ModalHttpGpuBackend`` (live calls NOT-RUN). ``get_gpu_backend()`` raises
``GpuNotConfiguredError`` (503) when ``GPU_BACKEND`` is ``disabled`` or the
Modal settings are missing.

No function here holds a database session or a row lock during a storage or
backend call.
"""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, Protocol, runtime_checkable
from urllib.parse import quote
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.exceptions import (
    BaseAPIException,
    ConflictException,
    NotFoundException,
    ServiceUnavailableException,
    ValidationException,
)
from app.core.http import get_general_client
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType
from app.models.tours import AIJob, Tour
from app.services.compute.contract import (
    GPU_JOB_TYPES,
    JOB_SCHEMA,
    MAX_TIMEOUT_S,
    NAME_PATTERN,
    SIGNATURE_HEADER,
    GpuEvent,
    GpuJobRequest,
    GpuLimits,
    LimitViolation,
    find_limit_violation,
    sign_body,
)
from app.services.r2 import ObjectStore, R2NotConfiguredError, get_object_store, keys
from app.services.tour_ai.job_registry import AwaitingExternal, JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import TERMINAL_JOB_STATUSES, complete_job, fail_job

logger = get_logger(__name__)

GPU_AI_JOB_TYPES = frozenset(AIJobType(job_type) for job_type in GPU_JOB_TYPES)
WEBHOOK_PATH = "/webhooks/gpu/events"
# The row waits this much longer than the GPU timeout before the sweep ends it.
GPU_DEADLINE_GRACE_S = 300
# Signed URLs live for the GPU timeout plus this time.
URL_GRACE_S = 3600
# The sweep polls a waiting row that did not change for this time, so a final
# event that the webhook missed is applied before the deadline.
GPU_POLL_STALE_S = 600
SWEEP_BATCH_SIZE = 50
BACKEND_TIMEOUT_S = 30.0
MAX_ERROR_CHARS = 2000

_PROCESSING = AIJobStatus.processing.value
_PENDING = AIJobStatus.pending.value


# -- errors --------------------------------------------------------------------


class GpuNotConfiguredError(ServiceUnavailableException):
    """No GPU backend is configured (HTTP 503)."""

    error_code = "GPU_NOT_CONFIGURED"
    detail = "GPU jobs are not configured"


class GpuLimitExceededError(ValidationException):
    """A GPU job is over a job limit (HTTP 422). ``details`` is ``{limit, value}``."""

    error_code = "GPU_LIMIT_EXCEEDED"
    detail = "The job is over a GPU job limit"

    def __init__(self, violation: LimitViolation) -> None:
        super().__init__(
            detail=violation.message,
            details={"limit": violation.limit, "value": violation.value},
        )
        self.violation = violation


class GpuWebhookDisabledError(ServiceUnavailableException):
    """``GPU_WEBHOOK_SECRET`` is empty, so the webhook refuses every event (HTTP 503)."""

    error_code = "GPU_WEBHOOK_DISABLED"
    detail = "The GPU webhook is not configured"


class GpuSignatureInvalidError(BaseAPIException):
    """The ``X-Tours-GPU-Signature`` header is missing, wrong or stale (HTTP 401).

    Not an ``UnauthorizedException``: that one sends a Bearer challenge, and
    this route takes no Bearer token.
    """

    status_code = 401
    error_code = "GPU_SIGNATURE_INVALID"
    detail = "Invalid or stale GPU event signature"


class GpuEventMismatchError(ConflictException):
    """The event does not belong to the stored external job (HTTP 409)."""

    error_code = "GPU_EVENT_MISMATCH"
    detail = "The event does not match the external GPU job of this AI job"


class GpuJobNotFoundError(NotFoundException):
    error_code = "GPU_JOB_NOT_FOUND"
    detail = "GPU job not found"


class GpuBackendError(Exception):
    """A GPU backend call failed (transport error, HTTP error or a bad answer)."""


# -- backends ------------------------------------------------------------------


class GpuPollStatus(BaseModel):
    """What the backend knows about an external job. ``event`` is the final event, if any."""

    model_config = ConfigDict(extra="ignore")

    state: Literal["queued", "running", "completed", "failed", "unknown"]
    event: GpuEvent | None = None


@runtime_checkable
class GpuBackend(Protocol):
    """Submit, poll and cancel external GPU jobs."""

    name: str

    async def submit(self, request: GpuJobRequest) -> str: ...

    async def poll(self, external_id: str) -> GpuPollStatus: ...

    async def cancel(self, external_id: str) -> None: ...


class LocalFakeGpuBackend:
    """GPU backend for tests and local runs. It runs nothing.

    ``submitted`` holds each request and ``external_ids`` the id given for it.
    ``poll`` gives ``queued`` until a test calls ``set_status``.
    """

    name = "fake"

    def __init__(self) -> None:
        self.submitted: list[GpuJobRequest] = []
        self.external_ids: list[str] = []
        self.cancelled: list[str] = []
        self.polled: list[str] = []
        self._statuses: dict[str, GpuPollStatus] = {}

    async def submit(self, request: GpuJobRequest) -> str:
        for prior, prior_id in zip(self.submitted, self.external_ids, strict=True):
            if prior.job_id == request.job_id and prior_id not in self.cancelled:
                if self._statuses[prior_id].state not in ("failed", "cancelled"):
                    return prior_id
        external_id = f"fake-{uuid4().hex}"
        self.submitted.append(request)
        self.external_ids.append(external_id)
        self._statuses[external_id] = GpuPollStatus(state="queued")
        return external_id

    async def poll(self, external_id: str) -> GpuPollStatus:
        self.polled.append(external_id)
        return self._statuses.get(external_id, GpuPollStatus(state="unknown"))

    async def cancel(self, external_id: str) -> None:
        self.cancelled.append(external_id)

    def set_status(self, external_id: str, status: GpuPollStatus) -> None:
        self._statuses[external_id] = status


class ModalHttpGpuBackend:
    """The web app of ``workers/gpu/modal_app.py``. Live calls are NOT-RUN.

    ``POST {base}/submit`` (signed body), ``GET {base}/status/{id}`` and
    ``POST {base}/cancel/{id}``, with the Modal proxy auth headers
    ``Modal-Key`` and ``Modal-Secret``.
    """

    name = "modal"

    def __init__(
        self,
        *,
        base_url: str,
        token_id: str,
        token_secret: str,
        webhook_secret: str,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._auth = {"Modal-Key": token_id, "Modal-Secret": token_secret}
        self._webhook_secret = webhook_secret
        self._client = client
        self._clock = clock

    async def _call(
        self,
        method: str,
        path: str,
        *,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        client = self._client or get_general_client()
        try:
            response = await client.request(
                method,
                f"{self.base_url}{path}",
                content=content,
                headers={**self._auth, **(headers or {})},
                timeout=BACKEND_TIMEOUT_S,
            )
        except httpx.HTTPError as exc:
            raise GpuBackendError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
        if response.is_error:
            raise GpuBackendError(f"{method} {path}: HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise GpuBackendError(f"{method} {path}: the answer is not JSON") from exc

    async def submit(self, request: GpuJobRequest) -> str:
        body = request.model_dump_json(by_alias=True).encode("utf-8")
        signature = sign_body(self._webhook_secret, body, timestamp=int(self._clock()))
        data = await self._call(
            "POST",
            "/submit",
            content=body,
            headers={"Content-Type": "application/json", SIGNATURE_HEADER: signature},
        )
        external_id = data.get("external_id") if isinstance(data, dict) else None
        if not isinstance(external_id, str) or not 0 < len(external_id) <= 128:
            raise GpuBackendError("POST /submit: the answer has no valid external_id")
        return external_id

    async def poll(self, external_id: str) -> GpuPollStatus:
        data = await self._call("GET", f"/status/{quote(external_id, safe='')}")
        try:
            return GpuPollStatus.model_validate(data)
        except ValidationError as exc:
            raise GpuBackendError(f"GET /status: bad answer: {exc}") from exc

    async def cancel(self, external_id: str) -> None:
        await self._call("POST", f"/cancel/{quote(external_id, safe='')}")


_override: GpuBackend | None = None
_fake: LocalFakeGpuBackend | None = None
_MODAL_SETTINGS = (
    "MODAL_GPU_BASE_URL",
    "MODAL_TOKEN_ID",
    "MODAL_TOKEN_SECRET",
    "GPU_WEBHOOK_SECRET",
)


def get_gpu_backend() -> GpuBackend:
    """The configured GPU backend. Raises ``GpuNotConfiguredError`` (503) when there is none.

    A backend set with ``set_gpu_backend`` wins. ``GPU_BACKEND=fake`` gives one
    ``LocalFakeGpuBackend`` per process; it runs nothing, so use it only in
    tests and local runs.
    """
    global _fake  # noqa: PLW0603
    if _override is not None:
        return _override
    mode = settings.GPU_BACKEND
    if mode == "fake":
        if _fake is None:
            _fake = LocalFakeGpuBackend()
        return _fake
    if mode == "modal":
        missing = [name for name in _MODAL_SETTINGS if not getattr(settings, name)]
        if missing:
            raise GpuNotConfiguredError(detail=f"GPU_BACKEND=modal needs {', '.join(missing)}")
        return ModalHttpGpuBackend(
            base_url=settings.MODAL_GPU_BASE_URL,
            token_id=settings.MODAL_TOKEN_ID,
            token_secret=settings.MODAL_TOKEN_SECRET,
            webhook_secret=settings.GPU_WEBHOOK_SECRET,
        )
    raise GpuNotConfiguredError()


def set_gpu_backend(backend: GpuBackend | None) -> None:
    """Use ``backend`` for every ``get_gpu_backend()`` call. ``None`` goes back to the settings."""
    global _override, _fake  # noqa: PLW0603
    _override = backend
    _fake = None


# -- limits and requests -------------------------------------------------------


def job_timeout_s() -> int:
    """The GPU time limit of one job: ``GPU_JOB_TIMEOUT_S``, at most 14400 s."""
    return min(settings.GPU_JOB_TIMEOUT_S, MAX_TIMEOUT_S)


def check_gpu_limits(
    job_type: AIJobType | str,
    params: dict[str, Any],
    input_sizes: list[int | None],
) -> None:
    """Raise ``GpuLimitExceededError`` (422) when the job breaks a job limit.

    The rules are ``find_limit_violation`` of the contract: every input at most
    4 GiB, a video of at most 600 s, a plan of at most 15 rooms. The GPU
    worker checks them again.
    """
    value = job_type.value if isinstance(job_type, AIJobType) else job_type
    violation = find_limit_violation(
        value, params, input_sizes, GpuLimits(timeout_s=job_timeout_s())
    )
    if violation is not None:
        raise GpuLimitExceededError(violation)


def gpu_callback_url() -> str:
    """The webhook URL that the GPU worker calls. Raises ``GpuNotConfiguredError`` without a base URL."""
    base = settings.GPU_CALLBACK_BASE_URL or settings.PUBLIC_BASE_URL or ""
    if not base:
        raise GpuNotConfiguredError(
            detail="Set GPU_CALLBACK_BASE_URL or PUBLIC_BASE_URL for the GPU webhook"
        )
    return f"{base.rstrip('/')}{settings.API_V1_STR}{WEBHOOK_PATH}"


class GpuPayloadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME_PATTERN)
    key: str = Field(min_length=1, max_length=1024)


class GpuPayloadOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=NAME_PATTERN)
    content_type: str = Field(min_length=1, max_length=255)


class GpuJobPayload(BaseModel):
    """``ai_jobs.payload`` of a GPU job: storage keys and names, never URLs."""

    model_config = ConfigDict(extra="forbid")

    inputs: list[GpuPayloadInput] = Field(default_factory=list, max_length=64)
    outputs: list[GpuPayloadOutput] = Field(default_factory=list, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict)


def parse_gpu_payload(payload: dict[str, Any] | None) -> GpuJobPayload:
    """Validate a GPU job payload. A bad payload raises ``NonRetryableJobError``."""
    try:
        parsed = GpuJobPayload.model_validate(payload or {})
    except ValidationError as exc:
        raise NonRetryableJobError(f"invalid GPU job payload: {exc}") from exc
    for items, what in ((parsed.inputs, "input"), (parsed.outputs, "output")):
        names = [item.name for item in items]
        if len(names) != len(set(names)):
            raise NonRetryableJobError(f"invalid GPU job payload: two {what}s have the same name")
    return parsed


def video_etag(value: object) -> str | None:
    """One strong S3/R2 validator. Preserve case and multipart suffixes."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'("?)([A-Za-z0-9._:+-]{1,256})\1', value)
    return match[2] if match else None


async def build_gpu_request(
    db: AsyncSession, job: AIJob, *, store: ObjectStore | None = None
) -> GpuJobRequest:
    """Build the ``tours360.gpu-job/1`` request of a GPU job row.

    It sets the tour storage prefix when the tour has none and commits it
    before any storage call. Every input key must be a file of the job's tour
    (``t/{prefix}/...``) that exists; its size comes from a HEAD call, not from
    the client. Outputs go to ``t/{prefix}/jobs/{job_id}/{name}``. Signed URLs
    live for the GPU timeout plus one hour.

    Raises ``NonRetryableJobError`` for a bad payload, a missing tour or input,
    or a key of another tour; ``GpuLimitExceededError`` for a broken limit;
    ``GpuNotConfiguredError`` without a callback base URL.
    """
    store = store or get_object_store()
    job_id, job_type, tour_id = job.id, job.job_type, job.tour_id
    payload = parse_gpu_payload(job.payload)
    attempt = job.attempts or 1
    if job_type not in GPU_JOB_TYPES:
        raise NonRetryableJobError(f"{job_type!r} is not a GPU job type")
    callback_url = gpu_callback_url()

    tour = await db.get(Tour, tour_id) if tour_id else None
    if tour is None or tour.deleted_at is not None:
        await db.rollback()
        raise NonRetryableJobError("the GPU job has no live tour")
    prefix = await keys.ensure_tour_storage_prefix(db, tour)
    await db.commit()

    expires_s = job_timeout_s() + URL_GRACE_S
    versioned_video = (
        job_type in ("video_to_world", "video_to_tour") and payload.params.get("build_version") == 1
    )
    if versioned_video and (len(payload.inputs) != 1 or payload.inputs[0].name != "video"):
        raise NonRetryableJobError("Expected a single video input")
    inputs: list[dict[str, Any]] = []
    for item in payload.inputs:
        parsed = keys.parse_tour_key(item.key)
        if parsed is None or parsed[0] != prefix:
            raise NonRetryableJobError(f"input {item.name!r} is not a file of the job's tour")
        info = await store.head(store.private_bucket, item.key)
        if info is None:
            raise NonRetryableJobError(f"input {item.name!r} is not in storage")
        if versioned_video:
            expected = video_etag(payload.params.get("video_etag"))
            if expected is None or video_etag(info.etag) != expected:
                raise NonRetryableJobError("Video changed since submission")
        inputs.append(
            {
                "name": item.name,
                "url": store.presign_get(store.private_bucket, item.key, expires_s=expires_s),
                "content_type": info.content_type or "application/octet-stream",
                "size_bytes": info.size_bytes,
            }
        )
    check_gpu_limits(job_type, payload.params, [item["size_bytes"] for item in inputs])

    outputs: list[dict[str, Any]] = []
    for output in payload.outputs:
        key = keys.job_key(prefix, job_id, output.name)
        signed = store.presign_put(
            store.private_bucket,
            key,
            content_type=output.content_type,
            content_length=None,
            expires_s=expires_s,
        )
        outputs.append(
            {
                "name": output.name,
                "url": signed.url,
                "content_type": output.content_type,
                "key": key,
            }
        )

    return GpuJobRequest.model_validate(
        {
            "schema": JOB_SCHEMA,
            "job_id": job_id,
            "job_type": job_type,
            "params": {**payload.params, "dispatch_attempt": attempt}
            if payload.params.get("build_version") == 1
            else payload.params,
            "inputs": inputs,
            "outputs": outputs,
            "limits": GpuLimits(timeout_s=job_timeout_s()).model_dump(),
            "callback": {"url": callback_url, "signature_header": SIGNATURE_HEADER},
            "submitted_at": utc_now(),
        }
    )


async def dispatch_gpu_job(ctx: JobContext) -> AwaitingExternal:
    """Queue handler of the GPU job types: submit the job and wait for its events.

    Missing GPU or R2 config, a bad payload and a broken limit give
    ``NonRetryableJobError``: a retry cannot fix them, and the final failure
    refunds the credits. A backend error raises as it is, so the job retries.
    The deadline is the database time + ``GPU_JOB_TIMEOUT_S`` + 300 s.
    """
    try:
        backend = get_gpu_backend()
        store = get_object_store()
    except (GpuNotConfiguredError, R2NotConfiguredError) as exc:
        raise NonRetryableJobError(str(exc.detail)) from exc

    async with get_bg_session_factory()() as db:
        db_now: datetime = (await db.execute(select(func.now()))).scalar_one()
        job = await db.get(AIJob, ctx.job_id)
        if job is None:
            raise NonRetryableJobError("the AI job row is gone")
        try:
            request = await build_gpu_request(db, job, store=store)
        except (GpuNotConfiguredError, GpuLimitExceededError) as exc:
            raise NonRetryableJobError(str(exc.detail)) from exc

        if request.params.get("build_version") == 1:
            from app.services.tour_ai.builds import guard_dispatch

            await guard_dispatch(db, ctx, request.params)
            await db.rollback()
    external_id = await backend.submit(request)
    logger.info(
        "GPU job %s (%s) submitted to %s as %s",
        ctx.job_id,
        ctx.job_type.value,
        backend.name,
        external_id,
    )
    deadline = db_now + timedelta(seconds=request.limits.timeout_s + GPU_DEADLINE_GRACE_S)
    return AwaitingExternal(external_id=external_id, deadline=deadline)


async def cancel_gpu_external(job: AIJob) -> None:
    """Cancel hook of the GPU job types: cancel the external job. Best effort; never raises."""
    external_id = job.external_id
    if not external_id:
        return
    try:
        backend = get_gpu_backend()
    except GpuNotConfiguredError:
        logger.warning("GPU job %s: no GPU backend to cancel %s", job.id, external_id)
        return
    try:
        await backend.cancel(external_id)
    except (GpuBackendError, httpx.HTTPError):
        logger.warning("GPU job %s: cancel of %s failed", job.id, external_id, exc_info=True)


# -- events --------------------------------------------------------------------

CompletionHook = Callable[[AsyncSession, AIJob, GpuEvent], Awaitable[None]]
# Job type -> code that writes the outputs of a completed job (for example a
# tour_worlds row) before the job completes. Empty until a GPU job type is built.
GPU_COMPLETION_HOOKS: dict[str, CompletionHook] = {}


class _InvalidGpuResult(ValueError):
    pass


class _CompletionHookError(RuntimeError):
    """A completion hook failed. Not a ``ValueError``: the job does not fail, the event is sent again."""


async def _store_metrics(db: AsyncSession, job_id: str, external_id: str, event: GpuEvent) -> None:
    """Write the GPU time and cost of the event. Guarded: only the waiting row of this external job."""
    if event.metrics is None:
        return
    cost = event.metrics.cost_usd
    await db.execute(
        update(AIJob)
        .where(
            AIJob.id == job_id,
            AIJob.status == _PROCESSING,
            AIJob.external_id == external_id,
        )
        .values(
            gpu_seconds=event.metrics.gpu_seconds,
            gpu_cost_usd=None if cost is None else Decimal(str(round(cost, 4))),
        )
        .execution_options(synchronize_session=False)
    )


async def _job_result(db: AsyncSession, job: AIJob, event: GpuEvent) -> dict[str, Any]:
    """The ``GpuJobResult`` of a completed event. Every output key must be one of the job's outputs."""
    outputs = dict(event.result.outputs) if event.result else {}
    if outputs:
        prefix = (
            await db.execute(select(Tour.storage_prefix).where(Tour.id == job.tour_id))
        ).scalar_one_or_none()
        try:
            names = {item.name for item in parse_gpu_payload(job.payload).outputs}
        except NonRetryableJobError as exc:
            raise _InvalidGpuResult(str(exc)) from exc
        for name, key in outputs.items():
            if name not in names or not prefix or key != keys.job_key(prefix, job.id, name):
                raise _InvalidGpuResult(f"output {name!r} is not an output of this job")
    return {
        "outputs": outputs,
        "metrics": event.metrics.model_dump() if event.metrics else {},
        "data": dict(event.result.data) if event.result else {},
    }


async def _fail_external(
    db: AsyncSession,
    job_id: str,
    external_id: str,
    message: str,
    *,
    retryable: bool,
    event: GpuEvent | None = None,
) -> AIJob | None:
    if event is not None:
        await _store_metrics(db, job_id, external_id, event)
    return await fail_job(
        db, job_id, None, message[:MAX_ERROR_CHARS], retryable=retryable, external_id=external_id
    )


@dataclass(frozen=True)
class GpuEventOutcome:
    """What ``apply_gpu_event`` did. ``applied`` is false when the event changed nothing."""

    job_id: str
    status: str
    applied: bool


async def _outcome(db: AsyncSession, job_id: str, applied: bool) -> GpuEventOutcome:
    """Read the job status after the write. A rollback expires ORM rows, so read it again."""
    status = (await db.execute(select(AIJob.status).where(AIJob.id == job_id))).scalar_one()
    await db.rollback()
    return GpuEventOutcome(job_id=job_id, status=str(status), applied=applied)


async def apply_gpu_event(db: AsyncSession, event: GpuEvent) -> GpuEventOutcome:
    """Write one GPU event and commit. Returns the job id, its status and whether the event changed it.

    - A final row ignores the event (``applied=False``), so a duplicate event
      changes nothing and an event cannot revive a cancelled job. A ``pending``
      row (a retry cleared ``external_id``) ignores it too.
    - The event ``external_id`` must equal the stored one. A null event id
      needs a stored id. Otherwise ``GpuEventMismatchError`` (409).
    - ``progress`` raises the progress. ``completed`` stores the GPU time and
      cost, runs the completion hook and completes the job; a result with an
      output that is not the job's fails the job without retry. ``failed``
      stores the cost and fails the job (retry when ``error.retryable``).

    The job has no worker id while it waits, so ``complete_job`` and
    ``fail_job`` get ``worker_id=None`` and the stored ``external_id``.
    """
    job = (
        await db.execute(
            select(AIJob)
            .where(AIJob.id == event.job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        await db.rollback()
        raise GpuJobNotFoundError()
    if job.queue != AIJobQueue.gpu:
        await db.rollback()
        raise GpuEventMismatchError(detail="The AI job is not a GPU job")
    # Read the fields before a rollback: a rollback expires the row.
    job_id, status, stored = job.id, job.status, job.external_id
    if status in TERMINAL_JOB_STATUSES or status == _PENDING:
        await db.rollback()
        logger.info("GPU event %s for job %s ignored (job is %s)", event.event, job_id, status)
        return GpuEventOutcome(job_id=job_id, status=status, applied=False)
    if stored is None or (event.external_id is not None and event.external_id != stored):
        await db.rollback()
        raise GpuEventMismatchError()

    if event.event == "progress":
        job.progress = max(job.progress or 0, event.progress)
        await db.commit()
        return GpuEventOutcome(job_id=job_id, status=status, applied=True)

    if event.event == "failed":
        error = event.error
        assert error is not None  # GpuEvent validation
        failed = await _fail_external(
            db,
            job_id,
            stored,
            f"{error.code}: {error.message}",
            retryable=error.retryable,
            event=event,
        )
        return await _outcome(db, job_id, failed is not None)

    # A hook error raises (HTTP 500 at the webhook): the GPU worker sends the
    # event again, and the sweep polls the job again.
    try:
        result = await _job_result(db, job, event)
        if (job.payload or {}).get("params", {}).get("build_version") == 1:
            from app.services.tour_ai.builds import materialize, validate_output_objects

            # Release the read transaction before network I/O. A cancellation,
            # duplicate completion or redispatch can win while the probes run.
            payload = job.payload or {}
            identity = (job.user_id, job.tour_id, job.job_type, job.attempts)
            await db.rollback()
            await validate_output_objects(payload, result)
            current = await db.scalar(
                select(AIJob)
                .where(AIJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if current is None:
                await db.rollback()
                raise GpuJobNotFoundError()
            if (
                current.status != _PROCESSING
                or current.queue != AIJobQueue.gpu
                or current.external_id != stored
                or (current.user_id, current.tour_id, current.job_type, current.attempts)
                != identity
                or current.payload != payload
            ):
                return await _outcome(db, job_id, False)
            job = current
            await materialize(db, job, result)
        hook = GPU_COMPLETION_HOOKS.get(job.job_type)
        if hook is not None:
            try:
                await hook(db, job, event)
            except ValueError as exc:
                raise _CompletionHookError(f"completion hook of {job.job_type}: {exc}") from exc
        await _store_metrics(db, job_id, stored, event)
        completed = await complete_job(db, job_id, None, result, external_id=stored)
    except ValueError as exc:
        # complete_job rolled back (or nothing was written yet): fail the job
        # once. The same output fails again on a retry.
        await db.rollback()
        failed = await _fail_external(
            db, job_id, stored, f"invalid result: {exc}", retryable=False, event=event
        )
        return await _outcome(db, job_id, failed is not None)
    return await _outcome(db, job_id, completed is not None)


async def _cancel_quietly(backend: GpuBackend, external_id: str) -> None:
    try:
        await backend.cancel(external_id)
    except Exception:
        logger.warning("GPU sweep: cancel of %s failed", external_id, exc_info=True)


async def sweep_gpu_jobs(
    db: AsyncSession, backend: GpuBackend | None, *, now: datetime | None = None
) -> int:
    """Poll the waiting GPU rows that the webhook did not end. Returns the rows changed.

    It reads ``processing`` gpu rows with an ``external_id`` that are past
    their deadline (``lease_until``) or did not change for ``GPU_POLL_STALE_S``.
    It holds no row lock while it polls.

    - A final event from the backend: ``apply_gpu_event``.
    - Past the deadline, still queued or running: cancel (best effort) and fail
      with ``"GPU timeout"``, without retry (a retry would run as long again).
    - Past the deadline, failed or unknown without an event: fail with
      retry (``"GPU job lost"``).
    - Past the deadline and the poll fails: cancel (best effort) and fail with
      ``"GPU timeout: …"``, without retry. Before the deadline a poll error
      skips the row until the next tick.
    - An event that cannot be applied (another external job, a hook error) is
      logged and counts as no event, so the row still times out.
    - ``backend`` is ``None`` (GPU not configured): rows past the deadline fail
      without retry, so no row waits for ever and the credits are refunded.

    An error on one row never stops the batch.
    """
    if now is None:
        now = (await db.execute(select(func.now()))).scalar_one()
    rows = (
        await db.execute(
            select(AIJob.id, AIJob.external_id, AIJob.lease_until)
            .where(
                AIJob.status == _PROCESSING,
                AIJob.queue == AIJobQueue.gpu,
                AIJob.external_id.is_not(None),
                or_(
                    AIJob.lease_until < now,
                    AIJob.updated_at < now - timedelta(seconds=GPU_POLL_STALE_S),
                ),
            )
            .order_by(AIJob.lease_until.asc().nulls_first())
            .limit(SWEEP_BATCH_SIZE)
        )
    ).all()
    await db.rollback()  # end the read; no transaction stays open during the polls

    changed = 0
    for job_id, external_id, lease_until in rows:
        try:
            changed += await _sweep_row(db, backend, job_id, external_id, lease_until, now)
        except Exception:
            await db.rollback()
            logger.warning("GPU sweep: job %s failed", job_id, exc_info=True)
    return changed


async def _sweep_row(
    db: AsyncSession,
    backend: GpuBackend | None,
    job_id: str,
    external_id: str,
    lease_until: datetime | None,
    now: datetime,
) -> int:
    """One row of ``sweep_gpu_jobs``. Returns 1 when it changed the row, else 0."""
    expired = lease_until is None or lease_until < now
    if backend is None:
        if expired:
            failed = await _fail_external(
                db,
                job_id,
                external_id,
                "GPU timeout: no GPU backend is configured",
                retryable=False,
            )
            return int(failed is not None)
        return 0
    try:
        status = await backend.poll(external_id)
    except Exception:
        logger.warning("GPU sweep: poll of %s (job %s) failed", external_id, job_id, exc_info=True)
        if expired:
            await _cancel_quietly(backend, external_id)
            failed = await _fail_external(
                db,
                job_id,
                external_id,
                "GPU timeout: the GPU backend did not answer",
                retryable=False,
            )
            return int(failed is not None)
        return 0
    event = status.event
    if event is not None and event.event in ("completed", "failed") and event.job_id == job_id:
        try:
            return int((await apply_gpu_event(db, event)).applied)
        except (GpuEventMismatchError, GpuJobNotFoundError):
            logger.warning("GPU sweep: event of %s does not match job %s", external_id, job_id)
        except Exception:
            await db.rollback()
            logger.warning(
                "GPU sweep: event of %s (job %s) failed", external_id, job_id, exc_info=True
            )
    if not expired:
        return 0
    if status.state in ("queued", "running"):
        await _cancel_quietly(backend, external_id)
        failed = await _fail_external(db, job_id, external_id, "GPU timeout", retryable=False)
    else:
        failed = await _fail_external(
            db,
            job_id,
            external_id,
            f"GPU job lost (backend state {status.state})",
            retryable=True,
        )
    return int(failed is not None)
