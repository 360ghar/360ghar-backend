"""
AI Job management for tour AI operations.

Provides CRUD operations for AI processing jobs, including creation,
status updates with WebSocket broadcasting, retrieval, and cancellation.

The table ``ai_jobs`` is also a durable queue. The API enqueues a row with
``enqueue_job``. The worker (``python -m app.worker``) claims it with
``claim_next_job`` (``FOR UPDATE SKIP LOCKED``), holds a lease, sends
heartbeats, and ends it with ``complete_job``, ``fail_job``, ``release_job`` or
``mark_awaiting_external``. ``recover_expired_leases`` retries rows whose
worker stopped. Every queue time uses the database clock (``now()``).

The queue functions own the transaction: each one commits or rolls back.
Give them a session that has no pending changes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import BadRequestException, NotFoundException
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.core.websocket import manager as ws_manager
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType
from app.models.tours import AIJob
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.tour import validate_ai_result
from app.services.tour_ai.job_registry import get_job_spec

logger = get_logger(__name__)

TERMINAL_JOB_STATUSES = frozenset(
    status.value for status in (AIJobStatus.completed, AIJobStatus.failed, AIJobStatus.cancelled)
)

_PENDING = AIJobStatus.pending.value
_PROCESSING = AIJobStatus.processing.value
_COMPLETED = AIJobStatus.completed.value
_FAILED = AIJobStatus.failed.value
_CANCELLED = AIJobStatus.cancelled.value

DEFAULT_MAX_ATTEMPTS = 3
LEASE_EXPIRED_MESSAGE = "lease expired"
LEGACY_JOB_MESSAGE = "legacy job without payload"
# Rows of each kind that one recovery pass locks. The next pass takes the rest.
RECOVERY_BATCH_SIZE = 100


class AIJobCancelledError(Exception):
    """Raised inside a worker when its job was cancelled. The worker stops and writes nothing more."""


def _validate_job_update(status: str, progress: int) -> AIJobStatus:
    try:
        status_value = AIJobStatus(status)
    except ValueError as exc:
        raise BadRequestException(detail=f"Invalid AI job status: {status}") from exc
    if not 0 <= progress <= 100:
        raise BadRequestException(detail="AI job progress must be between 0 and 100")
    return status_value


async def create_ai_job(
    db: AsyncSession,
    user_id: int,
    job_type: AIJobType,
    tour_id: str | None = None,
    scene_id: str | None = None,
) -> AIJob:
    """Create a new AI processing job."""
    job = AIJob(
        id=str(uuid4()),
        user_id=user_id,
        tour_id=tour_id,
        scene_id=scene_id,
        job_type=job_type.value,
        status="pending",
        progress=0,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)
    logger.info("AI job created: %s (type: %s)", job.id, job_type.value)
    return job


async def update_job_status(
    db: AsyncSession,
    job_id: str,
    status: str,
    progress: int = 0,
    result: dict[str, Any] | None = None,
    error_message: str | None = None,
    increment_retry: bool = False,
) -> AIJob:
    """Update an AI job's status and broadcast via WebSocket.

    A cancelled job raises ``AIJobCancelledError`` so the worker stops. Any other
    terminal job ignores the write, so a late worker cannot move it out of that state.
    """
    status_value = _validate_job_update(status, progress)

    # populate_existing: the worker session keeps AIJob in its identity map, and a
    # cancel from another session must be seen on the next write. FOR UPDATE makes the
    # status check and the write atomic with cancel_ai_job, which locks the same row.
    query = (
        select(AIJob)
        .where(AIJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    db_result = await db.execute(query)
    job = db_result.scalar_one_or_none()

    if not job:
        raise NotFoundException(detail="AI job not found")

    if job.status in TERMINAL_JOB_STATUSES:
        # Nothing changes. Commit to release the row lock, so a late worker does not hold it.
        await db.commit()
        if job.status == "cancelled":
            raise AIJobCancelledError(job_id)
        logger.info("AI job %s is %s; ignoring %s update", job_id, job.status, status)
        return job

    if result and status_value == AIJobStatus.completed:
        # Completed results must match the schema for the job type (see schemas.tour).
        # Validate before any field changes, so a failure leaves the job as it was.
        result = validate_ai_result(job.job_type, result)

    job.status = status_value.value
    job.progress = progress

    if increment_retry:
        job.retry_count = (job.retry_count or 0) + 1

    if status_value == AIJobStatus.processing and not job.started_at:
        job.started_at = utc_now()

    if status_value in (AIJobStatus.completed, AIJobStatus.failed, AIJobStatus.cancelled):
        job.completed_at = utc_now()
        # A final row holds no lease, so recovery never touches it.
        job.lease_until = None
        job.locked_by = None

    if result:
        job.result = result

    if error_message:
        job.error_message = error_message

    if status_value in (AIJobStatus.failed, AIJobStatus.cancelled):
        await _on_job_terminal(db, job)

    await db.commit()
    await db.refresh(job)

    # Broadcast update via WebSocket
    try:
        ws_update = {
            "status": status_value.value,
            "progress": progress,
            "result": result,
            "error_message": error_message,
        }
        await ws_manager.send_job_update(job_id, ws_update)

        # Send completion/error notifications to user
        if status_value == AIJobStatus.completed and result:
            await ws_manager.broadcast_job_completion(job_id, job.user_id, result)
        elif status_value == AIJobStatus.failed and error_message:
            await ws_manager.broadcast_job_error(job_id, job.user_id, error_message)
    except Exception as e:
        # Don't fail the job update if WebSocket broadcast fails
        logger.warning("Failed to broadcast job update via WebSocket: %s", e)

    return job


async def get_ai_job(db: AsyncSession, job_id: str, user_id: int | None = None) -> AIJob:
    """Get an AI job by ID."""
    query = select(AIJob).where(AIJob.id == job_id)

    if user_id is not None:
        query = query.where(AIJob.user_id == user_id)

    result = await db.execute(query)
    job = result.scalar_one_or_none()

    if not job:
        raise NotFoundException(detail="AI job not found")

    return job


async def get_user_ai_jobs(
    db: AsyncSession,
    user_id: int,
    status_filter: str | None = None,
    *,
    tour_id: str | None = None,
    cursor_payload: dict | None = None,
    limit: int = 20,
    with_total: bool = False,
) -> tuple[list[AIJob], dict | None, int | None]:
    """Get a user's AI jobs with optional tour and status filters.

    The user predicate is always applied before the optional tour filter, so a
    tour identifier can never expose another user's jobs.
    """
    if cursor_payload is None:
        cursor_payload = {}

    stmt = select(AIJob).where(AIJob.user_id == user_id)

    if status_filter:
        stmt = stmt.where(AIJob.status == status_filter)
    if tour_id:
        stmt = stmt.where(AIJob.tour_id == tour_id)

    count_total: int | None = None
    if with_total:
        count_total = (
            await db.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

    predicate = keyset_filter(AIJob.created_at, AIJob.id, cursor_payload, descending=True)
    if predicate is not None:
        stmt = stmt.where(predicate)

    stmt = stmt.order_by(AIJob.created_at.desc(), AIJob.id.desc()).limit(limit + 1)
    rows = list((await db.execute(stmt)).scalars().all())

    next_pg: dict | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        next_pg = keyset_payload(keyset_sort_value(rows[-1].created_at), rows[-1].id)

    return rows, next_pg, count_total


async def cancel_ai_job(db: AsyncSession, job_id: str, user_id: int) -> bool:
    """Cancel an AI job.

    After the commit, the ``on_cancel`` hook of the job type runs when the row
    has an ``external_id`` (for example a GPU job). The hook is best effort: an
    error in it is logged and does not change the return value.
    """
    job = (
        await db.execute(
            select(AIJob)
            .where(AIJob.id == job_id, AIJob.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundException(detail="AI job not found")

    if job.status in TERMINAL_JOB_STATUSES:
        await db.rollback()  # release the row lock
        return False

    job.status = _CANCELLED
    job.completed_at = utc_now()
    job.lease_until = None
    job.locked_by = None
    await _on_job_terminal(db, job)
    await db.commit()

    logger.info("AI job cancelled: %s", job_id)

    # After the commit, so the hook holds no row lock.
    spec = get_job_spec(job.job_type)
    if spec is not None and spec.on_cancel is not None and job.external_id:
        try:
            await spec.on_cancel(job)
        except Exception:
            logger.exception("on_cancel hook failed for AI job %s", job_id)
    return True


# ---------------------------------------------------------------------------
# Durable queue
# ---------------------------------------------------------------------------


async def _on_job_terminal(db: AsyncSession, job: AIJob) -> None:
    """Run when a job reaches final ``failed`` or ``cancelled``. Called before the commit.

    No-op for now. The credit refund (Task 4 of the WS0 plan) goes here, so it
    commits in the same transaction as the status.
    """
    del db, job


def retry_delay_s(attempts: int) -> float:
    """Seconds before the next attempt: ``min(JOB_RETRY_BASE_S × 2^(attempts − 1), JOB_RETRY_MAX_S)``."""
    exponent = max(attempts, 1) - 1
    return float(min(settings.JOB_RETRY_BASE_S * 2**exponent, settings.JOB_RETRY_MAX_S))


async def enqueue_job(
    db: AsyncSession,
    *,
    user_id: int,
    job_type: AIJobType,
    tour_id: str | None = None,
    scene_id: str | None = None,
    payload: dict[str, Any] | None = None,
    input_ref: str | None = None,
    charge: bool = True,
    run_after: datetime | None = None,
) -> AIJob:
    """Insert a ``pending`` queue row and commit.

    The row stores ``payload or {}``: a new row never has a NULL payload, so
    ``payload IS NULL`` marks only legacy rows from ``create_ai_job``. The queue
    and ``max_attempts`` come from the registered ``JobSpec`` (default ``cpu``, 3).
    ``charge`` controls the credit reserve that a later task adds here, before
    the commit. It has no effect yet.
    """
    del charge
    spec = get_job_spec(job_type)
    job = AIJob(
        id=str(uuid4()),
        user_id=user_id,
        tour_id=tour_id,
        scene_id=scene_id,
        job_type=job_type.value,
        status=_PENDING,
        progress=0,
        queue=spec.queue if spec is not None else AIJobQueue.cpu,
        max_attempts=spec.max_attempts if spec is not None else DEFAULT_MAX_ATTEMPTS,
        payload=dict(payload or {}),
        input_ref=input_ref,
    )
    if run_after is not None:
        job.run_after = run_after
    db.add(job)
    await db.commit()
    await db.refresh(job)
    logger.info("AI job enqueued: %s (type: %s, queue: %s)", job.id, job.job_type, job.queue)
    return job


async def claim_next_job(
    db: AsyncSession,
    *,
    queues: Sequence[AIJobQueue],
    worker_id: str,
    lease_s: float,
) -> AIJob | None:
    """Claim the oldest due ``pending`` row of ``queues`` and commit. Returns ``None`` when none is due.

    ``SKIP LOCKED`` lets workers claim at the same time without blocking, and
    each row goes to one worker only. Rows without a payload (legacy rows) are
    never claimed; recovery fails them.
    """
    if not queues:
        return None
    row = (
        await db.execute(
            select(AIJob, func.now())
            .where(
                AIJob.status == _PENDING,
                AIJob.payload.is_not(None),
                AIJob.queue.in_(list(queues)),
                AIJob.run_after <= func.now(),
            )
            .order_by(AIJob.run_after, AIJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        await db.rollback()
        return None
    job: AIJob = row[0]
    db_now: datetime = row[1]
    job.status = _PROCESSING
    job.attempts = (job.attempts or 0) + 1
    job.locked_by = worker_id
    job.lease_until = db_now + timedelta(seconds=lease_s)
    job.heartbeat_at = db_now
    if job.started_at is None:
        job.started_at = db_now
    await db.commit()
    logger.info(
        "AI job claimed: %s (type: %s, attempt %d/%d, worker %s)",
        job.id,
        job.job_type,
        job.attempts,
        job.max_attempts,
        worker_id,
    )
    return job


async def heartbeat_job(
    db: AsyncSession,
    job_id: str,
    worker_id: str,
    *,
    lease_s: float,
    progress: int | None = None,
) -> bool:
    """Extend the lease and commit. False when the row is not ``processing`` under ``worker_id``.

    False tells the worker to stop the handler: the job was cancelled, ended,
    or recovered after a lost lease.
    """
    values: dict[str, Any] = {
        "lease_until": func.now() + timedelta(seconds=lease_s),
        "heartbeat_at": func.now(),
    }
    if progress is not None:
        values["progress"] = max(0, min(100, progress))
    updated = (
        await db.execute(
            update(AIJob)
            .where(
                AIJob.id == job_id,
                AIJob.status == _PROCESSING,
                AIJob.locked_by == worker_id,
            )
            .values(**values)
            .returning(AIJob.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    await db.commit()
    return updated is not None


async def _lock_job(db: AsyncSession, job_id: str) -> tuple[AIJob, datetime] | None:
    """Lock one row and read the database clock in the same statement."""
    row = (
        await db.execute(
            select(AIJob, func.now())
            .where(AIJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        return None
    return row[0], row[1]


def _held_by(job: AIJob, worker_id: str | None, external_id: str | None) -> bool:
    """Owner guard: the row is ``processing`` and belongs to the caller.

    With ``worker_id`` the row must be locked by that worker. Without it (an
    external job after ``mark_awaiting_external``), ``external_id`` must be set
    and equal the stored ``external_id``.
    """
    if job.status != _PROCESSING:
        return False
    if worker_id is not None:
        return job.locked_by == worker_id
    return external_id is not None and job.external_id == external_id


async def _lock_held_job(
    db: AsyncSession,
    job_id: str,
    worker_id: str | None,
    *,
    external_id: str | None = None,
    action: str,
) -> tuple[AIJob, datetime] | None:
    """Lock a row that passes the owner guard. Otherwise roll back, log and return ``None``."""
    locked = await _lock_job(db, job_id)
    if locked is None or not _held_by(locked[0], worker_id, external_id):
        await db.rollback()  # release the row lock; write nothing
        logger.warning(
            "%s: AI job %s is not processing under %s; nothing written",
            action,
            job_id,
            f"worker {worker_id}" if worker_id is not None else f"external id {external_id}",
        )
        return None
    return locked


def _clear_lease(job: AIJob) -> None:
    job.lease_until = None
    job.locked_by = None


async def _fail_row(
    db: AsyncSession,
    job: AIJob,
    message: str,
    *,
    retryable: bool,
    now: datetime,
) -> None:
    """Fail one locked row without the owner guard. Does not commit.

    A retryable failure with attempts left puts the row back to ``pending``
    with backoff. It clears ``external_id`` too, so a late event for the old
    attempt cannot end the new one. Otherwise the row becomes ``failed``.
    """
    job.error_message = message
    if retryable and job.attempts < job.max_attempts:
        delay = retry_delay_s(job.attempts)
        job.status = _PENDING
        job.progress = 0
        job.run_after = now + timedelta(seconds=delay)
        _clear_lease(job)
        job.heartbeat_at = None
        job.external_id = None
        logger.info(
            "AI job %s will retry in %.0f s (attempt %d/%d): %s",
            job.id,
            delay,
            job.attempts,
            job.max_attempts,
            message,
        )
        return
    job.status = _FAILED
    job.completed_at = now
    _clear_lease(job)
    logger.warning(
        "AI job %s failed (attempt %d/%d): %s", job.id, job.attempts, job.max_attempts, message
    )
    await _on_job_terminal(db, job)


async def complete_job(
    db: AsyncSession,
    job_id: str,
    worker_id: str | None,
    result: dict[str, Any] | None,
    *,
    external_id: str | None = None,
) -> AIJob | None:
    """Mark a held job ``completed`` and commit. ``None`` when the owner guard does not match.

    The result is validated with ``validate_ai_result`` before any change. A
    result that does not match raises ``ValueError`` and writes nothing.
    """
    locked = await _lock_held_job(
        db, job_id, worker_id, external_id=external_id, action="complete_job"
    )
    if locked is None:
        return None
    job, db_now = locked
    stored: dict[str, Any] | None = None
    if result is not None:
        try:
            stored = validate_ai_result(job.job_type, result)
        except ValueError:
            await db.rollback()
            raise
    job.status = _COMPLETED
    job.progress = 100
    job.completed_at = db_now
    if stored is not None:
        job.result = stored
    _clear_lease(job)
    await db.commit()
    logger.info("AI job completed: %s", job_id)
    return job


async def fail_job(
    db: AsyncSession,
    job_id: str,
    worker_id: str | None,
    error_message: str,
    *,
    retryable: bool,
    external_id: str | None = None,
) -> AIJob | None:
    """Fail a held job and commit. ``None`` when the owner guard does not match.

    Retryable with attempts left: ``pending`` with backoff. Otherwise: ``failed``.
    """
    locked = await _lock_held_job(db, job_id, worker_id, external_id=external_id, action="fail_job")
    if locked is None:
        return None
    job, db_now = locked
    await _fail_row(db, job, error_message, retryable=retryable, now=db_now)
    await db.commit()
    return job


async def release_job(db: AsyncSession, job_id: str, worker_id: str) -> None:
    """Give a held job back at shutdown and commit: ``pending`` now, and the attempt does not count."""
    locked = await _lock_held_job(db, job_id, worker_id, action="release_job")
    if locked is None:
        return
    job, db_now = locked
    job.status = _PENDING
    job.attempts = max(0, job.attempts - 1)
    job.run_after = db_now
    _clear_lease(job)
    job.heartbeat_at = None
    await db.commit()
    logger.info("AI job released: %s (worker %s)", job_id, worker_id)


async def mark_awaiting_external(
    db: AsyncSession,
    job_id: str,
    worker_id: str,
    *,
    external_id: str,
    deadline: datetime,
) -> None:
    """Hand a held job to an external system and commit.

    The row stays ``processing`` with ``locked_by = NULL``, so this worker no
    longer owns it. A webhook or sweep ends it with ``worker_id=None`` and the
    same ``external_id``. ``deadline`` becomes the lease end.
    """
    locked = await _lock_held_job(db, job_id, worker_id, action="mark_awaiting_external")
    if locked is None:
        return
    job, _ = locked
    job.external_id = external_id
    job.lease_until = deadline
    job.locked_by = None
    await db.commit()
    logger.info("AI job %s waits for external job %s", job_id, external_id)


async def recover_expired_leases(db: AsyncSession, *, now: datetime | None = None) -> int:
    """Recover rows whose worker stopped, and commit. Returns the number of rows changed.

    - ``processing`` rows with a payload, no ``external_id`` and an expired
      lease: retryable failure with the message ``"lease expired"``.
    - Legacy rows (payload NULL, ``pending`` or ``processing``) that did not
      change for ``JOB_STALE_PROCESSING_S``: ``failed`` with no retry and no
      attempt change. The window keeps recovery away from a row that an old API
      process still runs in memory during a rolling deploy.

    ``now`` defaults to the database clock.
    """
    if now is None:
        now = (await db.execute(select(func.now()))).scalar_one()
    expired = (
        (
            await db.execute(
                select(AIJob)
                .where(
                    AIJob.status == _PROCESSING,
                    AIJob.payload.is_not(None),
                    AIJob.external_id.is_(None),
                    AIJob.lease_until < now,
                )
                .order_by(AIJob.lease_until)
                .limit(RECOVERY_BATCH_SIZE)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for job in expired:
        logger.warning("AI job %s lost its lease (worker %s)", job.id, job.locked_by)
        await _fail_row(db, job, LEASE_EXPIRED_MESSAGE, retryable=True, now=now)

    legacy = (
        (
            await db.execute(
                select(AIJob)
                .where(
                    AIJob.payload.is_(None),
                    AIJob.status.in_([_PENDING, _PROCESSING]),
                    AIJob.updated_at < now - timedelta(seconds=settings.JOB_STALE_PROCESSING_S),
                )
                .order_by(AIJob.updated_at)
                .limit(RECOVERY_BATCH_SIZE)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    for job in legacy:
        logger.warning("AI job %s has no payload (legacy row); failing it", job.id)
        job.status = _FAILED
        job.error_message = LEGACY_JOB_MESSAGE
        job.completed_at = now
        _clear_lease(job)
        await _on_job_terminal(db, job)

    await db.commit()
    return len(expired) + len(legacy)
