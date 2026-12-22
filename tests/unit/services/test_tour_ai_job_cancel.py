"""AI job cancel and terminal-state tests (tours-web-25, branch-drift-29, tours-web-12)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.core.exceptions import BadRequestException
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, Tour
from app.services.tour_ai.handlers import runner_handler
from app.services.tour_ai.job_registry import JobSpec, registry_override
from app.services.tour_ai.jobs import (
    AIJobCancelledError,
    AIJobLeaseLostError,
    _validate_job_update,
    cancel_ai_job,
    create_ai_job,
    enqueue_job,
    run_as_worker,
    update_job_status,
)
from app.worker.runner import Worker


def test_ai_job_update_validates_status_and_progress():
    assert _validate_job_update("processing", 50) is AIJobStatus.processing

    with pytest.raises(BadRequestException):
        _validate_job_update("unknown", 50)
    with pytest.raises(BadRequestException):
        _validate_job_update("processing", 101)


async def _job(db_session, user, status: str = "processing") -> AIJob:
    job = AIJob(
        id=str(uuid.uuid4()),
        user_id=user.id,
        job_type=AIJobType.generate_tour.value,
        status=status,
        progress=10,
    )
    db_session.add(job)
    await db_session.flush()
    return job


async def _stored_status(db_session, job_id: str) -> str:
    result = await db_session.execute(
        select(AIJob.status).where(AIJob.id == job_id).execution_options(populate_existing=True)
    )
    return result.scalar_one()


@pytest.mark.asyncio
async def test_write_to_a_cancelled_job_stops_the_worker(db_session, test_user):
    job = await _job(db_session, test_user, status="cancelled")
    with pytest.raises(AIJobCancelledError):
        await update_job_status(db_session, job.id, "processing", 50)
    assert await _stored_status(db_session, job.id) == "cancelled"


@pytest.mark.asyncio
async def test_cancel_from_another_session_is_seen_on_the_next_write(db_session, test_user):
    job = await _job(db_session, test_user, status="processing")
    # Load the row into the identity map, then cancel with a Core UPDATE that does not sync it.
    await update_job_status(db_session, job.id, "processing", 20)
    await db_session.execute(
        update(AIJob)
        .where(AIJob.id == job.id)
        .values(status="cancelled")
        .execution_options(synchronize_session=False)
    )
    with pytest.raises(AIJobCancelledError):
        await update_job_status(db_session, job.id, "processing", 60)


@pytest.mark.asyncio
async def test_late_write_cannot_move_a_completed_job(db_session, test_user):
    job = await _job(db_session, test_user, status="completed")
    returned = await update_job_status(db_session, job.id, "processing", 40)
    assert returned.status == "completed"
    assert await _stored_status(db_session, job.id) == "completed"


@pytest.mark.asyncio
async def test_create_ai_job_stores_the_enum_value(db_session, test_user):
    job = await create_ai_job(db_session, test_user.id, AIJobType.suggest_tour_hotspots)
    assert job.job_type == "suggest_tour_hotspots"


# ---------------------------------------------------------------------------
# Runners in the worker: cancel and lost lease (WS0 plan, Task 3)
# ---------------------------------------------------------------------------


def _bookkeeping(db_session):
    @asynccontextmanager
    async def factory() -> AsyncIterator:
        yield db_session

    return factory


def _worker(db_session) -> Worker:
    return Worker(
        worker_id="worker-a",
        queues=[AIJobQueue.cpu],
        concurrency=1,
        poll_interval_s=0.01,
        lease_s=60,
        heartbeat_s=3600,
        recovery_interval_s=3600,
        session_factory=_bookkeeping(db_session),
    )


@pytest.mark.asyncio
async def test_worker_stops_quietly_when_the_runner_sees_a_cancel(db_session, test_user):
    """A runner catches every error and writes "failed". A cancel still stops it with no write."""
    writes_after_cancel: list[str] = []

    async def run(job_id: str, tour_id: str) -> None:
        # The shape of every tour AI runner: progress writes, then "failed" on any error.
        try:
            assert await cancel_ai_job(db_session, job_id, test_user.id)
            await update_job_status(db_session, job_id, "processing", 50)
            writes_after_cancel.append("processing")
        except Exception as exc:
            await update_job_status(db_session, job_id, "failed", error_message=str(exc))
            writes_after_cancel.append("failed")

    spec = JobSpec(
        job_type=AIJobType.analyze_scenes,
        queue=AIJobQueue.cpu,
        handler=runner_handler(SimpleNamespace(run=run), "run"),
    )
    with registry_override(spec):
        job = await enqueue_job(
            db_session,
            user_id=test_user.id,
            job_type=AIJobType.analyze_scenes,
            payload={"tour_id": "tour-1"},
        )
        assert await _worker(db_session).run_once() is True

    stored = await _stored_row(db_session, job.id)
    assert writes_after_cancel == []
    assert stored.status == "cancelled"
    assert stored.error_message is None


async def _queue_row(db_session, user, *, status: str, locked_by: str | None) -> AIJob:
    job = AIJob(
        id=str(uuid.uuid4()),
        user_id=user.id,
        job_type=AIJobType.generate_tour.value,
        status=status,
        progress=0,
        payload={"tour_id": "tour-1", "user_id": user.id, "options": {}},
        attempts=1,
        locked_by=locked_by,
    )
    db_session.add(job)
    # Commit (to the test savepoint): a refused write rolls back the session.
    await db_session.commit()
    return job


async def _stored_row(db_session, job_id: str) -> AIJob:
    return (
        await db_session.execute(
            select(AIJob).where(AIJob.id == job_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "locked_by"),
    [("pending", None), ("processing", "worker-b"), ("processing", None)],
    ids=["recovered-to-pending", "claimed-by-another-worker", "awaiting-external"],
)
async def test_runner_cannot_write_a_row_its_worker_no_longer_holds(
    db_session, test_user, status, locked_by
):
    job = await _queue_row(db_session, test_user, status=status, locked_by=locked_by)
    job_id = job.id  # a refused write rolls back the session, which expires ``job``

    with run_as_worker(job_id, "worker-a"):
        with pytest.raises(AIJobLeaseLostError):
            await update_job_status(db_session, job_id, "processing", 50)
        # The runner's "failed" write in its except block stops too.
        with pytest.raises(AIJobLeaseLostError):
            await update_job_status(db_session, job_id, "failed", error_message="boom")

    stored = await _stored_row(db_session, job_id)
    assert stored.status == status
    assert stored.locked_by == locked_by
    assert stored.progress == 0
    assert stored.error_message is None
    assert issubclass(AIJobLeaseLostError, AIJobCancelledError)


@pytest.mark.asyncio
async def test_refused_write_discards_the_stale_runner_changes(db_session, test_user):
    """update_job_status commits the runner session. A stale runner must not commit its edits."""
    job = await _queue_row(db_session, test_user, status="pending", locked_by=None)
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=test_user.id,
        title="Original",
        status=TourStatus.draft,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    await db_session.commit()
    job_id, tour_id = job.id, tour.id

    tour.title = "Written by a stale runner"
    with run_as_worker(job_id, "worker-a"), pytest.raises(AIJobLeaseLostError):
        await update_job_status(db_session, job_id, "processing", 50)

    stored_title = (
        await db_session.execute(
            select(Tour.title).where(Tour.id == tour_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_title == "Original"


@pytest.mark.asyncio
async def test_runner_writes_while_its_worker_holds_the_row(db_session, test_user):
    job = await _queue_row(db_session, test_user, status="processing", locked_by="worker-a")

    with run_as_worker(job.id, "worker-a"):
        await update_job_status(db_session, job.id, "processing", 50)

    stored = await _stored_row(db_session, job.id)
    assert stored.status == "processing"
    assert stored.progress == 50
    assert stored.locked_by == "worker-a"


@pytest.mark.asyncio
async def test_owner_check_applies_only_to_the_running_job(db_session, test_user):
    """A runner can still write another row (none does today); the guard is per job id."""
    other = await _queue_row(db_session, test_user, status="processing", locked_by=None)

    with run_as_worker("some-other-job", "worker-a"):
        await update_job_status(db_session, other.id, "processing", 30)

    assert (await _stored_row(db_session, other.id)).progress == 30


@pytest.mark.asyncio
async def test_terminal_write_sets_database_timestamps(db_session, test_user):
    job = await _queue_row(db_session, test_user, status="processing", locked_by="worker-a")

    with run_as_worker(job.id, "worker-a"):
        await update_job_status(db_session, job.id, "failed", error_message="boom")

    stored = await _stored_row(db_session, job.id)
    assert stored.status == "failed"
    assert stored.completed_at is not None
    assert stored.completed_at.tzinfo is not None
    assert stored.lease_until is None and stored.locked_by is None
