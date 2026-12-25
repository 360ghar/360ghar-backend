"""Durable job queue on ai_jobs: claim, lease, heartbeat, retry, recovery and cancel.

These tests use real commits (``committed_session_factory``), because
``SKIP LOCKED`` and row locks need more than one transaction.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import timedelta
from itertools import product
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, select, update

from app.config import settings
from app.core.utils import utc_now
from app.models.enums import AIJobQueue, AIJobType
from app.models.tours import AIJob
from app.services.tour_ai import jobs as jobs_module
from app.services.tour_ai.job_registry import JobSpec, registry_override
from app.services.tour_ai.jobs import (
    LEASE_EXPIRED_MESSAGE,
    LEGACY_JOB_MESSAGE,
    TERMINAL_JOB_STATUSES,
    AIJobCancelledError,
    cancel_ai_job,
    claim_next_job,
    complete_job,
    create_ai_job,
    enqueue_job,
    fail_job,
    heartbeat_job,
    mark_awaiting_external,
    recover_expired_leases,
    release_job,
    run_as_worker,
    update_job_status,
)
from app.worker.runner import Worker

ALL_QUEUES = (AIJobQueue.cpu, AIJobQueue.gpu)
DESCRIPTION_RESULT = {"descriptions": [{"scene_id": "scene-1", "description": "A bright hall."}]}


async def _never_called(ctx):  # pragma: no cover - a test fails if it runs
    raise AssertionError(f"handler ran for {ctx.job_id}")


def _spec(job_type: AIJobType = AIJobType.generate_description, **kwargs) -> JobSpec:
    kwargs.setdefault("queue", AIJobQueue.cpu)
    kwargs.setdefault("handler", _never_called)
    return JobSpec(job_type=job_type, **kwargs)


async def _enqueue(factory, user, job_type=AIJobType.generate_description, **kwargs) -> AIJob:
    async with factory() as db:
        return await enqueue_job(db, user_id=user.id, job_type=job_type, **kwargs)


async def _claim(factory, worker_id: str = "worker-a", lease_s: float = 120, queues=ALL_QUEUES):
    async with factory() as db:
        return await claim_next_job(db, queues=queues, worker_id=worker_id, lease_s=lease_s)


async def _read(factory, job_id: str) -> AIJob:
    async with factory() as db:
        return (await db.execute(select(AIJob).where(AIJob.id == job_id))).scalar_one()


async def _make_due(factory, job_id: str) -> None:
    async with factory() as db:
        await db.execute(
            update(AIJob)
            .where(AIJob.id == job_id)
            .values(run_after=func.now() - timedelta(seconds=1))
        )
        await db.commit()


async def test_claim_marks_processing_and_sets_lease(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user, payload={"scene_id": "s1"})

    claimed = await _claim(committed_session_factory, worker_id="worker-a", lease_s=120)

    assert claimed is not None and claimed.id == job.id
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "processing"
    assert stored.attempts == 1
    assert stored.locked_by == "worker-a"
    assert stored.started_at is not None
    assert stored.heartbeat_at is not None
    assert stored.lease_until - stored.heartbeat_at == timedelta(seconds=120)
    assert stored.payload == {"scene_id": "s1"}
    # Nothing else is due.
    assert await _claim(committed_session_factory, worker_id="worker-b") is None


async def test_concurrent_claims_never_share_a_job(committed_session_factory, committed_user):
    job_ids = {
        (await _enqueue(committed_session_factory, committed_user, payload={"n": n})).id
        for n in range(5)
    }

    async def claim(n: int) -> str | None:
        # One session per claim: an AsyncSession allows one operation at a time.
        job = await _claim(committed_session_factory, worker_id=f"worker-{n % 2}")
        return job.id if job is not None else None

    claimed = [job_id for job_id in await asyncio.gather(*(claim(n) for n in range(10))) if job_id]

    assert len(claimed) == len(set(claimed)), "a job was claimed twice"
    assert set(claimed) == job_ids
    for job_id in job_ids:
        assert (await _read(committed_session_factory, job_id)).attempts == 1


async def test_claim_skips_a_locked_row_without_waiting(committed_session_factory, committed_user):
    first = await _enqueue(committed_session_factory, committed_user, payload={"n": 1})
    second = await _enqueue(committed_session_factory, committed_user, payload={"n": 2})

    async with committed_session_factory() as holder:
        # Another transaction holds the oldest row and does not commit.
        await holder.execute(select(AIJob.id).where(AIJob.id == first.id).with_for_update())

        claimed = await asyncio.wait_for(_claim(committed_session_factory), timeout=3)
        assert claimed is not None and claimed.id == second.id

        assert await asyncio.wait_for(_claim(committed_session_factory), timeout=3) is None
        await holder.rollback()

    claimed = await _claim(committed_session_factory)
    assert claimed is not None and claimed.id == first.id


async def test_claim_respects_run_after_and_queue(committed_session_factory, committed_user):
    with registry_override(_spec(AIJobType.depth, queue=AIJobQueue.gpu)):
        gpu_job = await _enqueue(committed_session_factory, committed_user, AIJobType.depth)
        later_job = await _enqueue(
            committed_session_factory,
            committed_user,
            payload={"later": True},
            run_after=utc_now() + timedelta(hours=1),
        )

    assert gpu_job.queue == AIJobQueue.gpu
    assert await _claim(committed_session_factory, queues=[AIJobQueue.cpu]) is None

    claimed = await _claim(committed_session_factory, queues=[AIJobQueue.gpu])
    assert claimed is not None and claimed.id == gpu_job.id

    assert await _claim(committed_session_factory) is None
    await _make_due(committed_session_factory, later_job.id)
    claimed = await _claim(committed_session_factory, queues=[AIJobQueue.cpu])
    assert claimed is not None and claimed.id == later_job.id


async def test_claim_skips_rows_without_payload(committed_session_factory, committed_user):
    async with committed_session_factory() as db:
        legacy = await create_ai_job(db, committed_user.id, AIJobType.generate_tour)
        # An explicit None is SQL NULL too (none_as_null), not JSON null.
        explicit_none = AIJob(
            user_id=committed_user.id,
            job_type=AIJobType.generate_tour.value,
            status="pending",
            payload=None,
        )
        db.add(explicit_none)
        await db.commit()

    assert await _claim(committed_session_factory) is None

    async with committed_session_factory() as db:
        stored = (
            (
                await db.execute(
                    select(AIJob.status).where(
                        AIJob.id.in_([legacy.id, explicit_none.id]), AIJob.payload.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
    assert stored == ["pending", "pending"]


async def test_enqueue_stores_empty_payload_not_null(committed_session_factory, committed_user):
    with registry_override(_spec(max_attempts=5)):
        job = await _enqueue(committed_session_factory, committed_user)

    async with committed_session_factory() as db:
        stored = (
            await db.execute(select(AIJob).where(AIJob.id == job.id, AIJob.payload.is_not(None)))
        ).scalar_one()
    assert stored.payload == {}
    assert stored.status == "pending"
    assert stored.queue == AIJobQueue.cpu
    assert stored.max_attempts == 5
    assert stored.attempts == 0
    # enqueue_job charges by default (Task 4): generate_description costs 1 credit.
    assert stored.cost_credits == 1

    # Without a spec: queue cpu and 3 attempts.
    with registry_override():
        plain = await _enqueue(committed_session_factory, committed_user, payload=None)
    assert plain.payload == {}
    assert plain.queue == AIJobQueue.cpu
    assert plain.max_attempts == 3


async def test_heartbeat_extends_lease_and_detects_cancel(
    committed_session_factory, committed_user
):
    job = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a", lease_s=60)
    before = await _read(committed_session_factory, job.id)

    async with committed_session_factory() as db:
        assert await heartbeat_job(db, job.id, "worker-a", lease_s=600, progress=40)
    after = await _read(committed_session_factory, job.id)
    assert after.lease_until > before.lease_until
    assert after.lease_until - after.heartbeat_at == timedelta(seconds=600)
    assert after.progress == 40

    async with committed_session_factory() as db:
        assert not await heartbeat_job(db, job.id, "worker-b", lease_s=600)

    async with committed_session_factory() as db:
        assert await cancel_ai_job(db, job.id, committed_user.id)
    async with committed_session_factory() as db:
        assert not await heartbeat_job(db, job.id, "worker-a", lease_s=600)
    cancelled = await _read(committed_session_factory, job.id)
    assert cancelled.status == "cancelled"
    assert cancelled.locked_by is None and cancelled.lease_until is None


async def test_expired_lease_is_retried_then_failed(committed_session_factory, committed_user):
    with registry_override(_spec(max_attempts=2)):
        job = await _enqueue(committed_session_factory, committed_user)
    first_run_after = job.run_after
    await _claim(committed_session_factory, worker_id="worker-a", lease_s=60)
    lease_until = (await _read(committed_session_factory, job.id)).lease_until

    async with committed_session_factory() as db:
        assert await recover_expired_leases(db, now=lease_until - timedelta(seconds=1)) == 0

    with patch.object(jobs_module, "_on_job_terminal", AsyncMock()) as on_terminal:
        async with committed_session_factory() as db:
            assert await recover_expired_leases(db, now=lease_until + timedelta(seconds=1)) == 1
        retried = await _read(committed_session_factory, job.id)
        assert retried.status == "pending"
        assert retried.attempts == 1
        assert retried.error_message == LEASE_EXPIRED_MESSAGE
        assert retried.run_after > first_run_after
        assert retried.locked_by is None and retried.lease_until is None
        on_terminal.assert_not_awaited()

        await _make_due(committed_session_factory, job.id)
        claimed = await _claim(committed_session_factory, worker_id="worker-b", lease_s=60)
        assert claimed is not None and claimed.attempts == 2
        lease_until = (await _read(committed_session_factory, job.id)).lease_until

        async with committed_session_factory() as db:
            assert await recover_expired_leases(db, now=lease_until + timedelta(seconds=1)) == 1

    failed = await _read(committed_session_factory, job.id)
    assert failed.status == "failed"
    assert failed.attempts == 2
    assert failed.error_message == LEASE_EXPIRED_MESSAGE
    assert failed.completed_at is not None
    assert failed.locked_by is None and failed.lease_until is None
    on_terminal.assert_awaited_once()
    assert on_terminal.await_args.args[1].id == job.id


async def test_legacy_rows_without_payload_fail_without_retry(
    committed_session_factory, committed_user
):
    stale = utc_now() - timedelta(seconds=settings.JOB_STALE_PROCESSING_S + 60)
    async with committed_session_factory() as db:
        # payload is left out on purpose: the column stays SQL NULL, as in a legacy row.
        old_pending = AIJob(
            user_id=committed_user.id,
            job_type=AIJobType.generate_description.value,
            status="pending",
            progress=0,
            updated_at=stale,
        )
        old_processing = AIJob(
            user_id=committed_user.id,
            job_type=AIJobType.generate_description.value,
            status="processing",
            progress=30,
            attempts=1,
            updated_at=stale,
        )
        db.add_all([old_pending, old_processing])
        await db.commit()
        fresh = await create_ai_job(db, committed_user.id, AIJobType.generate_description)

    handler = AsyncMock(return_value=DESCRIPTION_RESULT)
    with registry_override(_spec(handler=handler)):
        worker = Worker(
            worker_id="worker-a",
            queues=ALL_QUEUES,
            concurrency=1,
            poll_interval_s=0.01,
            lease_s=60,
            heartbeat_s=3600,
            recovery_interval_s=3600,
            session_factory=committed_session_factory,
        )
        assert await worker.run_once() is False
        with patch.object(jobs_module, "_on_job_terminal", AsyncMock()) as on_terminal:
            assert await worker.recover() == 2
        assert await worker.run_once() is False

    handler.assert_not_awaited()
    assert on_terminal.await_count == 2
    for row, attempts in ((old_pending, 0), (old_processing, 1)):
        stored = await _read(committed_session_factory, row.id)
        assert stored.status == "failed"
        assert stored.error_message == LEGACY_JOB_MESSAGE
        assert stored.attempts == attempts
        assert stored.completed_at is not None
    stored_fresh = await _read(committed_session_factory, fresh.id)
    assert stored_fresh.status == "pending"
    assert stored_fresh.error_message is None


async def test_release_job_restores_attempt(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a")

    async with committed_session_factory() as db:
        await release_job(db, job.id, "worker-b")  # not the owner: nothing changes
    assert (await _read(committed_session_factory, job.id)).status == "processing"

    async with committed_session_factory() as db:
        await release_job(db, job.id, "worker-a")
    released = await _read(committed_session_factory, job.id)
    assert released.status == "pending"
    assert released.attempts == 0
    assert released.locked_by is None and released.lease_until is None

    claimed = await _claim(committed_session_factory, worker_id="worker-b")
    assert claimed is not None and claimed.id == job.id and claimed.attempts == 1


async def test_external_job_complete_and_fail_need_matching_external_id(
    committed_session_factory, committed_user
):
    job = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a")
    deadline = utc_now() + timedelta(hours=1)
    async with committed_session_factory() as db:
        await mark_awaiting_external(
            db, job.id, "worker-a", external_id="gpu-run-1", deadline=deadline
        )
    waiting = await _read(committed_session_factory, job.id)
    assert waiting.status == "processing"
    assert waiting.locked_by is None
    assert waiting.external_id == "gpu-run-1"
    assert waiting.lease_until == deadline

    # Recovery leaves external jobs alone, also after their deadline.
    async with committed_session_factory() as db:
        assert await recover_expired_leases(db, now=deadline + timedelta(hours=1)) == 0

    async with committed_session_factory() as db:
        assert (
            await complete_job(db, job.id, None, DESCRIPTION_RESULT, external_id="gpu-run-2")
            is None
        )
    async with committed_session_factory() as db:
        assert await complete_job(db, job.id, None, DESCRIPTION_RESULT) is None
    async with committed_session_factory() as db:
        assert await complete_job(db, job.id, "worker-a", DESCRIPTION_RESULT) is None
    assert (await _read(committed_session_factory, job.id)).status == "processing"

    async with committed_session_factory() as db:
        done = await complete_job(db, job.id, None, DESCRIPTION_RESULT, external_id="gpu-run-1")
    assert done is not None
    completed = await _read(committed_session_factory, job.id)
    assert completed.status == "completed"
    assert completed.progress == 100
    assert completed.result == DESCRIPTION_RESULT
    assert completed.lease_until is None

    other = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a")
    async with committed_session_factory() as db:
        await mark_awaiting_external(
            db, other.id, "worker-a", external_id="gpu-run-3", deadline=deadline
        )
    async with committed_session_factory() as db:
        failed = await fail_job(
            db, other.id, None, "GPU worker lost", retryable=True, external_id="gpu-run-3"
        )
    assert failed is not None
    retried = await _read(committed_session_factory, other.id)
    assert retried.status == "pending"
    assert retried.external_id is None
    assert retried.error_message == "GPU worker lost"


async def test_complete_job_rejects_an_invalid_result(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a")

    async with committed_session_factory() as db:
        with pytest.raises(ValueError):
            await complete_job(db, job.id, "worker-a", {"descriptions": "not a list"})

    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "processing"
    assert stored.result is None


async def test_fail_job_needs_the_owner(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user)
    await _claim(committed_session_factory, worker_id="worker-a")

    async with committed_session_factory() as db:
        assert await fail_job(db, job.id, "worker-b", "late", retryable=False) is None
    assert (await _read(committed_session_factory, job.id)).status == "processing"

    async with committed_session_factory() as db:
        assert await fail_job(db, job.id, "worker-a", "bad input", retryable=False) is not None
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "failed"
    assert stored.error_message == "bad input"


async def test_cancel_calls_on_cancel_hook_after_commit(committed_session_factory, committed_user):
    seen: list[tuple[str, str, str]] = []

    async def on_cancel(job: AIJob) -> None:
        # A second session sees the cancel, so the commit came first.
        stored = await _read(committed_session_factory, job.id)
        seen.append((job.id, job.status, stored.status))

    failing_hook = AsyncMock(side_effect=RuntimeError("GPU provider unreachable"))

    async def awaiting_job() -> AIJob:
        job = await _enqueue(committed_session_factory, committed_user)
        await _claim(committed_session_factory, worker_id="worker-a")
        async with committed_session_factory() as db:
            await mark_awaiting_external(
                db,
                job.id,
                "worker-a",
                external_id=f"gpu-{job.id[:8]}",
                deadline=utc_now() + timedelta(hours=1),
            )
        return job

    with registry_override(_spec(on_cancel=on_cancel)):
        job = await awaiting_job()
        async with committed_session_factory() as db:
            assert await cancel_ai_job(db, job.id, committed_user.id) is True
        assert seen == [(job.id, "cancelled", "cancelled")]

        # A row without external_id: the hook is not called.
        plain = await _enqueue(committed_session_factory, committed_user)
        async with committed_session_factory() as db:
            assert await cancel_ai_job(db, plain.id, committed_user.id) is True
        assert len(seen) == 1

    with registry_override(_spec(on_cancel=failing_hook)):
        job = await awaiting_job()
        async with committed_session_factory() as db:
            assert await cancel_ai_job(db, job.id, committed_user.id) is True
        failing_hook.assert_awaited_once()
    assert (await _read(committed_session_factory, job.id)).status == "cancelled"


async def test_worker_heartbeats_through_its_own_sessions(
    committed_session_factory, committed_user
):
    """Heartbeats and the handler run at the same time, each in its own session."""

    async def slow_handler(ctx):
        await asyncio.sleep(0.3)
        return DESCRIPTION_RESULT

    with registry_override(_spec(handler=slow_handler)):
        job = await _enqueue(committed_session_factory, committed_user)
        worker = Worker(
            worker_id="worker-a",
            queues=ALL_QUEUES,
            concurrency=1,
            poll_interval_s=0.01,
            lease_s=60,
            heartbeat_s=0.05,
            recovery_interval_s=3600,
            session_factory=committed_session_factory,
        )
        with patch("app.worker.runner.heartbeat_job", wraps=heartbeat_job) as beat:
            assert await worker.run_once() is True

    assert beat.await_count >= 2
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "completed"
    assert stored.result == DESCRIPTION_RESULT


# ---------------------------------------------------------------------------
# The whole state machine
# ---------------------------------------------------------------------------

_NO_LEASE = {"locked_by": None, "lease_until": None}
_JOB_STATES: dict[str, dict] = {
    "waiting": {"status": "pending", **_NO_LEASE},
    "held by a": {"status": "processing", "locked_by": "worker-a", "lease_until": 60},
    "lease of a expired": {"status": "processing", "locked_by": "worker-a", "lease_until": -60},
    "at the GPU service": {"status": "processing", "locked_by": None, "lease_until": -60}
    | {"external_id": "gpu-1"},
    # A finished GPU job keeps its external id, so a repeated event finds the row.
    "completed": {"status": "completed", "external_id": "gpu-1", **_NO_LEASE},
    "failed": {"status": "failed", "external_id": "gpu-1", **_NO_LEASE},
    "cancelled": {"status": "cancelled", "external_id": "gpu-1", **_NO_LEASE},
}


def _job_operations(job_id: str, user_id: int, deadline) -> dict:
    """Name -> (operation, states it may change, status after). Two attempts are left."""
    held = {"held by a", "lease of a expired"}
    live = {name for name, row in _JOB_STATES.items() if row["status"] in ("pending", "processing")}
    gpu = {"at the GPU service"}

    async def write(db, status: str, worker_id: str | None) -> None:
        """``update_job_status`` as a runner under ``worker_id`` calls it, or outside a worker."""
        try:
            with run_as_worker(job_id, worker_id) if worker_id else nullcontext():
                await update_job_status(db, job_id, status, 100)
        except AIJobCancelledError:
            pass  # A cancelled job or a lost lease stops the runner.

    return {
        "claim": (
            lambda db: claim_next_job(db, queues=ALL_QUEUES, worker_id="worker-b", lease_s=9),
            {"waiting"},
            "processing",
        ),
        "complete a": (lambda db: complete_job(db, job_id, "worker-a", None), held, "completed"),
        "complete b": (lambda db: complete_job(db, job_id, "worker-b", None), set(), None),
        "retry a": (
            lambda db: fail_job(db, job_id, "worker-a", "x", retryable=True),
            held,
            "pending",
        ),
        "fail a": (
            lambda db: fail_job(db, job_id, "worker-a", "x", retryable=False),
            held,
            "failed",
        ),
        "fail b": (lambda db: fail_job(db, job_id, "worker-b", "x", retryable=False), set(), None),
        "release a": (lambda db: release_job(db, job_id, "worker-a"), held, "pending"),
        "release b": (lambda db: release_job(db, job_id, "worker-b"), set(), None),
        "hand over a": (
            lambda db: mark_awaiting_external(
                db, job_id, "worker-a", external_id="gpu-2", deadline=deadline
            ),
            held,
            "processing",
        ),
        "GPU done": (
            lambda db: complete_job(db, job_id, None, None, external_id="gpu-1"),
            gpu,
            "completed",
        ),
        "GPU done for an old attempt": (
            lambda db: complete_job(db, job_id, None, None, external_id="gpu-0"),
            set(),
            None,
        ),
        "GPU failed": (
            lambda db: fail_job(db, job_id, None, "x", retryable=True, external_id="gpu-1"),
            gpu,
            "pending",
        ),
        "recover": (recover_expired_leases, {"lease of a expired"}, "pending"),
        "cancel": (lambda db: cancel_ai_job(db, job_id, user_id), live, "cancelled"),
        "heartbeat a": (
            lambda db: heartbeat_job(db, job_id, "worker-a", lease_s=9),
            held,
            "processing",
        ),
        "heartbeat b": (
            lambda db: heartbeat_job(db, job_id, "worker-b", lease_s=9),
            set(),
            None,
        ),
        "runner a writes progress": (
            lambda db: write(db, "processing", "worker-a"),
            held,
            "processing",
        ),
        "runner a writes the end": (
            lambda db: write(db, "completed", "worker-a"),
            held,
            "completed",
        ),
        "runner a writes a failure": (
            lambda db: write(db, "failed", "worker-a"),
            held,
            "failed",
        ),
        "runner b writes the end": (lambda db: write(db, "completed", "worker-b"), set(), None),
        # Outside a worker this function does not ask who holds the job. It still never
        # changes a finished one.
        "a write outside a worker": (lambda db: write(db, "completed", None), live, "completed"),
    }


async def test_every_operation_on_every_job_state(committed_session_factory, committed_user):
    """A job ends once, a worker ends only its own job, and no row is left that nothing can pick up."""
    job_id = (await _enqueue(committed_session_factory, committed_user)).id
    async with committed_session_factory() as db:
        now = (await db.execute(select(func.now()))).scalar_one()
        operations = _job_operations(job_id, committed_user.id, now + timedelta(seconds=60))
        for (state, row), (name, (operation, changes, after)) in product(
            _JOB_STATES.items(), operations.items()
        ):
            lease = row["lease_until"]
            values = {"external_id": None, "attempts": 1, "completed_at": None, "run_after": now} | row
            values["lease_until"] = now + timedelta(seconds=lease) if lease else None
            await db.execute(update(AIJob).where(AIJob.id == job_id).values(**values))
            await db.commit()
            await operation(db)
            stored = await db.get(AIJob, job_id, populate_existing=True)
            case = (state, name)
            if state not in changes:
                assert {key: getattr(stored, key) for key in values} == values, case
                continue
            assert stored.status == after, case
            if after == "processing":
                assert stored.lease_until and (stored.locked_by or stored.external_id), case
            else:
                assert (stored.locked_by, stored.lease_until) == (None, None), case
            if after == "pending":
                assert stored.external_id is None, case
            assert (stored.completed_at is not None) == (after in TERMINAL_JOB_STATUSES), case
