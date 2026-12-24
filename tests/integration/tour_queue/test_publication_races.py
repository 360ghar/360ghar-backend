"""Use two real committed transactions. A stale decision must never win."""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from app.core.exceptions import ConflictException
from app.models.enums import TourStatus, TourVisibility
from app.models.properties import Property
from app.models.tours import Scene, Tour
from app.services.tour import delivery, publication
from app.services.tour.tours import publish_tour, unpublish_tour
from tests.api.test_publication_v2 import fixture_tour
from tests.api.test_publication_v2 import store as store
from tests.fixtures.factories import PropertyFactory

pytestmark = pytest.mark.asyncio


async def test_review_cannot_publish_concurrent_replacement(
    committed_session_factory, committed_user, store, monkeypatch
):
    factory = committed_session_factory
    async with factory() as db:
        t = await fixture_tour(db, committed_user, store)
        tid = t.id

    async def replace_during_review(*args):
        async with factory() as other:
            s = (await other.scalars(select(Scene).where(Scene.tour_id == tid))).first()
            # Change to another existing, permitted server-generated rendition.
            s.image_url = (
                await other.scalars(
                    select(Scene.image_url).where(Scene.tour_id == tid, Scene.id != s.id)
                )
            ).first()
            await other.commit()
        return True

    monkeypatch.setattr(delivery, "inspect_images", replace_during_review)
    async with factory() as db:
        with pytest.raises(ConflictException) as exc:
            await asyncio.wait_for(publish_tour(db, tid, committed_user.id), timeout=20)
        assert exc.value.error_code == "TOUR_REVIEW_CHANGED"
        assert (await db.get(Tour, tid)).status == TourStatus.draft


@pytest.fixture
async def committed_property(committed_session_factory, committed_user):
    async with committed_session_factory() as db:
        prop = await PropertyFactory.create(db, owner_id=committed_user.id)
        pid = prop.id
        await db.commit()
    try:
        yield pid
    finally:
        async with committed_session_factory() as db:
            await db.execute(delete(Tour).where(Tour.property_id == pid))
            await db.execute(delete(Property).where(Property.id == pid))
            await db.commit()


async def test_unpublish_waits_for_gallery_lock_then_preserves_owner_selection(
    committed_session_factory, committed_user, committed_property, monkeypatch
):
    factory = committed_session_factory
    uid = committed_user.id
    async with factory() as db:
        pid = committed_property
        prop = await db.get(Property, pid)
        a, b, c = [
            Tour(
                id=str(uuid4()),
                title="Test",
                user_id=uid,
                property_id=pid,
                status=TourStatus.published,
                visibility=TourVisibility.public,
                is_public=True,
            )
            for _ in range(3)
        ]
        prop.virtual_tour_url = publication.EMBED + a.id
        db.add_all([a, b, c])
        await db.commit()
        aid, bid = a.id, b.id
    entered = asyncio.Event()
    original = publication.locked_properties

    async def signal_lock(*args):
        entered.set()
        return await original(*args)

    monkeypatch.setattr(publication, "locked_properties", signal_lock)

    async def remove():
        async with factory() as db:
            await unpublish_tour(db, aid, uid)

    async with factory() as other:
        owner_choice = (await original(other, pid))[pid]
        task = asyncio.create_task(remove())
        await asyncio.wait_for(entered.wait(), timeout=10)
        assert not task.done()
        owner_choice.virtual_tour_url = publication.EMBED + bid
        await other.commit()
    await asyncio.wait_for(task, timeout=20)
    async with factory() as db:
        assert (await db.get(Property, pid)).virtual_tour_url == publication.EMBED + bid
        assert (await db.get(Tour, aid)).status == TourStatus.draft
