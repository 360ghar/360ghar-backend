"""Two simultaneous submissions with the same key must have one credit reserve."""

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.tour_credits import AICreditLedger
from app.models.tours import AIJob, Scene
from app.schemas.tour import TourAssembleRequest
from app.services.tour_ai.assembly import enqueue_assembly
from tests.api.test_tour_v2_fields import _tour


@pytest.mark.asyncio
async def test_simultaneous_assembly_with_same_attempt_key(
    committed_session_factory, committed_user
):
    barrier = asyncio.Barrier(2)
    user_id = committed_user.id
    async with committed_session_factory() as db:
        tid = (await _tour(db, committed_user)).id
        db.add(
            Scene(id=str(uuid4()), tour_id=tid, image_url="https://res.cloudinary.com/demo/web.jpg")
        )
        await db.commit()

    async def submit():
        async with committed_session_factory() as db:
            await barrier.wait()
            return (
                await enqueue_assembly(
                    db, tid, user_id, TourAssembleRequest(), idempotency_key="same-attempt"
                )
            ).id

    first, second = await asyncio.wait_for(asyncio.gather(submit(), submit()), timeout=20)
    assert first == second
    async with committed_session_factory() as db:
        assert (await db.scalars(select(AIJob.id).where(AIJob.tour_id == tid))).all() == [first]
        assert (
            await db.scalars(select(AICreditLedger.delta).where(AICreditLedger.job_id == first))
        ).all() == [-10]
