"""Tour AI handlers on the queue, with real commits (WS0 plan, Task 3).

The worker claims a row, runs the registered handler, and the handler calls the
runner with the row payload. The runner owns its session, so these tests use
``committed_session_factory``: the worker bookkeeping and the runner write in
different transactions, as in production.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select, update

from app.models.enums import AIJobQueue, AIJobType
from app.models.tours import AIJob, Scene
from app.schemas.tour import TourGenerationRequest
from app.services.tour_ai import background
from app.services.tour_ai.handlers import runner_handler
from app.services.tour_ai.job_registry import JobSpec, registry_override
from app.services.tour_ai.jobs import (
    AIJobLeaseLostError,
    claim_next_job,
    enqueue_job,
    recover_expired_leases,
    update_job_status,
)
from app.worker.runner import Worker

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"
_IMG_2 = "https://res.cloudinary.com/demo/image/upload/kitchen.jpg"


def _worker(factory, worker_id: str = "worker-a") -> Worker:
    return Worker(
        worker_id=worker_id,
        queues=[AIJobQueue.cpu],
        concurrency=1,
        poll_interval_s=0.01,
        lease_s=120,
        heartbeat_s=3600,
        recovery_interval_s=3600,
        session_factory=factory,
    )


async def _read(factory, job_id: str) -> AIJob:
    async with factory() as db:
        return (await db.execute(select(AIJob).where(AIJob.id == job_id))).scalar_one()


async def test_handler_calls_runner_with_payload(committed_session_factory, committed_user):
    payload = {
        "tour_id": "tour-queued",
        "user_id": committed_user.id,
        "options": {"spatial": False, "language": "Hindi"},
    }
    async with committed_session_factory() as db:
        job = await enqueue_job(
            db,
            user_id=committed_user.id,
            job_type=AIJobType.generate_tour,
            tour_id=None,
            payload=payload,
        )

    calls: list[tuple[str, dict[str, Any]]] = []

    async def fake_runner(job_id: str, tour_id: str, user_id: int, options: dict[str, Any]):
        calls.append((job_id, {"tour_id": tour_id, "user_id": user_id, "options": options}))
        async with committed_session_factory() as db:
            await update_job_status(db, job_id, "completed", 100)

    with patch.object(background, "_run_tour_generation", fake_runner):
        assert await _worker(committed_session_factory).run_once() is True

    assert calls == [(job.id, payload)]
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "completed"
    assert stored.attempts == 1
    assert stored.lease_until is None and stored.locked_by is None


async def test_generate_tour_runs_end_to_end_on_the_worker(
    committed_session_factory, committed_user
):
    """The API service enqueues; the worker runs the real runner with the stored payload."""
    data = TourGenerationRequest(
        title="Queued Tour", scenes=[{"image_url": _IMG}, {"image_url": _IMG_2}]
    )
    async with committed_session_factory() as db:
        job, tour, scene_ids = await background.generate_tour(db, committed_user.id, data)

    ai_reply = {"title": "Bright Hall", "description": "A bright hall.", "room_type": "Living Room"}
    with (
        patch.object(background, "get_bg_session_factory", return_value=committed_session_factory),
        patch.object(background, "_get_ai_provider_safe", AsyncMock(return_value=object())),
        patch.object(
            background, "_download_image_as_base64", AsyncMock(return_value=("aGk=", "image/jpeg"))
        ),
        patch.object(background, "_complete_json_with_retry", AsyncMock(return_value=ai_reply)),
    ):
        assert await _worker(committed_session_factory).run_once() is True

    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "completed", stored.error_message
    assert stored.progress == 100
    assert stored.result["tour_id"] == tour.id
    assert [item["scene_id"] for item in stored.result["generated"]] == scene_ids
    assert stored.result["generated"][0]["room_type"] == "living_room"
    async with committed_session_factory() as db:
        titles = (
            (await db.execute(select(Scene.title).where(Scene.tour_id == tour.id))).scalars().all()
        )
    assert set(titles) == {"Bright Hall"}


async def _expire_and_recover(factory, job_id: str) -> None:
    async with factory() as db:
        await db.execute(
            update(AIJob)
            .where(AIJob.id == job_id)
            .values(lease_until=func.now() - timedelta(seconds=1))
        )
        await db.commit()
    async with factory() as db:
        assert await recover_expired_leases(db) >= 1


async def _make_due(factory, job_id: str) -> None:
    async with factory() as db:
        await db.execute(
            update(AIJob)
            .where(AIJob.id == job_id)
            .values(run_after=func.now() - timedelta(seconds=1))
        )
        await db.commit()


def _stale_runner(factory, events: list[str], *, reclaim: bool):
    """A runner whose lease expires mid-run. It has the shape of every tour AI runner."""

    async def run(job_id: str, tour_id: str) -> None:
        async with factory() as db:
            try:
                await update_job_status(db, job_id, "processing", 10)
                events.append("progress 10")
                await _expire_and_recover(factory, job_id)
                if reclaim:
                    await _make_due(factory, job_id)
                    async with factory() as other:
                        claimed = await claim_next_job(
                            other, queues=[AIJobQueue.cpu], worker_id="worker-b", lease_s=120
                        )
                    assert claimed is not None and claimed.id == job_id
                await update_job_status(db, job_id, "processing", 50)
                events.append("progress 50")
            except AIJobLeaseLostError:
                events.append("lease lost")
                await update_job_status(db, job_id, "failed", error_message="stale")
                events.append("failed written")
            except Exception as exc:
                events.append(f"other error: {exc!r}")
                raise

    return run


async def test_runner_that_lost_its_lease_cannot_take_the_row_back(
    committed_session_factory, committed_user
):
    """T2 hand-off: a stale write must not move a recovered row back to processing."""
    events: list[str] = []
    spec = JobSpec(
        job_type=AIJobType.analyze_scenes,
        queue=AIJobQueue.cpu,
        handler=runner_handler(
            SimpleNamespace(run=_stale_runner(committed_session_factory, events, reclaim=False)),
            "run",
        ),
    )
    with registry_override(spec):
        async with committed_session_factory() as db:
            job = await enqueue_job(
                db,
                user_id=committed_user.id,
                job_type=AIJobType.analyze_scenes,
                payload={"tour_id": "t"},
            )
        assert await _worker(committed_session_factory).run_once() is True

    assert events == ["progress 10", "lease lost"]
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "pending"  # recovery put it back; the stale runner did not
    assert stored.lease_until is None and stored.locked_by is None
    assert stored.progress == 0
    assert stored.attempts == 1
    # The row is still claimable: claim and recovery can see it.
    await _make_due(committed_session_factory, job.id)
    async with committed_session_factory() as db:
        again = await claim_next_job(db, queues=[AIJobQueue.cpu], worker_id="worker-c", lease_s=60)
    assert again is not None and again.id == job.id


async def test_runner_that_lost_its_lease_cannot_write_over_the_new_owner(
    committed_session_factory, committed_user
):
    events: list[str] = []
    spec = JobSpec(
        job_type=AIJobType.analyze_scenes,
        queue=AIJobQueue.cpu,
        handler=runner_handler(
            SimpleNamespace(run=_stale_runner(committed_session_factory, events, reclaim=True)),
            "run",
        ),
    )
    with registry_override(spec):
        async with committed_session_factory() as db:
            job = await enqueue_job(
                db,
                user_id=committed_user.id,
                job_type=AIJobType.analyze_scenes,
                payload={"tour_id": "t"},
            )
        assert await _worker(committed_session_factory).run_once() is True

    assert events == ["progress 10", "lease lost"]
    stored = await _read(committed_session_factory, job.id)
    assert stored.status == "processing"
    assert stored.locked_by == "worker-b"
    assert stored.attempts == 2
    assert stored.progress == 0
