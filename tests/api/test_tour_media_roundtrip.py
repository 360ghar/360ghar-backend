"""Only unchanged, same-field owner preview tokens may round-trip."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.tours import FloorPlan, Hotspot, Scene
from app.services.r2 import keys
from app.services.tour import delivery
from tests.api.test_publication_v2 import fixture_tour
from tests.api.test_publication_v2 import store as store

pytestmark = pytest.mark.asyncio


async def ready(user_client, db_session, test_user, store):
    tour = await fixture_tour(db_session, test_user, store)

    async def image(name):
        key = keys.job_key(tour.storage_prefix, "edit", name + ".jpg")
        await store.put_bytes(store.private_bucket, key, name.encode(), content_type="image/jpeg")
        return delivery.register_generated(tour, key)

    scene = (
        await db_session.scalars(
            select(Scene).where(Scene.tour_id == tour.id).order_by(Scene.order_index)
        )
    ).first()
    scene.thumbnail_url = await image("thumb")
    scene.assets = {"web": {"url": scene.image_url, "width": 4096, "height": 2048}}
    tour.thumbnail_url = await image("cover")
    tour.settings = {"branding": {"logo_url": await image("logo")}}
    spot = Hotspot(
        id=str(uuid4()),
        scene_id=scene.id,
        type="info",
        content={"image_url": await image("info")},
        position={"yaw": 0, "pitch": 0},
        order_index=0,
    )
    floor = FloorPlan(tour_id=tour.id, name="Ground", image_url=await image("floor"))
    db_session.add_all([spot, floor])
    await db_session.commit()
    path = f"/api/v1/tours/{tour.id}"
    response = await user_client.post(path + "/publish")
    assert response.status_code == 200, response.text
    owner = (await user_client.get(path)).json()
    public = (await user_client.get(f"/api/v1/public/tours/{tour.id}")).json()
    return path, owner, public


async def test_owner_token_roundtrip_and_cross_field_rejection(
    user_client, db_session, test_user, store
):
    path, owner, public = await ready(user_client, db_session, test_user, store)
    scene = owner["scenes"][0]
    spot = scene["hotspots"][0]
    floor = owner["floor_plans"][0]
    logo = owner["settings"]["branding"]["logo_url"]
    assert all(
        "/preview/media/" in url
        for url in (
            logo,
            scene["thumbnail_url"],
            scene["image_url"],
            spot["content"]["image_url"],
            floor["image_url"],
            owner["thumbnail_url"],
        )
    )
    for method, url, patch in (
        (
            "patch",
            path,
            {
                "settings": {"branding": {"logo_url": logo, "primary_color": "#123456"}},
                "thumbnail_url": owner["thumbnail_url"],
            },
        ),
        (
            "patch",
            f"/api/v1/scenes/{scene['id']}",
            {
                "image_url": scene["image_url"],
                "thumbnail_url": scene["thumbnail_url"],
                "title": "New",
            },
        ),
        (
            "patch",
            f"/api/v1/hotspots/{spot['id']}",
            {"content": {"image_url": spot["content"]["image_url"], "text": "Updated"}},
        ),
        (
            "put",
            f"{path}/floor-plans/{floor['id']}",
            {"image_url": floor["image_url"], "name": "Updated"},
        ),
    ):
        response = await user_client.request(method, url, json=patch)
        assert response.status_code == 200, response.text
    after = (await user_client.get(path)).json()
    assert after["settings"]["branding"]["logo_url"] == logo
    assert after["scenes"][0]["assets"]["web"]["url"] == scene["image_url"]
    assert after["scenes"][0]["hotspots"][0]["content"]["text"] == "Updated"
    assert after["floor_plans"][0]["name"] == "Updated"
    for wrong in (scene["image_url"], logo.replace(owner["id"], "other"), public["thumbnail_url"]):
        res = await user_client.patch(path, json={"settings": {"branding": {"logo_url": wrong}}})
        assert res.status_code == 409, res.text
    live = await user_client.get(f"/api/v1/public/tours/{owner['id']}")
    assert (
        live.status_code == 200
        and live.json()["release_generation"] == public["release_generation"]
    )


@pytest.mark.parametrize(
    "action", ["logo", "floor", "scene", "disable", "replace", "delete", "create"]
)
async def test_real_media_mutation_revokes_release(
    action, user_client, db_session, test_user, store
):
    path, owner, public = await ready(user_client, db_session, test_user, store)
    scene = owner["scenes"][0]
    hotspot = f"/api/v1/hotspots/{scene['hotspots'][0]['id']}"
    new = "https://example.test/new.jpg"
    method, url, body = {
        "logo": ("patch", path, {"settings": {"branding": None}}),
        "floor": (
            "put",
            path + f"/floor-plans/{owner['floor_plans'][0]['id']}",
            {"image_url": new},
        ),
        "scene": ("patch", f"/api/v1/scenes/{scene['id']}", {"image_url": new}),
        "disable": ("patch", hotspot, {"is_active": False}),
        "replace": ("patch", hotspot, {"content": {"image_url": new}}),
        "delete": ("delete", hotspot, None),
        "create": (
            "post",
            f"/api/v1/scenes/{scene['id']}/hotspots",
            {"type": "info", "content": {"image_url": new}, "position": {"yaw": 10, "pitch": 0}},
        ),
    }[action]
    res = await user_client.request(method, url, json=body)
    assert res.status_code in (200, 201, 204), res.text
    assert (await user_client.get(path)).json()["status"] == "draft"
    assert (await user_client.get(f"/api/v1/public/tours/{owner['id']}")).status_code == 404
    assert (await user_client.get(public["scenes"][0]["image_url"])).status_code == 404


async def test_hidden_hotspot_media_is_owner_only_until_reactivation(
    user_client, db_session, test_user, store
):
    path, owner, _ = await ready(user_client, db_session, test_user, store)
    scene = owner["scenes"][0]
    spot = scene["hotspots"][0]
    endpoint = f"/api/v1/hotspots/{spot['id']}"
    hidden = await user_client.patch(endpoint, json={"is_active": False})
    assert hidden.status_code == 200
    link = await user_client.post(
        f"/api/v1/scenes/{scene['id']}/hotspots",
        json={
            "type": "link",
            "position": {"yaw": 0, "pitch": 0},
            "content": {"url": "https://example.test/contact"},
        },
    )
    assert link.status_code == 201, link.text
    published = await user_client.post(path + "/publish")
    assert published.status_code == 200, published.text
    public = (await user_client.get(f"/api/v1/public/tours/{owner['id']}")).json()
    active = public["scenes"][0]["hotspots"]
    assert [x["content"]["url"] for x in active] == ["https://example.test/contact"]
    records = (await user_client.get(path)).json()["scenes"][0]["hotspots"]
    inactive = next(s for s in records if s["id"] == spot["id"])
    assert inactive["content"]["image_url"] == spot["content"]["image_url"]
    assert (
        await user_client.patch(endpoint, json={"is_active": True, "content": inactive["content"]})
    ).status_code == 200
    assert (await user_client.get(path)).json()["status"] == "draft"


async def test_scene_edits_keep_usable_owner_media(user_client, db_session, test_user, store):
    path, owner, _ = await ready(user_client, db_session, test_user, store)
    scene = owner["scenes"][0]
    scene_path = f"/api/v1/scenes/{scene['id']}"
    spot = scene["hotspots"][0]
    hotspot_path = f"/api/v1/hotspots/{spot['id']}"

    async def check_media(url, expected):
        assert "/preview/media/" in url
        response = await user_client.get(url)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/jpeg"
        assert response.content == expected

    edit = await user_client.patch(scene_path, json={"title": "Bedroom"})
    assert edit.status_code == 200, edit.text
    assert edit.json()["title"] == "Bedroom"
    ids = [item["id"] for item in reversed(owner["scenes"])]
    reorder = await user_client.post(path + "/scenes/reorder", json={"scene_ids": ids})
    assert reorder.status_code == 200, reorder.text
    assert [s["id"] for s in reorder.json()["items"]] == ids
    for result in (edit.json(), reorder.json()["items"][-1]):
        assert result["image_url"] == scene["image_url"]
        assert result["thumbnail_url"] == scene["thumbnail_url"]
        assert result["assets"]["web"]["url"] == scene["image_url"]
        assert result["hotspots"][0]["content"] == spot["content"]
        await check_media(result["image_url"], b"0123456789")
        await check_media(result["assets"]["web"]["url"], b"0123456789")
        await check_media(result["thumbnail_url"], b"thumb")
        await check_media(result["hotspots"][0]["content"]["image_url"], b"info")

    listing = await user_client.get(scene_path + "/hotspots")
    assert listing.status_code == 200, listing.text
    assert listing.json()["items"][0]["content"] == spot["content"]
    await check_media(listing.json()["items"][0]["content"]["image_url"], b"info")
    for response in (
        await user_client.patch(hotspot_path, json={"title": "Window"}),
        await user_client.put(hotspot_path + "/position", json={"yaw": 5, "pitch": 6}),
    ):
        assert response.status_code == 200, response.text
        assert response.json()["content"] == spot["content"]
        await check_media(response.json()["content"]["image_url"], b"info")
