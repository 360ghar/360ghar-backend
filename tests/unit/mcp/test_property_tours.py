"""Public-only portal syndication and OAuth checks."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.mcp.apps_sdk import AuthRequiredError
from app.mcp.tool_ops.properties import public_tour_gallery
from app.mcp.user import owner
from app.models.enums import TourModerationStatus, TourVisibility
from app.services.tour.publication import EMBED, select_featured
from app.services.tour.tours import publish_tour, unpublish_tour
from tests.api.test_publication_v2 import fixture_tour
from tests.api.test_publication_v2 import store as store
from tests.fixtures.factories import PropertyFactory

pytestmark = pytest.mark.asyncio


async def test_partner_gallery_revocation_and_visibility(db_session, test_user, store, monkeypatch):
    db = db_session
    p = await PropertyFactory.create(db, owner_id=test_user.id)
    unrelated = await PropertyFactory.create(db, owner_id=test_user.id)
    a, b, hidden, other = [
        await fixture_tour(db, test_user, store, pid) for pid in (p.id, p.id, p.id, unrelated.id)
    ]
    hidden.visibility = TourVisibility.unlisted
    hidden.is_public = False
    await db.commit()
    for tour in (a, b, hidden, other):
        await publish_tour(db, tour.id, test_user.id)

    async def gallery():
        return (await public_tour_gallery(db, property_id=p.id))["tours"]

    assert [item["tour_id"] for item in await gallery()] == [b.id, a.id]
    for selected in (None, "https://external.example/tour"):
        p.virtual_tour_url = selected
        await db.flush()
        assert [item["featured"] for item in await gallery()] == [False, False]
    p.virtual_tour_url = None
    await db.flush()
    await select_featured(db, p.id, a.id, test_user.id, False)

    async def database():
        yield db

    monkeypatch.setattr(owner, "get_db", database)
    monkeypatch.setattr(owner, "_get_user", AsyncMock(return_value=None))
    with pytest.raises(AuthRequiredError):
        await owner.get_property_tours(p.id)
    monkeypatch.setattr(owner, "_get_user", AsyncMock(return_value=test_user))
    response = await owner.get_property_tours(p.id)
    assert response["ok"]
    payload = response["data"]
    assert payload["attribution"] == "360Ghar"
    assert payload["tours"][0] == {
        "tour_id": a.id,
        "featured": True,
        "embed_url": EMBED + a.id,
        "viewer_url": "https://tours.360ghar.com/view/" + a.id,
    }
    assert set(payload) == {"property_id", "attribution", "tours"}
    assert other.id not in str(payload) and hidden.id not in str(payload)
    await unpublish_tour(db, a.id, test_user.id)
    assert [item["tour_id"] for item in await gallery()] == [b.id]
    p.is_available = False
    await db.commit()
    assert await gallery() == []
    p.is_available = True
    b.moderation_status = TourModerationStatus.flagged
    await db.commit()
    assert await gallery() == []
    b.moderation_status = TourModerationStatus.approved
    b.visibility = TourVisibility.private
    await db.commit()
    assert await gallery() == []
