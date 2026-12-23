"""Publication, gallery, recipient and private delivery acceptance checks."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.enums import TourStatus
from app.models.tours import Scene, TourShareOpen
from app.services.r2 import keys
from app.services.r2.memory import InMemoryObjectStore
from app.services.tour import delivery
from tests.api.test_tour_property_link import _tour

pytestmark = pytest.mark.asyncio


@pytest.fixture
def store(monkeypatch):
    storage = InMemoryObjectStore()
    monkeypatch.setattr(settings, "TOUR_RELEASE_MODE", "review_required")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.test")
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", storage.public_base_url)
    monkeypatch.setattr(delivery, "get_object_store", lambda: storage)

    async def safe(media, urls):
        assert all(delivery.token_for(url) in media for url in urls)
        return True

    monkeypatch.setattr(delivery, "inspect_images", safe)
    return storage


async def fixture_tour(db, user, storage, prop=None):
    tour = await _tour(db, user, status=TourStatus.draft, property_id=prop)
    tour.storage_prefix = keys.new_storage_prefix()
    for scene in await db.scalars(select(Scene).where(Scene.tour_id == tour.id)):
        key = keys.job_key(tour.storage_prefix, "job", scene.id + ".jpg")
        scene.image_url = delivery.register_generated(tour, key)
        await storage.put_bytes(
            storage.private_bucket, key, b"0123456789", content_type="image/jpeg"
        )
    await db.commit()
    return tour


async def test_revoke_restore_and_range(user_client, db_session, test_user, store):
    t = await fixture_tour(db_session, test_user, store)
    url = f"/api/v1/tours/{t.id}"
    public = f"/api/v1/public/tours/{t.id}"
    owner = (await user_client.get(url)).json()["scenes"][0]["image_url"]
    assert "/preview/media/" in owner
    assert (await user_client.get(owner)).content == b"0123456789"
    result = await user_client.post(url + "/publish")
    assert result.status_code == 200, result.text
    visible = (await user_client.get(public)).json()
    media = visible["scenes"][0]["image_url"]
    assert "generated.invalid" not in str(visible)
    resp = await user_client.get(media, headers={"range": "bytes=2-4"})
    assert resp.status_code == 206 and resp.content == b"234"
    assert resp.headers["content-range"] == "bytes 2-4/10"
    assert "no-store" in resp.headers["cache-control"]
    assert (await user_client.head(media)).headers["content-length"] == "10"
    assert (await user_client.get(media, headers={"range": "bytes=20-"})).status_code == 416
    assert (await user_client.post(url + "/unpublish")).status_code == 200
    assert (await user_client.get(media)).status_code == 404
    assert (await user_client.post(url + "/publish")).status_code == 200
    new = (await user_client.get(public)).json()["scenes"][0]["image_url"]
    assert new != media and (await user_client.get(media)).status_code == 404
    assert (await user_client.get(new)).content == b"0123456789"


async def test_gallery_fallback_selection_and_external_url(
    user_client, db_session, test_user, test_property, store
):
    prop = test_property
    prop.virtual_tour_url = None
    a, b = [await fixture_tour(db_session, test_user, store, prop.id) for _ in range(2)]
    path = f"/api/v1/properties/{prop.id}/featured-tour"
    for tour in (a, b):
        res = await user_client.post(f"/api/v1/tours/{tour.id}/publish")
        assert res.status_code == 200, res.text
        await db_session.refresh(prop)
        assert prop.virtual_tour_url.endswith(tour.id)
    assert (await user_client.put(path, json={"tour_id": a.id})).json()["tour_id"] == a.id
    assert (await user_client.post(f"/api/v1/tours/{a.id}/unpublish")).status_code == 200
    await db_session.refresh(prop)
    assert prop.virtual_tour_url.endswith(b.id)
    prop.virtual_tour_url = "https://tours.360ghar.com.attacker.test/embed/wrong"
    await db_session.commit()
    assert (await user_client.put(path, json={"tour_id": b.id})).status_code == 409
    assert (await user_client.post(f"/api/v1/tours/{b.id}/unpublish")).status_code == 200
    await db_session.refresh(prop)
    assert "attacker.test" in prop.virtual_tour_url


async def test_recipient_replay_open_and_revoke(user_client, db_session, test_user, store):
    t = await fixture_tour(db_session, test_user, store)
    path = f"/api/v1/tours/{t.id}"
    assert (await user_client.post(path + "/publish")).status_code == 200
    body = {"request_id": str(uuid4())}
    links = path + "/share-links"
    created = await user_client.post(links, json=body)
    assert created.status_code == 201, created.text
    data = created.json()
    assert data == (await user_client.post(links, json=body)).json()
    html = await user_client.get(data["url"] + "?redirect=https://bad.example")
    assert html.status_code == 200 and "share_code=" in html.text and "bad.example" not in html.text
    assert not await db_session.scalar(select(TourShareOpen))
    public = "/api/v1/public/tours/" + t.id
    generation = (await user_client.get(public)).json()["release_generation"]
    event = {
        "share_code": data["code"],
        "release_generation": generation,
        "session_id": "device",
        "event_type": "session_start",
    }
    for _ in range(2):
        res = await user_client.post(public + "/events", json=event)
        assert res.status_code == 204, res.text
    assert (await user_client.get(links)).json()["items"][0]["opens"] == 1
    without_session = {key: value for key, value in event.items() if key != "session_id"}
    for headers in ({"x-session-id": "tablet"}, {"cookie": "session_id=phone"}):
        for _ in range(2):
            res = await user_client.post(public + "/events", json=without_session, headers=headers)
            assert res.status_code == 204, res.text
    assert (await user_client.get(links)).json()["items"][0]["opens"] == 3
    assert (await user_client.delete(links + "/" + data["id"])).status_code == 204
    assert (await user_client.get(data["url"])).status_code == 404
    assert (await user_client.post(public + "/events", json=event)).status_code == 404


async def test_review_fails_closed_and_flags(
    user_client, db_session, test_user, store, monkeypatch
):
    tour = await fixture_tour(db_session, test_user, store)
    url = f"/api/v1/tours/{tour.id}/publish"

    async def outage(*args):
        raise TimeoutError

    async def unsafe(*args):
        return False

    monkeypatch.setattr(delivery, "inspect_images", outage)
    assert (await user_client.post(url)).status_code == 503
    monkeypatch.setattr(delivery, "inspect_images", unsafe)
    assert (await user_client.post(url)).status_code == 409
    await db_session.refresh(tour)
    assert tour.status == "draft" and tour.moderation_status == "flagged"
    assert (await user_client.get(f"/api/v1/public/tours/{tour.id}")).status_code == 404


async def test_review_admin_preview_has_no_original_and_no_public_url(
    admin_client, db_session, test_user, store
):
    t = await fixture_tour(db_session, test_user, store)
    t.moderation_status = "flagged"
    await db_session.commit()
    preview = await admin_client.get(f"/api/v1/admin/tours/{t.id}/preview")
    assert preview.status_code == 200, preview.text
    assert "no-store" in preview.headers["cache-control"]
    assert "generated.invalid" not in preview.text and "jobs/" not in preview.text
    url = preview.json()["scenes"][0]["image_url"]
    assert (await admin_client.get(url)).content == b"0123456789"
    assert (await admin_client.get(f"/api/v1/public/tours/{t.id}")).status_code == 404


async def test_ledger_read_does_not_issue_grant(admin_client, test_user):
    path = f"/api/v1/admin/tours/credits/{test_user.id}"
    assert (await admin_client.get(path + "/ledger")).json()["items"] == []
    adjustment = await admin_client.post(
        path + "/adjust", json={"note": "verification", "delta": 5}
    )
    assert adjustment.status_code in (200, 201), adjustment.text
    results = await admin_client.get(path + "/ledger?reason=adjust&include_total=true")
    assert results.status_code == 200, results.text
    assert results.json()["total"] == 1 and results.json()["items"][0]["delta"] == 5


async def test_blocked_unmanaged_and_nonadmin(
    user_client, db_session, test_user, store, monkeypatch
):
    t = await _tour(db_session, test_user, status=TourStatus.draft)
    path = f"/api/v1/tours/{t.id}/publish"
    assert (await user_client.post(path)).json()["error"]["code"] == "TOUR_MEDIA_UNMANAGED"
    monkeypatch.setattr(settings, "TOUR_RELEASE_MODE", "blocked")
    assert (await user_client.post(path)).status_code == 503
    assert (await user_client.get(f"/api/v1/admin/tours/{t.id}/preview")).status_code == 403
    assert (
        await user_client.get(f"/api/v1/admin/tours/credits/{test_user.id}/ledger")
    ).status_code == 403


async def test_tiles_explicit_bounds_and_stale_events(user_client, db_session, test_user, store):
    t = await fixture_tour(db_session, test_user, store)
    scene = (await db_session.scalars(select(Scene).where(Scene.tour_id == t.id))).first()
    root = keys.scene_public_base(t.storage_prefix, scene.id, "rev") + "/tiles"
    await store.put_bytes(
        store.public_bucket, root + "/0/1_0.jpg", b"tile", content_type="image/jpeg"
    )
    scene.assets = {
        "tiles": {
            "base_url": store.public_url(root),
            "levels": [{"cols": 2, "rows": 1, "width": 1024}],
        }
    }
    await db_session.commit()
    path = f"/api/v1/tours/{t.id}"
    public = f"/api/v1/public/tours/{t.id}"
    assert (await user_client.post(path + "/publish")).status_code == 200
    data = (await user_client.get(public)).json()
    base = next(s["assets"]["tiles"]["base_url"] for s in data["scenes"] if s["assets"])
    assert base.endswith("/tiles") and "?" not in base
    assert (await user_client.get(base + "/0/1_0.jpg")).content == b"tile"
    assert (await user_client.get(base + "/0/2_0.jpg")).status_code == 404
    link = await user_client.post(path + "/share-links", json={"request_id": str(uuid4())})
    assert (await user_client.post(path + "/unpublish")).status_code == 200
    assert (await user_client.post(path + "/publish")).status_code == 200
    event = {
        "event_type": "session_start",
        "session_id": "stale",
        "share_code": link.json()["code"],
        "release_generation": data["release_generation"],
    }
    assert (await user_client.post(public + "/events", json=event)).status_code == 404
    assert (await user_client.get(base + "/0/1_0.jpg")).status_code == 404


async def test_lead_rejects_changed_property(
    user_client, db_session, test_user, test_property, store
):
    t = await fixture_tour(db_session, test_user, store, test_property.id)
    assert (await user_client.post(f"/api/v1/tours/{t.id}/publish")).status_code == 200
    body = {"tour_id": t.id, "property_id": test_property.id + 1, "phone": "9876543210"}
    mismatch = await user_client.post("/api/v1/leads", json=body)
    assert mismatch.status_code == 409, mismatch.text


async def test_moderation_approval_requires_current_preview(
    admin_client, db_session, test_user, store
):
    t = await fixture_tour(db_session, test_user, store)
    t.moderation_status = "flagged"
    await db_session.commit()
    path = f"/api/v1/admin/tours/{t.id}"
    prev = (await admin_client.get(path + "/preview")).json()
    request = {"action": "approve"}
    assert (await admin_client.post(path + "/moderation", json=request)).status_code == 409
    first, second, *_ = list(await db_session.scalars(select(Scene).where(Scene.tour_id == t.id)))
    first.image_url = second.image_url
    await db_session.commit()
    request["expected_review_revision"] = prev["review_revision"]
    res = await admin_client.post(path + "/moderation", json=request)
    assert res.status_code == 409, res.text
    request["expected_review_revision"] = (await admin_client.get(path + "/preview")).json()[
        "review_revision"
    ]
    res = await admin_client.post(path + "/moderation", json=request)
    assert res.status_code == 200, res.text
    assert res.json()["moderation_status"] == "approved"


async def test_ready_world_cannot_borrow_panorama_review(
    admin_client, db_session, test_user, store, monkeypatch
):
    from app.core.exceptions import ConflictException, TourUnderModerationError
    from app.models.enums import WorldStatus
    from app.models.tour_v2 import TourWorld
    from app.services.tour.tours import publish_tour, unpublish_tour
    from tests.api.test_tour_worlds import _world

    tour = await fixture_tour(db_session, test_user, store)
    world_id = await _world(db_session, tour.id, WorldStatus.ready)
    world = await db_session.get(TourWorld, world_id)
    await db_session.commit()
    tid, uid = tour.id, test_user.id
    path = f"/api/v1/admin/tours/{tid}"
    # External models are never fetched by the server or inserted into admin preview.
    with pytest.raises(ConflictException):
        await publish_tour(db_session, tid, uid)
    assert (await admin_client.get(path + "/preview")).status_code == 409

    key = keys.job_key(tour.storage_prefix, "render", "world.sog")
    world.url = delivery.register_generated(tour, key)
    await store.put_bytes(
        store.private_bucket, key, b"private model", content_type="application/octet-stream"
    )
    await db_session.commit()

    async def unexpected(*args):
        raise AssertionError("No vision call should be charged for a world requiring human review")

    monkeypatch.setattr(delivery, "inspect_images", unexpected)
    with pytest.raises(TourUnderModerationError):
        await publish_tour(db_session, tid, uid)
    public = f"/api/v1/public/tours/{tid}"
    assert (await admin_client.get(public)).status_code == 404
    preview = (await admin_client.get(path + "/preview")).json()
    url = preview["worlds"][0]["url"]
    assert "/admin/" in url and (await admin_client.get(url)).content == b"private model"
    approval = await admin_client.post(
        path + "/moderation",
        json={
            "action": "approve",
            "expected_review_revision": preview["review_revision"],
        },
    )
    assert approval.status_code == 200, approval.text
    await publish_tour(db_session, tid, uid)
    released = (await admin_client.get(public)).json()["worlds"][0]["url"]
    assert "/public/" in released and (await admin_client.get(released)).content == b"private model"
    await unpublish_tour(db_session, tid, uid)
    assert (await admin_client.get(released)).status_code == 404


async def test_vision_includes_all_staged_and_decluttered_variants(
    user_client, db_session, test_user, store, monkeypatch
):
    tour = await fixture_tour(db_session, test_user, store)
    scene = (await db_session.scalars(select(Scene).where(Scene.tour_id == tour.id))).first()
    variants = []
    for name in ("stage", "declutter"):
        key = keys.job_key(tour.storage_prefix, name, "edited.jpg")
        url = delivery.register_generated(tour, key)
        variants.append({"key": name, "url": url, "label": name, "provenance": "ai_edited"})
    scene.assets = {"variants": variants}
    await db_session.commit()
    inspected = []

    async def review(media, urls):
        inspected.extend(urls)
        return variants[-1]["url"] not in urls

    monkeypatch.setattr(delivery, "inspect_images", review)
    response = await user_client.post(f"/api/v1/tours/{tour.id}/publish")
    assert response.status_code == 409, response.text
    assert {scene.image_url, *(v["url"] for v in variants)} <= set(inspected)
    assert len(inspected) == len(set(inspected))
    assert (await user_client.get(f"/api/v1/public/tours/{tour.id}")).status_code == 404


async def test_owner_lists_project_managed_thumbnail_and_floor_plan(
    user_client, db_session, test_user, store
):
    from app.models.tours import FloorPlan

    t = await fixture_tour(db_session, test_user, store)
    key = keys.scene_public_base(t.storage_prefix, "image", "rev") + "/thumb.jpg"
    t.thumbnail_url = store.public_url(key)
    await store.put_bytes(store.public_bucket, key, b"thumbnail", content_type="image/jpeg")
    floor = keys.job_key(t.storage_prefix, "plans", "floor.jpg")
    db_session.add(
        FloorPlan(tour_id=t.id, name="Ground", image_url=delivery.register_generated(t, floor))
    )
    await store.put_bytes(store.private_bucket, floor, b"floor", content_type="image/jpeg")
    await db_session.commit()
    tours = await user_client.get("/api/v1/tours")
    plans = await user_client.get(f"/api/v1/tours/{t.id}/floor-plans")
    assert tours.status_code == plans.status_code == 200, (tours.text, plans.text)
    thumbnail = tours.json()["items"][0]["thumbnail_url"]
    drawing = plans.json()["items"][0]["image_url"]
    assert "/preview/media/" in thumbnail and "/preview/media/" in drawing
    assert (await user_client.get(thumbnail)).content == b"thumbnail"
    assert (await user_client.get(drawing)).content == b"floor"


async def test_empty_placeholder_keeps_live_release_until_its_image_arrives(
    user_client, db_session, test_user, store
):
    from app.schemas.tour import SceneCreate, SceneUpdate
    from app.services.tour.scenes import create_scene, update_scene

    tour = await fixture_tour(db_session, test_user, store)
    path = f"/api/v1/tours/{tour.id}"
    assert (await user_client.post(path + "/publish")).status_code == 200
    await db_session.refresh(tour)
    generation = tour.release_generation
    assert generation
    scene = await create_scene(db_session, tour.id, test_user.id, SceneCreate(image_url=""))
    await db_session.refresh(tour)
    assert tour.release_generation == generation
    image = "https://res.cloudinary.com/demo/image/upload/photo.jpg"
    await update_scene(db_session, scene.id, test_user.id, SceneUpdate(image_url=image))
    await db_session.refresh(tour)
    assert tour.release_generation != generation
