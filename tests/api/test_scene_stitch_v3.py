from __future__ import annotations

from unittest.mock import patch

import pytest

from app.models.enums import AIJobQueue
from app.services.r2 import InMemoryObjectStore, R2NotConfiguredError, set_object_store
from tests.api.test_scene_stitch_endpoint import FRAME_URLS, _make_scene, _queued_jobs
from tests.unit.schemas.test_stitch_v3_schemas import FRAME

pytestmark = pytest.mark.asyncio


@pytest.fixture
def storage():
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


async def test_v3_request_enqueues_pano_stitch_v3_and_reserves_5(
    user_client, db_session, test_user, storage
):
    scene = await _make_scene(db_session, test_user)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch",
        json={
            "frames": [{**FRAME, "url": url} for url in FRAME_URLS],
            "capture_mode": "motion_ultrawide",
            "pose_source": "game_rotation_vector",
        },
    )
    assert response.status_code == 202, response.text
    [job] = await _queued_jobs(db_session, scene)
    assert job.job_type == "pano_stitch_v3"
    assert job.queue == AIJobQueue.cpu and job.max_attempts == 2 and job.cost_credits == 5
    assert job.payload["expected_image_url"] == scene.image_url
    assert job.payload["capture_meta"]["pose_source"] == "game_rotation_vector"


async def test_legacy_frames_stored_without_v3_keys(user_client, db_session, test_user):
    scene = await _make_scene(db_session, test_user)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch",
        json={"frame_urls": FRAME_URLS, "frames": [{"url": url} for url in FRAME_URLS]},
    )
    assert response.status_code == 202
    [job] = await _queued_jobs(db_session, scene)
    assert job.job_type == "panorama_stitch"
    assert set(job.payload["frames"][0]) == {
        "url",
        "yaw",
        "pitch",
        "roll",
        "target_index",
        "low_quality",
    }


async def test_v3_without_r2_is_503(user_client, db_session, test_user):
    scene = await _make_scene(db_session, test_user)
    with patch(
        "app.services.tour_media.stitch_v3.get_object_store", side_effect=R2NotConfiguredError()
    ):
        response = await user_client.post(
            f"/api/v1/scenes/{scene.id}/stitch",
            json={"capture_mode": "arkit_main", "frames": [FRAME] * 2},
        )
    assert response.status_code == 503
    assert not await _queued_jobs(db_session, scene)


async def test_foreign_scene_404(user_client, db_session, test_user_2, storage):
    scene = await _make_scene(db_session, test_user_2)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch",
        json={"capture_mode": "arkit_main", "frames": [FRAME] * 2},
    )
    assert response.status_code == 404
    assert not await _queued_jobs(db_session, scene)


async def test_foreign_key_rejected_before_charge(user_client, db_session, test_user, storage):
    scene = await _make_scene(db_session, test_user)
    key = "t/" + ("a" * 24) + "/frames/" + ("b" * 32) + ".jpg"
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch",
        json={"capture_mode": "arkit_main", "frames": [{**FRAME, "key": key, "url": None}] * 2},
    )
    assert response.status_code == 404
    assert not await _queued_jobs(db_session, scene)


async def test_direct_stitch_rechecks_after_abort_before_lock(
    user_client, db_session, test_user, storage, monkeypatch
):
    from sqlalchemy import select

    from app.models.tour_credits import AICreditLedger
    from app.models.tours import Tour
    from app.schemas.tour_uploads import TourUploadAbort
    from app.services.tour_media import uploads

    scene = await _make_scene(db_session, test_user)
    tour = await db_session.get(Tour, scene.tour_id)
    tour.storage_prefix = "a" * 24
    key = f"t/{tour.storage_prefix}/frames/{'b' * 32}.jpg"
    await db_session.flush()
    await storage.put_bytes(storage.private_bucket, key, b"frame", content_type="image/jpeg")
    read = storage.head

    async def abort_after_head(bucket, path):
        info = await read(bucket, path)
        if info:
            await uploads.abort_upload(
                db_session, tour_id=tour.id, user_id=test_user.id, data=TourUploadAbort(key=path)
            )
        return info

    monkeypatch.setattr(storage, "head", abort_after_head)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch",
        json={"capture_mode": "arkit_main", "frames": [{**FRAME, "key": key, "url": None}, FRAME]},
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "UPLOAD_NOT_IN_STORAGE"
    assert not await _queued_jobs(db_session, scene)
    assert not await db_session.scalar(
        select(AICreditLedger.id).where(
            AICreditLedger.user_id == test_user.id, AICreditLedger.delta < 0
        )
    )


async def test_calibrated_request_requires_mode_before_charge(user_client, db_session, test_user):
    scene = await _make_scene(db_session, test_user)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/stitch", json={"frames": [FRAME] * 2}
    )
    assert response.status_code == 422
    assert not await _queued_jobs(db_session, scene)
