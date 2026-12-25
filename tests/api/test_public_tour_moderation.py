"""A flagged or rejected tour is hidden on every public path (tours v2, Task 8).

Public paths: the public tour and its scenes, viewer events, likes, the share
preview and the short link, the signed-in non-owner tour and scene reads, and
the tour link on a property. The owner still sees the tour and its
moderation state. An approved tour is public again.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from app.models.enums import TourModerationStatus, TourStatus, TourVisibility
from app.models.tours import Scene, Tour
from app.schemas.user import User as UserSchema
from app.services.tour.moderation import is_publicly_visible, publicly_visible_clause

pytestmark = pytest.mark.asyncio

_IMG = "https://res.cloudinary.com/demo/image/upload/pano.jpg"


@pytest_asyncio.fixture
async def act_as(test_app):
    """A client and a function that switches the signed-in user (None = guest)."""
    from app.api.api_v1.dependencies.auth import (
        get_current_active_user,
        get_current_admin,
        get_current_cached_active_user,
        get_current_user,
        get_current_user_optional,
    )

    deps = (
        get_current_user,
        get_current_active_user,
        get_current_cached_active_user,
        get_current_user_optional,
    )

    def _switch(user, *, admin: bool = False) -> None:
        for dep in (*deps, get_current_admin):
            test_app.dependency_overrides.pop(dep, None)
        if user is None:
            return
        schema = UserSchema.model_validate(user, from_attributes=True)

        async def _user():
            return schema

        for dep in deps:
            test_app.dependency_overrides[dep] = _user
        if admin:
            test_app.dependency_overrides[get_current_admin] = _user

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as ac:
        yield ac, _switch


async def _published_tour(
    db_session,
    owner,
    moderation: TourModerationStatus,
    *,
    property_id: int | None = None,
) -> tuple[str, str]:
    tour_id = str(uuid.uuid4())
    short_code = uuid.uuid4().hex[:6]
    db_session.add(
        Tour(
            id=tour_id,
            user_id=owner.id,
            property_id=property_id,
            title="Moderated tour",
            status=TourStatus.published,
            is_public=True,
            visibility=TourVisibility.public,
            short_code=short_code,
            moderation_status=moderation,
        )
    )
    await db_session.flush()
    db_session.add(Scene(id=str(uuid.uuid4()), tour_id=tour_id, image_url=_IMG, order_index=0))
    await db_session.commit()
    return tour_id, short_code


async def _public_statuses(client, tour_id: str, short_code: str) -> dict[str, int]:
    calls = {
        "public tour": client.get(f"/api/v1/public/tours/{tour_id}", params={"track": "false"}),
        "event": client.post(
            f"/api/v1/public/tours/{tour_id}/events", json={"event_type": "share"}
        ),
        "like": client.post(f"/api/v1/public/tours/{tour_id}/like"),
        "unlike": client.delete(f"/api/v1/public/tours/{tour_id}/like"),
        "share page": client.get(f"/share/tours/{tour_id}"),
        "short link": client.get(f"/v/{short_code}"),
    }
    return {name: (await call).status_code for name, call in calls.items()}


@pytest.mark.parametrize(
    "moderation", [TourModerationStatus.flagged, TourModerationStatus.rejected]
)
async def test_flagged_tour_hidden_on_every_public_path(
    act_as, db_session, test_user, test_user_2, moderation
):
    client, switch = act_as
    tour_id, short_code = await _published_tour(db_session, test_user, moderation)

    switch(None)
    statuses = await _public_statuses(client, tour_id, short_code)
    assert statuses == dict.fromkeys(statuses, 404), statuses

    switch(test_user_2)
    assert (await client.get(f"/api/v1/tours/{tour_id}")).status_code == 404
    assert (await client.get(f"/api/v1/tours/{tour_id}/scenes")).status_code == 404

    switch(test_user)
    owner = await client.get(f"/api/v1/tours/{tour_id}")
    assert owner.status_code == 200, owner.text
    assert owner.json()["moderation_status"] == moderation.value
    assert (await client.get(f"/api/v1/tours/{tour_id}/scenes")).status_code == 200


@pytest.mark.parametrize("moderation", [TourModerationStatus.none, TourModerationStatus.approved])
async def test_unflagged_tour_is_public(act_as, db_session, test_user, test_user_2, moderation):
    client, switch = act_as
    tour_id, short_code = await _published_tour(db_session, test_user, moderation)

    switch(None)
    statuses = await _public_statuses(client, tour_id, short_code)
    assert statuses == {
        "public tour": 200,
        "event": 204,
        "like": 200,
        "unlike": 200,
        "share page": 200,
        "short link": 200,
    }

    switch(test_user_2)
    viewer = await client.get(f"/api/v1/tours/{tour_id}")
    assert viewer.status_code == 200, viewer.text
    assert "moderation_status" not in viewer.json()


async def test_property_tour_link_skips_flagged_tour(
    act_as, db_session, test_user, test_admin_user, test_property
):
    client, switch = act_as
    property_id = test_property.id
    tour_id, _ = await _published_tour(
        db_session, test_user, TourModerationStatus.flagged, property_id=property_id
    )

    async def _links() -> list[tuple[str | None, str | None]]:
        detail = await client.get(f"/api/v1/properties/{property_id}")
        assert detail.status_code == 200, detail.text
        listed = await client.get("/api/v1/properties", params={"limit": 100})
        assert listed.status_code == 200, listed.text
        row = next(item for item in listed.json()["items"] if item["id"] == property_id)
        return [
            (detail.json()["tour_id"], detail.json()["tour_cover_pano_url"]),
            (row["tour_id"], row["tour_cover_pano_url"]),
        ]

    switch(None)
    assert await _links() == [(None, None), (None, None)]

    switch(test_admin_user, admin=True)
    approved = await client.post(
        f"/api/v1/admin/tours/{tour_id}/moderation", json={"action": "approve"}
    )
    assert approved.status_code == 200, approved.text

    switch(None)
    assert await _links() == [(tour_id, _IMG), (tour_id, _IMG)]

    await db_session.execute(
        update(Tour)
        .where(Tour.id == tour_id)
        .values(moderation_status=TourModerationStatus.rejected)
    )
    await db_session.commit()
    assert await _links() == [(None, None), (None, None)]


async def test_is_publicly_visible_reads_unflushed_tour_as_visible():
    """An unflushed Tour has moderation_status None (the column default comes at flush)."""
    assert is_publicly_visible(Tour(id="t", user_id=1, title="x")) is True
    for status, visible in (
        (TourModerationStatus.none, True),
        (TourModerationStatus.approved, True),
        (TourModerationStatus.flagged, False),
        (TourModerationStatus.rejected, False),
        ("flagged", False),
    ):
        tour = Tour(id="t", user_id=1, title="x", moderation_status=status)
        assert is_publicly_visible(tour) is visible, status


async def test_the_sql_rule_and_the_python_rule_agree_for_every_status(db_session, test_user):
    tours = [
        Tour(id=str(uuid.uuid4()), user_id=test_user.id, title="x", moderation_status=status)
        for status in TourModerationStatus
    ]
    db_session.add_all(tours)
    await db_session.flush()
    listed = await db_session.scalars(
        select(Tour.id).where(Tour.user_id == test_user.id, publicly_visible_clause())
    )
    assert set(listed) == {tour.id for tour in tours if is_publicly_visible(tour)}
