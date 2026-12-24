"""A saved layout participates in release review just like a changed panorama."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.exceptions import ConflictException, TourUnderModerationError
from app.models.enums import SceneProvenance, WorldStatus
from app.models.tour_v2 import PlanModel, TourWorld
from app.models.tours import Scene
from app.schemas.tour import PlanModelPut
from app.schemas.tour_assets import PlanModelData
from app.services.r2 import keys
from app.services.tour import delivery
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.plan_models import (
    confirm_plan_model,
    put_plan_model,
    upsert_estimated_plan_model,
)
from app.services.tour.tours import publish_tour
from tests.api.test_plan_models import act_as as act_as
from tests.api.test_publication_v2 import fixture_tour
from tests.api.test_publication_v2 import store as store
from tests.api.test_tour_worlds import _world

pytestmark = pytest.mark.asyncio


def layout(x=2):
    return {
        "schema": "tours360.plan-model/1",
        "units": "m",
        "rooms": [
            {
                "id": "private-room",
                "name": "private-name",
                "room_type": "private-label",
                "polygon": [[0, 0], [5, 0], [5, 5], [0, 5], [0, 0]],
            }
        ],
        "walls": [{"id": "private-wall", "a": [0, 0], "b": [5, 0], "thickness_m": 0.14}],
        "openings": [
            {
                "id": "private-door",
                "kind": "door",
                "wall_id": "private-wall",
                "offset_m": 2,
                "width_m": 1,
            }
        ],
        "furniture": [
            {
                "id": "private-bed",
                "kind": "bed",
                "room_id": "private-room",
                "x": x,
                "z": 2,
                "width_m": 1,
                "depth_m": 2,
                "height_m": 0.8,
                "yaw_deg": 30,
            }
        ],
    }


async def test_owner_save_stale_edit_revoke_republish_and_other_account(
    act_as, db_session, test_user, test_user_2, store
):
    tour = await fixture_tour(db_session, test_user, store)
    # The fixture inserts scene 1 before the cover. SQL row order is unspecified.
    scene = (
        await db_session.scalars(
            select(Scene).where(Scene.tour_id == tour.id, Scene.order_index == 0)
        )
    ).one()
    scene_id = scene.id
    scene.provenance = SceneProvenance.rendered_from_plan
    scene.room_key = delivery.render_room_key("private-room")
    scene.floor_index = 0
    await db_session.commit()
    client, switch = act_as
    switch(test_user)
    path = f"/api/v1/tours/{tour.id}"
    plan = path + "/plan-model"
    public = f"/api/v1/public/tours/{tour.id}"
    first = {"source": "video", "plan": layout(), "expected_updated_at": None}
    initial = await client.put(plan, json=first)
    assert initial.status_code == 200, initial.text
    assert (await client.put(plan, json=first)).status_code == 409
    assert (await client.post(path + "/publish")).status_code == 200
    estimate = (await client.get(public)).json()["plan_models"][0]
    assert not estimate["verified"] and not estimate.get("furniture") and not estimate["openings"]
    assert "private-" not in str(estimate)
    params = {"expected_updated_at": initial.json()["updated_at"]}
    headers = {"Idempotency-Key": "layout-review-1"}
    confirmed = await client.post(plan + "/confirm", params=params, headers=headers)
    assert confirmed.status_code == 200 and confirmed.json()["verified"]
    assert (await client.get(public)).status_code == 404
    assert (await client.post(path + "/publish")).status_code == 200
    live = (await client.get(public)).json()
    projected = live["plan_models"][0]
    # A new schema field must be reviewed before it can leave the owner view.
    assert (
        set(projected)
        == set(estimate)
        == {
            "floor_index",
            "verified",
            "units",
            "north_deg",
            "ceiling_height_m",
            "rooms",
            "walls",
            "openings",
            "furniture",
        }
    )
    for floor in (estimate, projected):
        assert set(floor["rooms"][0]) == {"id", "room_type", "polygon"}
        assert set(floor["walls"][0]) == {"id", "a", "b", "thickness_m"}
        assert floor["rooms"][0]["room_type"] is None
    assert set(projected["openings"][0]) == {
        "id",
        "kind",
        "wall_id",
        "offset_m",
        "width_m",
        "height_m",
        "sill_m",
    }
    assert set(projected["furniture"][0]) == {
        "id",
        "kind",
        "room_id",
        "x",
        "z",
        "yaw_deg",
        "width_m",
        "depth_m",
        "height_m",
    }
    assert "private-" not in str(projected)
    opaque = projected["rooms"][0]["id"]
    assert live["scenes"][0]["id"] == scene_id
    assert live["scenes"][0]["room_key"] == opaque
    assert live["scenes"][1]["room_key"] is None
    page = (await client.get(public + "/scenes")).json()
    assert page["items"][0]["id"] == scene_id
    assert page["items"][0]["room_key"] == opaque
    assert page["items"][1]["room_key"] is None
    owner = (await client.get(path)).json()["scenes"]
    assert owner[0]["id"] == scene_id
    assert owner[0]["room_key"] == delivery.render_room_key("private-room")
    assert owner[1]["room_key"] is None
    for key in ["frame-0", "frame-19"]:
        from types import SimpleNamespace

        video = SimpleNamespace(room_key=key, provenance=SceneProvenance.ai_generated)
        assert (
            delivery.project_room_keys(
                SimpleNamespace(id="tour", release_generation="generation", release_manifest=None),
                video,
            ).room_key
            == key
        )
    assert projected["furniture"][0]["room_id"] == projected["rooms"][0]["id"]
    assert projected["openings"][0]["wall_id"] == projected["walls"][0]["id"]
    old = live["scenes"][0]["image_url"]
    assert (await client.get(old)).status_code == 200
    assert (
        await client.post(plan + "/confirm", params=params, headers=headers)
    ).json() == confirmed.json()
    assert (await client.get(old)).status_code == 200
    edit = {
        "source": "video",
        "plan": layout(3),
        "expected_updated_at": confirmed.json()["updated_at"],
    }
    await db_session.refresh(test_user_2)
    switch(test_user_2)
    assert (await client.get(plan)).status_code == 404
    assert (await client.put(plan, json=edit)).status_code == 404
    await db_session.refresh(test_user)
    switch(test_user)
    changed = await client.put(plan, json=edit)
    assert changed.status_code == 200 and not changed.json()["verified"]
    assert (await client.get(old)).status_code == 404
    assert (await client.get(public)).status_code == 404
    assert (await client.post(plan + "/confirm", params=params, headers=headers)).status_code == 409
    assert (await client.put(plan, json=edit)).status_code == 409
    assert (
        await client.post(
            plan + "/confirm", params={"expected_updated_at": changed.json()["updated_at"]}
        )
    ).status_code == 200
    assert (await client.post(path + "/publish")).status_code == 200
    revised = (await client.get(public)).json()
    assert revised["release_generation"] != live["release_generation"]
    assert revised["plan_models"][0]["furniture"][0]["x"] == 3
    assert revised["plan_models"][0]["walls"][0]["id"] != projected["walls"][0]["id"]
    assert (await client.get(old)).status_code == 404
    # Defense in depth against a stale writer bypassing invalidation.
    row = await db_session.scalar(select(PlanModel).where(PlanModel.tour_id == tour.id))
    row.plan = layout(1.5)
    await db_session.commit()
    assert not (await client.get(public)).json()["plan_models"]


async def test_ready_world_cannot_borrow_approval_after_only_layout_changes(
    admin_client, db_session, test_user, store
):
    tour = await fixture_tour(db_session, test_user, store)
    tid, uid = tour.id, test_user.id
    world = await db_session.get(TourWorld, await _world(db_session, tid, WorldStatus.ready))
    world.url = delivery.register_generated(
        tour, keys.job_key(tour.storage_prefix, "render", "world.sog")
    )
    await db_session.commit()

    async def save(x):
        row = await put_plan_model(
            db_session,
            tid,
            uid,
            PlanModelPut.model_validate({"source": "video", "plan": layout(x)}),
        )
        return await confirm_plan_model(db_session, tid, uid, expected_updated_at=row.updated_at)

    await save(2)
    with pytest.raises(TourUnderModerationError):
        await publish_tour(db_session, tid, uid)
    path = f"/api/v1/admin/tours/{tid}"

    async def preview():
        result = await admin_client.get(path + "/preview")
        assert result.status_code == 200, result.text
        return result.json()

    before = await preview()
    assert before["plan_models"][0]["furniture"][0]["x"] == 2
    await save(3)
    old = {"action": "approve", "expected_review_revision": before["review_revision"]}
    assert (await admin_client.post(path + "/moderation", json=old)).status_code == 409
    now = await preview()
    assert now["plan_models"][0]["furniture"][0]["x"] == 3
    assert (
        await admin_client.post(
            path + "/moderation", json={**old, "expected_review_revision": now["review_revision"]}
        )
    ).status_code == 200
    await publish_tour(db_session, tid, uid)
    await save(2)
    with pytest.raises(TourUnderModerationError):
        await publish_tour(db_session, tid, uid)
    with pytest.raises(ConflictException):
        await put_plan_model(
            db_session,
            tid,
            uid,
            PlanModelPut.model_validate(
                {"source": "video", "plan": layout(), "expected_updated_at": None}
            ),
        )


async def test_furniture_and_opening_bounds(user_client, db_session, test_user, store):
    tour = await fixture_tour(db_session, test_user, store)
    path = f"/api/v1/tours/{tour.id}/plan-model"
    for attribute, value in [
        ("x", 0.2),
        ("room_id", "unknown"),
        ("height_m", 4),
        ("yaw_deg", 360),
        ("kind", "script"),
    ]:
        data = layout()
        data["furniture"][0][attribute] = value
        assert (
            await user_client.put(path, json={"plan": data, "source": "image"})
        ).status_code == 422
    data = layout()
    data["openings"][0]["offset_m"] = 4.5
    assert (await user_client.put(path, json={"plan": data, "source": "image"})).status_code == 422


@pytest.mark.parametrize(
    "source,verified,expected",
    [
        (None, False, "written"),
        ("panoramas", False, "written"),
        ("panoramas", True, "kept_verified"),
        ("video", False, "kept_other_source"),
    ],
)
async def test_assembly_revokes_only_written_plan_revisions(
    user_client, db_session, test_user, store, source, verified, expected
):
    tour = await fixture_tour(db_session, test_user, store)
    tid, uid = tour.id, test_user.id
    if source:
        await put_plan_model(
            db_session, tid, uid, PlanModelPut.model_validate({"source": source, "plan": layout()})
        )
    if verified:
        await confirm_plan_model(db_session, tid, uid)
    await publish_tour(db_session, tid, uid)
    public = f"/api/v1/public/tours/{tid}"
    before = (await user_client.get(public)).json()
    old_image = before["scenes"][0]["image_url"]

    await get_owned_live_tour(db_session, tid, uid, lock=True)
    estimate = PlanModelData.model_validate({**layout(), "north_deg": 37})
    assert await upsert_estimated_plan_model(db_session, tid, estimate) == expected
    await db_session.commit()
    if expected == "written":
        assert (await user_client.get(public)).status_code == 404
        assert (await user_client.get(old_image)).status_code == 404
        await publish_tour(db_session, tid, uid)
        after = (await user_client.get(public)).json()
        assert after["release_generation"] != before["release_generation"]
        assert after["plan_models"][0]["north_deg"] == 37
    else:
        after = (await user_client.get(public)).json()
        assert after["release_generation"] == before["release_generation"]
        assert after["plan_models"] == before["plan_models"]
