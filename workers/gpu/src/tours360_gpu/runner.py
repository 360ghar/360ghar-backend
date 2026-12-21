"""Run one GPU job and send its events to the API.

``run_job`` checks the job limits again, runs the handler of the job type and
returns the final event (``completed`` or ``failed``). It does not raise for a
job failure. ``post_event`` signs the event body and sends it to the callback
URL, with retries.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

import httpx

from tours360_gpu.contract import (
    EVENT_SCHEMA,
    SIGNATURE_HEADER,
    GpuError,
    GpuErrorCode,
    GpuEvent,
    GpuJobRequest,
    GpuMetrics,
    GpuResult,
    find_limit_violation,
)
from tours360_gpu.handlers import HANDLERS, Handler, JobFailure
from tours360_gpu.signing import sign_body

logger = logging.getLogger(__name__)

# post_event waits these times before each retry (3 retries after the first try).
RETRY_DELAYS_S = (2.0, 4.0, 8.0)
# A 409 can come when the event arrives before the API has stored the external
# id of the job. A 5xx is a server fault. Other answers are final.
RETRY_STATUS = frozenset({409, 500, 502, 503, 504})
MAX_MESSAGE_CHARS = 2000


def _now() -> datetime:
    return datetime.now(UTC)


def make_event(
    request: GpuJobRequest,
    event: str,
    *,
    external_id: str | None,
    progress: int,
    result: GpuResult | None = None,
    error: GpuError | None = None,
    metrics: GpuMetrics | None = None,
) -> GpuEvent:
    return GpuEvent.model_validate(
        {
            "schema": EVENT_SCHEMA,
            "job_id": request.job_id,
            "external_id": external_id,
            "event": event,
            "progress": progress,
            "result": result,
            "error": error,
            "metrics": metrics,
            "sent_at": _now(),
        }
    )


def failed_event(
    request: GpuJobRequest,
    code: GpuErrorCode,
    message: str,
    *,
    retryable: bool,
    external_id: str | None = None,
    metrics: GpuMetrics | None = None,
) -> GpuEvent:
    error = GpuError(code=code, message=message[:MAX_MESSAGE_CHARS], retryable=retryable)
    return make_event(
        request, "failed", external_id=external_id, progress=0, error=error, metrics=metrics
    )


def run_job(
    request: GpuJobRequest,
    *,
    external_id: str | None = None,
    gpu_type: str | None = None,
    on_progress: Callable[[GpuEvent], None] | None = None,
    handlers: dict[str, Handler] | None = None,
) -> GpuEvent:
    """Run the job and return its final event. Never raises for a job failure.

    - A broken limit gives ``limit_exceeded`` (not retryable).
    - ``JobFailure`` (and ``NotImplementedJob``) gives its own code.
    - Any other exception gives ``internal`` (retryable).
    """
    violation = find_limit_violation(
        request.job_type,
        request.params,
        [item.size_bytes for item in request.inputs],
        request.limits,
    )
    if violation is not None:
        return failed_event(
            request,
            "limit_exceeded",
            violation.message,
            retryable=False,
            external_id=external_id,
        )

    table = HANDLERS if handlers is None else handlers
    handler = table.get(request.job_type)
    if handler is None:
        return failed_event(
            request,
            "not_implemented",
            f"No handler for the GPU job type {request.job_type!r}.",
            retryable=False,
            external_id=external_id,
        )

    def report(progress: int) -> None:
        if on_progress is None:
            return
        value = max(0, min(99, int(progress)))
        event = make_event(request, "progress", external_id=external_id, progress=value)
        try:
            on_progress(event)
        except Exception:  # noqa: BLE001 - progress is best effort; the final event and the sweep end the job
            logger.warning("GPU job %s: progress %s not sent", request.job_id, value, exc_info=True)

    started = time.monotonic()

    def metrics() -> GpuMetrics:
        return GpuMetrics(gpu_seconds=round(time.monotonic() - started, 3), gpu_type=gpu_type)

    try:
        result = handler(request, report)
    except JobFailure as exc:
        return failed_event(
            request,
            exc.code,
            exc.message,
            retryable=exc.retryable,
            external_id=external_id,
            metrics=metrics(),
        )
    except Exception as exc:  # noqa: BLE001 - every failure becomes an event
        logger.exception("GPU job %s failed", request.job_id)
        return failed_event(
            request,
            "internal",
            f"{type(exc).__name__}: {exc}",
            retryable=True,
            external_id=external_id,
            metrics=metrics(),
        )
    return make_event(
        request,
        "completed",
        external_id=external_id,
        progress=100,
        result=result,
        metrics=metrics(),
    )


def event_body(event: GpuEvent) -> bytes:
    """The exact bytes that ``post_event`` signs and sends."""
    return event.model_dump_json(by_alias=True).encode("utf-8")


def post_event(
    event: GpuEvent,
    url: str,
    secret: str,
    *,
    client: httpx.Client,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> httpx.Response:
    """Sign the event and POST it to ``url``. Returns the last response.

    It retries after 2, 4 and 8 s on 409, on 5xx and on a transport error. Each
    try signs again with the current time. The last transport error is raised.
    """
    body = event_body(event)
    tries = len(RETRY_DELAYS_S) + 1
    for attempt in range(tries):
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign_body(secret, body, timestamp=int(clock())),
        }
        try:
            response = client.post(url, content=body, headers=headers)
        except httpx.TransportError:
            if attempt == tries - 1:
                raise
            logger.warning("GPU event for job %s: transport error; retrying", event.job_id)
        else:
            if response.status_code not in RETRY_STATUS or attempt == tries - 1:
                return response
            logger.warning(
                "GPU event for job %s: HTTP %d; retrying", event.job_id, response.status_code
            )
        sleep(RETRY_DELAYS_S[attempt])
    raise AssertionError("unreachable")  # pragma: no cover
