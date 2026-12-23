"""API tests for plan models (tours v2, Task 8).

GET, PUT and POST confirm on /tours/{tour_id}/plan-model. Owner only. A PUT
stores an unverified plan; a person confirms it. The stored JSON keeps the wire
key "schema".
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.models.enums import TourStatus, TourVisibility
from app.models.tour_v2 import PlanModel
from app.models.tours import FloorPlan, Scene, Tour
from app.schemas.user import User as UserSchema

pytestmark = pytest.mark.asyncio

_IMG = "https://res.cloudinary.com/demo/image/upload/plan.jpg"


@pytest_asyncio.fixture
async def act_as(test_app):
    """A client and a function that switches the signed-in user."""
    from app.api.api_v1.dependencies.auth import (
        get_current_active_user,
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

    def _switch(user) -> None:
        schema = UserSchema.model_validate(user, from_attributes=True)

        async def _user():
            return schema

        for dep in deps:
            test_app.dependency_overrides[dep] = _user

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as ac:
        yield ac, _switch


async def _tour(db_session, owner, *, published: bool = False) -> str:
    tour_id = str(uuid.uuid4())
    db_session.add(
        Tour(
            id=tour_id,
            user_id=owner.id,
            title="Plan tour",
            status=TourStatus.published if published else TourStatus.draft,
            is_public=published,
            visibility=TourVisibility.public if published else TourVisibility.private,
        )
    )
    await db_session.flush()
    db_session.add(Scene(id=str(uuid.uuid4()), tour_id=tour_id, image_url=_IMG, order_index=0))
    await db_session.flush()
    return tour_id


async def _floor_plan(db_session, tour_id: str) -> str:
    plan = FloorPlan(
        id=str(uuid.uuid4()),
        tour_id=tour_id,
        name="Ground",
        image_url=_IMG,
        floor_number=1,
        markers=[],
    )
    db_session.add(plan)
    await db_session.flush()
    return plan.id


def _plan() -> dict:
    return {
        "schema": "tours360.plan-model/1",
        "units": "m",
        "ceiling_height_m": 2.9,
        "walls": [
            {"id": "w1", "a": [0, 0], "b": [4, 0], "thickness_m": 0.2},
            {"id": "w2", "a": [4, 0], "b": [4, 3], "thickness_m": 0.2},
        ],
        "openings": [
            {"id": "d1", "wall_id": "w1", "kind": "door", "offset_m": 1.0, "width_m": 0.9}
        ],
        "rooms": [{"id": "r1", "name": "Living", "polygon": [[0, 0], [4, 0], [4, 3]]}],
    }


async def test_plan_model_put_get_confirm(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    floor_plan_id = await _floor_plan(db_session, tour_id)
    switch(test_user)

    missing = await client.get(f"/api/v1/tours/{tour_id}/plan-model")
    assert missing.status_code == 404, missing.text
    assert missing.json()["error"]["code"] == "PLAN_MODEL_NOT_FOUND"

    put = await client.put(
        f"/api/v1/tours/{tour_id}/plan-model",
        json={"source": "image", "floor_plan_id": floor_plan_id, "plan": _plan()},
    )
    assert put.status_code == 200, put.text
    body = put.json()
    assert body["tour_id"] == tour_id
    assert body["floor_index"] == 0
    assert body["floor_plan_id"] == floor_plan_id
    assert body["source"] == "image"
    assert body["verified"] is False
    assert body["verified_at"] is None
    assert body["plan"]["schema"] == "tours360.plan-model/1"
    assert body["plan"]["walls"][0]["id"] == "w1"
    assert "schema_id" not in body["plan"]

    stored = (
        await db_session.execute(select(PlanModel.plan).where(PlanModel.tour_id == tour_id))
    ).scalar_one()
    assert stored["schema"] == "tours360.plan-model/1"
    assert "schema_id" not in stored

    got = await client.get(f"/api/v1/tours/{tour_id}/plan-model", params={"floor_index": 0})
    assert got.status_code == 200, got.text
    assert got.json()["id"] == body["id"]
    assert got.json()["plan"] == body["plan"]

    confirmed = await client.post(f"/api/v1/tours/{tour_id}/plan-model/confirm")
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["verified"] is True
    assert confirmed.json()["verified_at"] is not None
    verified_by = (
        await db_session.execute(select(PlanModel.verified_by).where(PlanModel.id == body["id"]))
    ).scalar_one()
    assert verified_by == test_user.id

    # A new PUT is an unconfirmed plan again.
    changed = _plan()
    changed["ceiling_height_m"] = 3.1
    again = await client.put(
        f"/api/v1/tours/{tour_id}/plan-model", json={"source": "roomplan", "plan": changed}
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == body["id"]
    assert again.json()["verified"] is False
    assert again.json()["verified_at"] is None
    assert again.json()["source"] == "roomplan"
    assert again.json()["floor_plan_id"] is None
    assert again.json()["plan"]["ceiling_height_m"] == 3.1
    row = (
        await db_session.execute(
            select(PlanModel.verified, PlanModel.verified_by, PlanModel.verified_at).where(
                PlanModel.id == body["id"]
            )
        )
    ).one()
    assert tuple(row) == (False, None, None)


async def test_confirm_rejects_a_replacement_on_the_same_floor(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)
    path = f"/api/v1/tours/{tour_id}/plan-model"
    # Simulate a previous transaction. NOW() is fixed across this fixture's savepoints.
    db_session.add(
        PlanModel(
            tour_id=tour_id,
            source="image",
            plan=_plan(),
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
    )
    await db_session.flush()
    reviewed = (await client.get(path)).json()
    replacement = await client.put(
        path, json={"source": "roomplan", "plan": {**_plan(), "ceiling_height_m": 3.1}}
    )
    assert replacement.json()["id"] == reviewed["id"]
    assert replacement.json()["updated_at"] != reviewed["updated_at"]

    stale = await client.post(
        f"{path}/confirm", params={"expected_updated_at": reviewed["updated_at"]}
    )
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["code"] == "PLAN_MODEL_CHANGED"
    assert (await client.get(path)).json() == replacement.json()


async def test_confirm_accepts_matching_instant_and_requires_offset(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)
    path = f"/api/v1/tours/{tour_id}/plan-model"
    stored = await client.put(path, json={"source": "image", "plan": _plan()})
    updated = datetime.fromisoformat(stored.json()["updated_at"])
    naive = await client.post(
        f"{path}/confirm", params={"expected_updated_at": updated.replace(tzinfo=None).isoformat()}
    )
    assert naive.status_code == 422, naive.text
    local = updated.astimezone(timezone(timedelta(hours=5, minutes=30)))
    confirmed = await client.post(
        f"{path}/confirm", params={"expected_updated_at": local.isoformat()}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["verified"] is True


async def test_plan_model_floors_are_separate(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)

    put = await client.put(
        f"/api/v1/tours/{tour_id}/plan-model",
        json={"floor_index": 1, "source": "video", "plan": _plan()},
    )
    assert put.status_code == 200, put.text
    assert put.json()["floor_index"] == 1

    assert (await client.get(f"/api/v1/tours/{tour_id}/plan-model")).status_code == 404
    floor_one = await client.get(f"/api/v1/tours/{tour_id}/plan-model", params={"floor_index": 1})
    assert floor_one.status_code == 200, floor_one.text
    assert (await client.post(f"/api/v1/tours/{tour_id}/plan-model/confirm")).status_code == 404
    confirmed = await client.post(
        f"/api/v1/tours/{tour_id}/plan-model/confirm", params={"floor_index": 1}
    )
    assert confirmed.status_code == 200, confirmed.text


async def test_plan_model_rejects_foreign_floor_plan(act_as, db_session, test_user, test_user_2):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    other_tour = await _tour(db_session, test_user_2)
    foreign_plan = await _floor_plan(db_session, other_tour)
    own_other_tour = await _tour(db_session, test_user)
    own_foreign_plan = await _floor_plan(db_session, own_other_tour)
    switch(test_user)

    for plan_id in (foreign_plan, own_foreign_plan, str(uuid.uuid4())):
        response = await client.put(
            f"/api/v1/tours/{tour_id}/plan-model",
            json={"source": "image", "floor_plan_id": plan_id, "plan": _plan()},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "FLOOR_PLAN_NOT_IN_TOUR"


async def test_plan_model_owner_only(act_as, db_session, test_user, test_user_2):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user, published=True)
    switch(test_user)
    assert (
        await client.put(
            f"/api/v1/tours/{tour_id}/plan-model", json={"source": "image", "plan": _plan()}
        )
    ).status_code == 200

    switch(test_user_2)
    assert (await client.get(f"/api/v1/tours/{tour_id}/plan-model")).status_code == 404
    assert (
        await client.put(
            f"/api/v1/tours/{tour_id}/plan-model", json={"source": "image", "plan": _plan()}
        )
    ).status_code == 404
    assert (await client.post(f"/api/v1/tours/{tour_id}/plan-model/confirm")).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"source": "image", "plan": {**_plan(), "schema": "other/1"}},
        {
            "source": "image",
            "plan": {
                **_plan(),
                "openings": [
                    {"id": "d", "wall_id": "nope", "kind": "door", "offset_m": 0, "width_m": 1}
                ],
            },
        },
        {"source": "lidar", "plan": _plan()},
        {"source": "image", "floor_index": 201, "plan": _plan()},
        {"source": "image", "floor_index": -1, "plan": _plan()},
        {"source": "image"},
        {"source": "image", "plan": _plan(), "verified": True},
    ],
)
async def test_plan_model_rejects_bad_bodies(act_as, db_session, test_user, body):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)

    response = await client.put(f"/api/v1/tours/{tour_id}/plan-model", json=body)

    assert response.status_code == 422, response.text
