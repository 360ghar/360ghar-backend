"""Register private frames, create one draft per attempt, and consume credits atomically."""

from __future__ import annotations

from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update

from app.models.capture import CaptureSession
from app.models.enums import TourUploadKind
from app.models.tours import AIJob, MediaFile, Scene, Tour
from app.services.r2 import InMemoryObjectStore, R2NotConfiguredError, keys, set_object_store
from tests.api.test_tour_ai_limits_and_credits import _set_grant
from tests.api.test_tour_property_link import other_user_client as other_user_client
from tests.api.test_tour_worlds import _tour

pytestmark = pytest.mark.asyncio
URL = "/api/v1/capture-sessions"
PHOTO = "https://res.cloudinary.com/demo/image/upload/frame.jpg"
POSE = {"orientation_quat": {"w": 1, "x": 0, "y": 0, "z": 0}}
CAMERA = {"intrinsics": {"fx": 280, "fy": 280, "cx": 240, "cy": 320}, "resolution": [480, 640]}
META = {
    "capture_mode": "motion_ultrawide",
    "pose_source": "game_rotation_vector",
    "lens": "ultra_wide",
}


@pytest.fixture
def store():
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


async def create(client, **fields):
    response = await client.post(
        URL, json={"title": "Gurugram", "capture_meta": {"capture_mode": "quick"}, **fields}
    )
    assert response.status_code == 201, response.text
    return response.json()


def frame(index, waypoint="w", **fields):
    return {
        "room_id": "r",
        "room_label": "Study",
        "waypoint_id": waypoint,
        "frame_index": index,
        "image_url": PHOTO,
        "metadata": {"pose": POSE, "camera": CAMERA, "compass_heading_deg": 0},
        **fields,
    }


async def add(client, sid, waypoint="w", **fields):
    for index in range(2):
        r = await client.post(f"{URL}/{sid}/frames", json=frame(index, waypoint, **fields))
        assert r.status_code == 201, r.text


async def test_create_makes_capture_tour_and_location_once(user_client, db_session):
    body = {
        "title": "Office",
        "capture_meta": META,
        "location": {"latitude": 28, "longitude": 77, "heading_deg": 120},
    }
    headers = {"Idempotency-Key": "device-attempt-1"}
    response = await user_client.post(URL, json=body, headers=headers)
    assert response.status_code == 201, response.text
    first = response.json()
    tour = await db_session.get(Tour, first["tour_id"])
    assert (
        first["created_tour"]
        and META.items() <= first["capture_meta"].items()
        and not tour.is_public
    )
    assert tour.source_mode == "capture" and tour.status == "draft"
    loc = (await user_client.get(f"/api/v1/tours/{tour.id}/location")).json()["location"]
    assert loc["source"] == "capture" and loc["heading_deg"] == 120
    assert (await user_client.post(URL, json=body, headers=headers)).json()["id"] == first["id"]
    conflict = await user_client.post(URL, json={**body, "title": "Different"}, headers=headers)
    assert conflict.status_code == 409
    assert await db_session.scalar(select(func.count(Tour.id)).where(Tour.title == "Office")) == 1
    assert (await user_client.post(f"{URL}/{first['id']}/cancel")).status_code == 200
    assert (await user_client.post(URL, json=body, headers=headers)).status_code == 404


async def test_tour_create_returns_original_on_response_loss(user_client):
    headers = {"Idempotency-Key": "upload-1"}
    body = {"title": "Study"}
    first = await user_client.post("/api/v1/tours", json=body, headers=headers)
    assert first.status_code == 201
    retry = await user_client.post("/api/v1/tours", json=body, headers=headers)
    assert retry.json()["id"] == first.json()["id"]
    assert (
        await user_client.post("/api/v1/tours", json={"title": "Hall"}, headers=headers)
    ).status_code == 409
    await user_client.delete("/api/v1/tours/" + first.json()["id"])
    assert (await user_client.post("/api/v1/tours", json=body, headers=headers)).status_code == 404


