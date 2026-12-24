"""API tests for the tour-to-property link (tours.property_id).

Covers link and unlink through the tour routes, the ownership check, the
property_id field on the public tour, and tour_id / tour_cover_pano_url on
the property list and detail responses.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.models.enums import TourStatus, TourVisibility
from app.models.tours import Scene, Tour
from tests.fixtures.factories import PropertyFactory

_COVER = "https://res.cloudinary.com/demo/image/upload/first.jpg"
_SECOND = "https://res.cloudinary.com/demo/image/upload/second.jpg"


@pytest_asyncio.fixture
async def other_user_client(test_app, test_user_2):
    """Authenticated as test_user_2, who owns neither the tour nor test_property."""
    from app.api.api_v1.dependencies.auth import (
        get_current_active_user,
        get_current_cached_active_user,
        get_current_user,
        get_current_user_optional,
    )
    from app.schemas.user import User as UserSchema

    schema = UserSchema.model_validate(test_user_2, from_attributes=True)

    async def _user():
        return schema

    test_app.dependency_overrides[get_current_user] = _user
    test_app.dependency_overrides[get_current_active_user] = _user
    test_app.dependency_overrides[get_current_cached_active_user] = _user
    test_app.dependency_overrides[get_current_user_optional] = _user
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as ac:
        yield ac
    test_app.dependency_overrides.clear()


async def _tour(
    db_session,
    owner,
    *,
    property_id: int | None = None,
    status: TourStatus = TourStatus.published,
    visibility: TourVisibility = TourVisibility.public,
) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        property_id=property_id,
        title="Linked tour",
        status=status,
        is_public=visibility == TourVisibility.public,
        visibility=visibility,
    )
    db_session.add(tour)
    await db_session.flush()
    # Inserted out of order: the cover must come from the lowest order_index.
    db_session.add(Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url=_SECOND, order_index=1))
    db_session.add(Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url=_COVER, order_index=0))
    await db_session.flush()
    return tour


@pytest.mark.asyncio
async def test_create_links_owned_property(user_client, test_property):
    response = await user_client.post(
        "/api/v1/tours", json={"title": "Flat tour", "property_id": test_property.id}
    )

    assert response.status_code == 201, response.text
    assert response.json()["property_id"] == test_property.id


@pytest.mark.asyncio
async def test_update_links_then_unlinks(user_client, db_session, test_user, test_property):
    tour = await _tour(db_session, test_user, status=TourStatus.draft)

    linked = await user_client.patch(
        f"/api/v1/tours/{tour.id}", json={"property_id": test_property.id}
    )
    assert linked.status_code == 200, linked.text
    assert linked.json()["property_id"] == test_property.id

    listed = await user_client.get("/api/v1/tours")
    assert listed.json()["items"][0]["property_id"] == test_property.id

    unlinked = await user_client.patch(f"/api/v1/tours/{tour.id}", json={"property_id": None})
    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["property_id"] is None


@pytest.mark.asyncio
async def test_link_to_other_users_property_is_403(
    other_user_client, db_session, test_user_2, test_property
):
    created = await other_user_client.post(
        "/api/v1/tours", json={"title": "Not mine", "property_id": test_property.id}
    )
    assert created.status_code == 403, created.text
    assert created.json()["error"]["code"] == "PROPERTY_OWNERSHIP_REQUIRED"

    tour = await _tour(db_session, test_user_2, status=TourStatus.draft)
    updated = await other_user_client.patch(
        f"/api/v1/tours/{tour.id}", json={"property_id": test_property.id}
    )
    assert updated.status_code == 403, updated.text


@pytest.mark.asyncio
async def test_link_to_missing_property_is_404(user_client):
    response = await user_client.post(
        "/api/v1/tours", json={"title": "Ghost", "property_id": 987654321}
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "PROPERTY_NOT_FOUND"


@pytest.mark.asyncio
async def test_admin_may_link_any_property(admin_client, test_property):
    response = await admin_client.post(
        "/api/v1/tours", json={"title": "Admin tour", "property_id": test_property.id}
    )

    assert response.status_code == 201, response.text
    assert response.json()["property_id"] == test_property.id


@pytest.mark.asyncio
async def test_public_tour_carries_property_id(guest_client, db_session, test_user, test_property):
    tour = await _tour(db_session, test_user, property_id=test_property.id)

    response = await guest_client.get(f"/api/v1/public/tours/{tour.id}", params={"track": "false"})

    assert response.status_code == 200, response.text
    assert response.json()["property_id"] == test_property.id


@pytest.mark.asyncio
async def test_property_list_and_detail_carry_tour_fields(
    user_client, db_session, test_user, test_property
):
    tour = await _tour(db_session, test_user, property_id=test_property.id)
    unlinked = await PropertyFactory.create(db_session, owner=test_user, title="No tour")

    mine = await user_client.get("/api/v1/properties/me")
    assert mine.status_code == 200, mine.text
    by_id = {item["id"]: item for item in mine.json()["items"]}
    assert by_id[test_property.id]["tour_id"] == tour.id
    assert by_id[test_property.id]["tour_cover_pano_url"] == _COVER
    assert by_id[unlinked.id]["tour_id"] is None
    assert by_id[unlinked.id]["tour_cover_pano_url"] is None

    detail = await user_client.get(f"/api/v1/properties/{test_property.id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["tour_id"] == tour.id
    assert detail.json()["tour_cover_pano_url"] == _COVER


@pytest.mark.asyncio
async def test_private_or_draft_tour_is_not_exposed_on_property(
    guest_client, db_session, test_user, test_property
):
    await _tour(db_session, test_user, property_id=test_property.id, status=TourStatus.draft)
    await _tour(
        db_session,
        test_user,
        property_id=test_property.id,
        visibility=TourVisibility.private,
    )

    detail = await guest_client.get(f"/api/v1/properties/{test_property.id}")

    assert detail.status_code == 200, detail.text
    assert detail.json()["tour_id"] is None
    assert detail.json()["tour_cover_pano_url"] is None


@pytest.mark.asyncio
async def test_unlisted_tour_is_not_exposed_on_property(
    guest_client, db_session, test_user, test_property
):
    await _tour(
        db_session,
        test_user,
        property_id=test_property.id,
        visibility=TourVisibility.unlisted,
    )

    detail = await guest_client.get(f"/api/v1/properties/{test_property.id}")

    assert detail.status_code == 200, detail.text
    assert detail.json()["tour_id"] is None
    assert detail.json()["tour_cover_pano_url"] is None

    listed = await guest_client.get("/api/v1/properties", params={"limit": 100})
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == test_property.id)
    assert row["tour_id"] is None
    assert row["tour_cover_pano_url"] is None


@pytest.mark.asyncio
async def test_cards_refresh_cached_public_links(
    guest_client, db_session, test_user, test_property
):
    from app.models.enums import TourModerationStatus
    from app.services.tour.publication import EMBED

    public = await _tour(db_session, test_user, property_id=test_property.id)
    unlisted = await _tour(
        db_session, test_user, property_id=test_property.id, visibility=TourVisibility.unlisted
    )

    async def card_url():
        await db_session.flush()
        response = await guest_client.get("/api/v1/properties/cards", params={"limit": 100})
        assert response.status_code == 200, response.text
        row = next(r for r in response.json()["items"] if r["id"] == test_property.id)
        assert "tour_id" not in row and "tour_cover_pano_url" not in row
        return row["virtual_tour_url"]

    test_property.virtual_tour_url = None
    assert await card_url() == EMBED + public.id
    test_property.virtual_tour_url = "https://example.org/tour"
    assert await card_url() == "https://example.org/tour"
    other = await _tour(db_session, test_user, property_id=test_property.id)
    test_property.virtual_tour_url = EMBED + other.id
    assert await card_url() == EMBED + other.id
    other.moderation_status = TourModerationStatus.flagged
    assert await card_url() == EMBED + public.id
    public.status = TourStatus.draft
    test_property.virtual_tour_url = EMBED + unlisted.id
    assert await card_url() is None


@pytest.mark.asyncio
async def test_showcase_lookup_uses_fresh_rows_without_counting_views(
    guest_client, db_session, test_user, test_property, monkeypatch
):
    from app.core.cache import PropertyCacheManager

    async def unexpected_cache(*args, **kwargs):
        pytest.fail("ID lookups must not use a cached listing")

    monkeypatch.setattr(PropertyCacheManager, "get_cached_properties", unexpected_cache)
    monkeypatch.setattr(PropertyCacheManager, "cache_properties", unexpected_cache)
    views = test_property.view_count

    async def lookup():
        response = await guest_client.get("/api/v1/properties", params={"ids": test_property.id})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["cloudflare-cdn-cache-control"] == "no-store"
        rows = response.json()["items"]
        assert [item["id"] for item in rows] == [test_property.id]
        return rows[0]

    assert (await lookup())["tour_id"] is None
    linked = await _tour(db_session, test_user, property_id=test_property.id)
    assert (await lookup())["tour_id"] == linked.id
    linked.visibility = TourVisibility.private
    await db_session.flush()
    assert (await lookup())["tour_id"] is None
    await db_session.refresh(test_property)
    assert test_property.view_count == views
