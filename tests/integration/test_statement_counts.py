"""Work on many rows must not send one statement per row."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import event, insert, select

from app.models.conversations import Conversation, ConversationParticipant
from app.models.enums import LeaseStatus
from app.models.pm_finance import RentCharge
from app.models.pm_leases import Lease
from app.models.properties import Property, PropertyAmenity, PropertyImage
from app.models.tours import Scene, Tour
from app.models.users import User, UserSwipe
from app.services.pm_rent import generate_rent_charges
from app.services.swipe import batch_unswipe
from app.services.tour.scenes import reorder_scenes
from tests.fixtures.factories import (
    AmenityFactory,
    BookingFactory,
    PropertyFactory,
    SwipeFactory,
    VisitFactory,
)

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


async def test_a_reorder_touches_only_the_scenes_that_move(db_session, test_user):
    """A scene added by another request after the check keeps its place, as do unmoved scenes."""
    tour = Tour(user_id=test_user.id, title="Home")
    db_session.add(tour)
    await db_session.flush()
    long_ago = datetime(2020, 1, 1, tzinfo=timezone.utc)
    values = {"tour_id": tour.id, "image_url": "https://x/1.jpg", "updated_at": long_ago}
    scenes = [Scene(**values, title=str(index), order_index=index) for index in range(3)]
    db_session.add_all(scenes)
    await db_session.commit()
    first, second, third = [scene.id for scene in scenes]
    connection = db_session.bind.sync_connection

    def add_late_scene(conn, _cursor, statement, *_):
        if statement.startswith("UPDATE scenes"):
            conn.execute(insert(Scene.__table__).values(**values, title="late", order_index=3))

    event.listen(connection, "before_cursor_execute", add_late_scene)
    try:
        result = await reorder_scenes(db_session, tour.id, test_user.id, [second, first, third])
    finally:
        event.remove(connection, "before_cursor_execute", add_late_scene)

    late = result[-1]
    assert [(scene.id, scene.order_index) for scene in result] == [
        (second, 0), (first, 1), (third, 2), (late.id, 3),
    ]
    await db_session.refresh(late)
    assert late.title == "late"
    stored = await db_session.execute(
        select(Scene.id).where(Scene.tour_id == tour.id, Scene.updated_at == long_ago)
    )
    assert set(stored.scalars()) == {third, late.id}


async def _add_activity(db_session, me: User, number: int) -> None:
    """One more row for each list, every row with an owner, a listing and a peer of its own."""
    peer = User(
        supabase_user_id=f"peer-{number}",
        phone=f"+9198000000{number:02d}",
        full_name=f"Peer {number}",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(peer)
    amenity = await AmenityFactory.create(db_session, title=f"Amenity {number}")
    theirs = await PropertyFactory.create(db_session, owner=peer)
    mine = await PropertyFactory.create(db_session, owner=me, is_managed=True)
    conversation = Conversation(
        app="flatmates", created_by_user_id=me.id, status="active", source="listing_interest"
    )
    db_session.add(conversation)
    await db_session.flush()
    db_session.add_all(
        [
            PropertyImage(property_id=theirs.id, image_url="https://x/1.jpg"),
            PropertyAmenity(property_id=theirs.id, amenity_id=amenity.id),
            ConversationParticipant(conversation_id=conversation.id, user_id=me.id),
            ConversationParticipant(conversation_id=conversation.id, user_id=peer.id),
            Lease(
                property_id=mine.id,
                owner_id=me.id,
                tenant_user_id=peer.id,
                status=LeaseStatus.active,
                start_date=date(2025, 1, 1),
                end_date=date(2085, 12, 31),
                monthly_rent=30000,
                security_deposit=60000,
            ),
        ]
    )
    await SwipeFactory.create(db_session, me, theirs)
    await VisitFactory.create(db_session, me, theirs)
    await BookingFactory.create(db_session, me, theirs)


async def test_a_longer_list_needs_no_more_statements(authenticated_client, db_session, test_user):
    paths = (
        "/api/v1/properties/me",
        "/api/v1/properties/recommendations",
        "/api/v1/visits",
        "/api/v1/bookings",
        "/api/v1/swipes",
        "/api/v1/flatmates/conversations",
        "/api/v1/pm/properties",
        "/api/v1/pm/leases",
    )
    counts: dict[int, dict[str, int]] = {}
    for size, numbers in ((1, [0]), (4, [1, 2, 3])):
        for number in numbers:
            await _add_activity(db_session, test_user, number)
        await db_session.commit()
        counts[size] = {}
        for path in paths:
            db_session.expunge_all()
            with recorded_statements(db_session) as statements:
                response = await authenticated_client.get(path)
            assert response.status_code == 200, response.text
            assert len(response.json()["items"]) >= size, path
            counts[size][path] = len(statements)
    assert counts[4] == counts[1]
