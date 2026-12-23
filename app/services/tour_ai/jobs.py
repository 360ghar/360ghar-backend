"""
AI Job management for tour AI operations.

Provides CRUD operations for AI processing jobs: creation, status updates,
retrieval, and cancellation. Status updates write the row only. The WebSocket
routes (``/ws/jobs/{job_id}`` and ``/ws/user``) read the rows on a timer, so
they also see writes from the worker process.

The table ``ai_jobs`` is also a durable queue. The API enqueues a row with
``enqueue_job``. The worker (``python -m app.worker``) claims it with
``claim_next_job`` (``FOR UPDATE SKIP LOCKED``), holds a lease, sends
heartbeats, and ends it with ``complete_job``, ``fail_job``, ``release_job`` or
``mark_awaiting_external``. ``recover_expired_leases`` retries rows whose
worker stopped. Every queue time uses the database clock (``now()``).

``enqueue_job`` reserves the credits of the job in the same transaction
(``app/services/tour_credits/``). Every path that ends a job ``failed`` or
``cancelled`` calls ``_on_job_terminal``, which refunds them once and sets a
world that the job was building (``tour_worlds.job_id``) to ``failed``.

The queue functions own the transaction: each one commits or rolls back.
Give them a session that has no pending changes. ``enqueue_job`` is the one
exception: it commits (or, on a quota failure, rolls back) the caller's
pending rows together with the job.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.config import settings
from app.core.exceptions import BadRequestException, ConflictException, NotFoundException
from app.core.logging import get_logger
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, WorldStatus
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Scene
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.tour import validate_ai_result
from app.services.tour_ai.job_registry import get_job_spec
from app.services.tour_credits import credit_cost, refund_job_credits, reserve_credits

logger = get_logger(__name__)

TERMINAL_JOB_STATUSES = frozenset(
    status.value for status in (AIJobStatus.completed, AIJobStatus.failed, AIJobStatus.cancelled)
)

# Jobs that the system queues for a user, not jobs that the user asked for
# (tour_media_purge after a tour delete). The user cannot cancel them, and
# /ws/user sends no job notice for them.
SYSTEM_JOB_TYPES = frozenset({AIJobType.tour_media_purge.value})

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


class AIJobLeaseLostError(AIJobCancelledError):
    """Raised inside a handler when its worker no longer holds the job.

    Recovery gave the row to a new attempt (it is ``pending`` again, or another
    worker claimed it). The handler stops and writes nothing more, the same as
    for a cancel, so the new attempt keeps the row.
    """


# (job id, worker id) of the job that the current handler runs. The worker sets
# it around each handler (``run_as_worker``); asyncio tasks copy it, so the
# runner and the tasks that it starts see it too. ``None`` outside the worker.
_running_job: ContextVar[tuple[str, str] | None] = ContextVar("tour_running_job", default=None)


@contextmanager
def run_as_worker(job_id: str, worker_id: str) -> Iterator[None]:
    """Mark the code in this block as the handler of ``job_id`` under ``worker_id``.

    In the block, ``update_job_status`` writes ``job_id`` only while the row is
    ``processing`` and locked by ``worker_id``. Otherwise it raises
    ``AIJobLeaseLostError``. A runner that lost its lease therefore cannot set
    a recovered row back to ``processing`` (with no lease, so claim and
    recovery would skip it for ever) or write over the next attempt.
    """
    token = _running_job.set((job_id, worker_id))
    try:
        yield
    finally:
        _running_job.reset(token)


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
    """Create a job row without a payload (the pre-queue form). Use ``enqueue_job`` instead.

    The worker never claims a row without a payload, and recovery fails it
    after ``JOB_STALE_PROCESSING_S``. Only tests use this function, to make
    such legacy rows.
    """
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
    """Update an AI job's status and progress, and commit. Sends no WebSocket frame.

    A cancelled job raises ``AIJobCancelledError`` so the worker stops. Any other
    terminal job ignores the write, so a late worker cannot move it out of that state.
    Inside ``run_as_worker`` for this job, a row that the worker no longer holds
    raises ``AIJobLeaseLostError`` and is not changed.

    ``started_at`` and ``completed_at`` use the database clock at this statement
    (``statement_timestamp()``), not the start of the caller's transaction:
    a runner can hold one transaction for minutes, and ``/ws/user`` compares
    ``completed_at`` with the database time.
    """
    status_value = _validate_job_update(status, progress)

    # populate_existing: the worker session keeps AIJob in its identity map, and a
    # cancel from another session must be seen on the next write. FOR UPDATE makes the
    # status check and the write atomic with cancel_ai_job, which locks the same row.
    query = (
        select(AIJob, func.statement_timestamp())
        .where(AIJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    row = (await db.execute(query)).one_or_none()

    if row is None:
        raise NotFoundException(detail="AI job not found")
    job: AIJob = row[0]
    db_now: datetime = row[1]

    if job.status in TERMINAL_JOB_STATUSES:
        # Nothing changes. Commit to release the row lock, so a late worker does not hold it.
        await db.commit()
        if job.status == "cancelled":
            raise AIJobCancelledError(job_id)
        logger.info("AI job %s is %s; ignoring %s update", job_id, job.status, status)
        return job

    owner = _running_job.get()
    if owner is not None and owner[0] == job_id:
        worker_id = owner[1]
        row_status, row_owner = job.status, job.locked_by
        if row_status != _PROCESSING or row_owner != worker_id:
            # Write nothing, not even the runner's own pending changes: this
            # attempt no longer owns the job. The rollback also releases the row
            # lock for the attempt that holds the row now. (It expires ``job``,
            # so the values were read before it.)
            await db.rollback()
            logger.warning(
                "AI job %s: worker %s lost its lease (row is %s, locked by %s); handler stops",
                job_id,
                worker_id,
                row_status,
                row_owner,
            )
            raise AIJobLeaseLostError(job_id)

    if result and status_value == AIJobStatus.completed:
        # Completed results must match the schema for the job type (see schemas.tour).
        # Validate before any field changes, so a failure leaves the job as it was.
        result = validate_ai_result(job.job_type, result)

    job.status = status_value.value
    job.progress = progress

    if increment_retry:
        job.retry_count = (job.retry_count or 0) + 1

    if status_value == AIJobStatus.processing and not job.started_at:
        job.started_at = db_now

    if status_value in (AIJobStatus.completed, AIJobStatus.failed, AIJobStatus.cancelled):
        job.completed_at = db_now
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
        # Single-scene jobs (analyze_scene, generate_description, suggest_hotspots)
        # store only scene_id, so a job of a scene of the tour counts too.
        tour_scenes = select(Scene.id).where(Scene.tour_id == tour_id)
        stmt = stmt.where(or_(AIJob.tour_id == tour_id, AIJob.scene_id.in_(tour_scenes)))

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


async def list_jobs_admin(
    db: AsyncSession,
    *,
    status: AIJobStatus | None = None,
    job_type: AIJobType | None = None,
    user_id: int | None = None,
    queue: AIJobQueue | None = None,
    tour_id: str | None = None,
    cursor_payload: dict[str, Any] | None = None,
    limit: int = 20,
    with_total: bool = False,
) -> tuple[list[AIJob], dict | None, int | None]:
    """Every user's jobs for the admin API, newest first, with optional filters.

    Keyset on (created_at, id), descending. Each filter is an exact match.
    """
    stmt = select(AIJob)
    if status is not None:
        stmt = stmt.where(AIJob.status == AIJobStatus(status).value)
    if job_type is not None:
        stmt = stmt.where(AIJob.job_type == AIJobType(job_type).value)
    if user_id is not None:
        stmt = stmt.where(AIJob.user_id == user_id)
    if queue is not None:
        stmt = stmt.where(AIJob.queue == AIJobQueue(queue))
    if tour_id is not None:
        stmt = stmt.where(AIJob.tour_id == tour_id)

    count_total: int | None = None
    if with_total:
        count_total = (
            await db.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

    predicate = keyset_filter(AIJob.created_at, AIJob.id, cursor_payload or {}, descending=True)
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
    """Cancel an AI job. A system job (``SYSTEM_JOB_TYPES``) gives 409 ``JOB_NOT_CANCELLABLE``.

    After the commit, the ``on_cancel`` hook of the job type runs when the row
    has an ``external_id`` (for example a GPU job). The hook is best effort: an
    error in it is logged and does not change the return value.
    """
    row = (
        await db.execute(
            select(AIJob, func.statement_timestamp())
            .where(AIJob.id == job_id, AIJob.user_id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundException(detail="AI job not found")
    job: AIJob = row[0]

    if job.job_type in SYSTEM_JOB_TYPES:
        await db.rollback()  # release the row lock
        raise ConflictException(
            detail="This job runs for the system and cannot be cancelled.",
            error_code="JOB_NOT_CANCELLABLE",
        )
    if job.status in TERMINAL_JOB_STATUSES:
        await db.rollback()  # release the row lock
        return False

    job.status = _CANCELLED
    job.completed_at = row[1]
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

    Refunds the job's credit reserve (``refund_job_credits``: once, in the
    period of the reserve, nothing without a reserve row). A gpu job can build a
    tour world (``world_providers``): a world of this job that is still
    ``pending`` or ``processing`` becomes ``failed``. Both writes commit in the
    same transaction as the status. A retry is not final and does not come here.
    """
    await refund_job_credits(db, job)
    if (
        getattr(job.queue, "value", job.queue) == AIJobQueue.gpu.value
        or job.job_type == AIJobType.building_massing.value
        or job.job_type == AIJobType.atlas_draft.value
    ):
        await db.execute(
            update(TourWorld)
            .where(
                TourWorld.job_id == job.id,
                TourWorld.status.in_([WorldStatus.pending, WorldStatus.processing]),
            )
            .values(status=WorldStatus.failed)
            .execution_options(synchronize_session=False)
        )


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
    commit: bool = True,
) -> AIJob:
    """Insert a ``pending`` queue row, reserve its credits, and commit.

    The row stores ``payload or {}``: a new row never has a NULL payload, so
    ``payload IS NULL`` marks only legacy rows from ``create_ai_job``. The queue
    and ``max_attempts`` come from the registered ``JobSpec`` (default ``cpu``, 3).

    When ``charge`` is set and the job type costs credits (``credit_cost``), the
    reserve runs in the same transaction as the insert, after a row lock on the
    user's entitlement (``reserve_credits``). When the balance is too low, the
    function rolls back and raises ``QuotaExceededError`` (402): no job row and
    no reserve row remain. The commit (or the rollback) also covers the
    caller's pending changes, so a caller can flush related rows (for example
    a new tour) and have them saved only together with the job.

    With ``commit=False`` the function flushes the job row and its reserve
    instead, and the caller commits. Use this for a row that holds a foreign
    key to the job (for example ``tour_worlds.job_id``): add it after this
    call, then commit once. The flush order of two mappers without a
    relationship does not follow foreign keys, so the job row must be flushed
    first. An error still rolls back and raises.
    """
    spec = get_job_spec(job_type)
    cost = credit_cost(job_type) if charge else 0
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
    try:
        if cost > 0:
            await reserve_credits(db, user_id=user_id, job=job, cost=cost)
        if commit:
            await db.commit()
        else:
            await db.flush()
    except BaseException:
        # Release the entitlement lock and drop the job; the error is built
        # before this, so nothing reads an expired object.
        await db.rollback()
        raise
    await db.refresh(job)
    logger.info(
        "AI job enqueued: %s (type: %s, queue: %s, credits: %d)",
        job.id,
        job.job_type,
        job.queue,
        job.cost_credits,
    )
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
    # A copy cannot spend attempts while its panorama is still being stitched.
    # A failed or missing source releases it too, so the worker reports the failure.
    parent = aliased(AIJob)
    waiting = (
        select(parent.id)
        .where(
            parent.id == AIJob.payload["awaiting_stitch_job_id"].as_string(),
            parent.user_id == AIJob.user_id,
            parent.job_type == AIJobType.pano_stitch_v3.value,
            parent.status.in_([_PENDING, _PROCESSING]),
        )
        .correlate(AIJob)
        .exists()
    )
    # A form upload waits for its own images only. A missing or failed dependency
    # releases the generation job so it can refund without sending anything to AI.
    preparing_images = (
        select(parent.id)
        .where(
            AIJob.job_type == AIJobType.generate_tour.value,
            parent.tour_id == AIJob.tour_id,
            parent.user_id == AIJob.user_id,
            parent.job_type == AIJobType.pano_preprocess.value,
            parent.status.in_([_PENDING, _PROCESSING]),
            func.jsonb_exists(AIJob.payload["options"]["preprocess_ids"], parent.id),
        )
        .correlate(AIJob)
        .exists()
    )
    row = (
        await db.execute(
            select(AIJob, func.now())
            .where(
                AIJob.status == _PENDING,
                AIJob.payload.is_not(None),
                AIJob.queue.in_(list(queues)),
                AIJob.run_after <= func.now(),
                ~waiting,
                ~preparing_images,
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
) -> bool:
    """Hand a held job to an external system and commit. False when the owner guard does not match.

    The row stays ``processing`` with ``locked_by = NULL``, so this worker no
    longer owns it. A webhook or sweep ends it with ``worker_id=None`` and the
    same ``external_id``. ``deadline`` becomes the lease end. False means that
    nothing was written (for example the job was cancelled while the handler
    submitted it), so the caller must stop the external job itself.
    """
    locked = await _lock_held_job(db, job_id, worker_id, action="mark_awaiting_external")
    if locked is None:
        return False
    job, _ = locked
    job.external_id = external_id
    job.lease_until = deadline
    job.locked_by = None
    await db.commit()
    logger.info("AI job %s waits for external job %s", job_id, external_id)
    return True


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


async def lock_runner_output(db: AsyncSession, job_id: str, user_id: int, tour_id: str) -> None:
    """Recheck cancellation and lease before a runner changes any user content."""
    job = await db.scalar(
        select(AIJob)
        .where(AIJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    owner = _running_job.get()
    if job is None or job.user_id != user_id or job.tour_id != tour_id or job.status != _PROCESSING:
        raise AIJobCancelledError(job_id)
    if owner is not None and owner != (job_id, job.locked_by):
        raise AIJobLeaseLostError(job_id)
    if (
        job.lease_until is not None
        and job.lease_until <= (await db.execute(select(func.clock_timestamp()))).scalar_one()
    ):
        raise AIJobLeaseLostError(job_id)
