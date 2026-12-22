"""``POST /api/v1/webhooks/gpu/events``: the signed event webhook of the GPU worker.

The app is the full test app (``client``); the rows are committed in
``db_session`` before each call. The bodies are signed with the same code as
the GPU worker (``sign_body``).
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.utils import utc_now
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, Tour
from app.services.compute.contract import EVENT_SCHEMA, SIGNATURE_HEADER, sign_body

pytestmark = pytest.mark.asyncio

URL = "/api/v1/webhooks/gpu/events"
SECRET = "gpu-webhook-test-secret"
EXTERNAL_ID = "fc-test-external-1"


@pytest.fixture(autouse=True)
def webhook_secret(monkeypatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "GPU_WEBHOOK_SECRET", SECRET)
    with patch(
        "app.api.api_v1.endpoints.webhooks.gpu._gpu_webhook_limiter.check_rate_limit",
        new=AsyncMock(return_value=True),
    ):
        yield


async def _job(db_session, user, *, status: str = AIJobStatus.processing.value) -> tuple[str, str]:
    """A committed GPU depth job that waits for ``EXTERNAL_ID``. Returns (job id, prefix)."""
    prefix = uuid.uuid4().hex[:24]
    tour_id = str(uuid.uuid4())
    job_id = str(uuid.uuid4())
    db_session.add(
        Tour(
            id=tour_id,
            user_id=user.id,
            title="GPU Webhook Tour",
            status=TourStatus.draft,
            is_public=False,
            visibility=TourVisibility.private,
            storage_prefix=prefix,
        )
    )
    await db_session.flush()
    db_session.add(
        AIJob(
            id=job_id,
            user_id=user.id,
            tour_id=tour_id,
            job_type=AIJobType.depth.value,
            status=status,
            queue=AIJobQueue.gpu,
            payload={
                "inputs": [],
                "outputs": [{"name": "depth.exr", "content_type": "image/x-exr"}],
                "params": {},
            },
            external_id=EXTERNAL_ID,
            attempts=1,
            max_attempts=2,
            lease_until=utc_now() + timedelta(hours=1),
        )
    )
    # Commit: the route commits and rolls back on its own.
    await db_session.commit()
    return job_id, prefix


def _body(job_id: str, kind: str = "completed", **fields: Any) -> bytes:
    event: dict[str, Any] = {
        "schema": EVENT_SCHEMA,
        "job_id": job_id,
        "external_id": EXTERNAL_ID,
        "event": kind,
        "progress": 100 if kind == "completed" else 0,
        "sent_at": "2026-12-17T10:00:00Z",
    }
    event.update(fields)
    return json.dumps(event, separators=(",", ":")).encode()


async def _post(client, body: bytes, *, secret: str = SECRET, timestamp: int | None = None):
    header = sign_body(secret, body, timestamp=int(time.time()) if timestamp is None else timestamp)
    return await client.post(
        URL, content=body, headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"}
    )


async def _stored(db_session, job_id: str) -> AIJob:
    return (
        await db_session.execute(
            select(AIJob).where(AIJob.id == job_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_webhook_completes_job_and_logs_cost(client, db_session, test_user):
    job_id, prefix = await _job(db_session, test_user)
    key = f"t/{prefix}/jobs/{job_id}/depth.exr"
    body = _body(
        job_id,
        result={"outputs": {"depth.exr": key}, "data": {"max_depth_m": 7.25}},
        metrics={"gpu_seconds": 61.5, "gpu_type": "L4", "cost_usd": 0.01367},
    )

    response = await _post(client, body)

    assert response.status_code == 200, response.text
    assert response.json() == {"job_id": job_id, "status": "completed", "applied": True}
    job = await _stored(db_session, job_id)
    assert job.status == AIJobStatus.completed.value
    assert job.progress == 100
    assert job.gpu_seconds == 61.5
    assert job.gpu_cost_usd == Decimal("0.0137")
    assert job.result == {
        "outputs": {"depth.exr": key},
        "metrics": {"gpu_seconds": 61.5, "gpu_type": "L4", "cost_usd": 0.01367},
        "data": {"max_depth_m": 7.25},
    }


async def test_webhook_progress_raises_progress_only(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user)

    first = await _post(client, _body(job_id, "progress", progress=40))
    lower = await _post(client, _body(job_id, "progress", progress=10))

    assert first.json() == {"job_id": job_id, "status": "processing", "applied": True}
    assert lower.status_code == 200
    job = await _stored(db_session, job_id)
    assert (job.status, job.progress) == (AIJobStatus.processing.value, 40)


async def test_webhook_duplicate_is_noop(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user)
    body = _body(job_id, metrics={"gpu_seconds": 10.0, "cost_usd": 0.002})

    first = await _post(client, body)
    again = await _post(client, body)

    assert first.json()["applied"] is True
    assert again.status_code == 200
    assert again.json() == {"job_id": job_id, "status": "completed", "applied": False}
    job = await _stored(db_session, job_id)
    assert job.gpu_cost_usd == Decimal("0.0020")


async def test_webhook_on_cancelled_job_is_ignored(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user, status=AIJobStatus.cancelled.value)

    response = await _post(client, _body(job_id))

    assert response.status_code == 200
    assert response.json() == {"job_id": job_id, "status": "cancelled", "applied": False}
    job = await _stored(db_session, job_id)
    assert job.status == AIJobStatus.cancelled.value
    assert job.result is None


async def test_webhook_failed_event_fails_the_job(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user)
    body = _body(
        job_id,
        "failed",
        error={"code": "not_implemented", "message": "not built yet", "retryable": False},
    )

    response = await _post(client, body)

    assert response.json() == {"job_id": job_id, "status": "failed", "applied": True}
    job = await _stored(db_session, job_id)
    assert job.error_message == "not_implemented: not built yet"


async def test_webhook_bad_signature_401(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user)
    body = _body(job_id)
    now = int(time.time())

    wrong_secret = await _post(client, body, secret="another-secret")
    stale = await _post(client, body, timestamp=now - 301)
    missing = await client.post(URL, content=body, headers={"Content-Type": "application/json"})
    tampered = await client.post(
        URL,
        content=body.replace(b'"progress":100', b'"progress":99'),
        headers={SIGNATURE_HEADER: sign_body(SECRET, body, timestamp=now)},
    )

    for response in (wrong_secret, stale, missing, tampered):
        assert response.status_code == 401, response.text
        assert response.json()["error"]["code"] == "GPU_SIGNATURE_INVALID"
    assert (await _stored(db_session, job_id)).status == AIJobStatus.processing.value


async def test_webhook_non_ascii_signature_is_401_not_500(client):
    body = _body(str(uuid.uuid4()))
    for header in (f"t={int(time.time())},v1=\u00e9".encode(), "t=\u00b2,v1=00".encode()):
        response = await client.post(
            URL, content=body, headers={SIGNATURE_HEADER: header, "Content-Type": "application/json"}
        )
        assert response.status_code == 401, response.text
        assert response.json()["error"]["code"] == "GPU_SIGNATURE_INVALID"


async def test_webhook_checks_the_signature_before_the_body(client):
    unsigned = await client.post(URL, content=b"not json")
    signed = await _post(client, b"not json")

    assert unsigned.status_code == 401
    assert signed.status_code == 422


async def test_webhook_refuses_a_large_body_before_reading_it(client):
    """The body is read before the signature check, so the route has a size cap."""
    declared = await client.post(URL, content=b"x" * (256 * 1024 + 1))

    async def chunks():
        for _ in range(9):
            yield b"x" * (32 * 1024)

    chunked = await client.post(URL, content=chunks())

    for response in (declared, chunked):
        assert response.status_code == 413, response.text
        assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_webhook_disabled_without_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "GPU_WEBHOOK_SECRET", "")

    response = await _post(client, _body(str(uuid.uuid4())), secret="any-secret")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "GPU_WEBHOOK_DISABLED"


async def test_webhook_unknown_job_404(client):
    response = await _post(client, _body(str(uuid.uuid4())))

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "GPU_JOB_NOT_FOUND"


async def test_webhook_other_external_job_409(client, db_session, test_user):
    job_id, _ = await _job(db_session, test_user)

    response = await _post(client, _body(job_id, external_id="fc-some-other-run"))

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "GPU_EVENT_MISMATCH"
    assert (await _stored(db_session, job_id)).status == AIJobStatus.processing.value


async def test_webhook_rate_limit_429(client):
    with patch(
        "app.api.api_v1.endpoints.webhooks.gpu._gpu_webhook_limiter.check_rate_limit",
        new=AsyncMock(return_value=False),
    ):
        response = await _post(client, _body(str(uuid.uuid4())))

    assert response.status_code == 429
