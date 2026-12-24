"""WebSocket frames for AI job progress and user notifications.

Frames are the typed models in ``app.schemas.realtime``.

Tour AI jobs end in the worker process, which has no sockets. The routes
``/ws/jobs/{job_id}`` and ``/ws/user`` therefore read the ``ai_jobs`` rows on a
timer and build their frames with ``job_frame``, ``job_completed_notification``
and ``job_failed_notification``.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from app.schemas.realtime import (
    JobUpdateData,
    JobUpdateFrame,
    UserNotificationFrame,
    UserNotificationPayload,
)


def job_frame(job_id: str, data: dict[str, Any]) -> JobUpdateFrame:
    """Build the job frame from the state dict used by the job pipeline.

    Keys: ``status``, ``progress``, ``error_message``, ``result``. Missing keys are null.
    """
    progress = data.get("progress")
    return JobUpdateFrame(
        job_id=job_id,
        data=JobUpdateData(
            status=str(data.get("status") or ""),
            progress=int(progress) if progress is not None else None,
            error_message=data.get("error_message"),
            result=data.get("result"),
        ),
    )


JOB_COMPLETED_TITLE = "Processing complete"
JOB_COMPLETED_MESSAGE = "Your tour job has finished."
JOB_FAILED_TITLE = "Processing failed"
# ``message`` is a required string; a failed row can have no error message.
JOB_FAILED_FALLBACK_MESSAGE = "Your tour job failed."


def job_completed_notification(job_id: str, completed_at: datetime) -> dict[str, Any]:
    """The ``notification`` data for a job that completed."""
    return {
        "id": job_id,
        "type": "job_completed",
        "title": JOB_COMPLETED_TITLE,
        "message": JOB_COMPLETED_MESSAGE,
        "created_at": completed_at,
    }


def job_failed_notification(
    job_id: str, error_message: str | None, completed_at: datetime
) -> dict[str, Any]:
    """The ``notification`` data for a job that failed."""
    return {
        "id": job_id,
        "type": "job_failed",
        "title": JOB_FAILED_TITLE,
        "message": error_message or JOB_FAILED_FALLBACK_MESSAGE,
        "created_at": completed_at,
    }


def user_notification_frame(notification: Mapping[str, Any]) -> UserNotificationFrame:
    """Build the ``notification`` frame. ``notification`` holds id, type, title, message, created_at."""
    return UserNotificationFrame(data=UserNotificationPayload.model_validate(dict(notification)))
