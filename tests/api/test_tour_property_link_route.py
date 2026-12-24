"""Owner and administrator entry point for property links."""

from datetime import UTC, datetime

import pytest

from tests.api.test_tour_property_link import _tour

pytestmark = pytest.mark.asyncio


async def test_owner_links_own_property_and_unlinks_with_null(
    user_client, db_session, test_user, test_property
):
    tour = await _tour(db_session, test_user)
    path = f"/api/v1/tours/{tour.id}/property"
    for value in (test_property.id, test_property.id, None):
        result = await user_client.put(path, json={"property_id": value})
        assert result.status_code == 200, result.text
        assert result.json() == {"tour_id": tour.id, "property_id": value}
        await db_session.refresh(tour)
        assert tour.property_id == value


async def test_owner_cannot_link_another_property_403(
    user_client, db_session, test_user, test_user_2
):
    from tests.fixtures.factories import PropertyFactory

    other = await PropertyFactory.create(db_session, owner=test_user_2)
    tour = await _tour(db_session, test_user)
    response = await user_client.put(
        f"/api/v1/tours/{tour.id}/property", json={"property_id": other.id}
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "PROPERTY_OWNERSHIP_REQUIRED"
    await db_session.refresh(tour)
    assert tour.property_id is None


async def test_admin_links_any_live_tour(admin_client, db_session, test_user_2, test_property):
    tour = await _tour(db_session, test_user_2)
    result = await admin_client.put(
        f"/api/v1/tours/{tour.id}/property", json={"property_id": test_property.id}
    )
    assert result.status_code == 200 and result.json()["property_id"] == test_property.id


async def test_non_owner_non_admin_404(user_client, db_session, test_user_2, test_property):
    tour = await _tour(db_session, test_user_2)
    response = await user_client.put(
        f"/api/v1/tours/{tour.id}/property", json={"property_id": test_property.id}
    )
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "TOUR_NOT_FOUND"


async def test_missing_property_and_invalid_input(
    user_client, db_session, test_user, test_property
):
    tour = await _tour(db_session, test_user, property_id=test_property.id)
    path = f"/api/v1/tours/{tour.id}/property"
    result = await user_client.put(path, json={"property_id": 9223372036854775807})
    assert result.status_code == 404, result.text
    assert result.json()["error"]["code"] == "PROPERTY_NOT_FOUND"
    for invalid in (
        {},
        {"property_id": 0},
        {"property_id": 2**63},
        {"property_id": True},
        {"property_id": None, "is_admin": True},
    ):
        assert (await user_client.put(path, json=invalid)).status_code == 422
    await db_session.refresh(tour)
    assert tour.property_id == test_property.id


async def test_deleted_tour_is_404_even_for_admin(
    admin_client, db_session, test_user, test_property
):
    tour = await _tour(db_session, test_user)
    tour.deleted_at = tour.archived_at = datetime.now(UTC)
    await db_session.commit()
    result = await admin_client.put(
        f"/api/v1/tours/{tour.id}/property", json={"property_id": test_property.id}
    )
    assert result.status_code == 404