async def test_owner_and_property_checks(other_user_client, db_session, test_user, test_property):
    foreign = await _tour(db_session, test_user)
    denied = await other_user_client.post(URL, json={"title": "Bad", "tour_id": foreign})
    assert denied.status_code == 404
    denied = await other_user_client.post(
        URL, json={"title": "Bad", "property_id": test_property.id}
    )
    assert denied.status_code == 403


async def test_register_private_key_and_check_metadata(user_client, db_session, store):
    created = await create(user_client)
    route = f"{URL}/{created['id']}/frames"
    ticket = await user_client.post(
        f"/api/v1/tours/{created['tour_id']}/uploads",
        json={
            "kind": "capture_frame",
            "filename": "room.jpg",
            "size_bytes": 4,
            "content_type": "image/jpeg",
        },
    )
    assert ticket.status_code in (200, 201), ticket.text
    key = ticket.json()["key"]
    body = frame(0, image_url=None, r2_key=key)
    assert (await user_client.post(route, json=body)).status_code == 409
    assert (await user_client.post(route, json={**body, "image_url": PHOTO})).status_code == 400
    foreign = keys.upload_key("c" * 24, TourUploadKind.capture_frame, uuid4().hex, "jpg")
    assert (await user_client.post(route, json={**body, "r2_key": foreign})).status_code == 404
    await store.put_bytes(store.private_bucket, key, b"jpeg", content_type="image/jpeg")
    body["metadata"] = {
        "timestamp_s": 2,
        "pose": {**POSE, "tracking_backend": "game_rotation_vector"},
        "camera": {**CAMERA, "distortion": {"model": "opencv", "coeffs": [0.01, 0, 0, 0, 0]}},
        "exposure": {"duration_s": 0.01, "iso": 200, "locked": True},
        "white_balance": {"gains_rgb": [1.1, 1.0, 1.05], "locked": True},
        "target": {"index": 0, "yaw_deg": 0, "pitch_deg": -23},
    }
    frame_response = await user_client.post(route, json=body)
    assert frame_response.status_code == 201, frame_response.text
    assert frame_response.json()["r2_key"] == key
    abort = await user_client.post(
        f"/api/v1/tours/{created['tour_id']}/uploads/abort", json={"key": key}
    )
    assert abort.status_code == 409
    assert await store.head(store.private_bucket, key)
    body["metadata"]["unknown"] = 2
    assert (await user_client.post(route, json=body)).status_code == 422
    cancelled = await user_client.post(f"{URL}/{created['id']}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    assert await db_session.scalar(
        select(AIJob.id).where(
            AIJob.tour_id == created["tour_id"], AIJob.job_type == "tour_media_purge"
        )
    )


async def test_old_media_file_frames_still_register(user_client, db_session, test_user, store):
    media = MediaFile(
        id=str(uuid4()),
        user_id=test_user.id,
        filename="f.jpg",
        original_filename="f.jpg",
        file_url=PHOTO,
        file_size=123,
        mime_type="image/jpeg",
        upload_status="complete",
    )
    db_session.add(media)
    await db_session.commit()
    sid = (await create(user_client))["id"]
    await add(user_client, sid, image_url=None, media_file_id=media.id)
    assert (await user_client.post(f"{URL}/{sid}/complete")).status_code == 200


