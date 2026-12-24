"""Panorama intake checks metadata, protects attached keys and replays a batch safely."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.tours import AIJob, Scene
from app.services.r2 import keys as media_keys
from app.services.tour import delivery
from tests.api.test_scene_from_upload import _original, _tour
from tests.api.test_scene_from_upload import store as store
from tests.fixtures.intake import CROP, HEIC, panorama, xmp

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (panorama(dual=True), "INSTA360_EXPORT_REQUIRED"),
        (panorama((400, 300)), "NOT_A_PANORAMA"),
        (b"not a photo", "NOT_A_PANORAMA"),
    ],
)
async def test_from_upload_probe_422(user_client, db_session, test_user, store, data, code):
    tour = await _tour(db_session, test_user)
    key = await _original(store, data=data)
    result = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )
    assert result.status_code == 422, result.text
    assert result.json()["error"]["code"] == code
    assert not (await db_session.scalars(select(Scene).where(Scene.tour_id == tour.id))).all()


async def test_from_upload_records_exif_location_without_overwriting_owner(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user)
    path = f"/api/v1/tours/{tour.id}"
    for direction in ["NE", "SW"]:
        key = await _original(store, data=panorama(gps=direction))
        result = await user_client.post(path + "/scenes/from-upload", json={"original_key": key})
        assert result.status_code == 202, result.text
        scene = result.json()["scene"]
        assert scene["scene_metadata"]["gps"]["latitude"] == pytest.approx(
            28.6 if direction == "NE" else -28.6
        )
        location = (await user_client.get(path + "/location")).json()["location"]
        if direction == "NE":
            assert location["source"] == "exif"
            assert location["longitude"] == pytest.approx(77.2)
            assert location["heading_deg"] is None
            assert (
                await user_client.patch(
                    path + "/location", json={"latitude": 24.0, "longitude": 76.0}
                )
            ).status_code == 200
        else:
            assert location["source"] == "owner" and location["latitude"] == 24


async def test_from_upload_partial_meta(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    key = await _original(store, data=panorama((400, 100), metadata=xmp(**CROP)))
    result = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )
    assert result.status_code == 202, result.text
    scene = result.json()["scene"]
    meta = scene["capture_meta"]
    assert meta["intake"]["source"] == "gpano" and meta["intake"]["kind"] == "partial"
    assert meta["covered_yaw_deg"] == [-90, 90] and meta["covered_pitch_deg"] == [0, 45]
    assert meta["compass_heading_deg"] == 32.5 and scene["heading_deg"] is None
    job = await db_session.get(AIJob, result.json()["job"]["id"])
    assert job.payload["intake"]["coverage"]["estimated"] is False


async def test_batch_creates_scene_per_item_with_item_errors(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user)
    keys = [
        await _original(store, data=panorama()),
        await _original(store, data=panorama(dual=True)),
        await _original(store, data=HEIC.read_bytes(), content_type="image/heic"),
    ]
    items = [{"original_key": key, "title": f"Room {idx}"} for idx, key in enumerate(keys)]
    path = f"/api/v1/tours/{tour.id}/scenes/from-uploads"

    async def batch():
        result = await user_client.post(path, json={"items": items})
        assert result.status_code == 202, result.text
        response = result.json()["items"]
        assert [r["original_key"] for r in response] == keys
        assert [r["index"] for r in response] == [0, 1, 2]
        assert response[1]["error"]["code"] == "INSTA360_EXPORT_REQUIRED"
        assert all(response[index]["job"]["job_type"] == "pano_preprocess" for index in (0, 2))
        assert response[1]["scene"] is None and response[1]["job"] is None
        assert [response[n]["scene"]["title"] for n in (0, 2)] == ["Room 0", "Room 2"]
        return [(r["scene"]["id"], r["job"]["id"]) for r in response if not r["error"]]

    assert len(first := await batch()) == 2
    assert await batch() == first
    assert len((await db_session.scalars(select(AIJob).where(AIJob.tour_id == tour.id))).all()) == 2


@pytest.mark.parametrize("count", [0, 51])
async def test_batch_size_422(user_client, db_session, test_user, store, count):
    tour = await _tour(db_session, test_user)
    body = {"items": [{"original_key": "x"}] * count}
    result = await user_client.post(f"/api/v1/tours/{tour.id}/scenes/from-uploads", json=body)
    assert result.status_code == 422


async def test_batch_refuses_other_tour(user_client, db_session, test_user_2, store):
    tour = await _tour(db_session, test_user_2)
    result = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-uploads", json={"items": [{"original_key": "x"}]}
    )
    assert result.status_code == 404


async def test_abort_cannot_delete_attached_original(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    key = await _original(store, data=panorama())
    path = f"/api/v1/tours/{tour.id}"
    assert (
        await user_client.post(path + "/scenes/from-upload", json={"original_key": key})
    ).status_code == 202
    abort = await user_client.post(path + "/uploads/abort", json={"key": key})
    assert abort.status_code == 409 and abort.json()["error"]["code"] == "UPLOAD_IN_USE"
    assert await store.head(store.private_bucket, key)


async def test_abort_between_probe_and_attach_does_not_leave_broken_scene(
    user_client, db_session, test_user, store, monkeypatch
):
    tour = await _tour(db_session, test_user)
    key = await _original(store, data=panorama())
    read = store.get_range

    async def read_then_abort(*args, **kwargs):
        head = await read(*args, **kwargs)
        await store.delete_object(store.private_bucket, key)
        return head

    monkeypatch.setattr(store, "get_range", read_then_abort)
    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )
    assert response.status_code == 409, response.text
    assert not await db_session.scalar(select(Scene.id).where(Scene.tour_id == tour.id))


async def test_abort_protects_stitch_inputs_before_registration(
    user_client, db_session, test_user, store
):
    from uuid import uuid4

    tour = await _tour(db_session, test_user)
    key = await _original(store, folder="frames", data=panorama())
    db_session.add(
        AIJob(
            id=str(uuid4()),
            user_id=test_user.id,
            tour_id=tour.id,
            job_type="pano_stitch_v3",
            status="processing",
            payload={"frames": [{"key": key, "timestamp_s": 12}]},
        )
    )
    await db_session.commit()
    response = await user_client.post(f"/api/v1/tours/{tour.id}/uploads/abort", json={"key": key})
    assert response.status_code == 409, response.text
    assert await store.head(store.private_bucket, key)


async def test_completed_upload_replays_serve_owner_media_once_per_batch(
    user_client, db_session, test_user, store, monkeypatch
):
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://api.test")
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", store.public_base_url)
    snapshot = AsyncMock(wraps=delivery.snapshot)
    monkeypatch.setattr(delivery, "snapshot", snapshot)
    tour = await _tour(db_session, test_user)
    tid, prefix = tour.id, tour.storage_prefix
    path = f"/api/v1/tours/{tid}/scenes/from-upload"
    items = [{"original_key": await _original(store)} for _ in range(3)]
    response = await user_client.post(path + "s", json={"items": items})
    assert response.status_code == 202, response.text
    initial = response.json()["items"]
    snapshot.assert_not_awaited()

    # Complete two uploads. Leave the last pending and mix in a rejected file.
    for result in initial[:2]:
        scene = await db_session.get(Scene, result["scene"]["id"])
        job = await db_session.get(AIJob, result["job"]["id"])
        base = media_keys.scene_public_base(prefix, scene.id, "rev")
        for variant in ("web", "thumb", "vr"):
            await store.put_bytes(
                store.public_bucket,
                f"{base}/{variant}.jpg",
                f"{scene.id}-{variant}".encode(),
                content_type="image/jpeg",
            )
        scene.image_url = store.public_url(f"{base}/web.jpg")
        scene.thumbnail_url = store.public_url(f"{base}/thumb.jpg")
        scene.vr_url = store.public_url(f"{base}/vr.jpg")
        scene.assets = {
            **scene.assets,
            "web": {"url": scene.image_url, "width": 4096, "height": 2048},
            "vr": {"url": scene.vr_url, "width": 8192, "height": 4096},
        }
        scene.is_processed = True
        job.status = "completed"
    await db_session.commit()
    bad = {"original_key": await _original(store, data=b"bad")}
    replay = await user_client.post(path + "s", json={"items": [items[1], bad, items[2], items[0]]})
    assert replay.status_code == 202, replay.text
    rows = replay.json()["items"]
    assert rows[1]["error"]["code"] == "NOT_A_PANORAMA"
    assert rows[2]["scene"]["image_url"] == ""
    snapshot.assert_awaited_once()

    single = await user_client.post(path, json=items[0])
    assert single.status_code == 202, single.text
    assert single.json()["scene"] == rows[3]["scene"]
    assert single.json()["job"]["id"] == initial[0]["job"]["id"]
    for result, original in [(rows[3], initial[0]), (rows[0], initial[1])]:
        view = result["scene"]
        assert view["id"] == original["scene"]["id"]
        assert result["job"]["id"] == original["job"]["id"]
        assert view["assets"]["original"]["key"] == original["original_key"]
        assert view["assets"]["web"]["url"] == view["image_url"]
        assert view["assets"]["vr"]["url"] == view["vr_url"]
        assert store.public_base_url not in str(view)
        for name, variant in (("image_url", "web"), ("thumbnail_url", "thumb"), ("vr_url", "vr")):
            assert f"/tours/{tid}/preview/media/" in view[name]
            image = await user_client.get(view[name])
            assert image.status_code == 200
            assert image.content == f"{view['id']}-{variant}".encode()
        stored = await db_session.get(Scene, view["id"], populate_existing=True)
        assert stored.image_url.startswith(store.public_base_url)
