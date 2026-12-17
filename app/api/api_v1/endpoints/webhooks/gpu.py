"""GPU worker webhook: ``POST /api/v1/webhooks/gpu/events``.

The GPU worker (``workers/gpu``) sends ``tours360.gpu-event/1`` events here.
The route has no Bearer auth. It reads the raw body and checks the
``X-Tours-GPU-Signature`` header (HMAC-SHA256 with ``GPU_WEBHOOK_SECRET``, at
most 300 s old) before it parses the body, so an unsigned body never gets a
validation answer.

- Empty secret: 503 ``GPU_WEBHOOK_DISABLED``.
- Missing, wrong or stale signature: 401 ``GPU_SIGNATURE_INVALID``.
- Unknown job: 404 ``GPU_JOB_NOT_FOUND``.
- An ``external_id`` that is not the stored one: 409 ``GPU_EVENT_MISMATCH``.
  The worker retries a 409, because an event can arrive before the API has
  stored the external id.
- A final job ignores the event: 200 with ``applied: false``.

Per-IP limit: 600 calls a minute.
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.core.exceptions import RateLimitException
from app.core.logging import get_logger
from app.middleware.rate_limit import EndpointRateLimiter
from app.models.enums import AIJobStatus
from app.schemas.tour import GpuEventAck
from app.services.compute.contract import SIGNATURE_HEADER, GpuEvent, verify_signature
from app.services.compute.gpu import (
    GpuSignatureInvalidError,
    GpuWebhookDisabledError,
    apply_gpu_event,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/webhooks/gpu", tags=["webhooks"])

_gpu_webhook_limiter = EndpointRateLimiter(calls=600, period=60)

_EVENT_BODY = {
    "required": True,
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/GpuEvent"}}},
}


@router.post(
    "/events",
    response_model=GpuEventAck,
    status_code=status.HTTP_200_OK,
    summary="GPU worker webhook: apply a signed GPU job event",
    responses={
        401: {"description": "Missing, wrong or stale signature (GPU_SIGNATURE_INVALID)."},
        404: {"description": "Unknown job (GPU_JOB_NOT_FOUND)."},
        409: {"description": "The event is not for the stored external job (GPU_EVENT_MISMATCH)."},
        422: {"description": "The signed body is not a valid tours360.gpu-event/1."},
        429: {"description": "More than 600 calls a minute from one IP."},
        503: {"description": "GPU_WEBHOOK_SECRET is not set (GPU_WEBHOOK_DISABLED)."},
    },
    openapi_extra={"requestBody": _EVENT_BODY},
)
async def gpu_event_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> GpuEventAck:
    """Apply one ``tours360.gpu-event/1`` event of the GPU worker.

    Headers:
        X-Tours-GPU-Signature: ``t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>``.
    """
    client_id = _gpu_webhook_limiter.get_client_id(request)
    endpoint = f"{request.method}:{request.url.path}"
    if not await _gpu_webhook_limiter.check_rate_limit(client_id, endpoint):
        raise RateLimitException(detail="Too many requests; please slow down")

    secret = settings.GPU_WEBHOOK_SECRET
    if not secret:
        raise GpuWebhookDisabledError()

    raw_body = await request.body()
    header = request.headers.get(SIGNATURE_HEADER)
    if not verify_signature(secret, raw_body, header, now=int(time.time())):
        logger.warning("GPU webhook: refused an event with a bad or stale signature")
        raise GpuSignatureInvalidError()

    try:
        event = GpuEvent.model_validate_json(raw_body)
    except ValidationError as exc:
        errors = [
            {**error, "loc": ("body", *error["loc"])}
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        ]
        raise RequestValidationError(errors) from exc

    outcome = await apply_gpu_event(db, event)
    return GpuEventAck(
        job_id=outcome.job_id, status=AIJobStatus(outcome.status), applied=outcome.applied
    )