async def test_complete_groups_frames_and_keeps_client_mode_only(user_client, db_session, store):
    created = await create(user_client, capture_meta=META)
    sid = created["id"]
    await add(user_client, sid, "near")
    await add(user_client, sid, "far")
    await add(user_client, sid, "no-pose", metadata={"camera": CAMERA})
    complete = f"{URL}/{sid}/complete"
    first = await user_client.post(complete)
    assert first.status_code == 200, first.text
    result = first.json()
    assert result["status"] == "processing" and result["frame_count"] == 6
    assert result["processing"]["skipped"] == [
        {"room_id": "r", "waypoint_id": "no-pose", "reason": "missing_pose"}
    ]
    items = result["processing"]["items"]
    assert sorted(i["waypoint_id"] for i in items) == ["far", "near"]
    assert (await user_client.post(complete)).json()["processing"]["items"] == items
    for item in items:
        scene = await db_session.get(Scene, item["scene_id"])
        job = await db_session.get(AIJob, item["job_id"])
        assert (
            not scene.is_processed
            and scene.image_url == ""
            and scene.room_key == "r"
            and scene.provenance == "phone_stitch"
        )
        assert scene.title == "Study" and scene.tour_id == created["tour_id"]
        assert job.job_type == "pano_stitch_v3" and job.cost_credits == 5
        assert META.items() <= job.payload["capture_meta"].items()
        assert job.payload["capture_meta"]["compass_heading_deg"] == 0
        assert job.payload["capture_session_id"] == sid
        assert item["status"] == "pending" and item["frame_count"] == 2 and not item["replaced"]
    assert (
        await db_session.scalar(
            select(func.count(AIJob.id)).where(AIJob.tour_id == created["tour_id"])
        )
        == 2
    )
    cancelled = await user_client.post(f"{URL}/{sid}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert (
        await db_session.scalar(select(Tour.deleted_at).where(Tour.id == created["tour_id"]))
    ) is not None
    assert (
        await db_session.scalar(
            select(func.count(Scene.id)).where(Scene.tour_id == created["tour_id"])
        )
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count(AIJob.id)).where(
                AIJob.tour_id == created["tour_id"], AIJob.status == "cancelled"
            )
        )
        == 2
    )


async def test_old_defaults_do_not_leak_and_replace_keeps_current_image(
    user_client, db_session, test_user, store
):
    tour_id = await _tour(db_session, test_user, scene_urls=(PHOTO,))
    scene = await db_session.scalar(select(Scene).where(Scene.tour_id == tour_id))
    created = await create(user_client, tour_id=tour_id)
    assert not created["created_tour"]
    sid = created["id"]
    await add(user_client, sid)
    route = f"{URL}/{sid}/complete"

    def target(id_):
        return {"replace": [{"room_id": "r", "waypoint_id": "w", "scene_id": id_}]}

    assert (await user_client.post(route, json=target(str(uuid4())))).status_code == 404
    response = await user_client.post(route, json=target(scene.id))
    assert response.status_code == 200, response.text
    [item] = response.json()["processing"]["items"]
    assert item["replaced"] and item["scene_id"] == scene.id
    job = await db_session.get(AIJob, item["job_id"])
    assert job.payload["expected_image_url"] == PHOTO
    assert (
        job.payload["capture_meta"]["capture_mode"] == "quick"
        and "pose_source" not in job.payload["capture_meta"]
    )
    assert (await user_client.post(f"{URL}/{sid}/cancel")).status_code == 200
    assert (await db_session.get(Tour, tour_id)).deleted_at is None
    assert (await db_session.get(Scene, scene.id)).image_url == PHOTO


@pytest.mark.parametrize("legacy", [False, True])
async def test_quota_reserve_rolls_back_all_waypoints(
    user_client, db_session, test_user, store, legacy
):
    await _set_grant(db_session, test_user.id, 5)
    created = await create(user_client)
    sid = created["id"]
    await add(user_client, sid, "left")
    await add(user_client, sid, "right")
    if legacy:
        await db_session.execute(
            update(CaptureSession)
            .where(CaptureSession.id == sid)
            .values(tour_id=None, created_tour=False)
        )
        await db_session.commit()
    before = await db_session.scalar(select(func.count(Tour.id)))
    response = await user_client.post(f"{URL}/{sid}/complete")
    assert response.status_code == 402, response.text
    assert response.json()["error"]["code"] == "QUOTA_EXCEEDED"
    status = (await user_client.get(f"{URL}/{sid}")).json()
    assert status["status"] == "capturing" and status["processing"] is None
    assert await db_session.scalar(select(func.count(Tour.id))) == before
    assert (
        await db_session.scalar(
            select(func.count(Scene.id)).where(Scene.tour_id == created["tour_id"])
        )
        == 0
    )
    assert (
        await db_session.scalar(
            select(func.count(AIJob.id)).where(AIJob.tour_id == created["tour_id"])
        )
        == 0
    )


