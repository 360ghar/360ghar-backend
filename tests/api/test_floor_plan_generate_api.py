"""API tests for POST /tours/{tour_id}/floor-plans/generate.

The endpoint is synchronous and deterministic: it reads the scenes' stored room
types and navigation hotspots, renders a schematic PNG (Pillow), uploads it
(mocked here), and saves or updates one floor-plan row.
"""

from __future__ import annotations

import uuid

import pytest

from app.models.enums import HotspotType, TourStatus, TourVisibility
from app.models.tours import Hotspot, Scene, Tour
from app.services.r2 import keys
from app.services.tour import delivery, floor_plans
from tests.api.test_publication_v2 import store as store

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"


async def _tour(db_session, owner, *, settings=None) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Layout Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
        settings=settings,
    )
    db_session.add(tour)
    await db_session.flush()
    return tour


async def _scene(db_session, tour: Tour, order_index: int, title: str, room_type=None) -> Scene:
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        title=title,
        image_url=_IMG,
        order_index=order_index,
        scene_metadata={"room_type": room_type} if room_type else None,
        is_processed=True,
    )
    db_session.add(scene)
    await db_session.flush()
    return scene


async def _nav(db_session, scene: Scene, target_scene_id: str, yaw: float) -> Hotspot:
    hotspot = Hotspot(
        id=str(uuid.uuid4()),
        scene_id=scene.id,
        type=HotspotType.navigation,
        position={"yaw": yaw, "pitch": -28.0},
        target_scene_id=target_scene_id,
        title="Go here",
        custom_data={"auto_generated": True, "spatial": True},
        order_index=0,
        is_active=True,
    )
    db_session.add(hotspot)
    await db_session.flush()
    return hotspot


@pytest.fixture
def storage(store, monkeypatch):
    monkeypatch.setattr(floor_plans, "get_object_store", lambda: store)
    return store


@pytest.mark.asyncio
async def test_generate_creates_plan_with_markers_and_uploads_png(
    user_client, db_session, test_user, storage
):
    tour = await _tour(db_session, test_user)
    living = await _scene(db_session, tour, 0, "Living room", "living_room")
    kitchen = await _scene(db_session, tour, 1, "Kitchen", "kitchen")
    tour.settings = {"initial_scene_id": living.id}
    await _nav(db_session, living, kitchen.id, -90.0)
    await _nav(db_session, kitchen, living.id, 90.0)
    await db_session.flush()

    response = await user_client.post(f"/api/v1/tours/{tour.id}/floor-plans/generate")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "Estimated layout (AI)"
    assert "/preview/media/" in body["image_url"]
    assert body["floor_number"] == 1
    assert {marker["scene_id"] for marker in body["markers"]} == {living.id, kitchen.id}
    for marker in body["markers"]:
        assert 0 <= marker["x"] <= 100
        assert 0 <= marker["y"] <= 100
        assert marker["label"]

    image = await user_client.get(body["image_url"])
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.content.startswith(b"\x89PNG")
    assert not storage.keys(storage.public_bucket)
    await db_session.refresh(tour)
    assert len(tour.generated_media) == 1
    key = next(iter(tour.generated_media.values()))
    assert key.startswith(keys.tour_root(tour.storage_prefix)) and key.endswith("/floor-plan.png")


@pytest.mark.asyncio
async def test_regenerate_replaces_the_generated_plan(user_client, db_session, test_user, storage):
    tour = await _tour(db_session, test_user)
    living = await _scene(db_session, tour, 0, "Living room", "living_room")
    kitchen = await _scene(db_session, tour, 1, "Kitchen", "kitchen")
    await _nav(db_session, living, kitchen.id, -90.0)

    tour.storage_prefix = keys.new_storage_prefix()
    for scene in (living, kitchen):
        key = keys.job_key(tour.storage_prefix, "job", scene.id + ".jpg")
        scene.image_url = delivery.register_generated(tour, key)
        await storage.put_bytes(
            storage.private_bucket, key, b"0123456789", content_type="image/jpeg"
        )
    tour.visibility = TourVisibility.public
    await db_session.commit()
    url = f"/api/v1/tours/{tour.id}"
    public = f"/api/v1/public/tours/{tour.id}"
    first = await user_client.post(url + "/floor-plans/generate")
    assert first.status_code == 200, first.text
    published = await user_client.post(url + "/publish")
    assert published.status_code == 200, published.text
    visible = (await user_client.get(public)).json()
    image_url = visible["floor_plans"][0]["image_url"]
    assert "generated.invalid" not in image_url and "/preview/" not in image_url
    assert (await user_client.get(image_url)).content.startswith(b"\x89PNG")
    second = await user_client.post(url + "/floor-plans/generate")
    assert second.status_code == 200, second.text
    assert first.json()["image_url"] != second.json()["image_url"]
    assert (await user_client.get(image_url)).status_code == 404
    assert (await user_client.post(url + "/publish")).status_code == 200
    assert first.json()["id"] == second.json()["id"]

    listed = await user_client.get(f"/api/v1/tours/{tour.id}/floor-plans")
    assert listed.status_code == 200, listed.text
    generated = [plan for plan in listed.json()["items"] if plan["name"] == "Estimated layout (AI)"]
    assert len(generated) == 1


@pytest.mark.asyncio
async def test_generate_needs_at_least_two_scenes(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)
    await _scene(db_session, tour, 0, "Only room", "living_room")

    response = await user_client.post(f"/api/v1/tours/{tour.id}/floor-plans/generate")
    assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_generate_is_scoped_to_the_owner(user_client, db_session, test_user_2):
    tour = await _tour(db_session, test_user_2)
    await _scene(db_session, tour, 0, "Living", "living_room")
    await _scene(db_session, tour, 1, "Kitchen", "kitchen")

    response = await user_client.post(f"/api/v1/tours/{tour.id}/floor-plans/generate")
    assert response.status_code in (403, 404), response.text
