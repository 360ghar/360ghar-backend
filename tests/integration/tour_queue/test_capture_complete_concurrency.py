"""Check at-most-once results under simultaneous create and complete requests."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from app.models.capture import CaptureSession
from app.models.tours import AIJob, Scene, Tour
from app.schemas.capture import CaptureFrameCreate, CaptureSessionCreate
from app.services.capture import completion, sessions
from tests.api.test_capture_sessions_v3 import frame
from tests.api.test_capture_sessions_v3 import store as store


@pytest.mark.asyncio
@pytest.mark.usefixtures("store")
async def test_parallel_complete_makes_one_job_set(committed_session_factory, committed_user):
    factory = committed_session_factory
    user = committed_user.id
    barrier = asyncio.Barrier(2)

    async def create():
        async with factory() as db:
            await barrier.wait()
            return await sessions.create_session(
                db,
                user,
                CaptureSessionCreate.model_validate(
                    {"title": "Parallel attempt", "capture_meta": {"capture_mode": "quick"}}
                ),
                idempotency_key="same-attempt",
            )

    a, b = await asyncio.wait_for(asyncio.gather(create(), create()), 20)
    assert a["id"] == b["id"] and a["tour_id"] == b["tour_id"]
    sid = a["id"]
    async with factory() as db:
        for model in (Tour, CaptureSession):
            assert await db.scalar(select(func.count(model.id)).where(model.user_id == user)) == 1
        for i in range(2):
            await sessions.add_frame(db, sid, user, CaptureFrameCreate.model_validate(frame(i)))

    async def complete():
        async with factory() as db:
            await barrier.wait()
            return await completion.complete_session(db, sid, user)

    one, two = await asyncio.wait_for(asyncio.gather(complete(), complete()), 20)
    assert one["processing"]["items"] == two["processing"]["items"]
    async with factory() as db:
        assert await db.scalar(select(func.count(AIJob.id)).where(AIJob.user_id == user)) == 1
        assert (
            await db.scalar(select(func.count(Scene.id)).where(Scene.tour_id == a["tour_id"])) == 1
        )