async def test_stitchability_precedes_storage_check(user_client):
    sid = (await create(user_client))["id"]
    await add(user_client, sid, metadata={"pose": POSE})
    with patch(
        "app.services.capture.completion.get_object_store", side_effect=R2NotConfiguredError()
    ):
        res = await user_client.post(f"{URL}/{sid}/complete")
        assert res.status_code == 400, res.text
        assert res.json()["error"]["details"]["skipped"][0]["reason"] == "missing_intrinsics"
        await add(user_client, sid)
        assert (await user_client.post(f"{URL}/{sid}/complete")).status_code == 503


async def test_pre_phase_one_session_makes_draft_and_marks_failed_jobs(
    user_client, db_session, store
):
    sid = (await create(user_client))["id"]
    await add(user_client, sid)
    await db_session.execute(
        update(CaptureSession)
        .where(CaptureSession.id == sid)
        .values(tour_id=None, created_tour=False)
    )
    await db_session.commit()
    saved = await user_client.post(f"{URL}/{sid}/complete")
    assert saved.status_code == 200, saved.text
    assert saved.json()["created_tour"] and saved.json()["tour_id"]
    [item] = saved.json()["processing"]["items"]
    await db_session.execute(
        update(AIJob).where(AIJob.id == item["job_id"]).values(status="failed", progress=100)
    )
    await db_session.commit()
    refreshed = (await user_client.get(f"{URL}/{sid}")).json()
    assert (
        refreshed["status"] == "failed" and refreshed["error_message"] == "All stitch jobs failed"
    )


async def test_cancel_keeps_another_scene(user_client, db_session, store):
    created = await create(user_client)
    sid = created["id"]
    scene = Scene(
        id=str(uuid4()), tour_id=created["tour_id"], order_index=0, image_url=PHOTO, title="Old"
    )
    db_session.add(scene)
    await db_session.commit()
    await add(user_client, sid)
    assert (await user_client.post(f"{URL}/{sid}/complete")).status_code == 200
    assert (await user_client.post(f"{URL}/{sid}/cancel")).status_code == 200
    assert (await db_session.get(Tour, created["tour_id"])).deleted_at is None
    assert (await db_session.get(Scene, scene.id)).image_url == PHOTO


