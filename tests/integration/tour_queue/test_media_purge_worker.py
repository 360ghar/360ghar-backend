"""tour_media_purge through the real worker: claim, handler, stored result, retries.

The tests in ``tests/unit/services/tour_media`` call the handler directly. Here
``Worker.run_once`` claims the row that ``delete_tour`` queued, runs the
registered handler and writes the row, with real commits.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.exceptions import TourNotFoundException
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tour_credits import AICreditLedger
from app.models.tours import AIJob, Tour
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour.tours import delete_tour, duplicate_tour
from app.services.tour_media import purge
from app.worker.runner import Worker

pytestmark = pytest.mark.asyncio

PREFIX = "a1b2c3d4e5f6a7b8c9d0e1f2"


def _worker(factory) -> Worker:
    return Worker(
        worker_id="purge-worker",
        queues=[AIJobQueue.cpu],
        concurrency=1,
        poll_interval_s=0.01,
        lease_s=120,
        heartbeat_s=3600,
        recovery_interval_s=3600,
        session_factory=factory,
    )


@pytest.fixture
def cloudinary() -> Iterator[MagicMock]:
    service = MagicMock()
    service.delete_by_prefix.return_value = 3
    with patch.object(purge, "get_cloudinary_service", return_value=service):
        yield service


@pytest.fixture
def bg_sessions(committed_session_factory) -> Iterator[None]:
    with patch.object(purge, "get_bg_session_factory", lambda: committed_session_factory):
        yield


async def _deleted_tour_job(factory, user) -> tuple[str, str]:
    """A committed tour with a prefix, deleted with ``delete_tour``. Returns (tour id, job id)."""
    tour_id = str(uuid.uuid4())
    async with factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=user.id,
                title="Worker Purge Tour",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
                storage_prefix=PREFIX,
            )
        )
        await db.commit()
    async with factory() as db:
        await delete_tour(db, tour_id, user.id)
    async with factory() as db:
        job_id = (
            await db.execute(
                select(AIJob.id).where(
                    AIJob.tour_id == tour_id, AIJob.job_type == AIJobType.tour_media_purge.value
                )
            )
        ).scalar_one()
    return tour_id, job_id


async def _job(factory, job_id: str) -> AIJob:
    async with factory() as db:
        return (await db.execute(select(AIJob).where(AIJob.id == job_id))).scalar_one()


async def test_worker_runs_the_purge_and_stores_the_result(
    committed_session_factory, committed_user, cloudinary, bg_sessions
):
    store = InMemoryObjectStore()
    set_object_store(store)
    try:
        await store.put_bytes(
            store.private_bucket, f"t/{PREFIX}/originals/a.jpg", b"x", content_type="image/jpeg"
        )
        await store.put_bytes(
            store.public_bucket, f"t/{PREFIX}/scenes/s/r1/a.jpg", b"y", content_type="image/jpeg"
        )
        tour_id, job_id = await _deleted_tour_job(committed_session_factory, committed_user)

        assert await _worker(committed_session_factory).run_once() is True
    finally:
        set_object_store(None)

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.completed.value
    assert job.cost_credits == 0
    assert job.result == {
        "tour_id": tour_id,
        "r2_private_deleted": 1,
        "r2_public_deleted": 1,
        "cloudinary_deleted": 3,
        "r2_skipped_reason": None,
        "cloudinary_skipped_reason": None,
        "skipped_reason": None,
    }
    assert store.keys(store.private_bucket) == []
    assert store.keys(store.public_bucket) == []


async def test_worker_retries_then_fails_when_r2_is_not_configured(
    committed_session_factory, committed_user, cloudinary, bg_sessions, monkeypatch
):
    """Prefix set and no R2: each attempt runs Cloudinary, then the job retries and ends failed.

    The job costs 0 credits, so the failure writes no refund row.
    """
    set_object_store(None)
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    _, job_id = await _deleted_tour_job(committed_session_factory, committed_user)
    worker = _worker(committed_session_factory)

    for attempt in (1, 2, 3):
        assert await worker.run_once() is True
        job = await _job(committed_session_factory, job_id)
        assert job.attempts == attempt
        assert f"R2 not configured; objects under t/{PREFIX}/ remain" in (job.error_message or "")
        if attempt < 3:
            assert job.status == AIJobStatus.pending.value
            async with committed_session_factory() as db:
                await db.execute(
                    update(AIJob)
                    .where(AIJob.id == job_id)
                    .values(run_after=func.now() - timedelta(seconds=1))
                )
                await db.commit()

    assert job.status == AIJobStatus.failed.value
    assert job.max_attempts == 3
    assert cloudinary.delete_by_prefix.call_count == 3
    async with committed_session_factory() as db:
        ledger = (
            await db.execute(
                select(func.count())
                .select_from(AICreditLedger)
                .where(AICreditLedger.job_id == job_id)
            )
        ).scalar_one()
    assert ledger == 0


async def test_duplicate_waits_for_a_delete_in_flight(committed_session_factory, committed_user):
    """A copy made while the source is being deleted would hold media that the
    purge cannot see. The copy waits for the delete and then gives 404."""
    tour_id = str(uuid.uuid4())
    async with committed_session_factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=committed_user.id,
                title="Deleted While Copied",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
            )
        )
        await db.commit()

    async with committed_session_factory() as deleting:
        # The delete has written the row but has not committed yet.
        await deleting.execute(update(Tour).where(Tour.id == tour_id).values(deleted_at=func.now()))

        async def copy() -> None:
            async with committed_session_factory() as db:
                await duplicate_tour(db, tour_id, committed_user.id)

        task = asyncio.create_task(copy())
        await asyncio.sleep(0.5)
        assert not task.done(), "the copy did not wait for the row lock of the delete"
        await deleting.commit()

    with pytest.raises(TourNotFoundException):
        await asyncio.wait_for(task, timeout=10)
    async with committed_session_factory() as db:
        copies = (
            await db.execute(
                select(func.count())
                .select_from(Tour)
                .where(
                    Tour.user_id == committed_user.id, Tour.title == "Deleted While Copied (Copy)"
                )
            )
        ).scalar_one()
    assert copies == 0


async def test_two_workers_enqueue_only_one_post_expiry_purge(
    committed_session_factory, committed_user, cloudinary, bg_sessions, monkeypatch
):
    factory = committed_session_factory
    store = InMemoryObjectStore()
    set_object_store(store)
    try:
        tour_id, _ = await _deleted_tour_job(factory, committed_user)
        first, second = _worker(factory), _worker(factory)
        assert await first.run_once()
        await store.put_bytes(
            store.private_bucket, f"t/{PREFIX}/late.jpg", b"late", content_type="image/jpeg"
        )
        async with factory() as db:
            deleted = await db.scalar(select(Tour.deleted_at).where(Tour.id == tour_id))
        now = deleted + timedelta(days=1)
        monkeypatch.setattr(purge, "utc_now", lambda: now)
        assert sum(await asyncio.gather(first.recover(), second.recover())) == 1
        assert await second.run_once()
        assert store.keys(store.private_bucket) == []
        now += timedelta(days=2)
        assert await first.recover() == 0
        async with factory() as db:
            jobs = list(await db.scalars(select(AIJob).where(AIJob.tour_id == tour_id)))
            assert len(jobs) == 2
            assert all(job.status == "completed" and job.cost_credits == 0 for job in jobs)
            assert await db.scalar(select(Tour.purge_recheck_at).where(Tour.id == tour_id)) is None
    finally:
        set_object_store(None)


async def test_overlapping_cascades_lock_once_in_order(committed_session_factory, committed_user):
    uid = committed_user.id
    ids = {str(uuid.uuid4()) for _ in range(3)}
    async with committed_session_factory() as db:
        for tid in ids:
            db.add(
                Tour(
                    id=tid,
                    user_id=uid,
                    title="Retired",
                    deleted_at=func.now(),
                    status=TourStatus.draft,
                )
            )
        await db.commit()

    barrier = asyncio.Barrier(2)

    async def cascade():
        async with committed_session_factory() as db:
            await barrier.wait()
            return await purge._queue_cascade(db, ids, uid)

    left, right = await asyncio.wait_for(asyncio.gather(cascade(), cascade()), timeout=10)
    assert sorted((left, right)) == [[], sorted(ids)]
