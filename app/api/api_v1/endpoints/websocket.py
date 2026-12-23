"""WebSocket endpoints for AI job progress and user notifications.

The token is not in the URL. The server accepts the socket, then waits for one
``auth`` frame (see ``app.schemas.realtime``). Close codes: 4001 for a missing
or invalid token, 4004 for a job the caller cannot see.

Tour AI jobs run in the worker process (``python -m app.worker``), which has no
sockets. Both routes therefore read ``ai_jobs`` rows on a timer, with a new
short session for each read, so they work with more than one API replica:

- ``/ws/jobs/{job_id}`` reads the job every ``JOB_POLL_INTERVAL_S`` and sends a
  ``job_update`` frame when its status, progress, error or result changed.
- ``/ws/user`` reads the caller's jobs that ended (``completed`` or ``failed``)
  every ``USER_JOB_POLL_INTERVAL_S`` and sends one ``notification`` per job.

NOTE: Active WebSocket connections keep the server alive because the
underlying TCP connection generates outbound ACK packets. Railway's
serverless idle detection monitors outbound traffic, so any active
WebSocket session will prevent scale-to-zero. This is expected —
clients maintaining real-time connections need the server running.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Collection, MutableMapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from typing import Any, NamedTuple, TypeAlias

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import verify_supabase_token
from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.core.websocket import (
    job_completed_notification,
    job_failed_notification,
    job_frame,
    manager,
    user_notification_frame,
)
from app.models.enums import AIJobStatus
from app.models.tours import AIJob
from app.schemas.realtime import (
    WS_CLOSE_NOT_FOUND,
    WS_CLOSE_UNAUTHORIZED,
    ClientAuthFrame,
    ControlFrame,
)
from app.services import tour_ai
from app.services.tour.delivery import owner_job_result
from app.services.tour_ai.jobs import SYSTEM_JOB_TYPES, TERMINAL_JOB_STATUSES
from app.services.user import get_or_create_user_from_supabase

router = APIRouter()
logger = get_logger(__name__)

# Send a heartbeat after this many seconds without a frame to the client.
HEARTBEAT_INTERVAL: float = 30
# Time allowed between accept and the auth frame
AUTH_TIMEOUT_SECONDS = 10.0
# /ws/jobs/{job_id}: seconds between two reads of the job row.
JOB_POLL_INTERVAL_S = 1.0
# /ws/user: seconds between two reads of the caller's finished jobs.
USER_JOB_POLL_INTERVAL_S = 5.0
# /ws/user: the most notices that one read sends. The next read sends the rest.
USER_JOB_NOTICE_LIMIT = 20
# /ws/user: each read looks this many seconds before the newest notice sent.
# ``completed_at`` is set before the commit, so a job can become visible after
# a newer one. Ids already sent are excluded, so the overlap sends no repeat.
USER_JOB_OVERLAP_S = 30.0

SessionFactory: TypeAlias = Callable[[], AbstractAsyncContextManager[AsyncSession]]
# Both poll loops open a new short session from this factory for each read.
# Tests that need real commits set it to their own factory.
_poll_session_factory: SessionFactory = AsyncSessionLocal

# (status, progress, error_message, result): a frame is sent when this changes.
JobState: TypeAlias = tuple[str, int | None, str | None, dict[str, Any] | None]
# A poll returns the frames to send and whether to keep polling.
PollFn: TypeAlias = Callable[[], Awaitable[tuple[list[str], bool]]]


class FinishedJob(NamedTuple):
    """A job row that ``/ws/user`` reports."""

    id: str
    status: str
    error_message: str | None
    completed_at: datetime


async def resolve_websocket_user_id(token: str, db: AsyncSession) -> int | None:
    """
    Verify Supabase access token and resolve the local user id.

    Args:
        token: JWT access token

    Returns:
        Local user ID if valid, None otherwise
    """
    try:
        supabase_user_data = await verify_supabase_token(token)
        if supabase_user_data is None:
            return None

        user = await get_or_create_user_from_supabase(db, supabase_user_data)
        if not user or getattr(user, "id", None) is None:
            return None

        return int(user.id)
    except Exception as e:
        logger.warning("Token verification failed: %s", e, exc_info=True)
        return None


async def _read_auth_token(websocket: WebSocket) -> str | None:
    """Read the first frame after accept. Returns the token, or None when the frame is missing or invalid.

    A binary frame, a timeout and a disconnect are not valid auth frames.
    """
    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=AUTH_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, WebSocketDisconnect):
        return None
    raw = message.get("text")
    if raw is None:
        return None
    try:
        return ClientAuthFrame.model_validate_json(raw).token
    except (ValidationError, ValueError):
        return None


async def _authenticate(websocket: WebSocket) -> int | None:
    """Read the auth frame and resolve the user. None means the caller must close with 4001."""
    token = await _read_auth_token(websocket)
    if token is None:
        return None
    # A WebSocket lives for minutes and is not a request dependency, so the
    # session is opened and closed here. ``async for db in get_db(): return``
    # abandoned the generator and left the session (and its pooler slot) to GC.
    async with AsyncSessionLocal() as db:
        user_id = await resolve_websocket_user_id(token, db)
        if user_id is not None:
            # ``get_or_create_user_from_supabase`` flushes, it does not commit.
            await db.commit()
        return user_id


async def _close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:
        logger.debug("WebSocket close failed (code %s)", code, exc_info=True)


async def _send(websocket: WebSocket, text: str, label: str) -> bool:
    """Send one text frame. False when the socket is gone."""
    try:
        await websocket.send_text(text)
    except Exception:
        logger.debug("WebSocket send failed for %s; closing", label, exc_info=True)
        return False
    return True


async def _serve_polling(
    websocket: WebSocket,
    *,
    label: str,
    interval_s: float,
    poll: PollFn,
    polling: bool = True,
) -> None:
    """Answer ``ping``, call ``poll`` on a fixed timer, and send heartbeats.

    The timer uses deadlines, so a client that sends often does not delay the
    reads. A heartbeat goes out after ``HEARTBEAT_INTERVAL`` seconds without a
    frame. The loop ends when the client leaves (``WebSocketDisconnect``) or a
    send fails. ``poll`` returns the frames to send and False to stop polling;
    the socket then stays open and keeps answering pings.
    """
    loop = asyncio.get_running_loop()
    next_poll = loop.time() + interval_s
    last_frame = loop.time()
    while True:
        deadline = min(next_poll if polling else math.inf, last_frame + HEARTBEAT_INTERVAL)
        try:
            message: MutableMapping[str, Any] | None = await asyncio.wait_for(
                websocket.receive(), timeout=max(0.0, deadline - loop.time())
            )
        except TimeoutError:
            message = None
        if message is not None:
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message.get("code", 1000))
            # Binary frames are ignored. Only a text ping gets a reply.
            if message.get("text") == "ping":
                if not await _send(websocket, "pong", label):
                    return
                last_frame = loop.time()
            continue
        if polling and loop.time() >= next_poll:
            frames, polling = await poll()
            next_poll = loop.time() + interval_s
            for frame in frames:
                if not await _send(websocket, frame, label):
                    return
                last_frame = loop.time()
        if loop.time() - last_frame >= HEARTBEAT_INTERVAL:
            if not await _send(websocket, ControlFrame(type="heartbeat").model_dump_json(), label):
                return
            last_frame = loop.time()


# ---------------------------------------------------------------------------
# /ws/jobs/{job_id}
# ---------------------------------------------------------------------------


class _JobGone(Exception):
    """The job no longer exists, or the caller cannot see it."""


async def _read_job_state(job_id: str, user_id: int) -> JobState:
    """Read the job row in a new session. Raises ``_JobGone`` when it is not found."""
    async with _poll_session_factory() as db:
        try:
            job = await tour_ai.get_ai_job(db, job_id, user_id)
        except HTTPException as exc:
            raise _JobGone(job_id) from exc
        return (job.status, job.progress, job.error_message, owner_job_result(job))


def _job_state_frame(job_id: str, state: JobState) -> str:
    status, progress, error_message, result = state
    return job_frame(
        job_id,
        {"status": status, "progress": progress, "error_message": error_message, "result": result},
    ).model_dump_json()


async def _serve_job(
    websocket: WebSocket, job_id: str, user_id: int, *, last_state: JobState | None = None
) -> None:
    """Poll one job row and send a ``job_update`` frame for each change.

    ``last_state`` is the state that the client already has (the snapshot).
    Polling stops after a final state (completed, failed or cancelled); the
    socket stays open until the client leaves. When the job disappears, the
    socket closes with 4004. A failed read is logged and tried again on the
    next tick.
    """
    label = f"job {job_id}"
    sent: list[JobState | None] = [last_state]

    async def poll() -> tuple[list[str], bool]:
        try:
            state = await _read_job_state(job_id, user_id)
        except _JobGone:
            raise
        except Exception:
            logger.warning("Job poll failed for %s; trying again", label, exc_info=True)
            return [], True
        if state == sent[0]:
            return [], True
        sent[0] = state
        return [_job_state_frame(job_id, state)], state[0] not in TERMINAL_JOB_STATUSES

    polling = last_state is None or last_state[0] not in TERMINAL_JOB_STATUSES
    try:
        await _serve_polling(
            websocket, label=label, interval_s=JOB_POLL_INTERVAL_S, poll=poll, polling=polling
        )
    except _JobGone:
        await _close(websocket, WS_CLOSE_NOT_FOUND, "Job not found or not authorized")


@router.websocket("/ws/jobs/{job_id}")
async def websocket_job_updates(websocket: WebSocket, job_id: str):
    """AI job progress. Frames: ``job_update`` (data: status, progress, error_message, result), ``heartbeat``.

    First frame from the client: ``{"type": "auth", "token": "<JWT>"}``. The
    first server frame is the job state. Later frames come from a read of the
    job row every ``JOB_POLL_INTERVAL_S`` seconds, only when the state changed.
    """
    await websocket.accept()
    user_id = await _authenticate(websocket)
    if user_id is None:
        await _close(websocket, WS_CLOSE_UNAUTHORIZED, "Invalid or expired token")
        return

    try:
        try:
            state = await _read_job_state(job_id, user_id)
        except _JobGone:
            await _close(websocket, WS_CLOSE_NOT_FOUND, "Job not found or not authorized")
            return
        await websocket.send_text(_job_state_frame(job_id, state))
        await _serve_job(websocket, job_id, user_id, last_state=state)
    except WebSocketDisconnect:
        logger.debug("WebSocket disconnected for job %s", job_id)
    except Exception as e:
        logger.error("WebSocket error for job %s: %s", job_id, e, exc_info=True)


# ---------------------------------------------------------------------------
# /ws/user
# ---------------------------------------------------------------------------

_NOTIFIED_STATUSES = (AIJobStatus.completed.value, AIJobStatus.failed.value)


async def _db_now() -> datetime:
    """The database clock. ``completed_at`` uses the same clock."""
    async with _poll_session_factory() as db:
        return (await db.execute(select(func.now()))).scalar_one()


async def _read_finished_jobs(
    user_id: int, *, after: datetime, exclude_ids: Collection[str], limit: int
) -> Sequence[FinishedJob]:
    """The caller's ``completed`` and ``failed`` jobs with ``completed_at > after``, oldest first.

    Cancelled jobs are left out: the user cancelled them. System jobs
    (``SYSTEM_JOB_TYPES``, for example the media purge after a tour delete) are
    left out: the user did not ask for them. Uses the index on ``ai_jobs.user_id``.
    """
    query = (
        select(AIJob.id, AIJob.status, AIJob.error_message, AIJob.completed_at)
        .where(
            AIJob.user_id == user_id,
            AIJob.status.in_(_NOTIFIED_STATUSES),
            AIJob.completed_at > after,
            AIJob.job_type.not_in(sorted(SYSTEM_JOB_TYPES)),
        )
        .order_by(AIJob.completed_at, AIJob.id)
        .limit(limit)
    )
    if exclude_ids:
        query = query.where(AIJob.id.not_in(list(exclude_ids)))
    async with _poll_session_factory() as db:
        rows = (await db.execute(query)).all()
    return [FinishedJob(row[0], row[1], row[2], row[3]) for row in rows]


def _job_notice_frame(job: FinishedJob) -> str:
    if job.status == AIJobStatus.completed.value:
        notification = job_completed_notification(job.id, job.completed_at)
    else:
        notification = job_failed_notification(job.id, job.error_message, job.completed_at)
    return user_notification_frame(notification).model_dump_json()


async def _serve_user(websocket: WebSocket, user_id: int) -> None:
    """Send a ``notification`` for each of the caller's jobs that ends after the connect.

    Reads every ``USER_JOB_POLL_INTERVAL_S`` seconds. There is no backlog: a
    job that ended before the connect is not sent. A failed read is logged and
    tried again on the next tick.
    """
    label = f"user {user_id}"
    try:
        since = await _db_now()
    except Exception:
        logger.warning("Cannot read the database clock for %s; using this host", label)
        since = utc_now()
    sent: dict[str, datetime] = {}  # job id -> completed_at of the notices sent
    floor = [since]

    async def poll() -> tuple[list[str], bool]:
        try:
            jobs = await _read_finished_jobs(
                user_id, after=floor[0], exclude_ids=list(sent), limit=USER_JOB_NOTICE_LIMIT
            )
        except Exception:
            logger.warning("Job notice poll failed for %s; trying again", label, exc_info=True)
            return [], True
        frames: list[str] = []
        for job in jobs:
            if job.id in sent:
                continue
            frames.append(_job_notice_frame(job))
            sent[job.id] = job.completed_at
        if sent:
            newest = max(sent.values())
            floor[0] = max(since, newest - timedelta(seconds=USER_JOB_OVERLAP_S))
            for job_id in [key for key, at in sent.items() if at <= floor[0]]:
                del sent[job_id]  # older than the window: the query cannot return it
        return frames, True

    await _serve_polling(websocket, label=label, interval_s=USER_JOB_POLL_INTERVAL_S, poll=poll)


@router.websocket("/ws/user")
async def websocket_user_updates(websocket: WebSocket):
    """User notifications. Frames: ``notification`` (data: id, type, title, message, created_at), ``heartbeat``.

    First frame from the client: ``{"type": "auth", "token": "<JWT>"}``. Job
    notices (``job_completed``, ``job_failed``) come from a read of the
    caller's jobs every ``USER_JOB_POLL_INTERVAL_S`` seconds. Other
    notifications that this process sends through the connection manager
    still arrive.
    """
    await websocket.accept()
    user_id = await _authenticate(websocket)
    if user_id is None:
        await _close(websocket, WS_CLOSE_UNAUTHORIZED, "Invalid or expired token")
        return

    await manager.connect_user(websocket, user_id)
    try:
        await websocket.send_text(
            ControlFrame(
                type="connected", message="Connected to user notifications"
            ).model_dump_json()
        )
        await _serve_user(websocket, user_id)
    except WebSocketDisconnect:
        logger.debug("WebSocket disconnected for user %s", user_id)
    except Exception as e:
        logger.error("WebSocket error for user %s: %s", user_id, e, exc_info=True)
    finally:
        await manager.disconnect_user(websocket, user_id)