async def test_cancel_stops_ready_parents_open_child_and_preserves_given_tour(
    user_client, db_session, store, test_user
):
    tour_id = await _tour(db_session, test_user)
    sid = (await create(user_client, tour_id=tour_id))["id"]
    for step in ("near", "far"):
        await add(user_client, sid, step)
    result = (await user_client.post(f"{URL}/{sid}/complete")).json()
    left, right = result["processing"]["items"]
    parent = await db_session.get(AIJob, left["job_id"])
    child = AIJob(
        id=str(uuid4()),
        user_id=test_user.id,
        tour_id=tour_id,
        scene_id=left["scene_id"],
        job_type="pano_derive",
        payload={"scene_id": left["scene_id"]},
        status="pending",
        progress=0,
    )
    db_session.add(child)
    parent.status = "completed"
    parent.progress = 100
    parent.result = {"next_job_id": child.id}
    await db_session.commit()
    snapshot = (await user_client.get(f"{URL}/{sid}")).json()
    assert snapshot["status"] == "processing" and snapshot["progress"] == 50
    cancelled = await user_client.post(f"{URL}/{sid}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    for job_id in [child.id, right["job_id"]]:
        assert (
            await db_session.scalar(select(AIJob.status).where(AIJob.id == job_id)) == "cancelled"
        )
    assert (await db_session.get(Tour, tour_id)).deleted_at is None
    assert (await user_client.post(f"{URL}/{sid}/cancel")).status_code == 200


async def test_new_metadata_cannot_spoof_privileged_or_unknown_values(user_client):
    for meta in (
        {"capture_mode": "x" * 33},
        {"pose_source": "fake"},
        {"method": "video"},
        {"extra": {"key": "a" * 8200}},
    ):
        response = await user_client.post(URL, json={"title": "Check", "capture_meta": meta})
        assert response.status_code == 422
    duplicate = {"room_id": "r", "waypoint_id": "w", "scene_id": "s"}
    sid = (await create(user_client))["id"]
    bad = await user_client.post(f"{URL}/{sid}/complete", json={"replace": [duplicate, duplicate]})
    assert bad.status_code == 422


async def test_capture_accepts_the_property_bigint_range(user_client, db_session, test_property):
    test_property.id = 2**31 + 21
    await db_session.flush()
    created = await create(user_client, property_id=test_property.id)
    tour = await db_session.get(Tour, created["tour_id"])
    assert tour.property_id == test_property.id


@pytest.mark.parametrize("invalid", [True, 0, 2**63])
async def test_capture_rejects_invalid_property_ids(user_client, invalid):
    response = await user_client.post(URL, json={"title": "Study", "property_id": invalid})
    assert response.status_code == 422, response.text


async def test_legacy_session_must_choose_mode_at_completion(user_client, db_session, store):
    created = await create(user_client, capture_meta=None)
    sid = created["id"]
    await add(user_client, sid)
    route = f"{URL}/{sid}/complete"
    missing = await user_client.post(route)
    assert missing.status_code == 400 and missing.json()["error"]["code"] == "CAPTURE_MODE_REQUIRED"
    assert not await db_session.scalar(select(AIJob.id).where(AIJob.tour_id == created["tour_id"]))
    response = await user_client.post(route, json={"capture_mode": "arkit_main"})
    assert response.status_code == 200, response.text
    job = await db_session.get(AIJob, response.json()["processing"]["items"][0]["job_id"])
    assert job.payload["capture_meta"]["capture_mode"] == "arkit_main"


async def test_skipped_replacement_aborts_the_whole_batch(
    user_client, db_session, store, test_user
):
    tour_id = await _tour(db_session, test_user, scene_urls=(PHOTO,))
    scene = await db_session.scalar(select(Scene).where(Scene.tour_id == tour_id))
    sid = (await create(user_client, tour_id=tour_id))["id"]
    await add(user_client, sid, "good")
    await add(user_client, sid, "skipped", metadata={"camera": CAMERA})
    response = await user_client.post(
        f"{URL}/{sid}/complete",
        json={"replace": [{"room_id": "r", "waypoint_id": "skipped", "scene_id": scene.id}]},
    )
    assert response.status_code == 400, response.text
    assert not await db_session.scalar(select(AIJob.id).where(AIJob.tour_id == tour_id))


@pytest.mark.parametrize("terminal", ["ready", "failed"])
async def test_cancel_preserves_terminal_status_while_stopping_jobs(
    user_client, db_session, store, monkeypatch, terminal
):
    from app.services.capture import sessions

    created = await create(user_client)
    sid = created["id"]
    await add(user_client, sid)
    assert (await user_client.post(f"{URL}/{sid}/complete")).status_code == 200

    async def finish(db, *args):
        await db.execute(
            update(CaptureSession).where(CaptureSession.id == sid).values(status=terminal)
        )
        await db.commit()

    monkeypatch.setattr(sessions, "stop_items", finish)
    assert (await user_client.post(f"{URL}/{sid}/cancel")).status_code == 400
    status = (await user_client.get(f"{URL}/{sid}")).json()
    assert status["status"] == terminal
    assert (await db_session.get(Tour, created["tour_id"])).deleted_at is None


async def test_cancel_after_unpolled_failed_job_keeps_scene(user_client, db_session, store):
    created = await create(user_client)
    sid = created["id"]
    await add(user_client, sid)
    result = (await user_client.post(f"{URL}/{sid}/complete")).json()
    [item] = result["processing"]["items"]
    await db_session.execute(
        update(AIJob).where(AIJob.id == item["job_id"]).values(status="failed")
    )
    await db_session.commit()
    assert (await user_client.post(f"{URL}/{sid}/cancel")).status_code == 400
    assert (await user_client.get(f"{URL}/{sid}")).json()["status"] == "failed"
    assert await db_session.get(Scene, item["scene_id"])
