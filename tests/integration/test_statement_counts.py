"""Work on many rows must not send one statement per row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import event, select

from app.models.pm_finance import RentCharge
from app.models.properties import Property
from app.models.tours import Scene, Tour
from app.models.users import UserSwipe
from app.services.pm_rent import generate_rent_charges
from app.services.swipe import batch_unswipe
from app.services.tour.scenes import reorder_scenes
from tests.fixtures.factories import PropertyFactory, SwipeFactory

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@contextmanager
def recorded_statements(db_session) -> Iterator[list[str]]:
    """Collect every SQL statement the test session sends."""
    statements: list[str] = []
    connection = db_session.bind.sync_connection

    def keep(_conn, _cursor, statement, *_):
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", keep)
    try:
        yield statements
    finally:
        event.remove(connection, "before_cursor_execute", keep)


async def test_rent_charges_are_inserted_together(db_session, test_user, test_active_lease):
    test_active_lease.end_date = date(2085, 12, 31)
    await db_session.flush()
    month = date(2080, 1, 1)
    counts = {}
    for months in (1, 24):
        with recorded_statements(db_session) as statements:
            result = await generate_rent_charges(
                db_session,
                actor=test_user,
                lease_id=test_active_lease.id,
                start_month=month,
                months=months,
            )
        counts[months] = len(statements)
        # The second run bills the months after the first one, which it skips.
        assert result == {"created": max(1, months - 1), "skipped": 0 if months == 1 else 1}
    assert counts[24] == counts[1]
    billed = select(RentCharge.billing_month).where(RentCharge.lease_id == test_active_lease.id)
    assert len(set((await db_session.execute(billed)).scalars())) == 24


async def test_swipes_are_removed_together(db_session, test_user, test_agent_user):
    counts = {}
    for size in (1, 6):
        likes = {}
        for index in range(size):
            listing = await PropertyFactory.create(db_session, owner=test_agent_user)
            listing.like_count = index % 3
            liked = index % 2 == 0
            await SwipeFactory.create(db_session, test_user, listing, is_liked=liked)
            # A like comes off once and never below zero; a pass changes nothing.
            likes[listing.id] = max(listing.like_count - 1, 0) if liked else listing.like_count
        await db_session.flush()
        with recorded_statements(db_session) as statements:
            removed = await batch_unswipe(db_session, test_user.id, [*likes, *likes, 0])
        counts[size] = len(statements)
        assert sorted(removed) == sorted(likes)
        rows = await db_session.execute(
            select(Property.id, Property.like_count).where(Property.id.in_(likes))
        )
        assert dict(rows.tuples().all()) == likes
        assert not (await db_session.execute(select(UserSwipe.id))).all()
    assert counts[6] == counts[1]


async def test_scenes_are_reordered_together(db_session, test_user):
    counts = {}
    for size in (2, 12):
        tour = Tour(user_id=test_user.id, title="Home")
        db_session.add(tour)
        await db_session.flush()
        scenes = [
            Scene(tour_id=tour.id, title=str(index), image_url="https://x/1.jpg", order_index=index)
            for index in range(size)
        ]
        db_session.add_all(scenes)
        await db_session.commit()
        wanted = [scene.id for scene in scenes[1::2] + scenes[::2]]
        with recorded_statements(db_session) as statements:
            result = await reorder_scenes(db_session, tour.id, test_user.id, wanted)
        counts[size] = len(statements)
        assert [(scene.id, scene.order_index) for scene in result] == [
            (scene_id, index) for index, scene_id in enumerate(wanted)
        ]
    assert counts[12] == counts[2]
