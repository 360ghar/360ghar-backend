"""Viewers who act on one tour at the same time are all counted."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.tours import Tour
from app.models.users import User
from app.services.tour import record_analytics_event


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "counter", "start", "total"),
    [
        ("view", "view_count", 0, 6),
        ("share", "share_count", 0, 6),
        ("like", "like_count", 0, 6),
        ("unlike", "like_count", 7, 1),
        ("unlike", "like_count", 2, 0),
    ],
)
async def test_events_at_the_same_time_are_all_counted(
    real_engine, new_session, event, counter, start, total
) -> None:
    owner = User(supabase_user_id="maker", phone="+919000000001", role="user", is_active=True)
    new_session.add(owner)
    await new_session.flush()
    tour = Tour(title="Flat", user_id=owner.id, **{counter: start})
    new_session.add(tour)
    await new_session.commit()

    sessions = async_sessionmaker(real_engine, expire_on_commit=False)

    async def act() -> None:
        async with sessions() as db:
            # Load the tour first, as the routes do, so every request has read the old count.
            assert await db.get(Tour, tour.id) is not None
            await ready.wait()
            await record_analytics_event(db, tour.id, event)

    ready = asyncio.Barrier(6)
    await asyncio.gather(*(act() for _ in range(6)))

    await new_session.refresh(tour)
    assert getattr(tour, counter) == total
