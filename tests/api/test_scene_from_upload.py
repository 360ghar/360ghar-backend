"""POST /api/v1/tours/{tour_id}/scenes/from-upload and scene readiness on public paths.

A scene from an R2 original has image_url "" until its pano_preprocess job ends.
Public views, the non-owner scene list and the property cover skip such a scene.
The object store is ``InMemoryObjectStore``; no R2 or network call is made.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    SceneProvenance,
    TourStatus,
    TourVisibility,
)
from app.models.tours import AIJob, Scene, Tour
from app.services.r2 import InMemoryObjectStore, set_object_store
from tests.fixtures.intake import panorama

pytestmark = pytest.mark.asyncio

PREFIX = "0123456789abcdef01234567"
OTHER_PREFIX = "fedcba9876543210fedcba98"
READY_URL = "https://res.cloudinary.com/demo/image/upload/ready.webp"
LATER_URL = "https://res.cloudinary.com/demo/image/upload/later.webp"


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


async def _tour(
    db_session,
    owner,
    *,
    prefix: str | None = PREFIX,
    published: bool = False,
    property_id: int | None = None,
    settings_json: dict | None = None,
) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Upload Scenes Tour",
        status=TourStatus.published if published else TourStatus.draft,
        is_public=published,
        visibility=TourVisibility.public if published else TourVisibility.private,
        storage_prefix=prefix,
        property_id=property_id,
        settings=settings_json,
    )
    db_session.add(tour)
    await db_session.commit()
    return tour


async def _original(
    store: InMemoryObjectStore,
    *,
    prefix: str = PREFIX,
    folder: str = "originals",
    content_type: str = "image/jpeg",
    data: bytes | None = None,
) -> str:
    key = f"t/{prefix}/{folder}/{uuid.uuid4().hex}.jpg"
    await store.put_bytes(
        store.private_bucket, key, panorama() if data is None else data, content_type=content_type
    )
    return key


async def _scenes(db_session, owner, tour: Tour) -> tuple[Scene, Scene, Scene]:
    """Order 0: not ready. Order 1: ready. Order 2: ready."""
    unready = Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url="", order_index=0)
    ready = Scene(
        id=str(uuid.uuid4()), tour_id=tour.id, image_url=READY_URL, order_index=1, is_processed=True
    )
    later = Scene(
        id=str(uuid.uuid4()), tour_id=tour.id, image_url=LATER_URL, order_index=2, is_processed=True
    )
    db_session.add_all([unready, ready, later])
    await db_session.commit()
    return unready, ready, later


async def test_from_upload_refuses_a_tour_deleted_during_the_storage_check(
    db_session, test_user, store
):
    """The delete commits while the R2 HEAD runs. The lock must find no live tour."""
    from datetime import UTC, datetime
    from unittest.mock import patch

    from sqlalchemy import func, update

    from app.core.exceptions import TourNotFoundException
    from app.schemas.tour import SceneFromUpload
    from app.services.tour_media import intake_service

    tour = await _tour(db_session, test_user)
    key = await _original(store)
    real_check = intake_service.require_stored_upload

    async def check_then_delete(*args, **kwargs):
        info = await real_check(*args, **kwargs)
        await db_session.execute(
            update(Tour)
            .where(Tour.id == tour.id)
            .values(deleted_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        return info

    with (
        patch.object(intake_service, "require_stored_upload", check_then_delete),
        pytest.raises(TourNotFoundException),
    ):
        await intake_service.create_scene_from_upload(
            db_session,
            tour_id=tour.id,
            user_id=test_user.id,
            data=SceneFromUpload(original_key=key),
        )

    scenes = select(func.count()).select_from(Scene).where(Scene.tour_id == tour.id)
    jobs = select(func.count()).select_from(AIJob).where(AIJob.tour_id == tour.id)
    assert (await db_session.execute(scenes)).scalar_one() == 0
    assert (await db_session.execute(jobs)).scalar_one() == 0


async def test_from_upload_creates_pending_scene_and_job(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    db_session.add(Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url=READY_URL, order_index=4))
    await db_session.commit()
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload",
        json={
            "original_key": key,
            "title": "Hall",
            "provenance": "phone_stitch",
            "capture_meta": {"method": "capture", "capture_mode": "A"},
            "position_m": {"x": 1.5, "y": 0, "z": -2},
            "heading_deg": 90,
            "floor_index": 1,
            "room_key": "hall",
        },
    )

    assert response.status_code == 202, response.text
    body = response.json()
    scene = body["scene"]
    assert scene["tour_id"] == tour.id
    assert scene["image_url"] == ""
    assert scene["thumbnail_url"] is None
    assert scene["is_processed"] is False
    assert scene["order_index"] == 5
    assert scene["title"] == "Hall"
    assert scene["provenance"] == "phone_stitch"
    assert scene["capture_meta"] == {
        "method": "capture",
        "capture_mode": "A",
        "intake": {"kind": "full", "source": "aspect"},
    }
    assert scene["position_m"] == {"x": 1.5, "y": 0.0, "z": -2.0, "estimated": True}
    assert (scene["heading_deg"], scene["floor_index"], scene["room_key"]) == (90.0, 1, "hall")
    assert scene["assets"]["original"]["key"] == key
    assert scene["assets"]["original"]["content_type"] == "image/jpeg"
    assert scene["hotspots"] == []

    job = body["job"]
    assert job["job_type"] == "pano_preprocess"
    assert job["status"] == "pending"
    assert job["queue"] == "cpu"
    assert job["cost_credits"] == 0
    assert job["scene_id"] == scene["id"] and job["tour_id"] == tour.id

    row = (await db_session.execute(select(AIJob).where(AIJob.id == job["id"]))).scalar_one()
    info = await store.head(store.private_bucket, key)
    assert info.etag and "original_etag" not in response.text
    assert row.payload == {
        "original_etag": info.etag,
        "scene_id": scene["id"],
        "original_key": key,
        "expected_image_url": "",
        "options": {
            "level": True,
            "blur": True,
            "nadir": "none",
            "depth": True,
            "nadir_radius_deg": 20.0,
            "nadir_logo_url": None,
        },
        "intake": {"kind": "full", "coverage": None},
    }
    assert row.input_ref == key
    assert row.queue == AIJobQueue.cpu
    assert row.status == AIJobStatus.pending.value
    assert row.job_type == AIJobType.pano_preprocess.value


async def test_from_upload_without_provenance_stores_null(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user)
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )

    assert response.status_code == 202, response.text
    scene_id = response.json()["scene"]["id"]
    assert response.json()["scene"]["provenance"] is None
    stored = (await db_session.execute(select(Scene).where(Scene.id == scene_id))).scalar_one()
    assert stored.provenance is None
    assert stored.order_index == 0


async def test_from_upload_rejects_keys_that_are_not_originals_of_the_tour(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user)
    foreign = await _original(store, prefix=OTHER_PREFIX)
    video = await _original(store, folder="video")
    missing = f"t/{PREFIX}/originals/{uuid.uuid4().hex}.jpg"
    path = f"/api/v1/tours/{tour.id}/scenes/from-upload"

    for key in (foreign, video, "t/x", f"t/{PREFIX}/originals/../a.jpg"):
        response = await user_client.post(path, json={"original_key": key})
        assert response.status_code == 404, (key, response.text)
        assert response.json()["error"]["code"] == "UPLOAD_NOT_FOUND"

    response = await user_client.post(path, json={"original_key": missing})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "UPLOAD_NOT_IN_STORAGE"

    pdf = await _original(store, content_type="application/pdf")
    response = await user_client.post(path, json={"original_key": pdf})
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "UPLOAD_TYPE_NOT_ALLOWED"

    assert (await db_session.execute(select(Scene).where(Scene.tour_id == tour.id))).all() == []
    jobs = await db_session.execute(select(AIJob).where(AIJob.tour_id == tour.id))
    assert jobs.all() == []


async def test_from_upload_on_a_tour_without_prefix_is_404(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user, prefix=None)
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )

    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "UPLOAD_NOT_FOUND"


async def test_from_upload_foreign_tour_404(user_client, db_session, test_user_2, store):
    tour = await _tour(db_session, test_user_2, published=True)
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload", json={"original_key": key}
    )

    assert response.status_code == 404, response.text


async def test_from_upload_r2_not_configured_503(user_client, db_session, test_user, monkeypatch):
    set_object_store(None)
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    tour = await _tour(db_session, test_user)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload",
        json={"original_key": f"t/{PREFIX}/originals/{uuid.uuid4().hex}.jpg"},
    )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "R2_NOT_CONFIGURED"


async def test_from_upload_rejects_unknown_fields(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload",
        json={"original_key": key, "image_url": "https://example.com/x.jpg"},
    )

    assert response.status_code == 422, response.text


async def test_public_view_hides_unprocessed_scene(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user, published=True)
    unready, ready, later = await _scenes(db_session, test_user, tour)
    row = (await db_session.execute(select(Tour).where(Tour.id == tour.id))).scalar_one()
    row.settings = {"initial_scene_id": unready.id}
    await db_session.commit()

    response = await user_client.get(f"/api/v1/public/tours/{tour.id}", params={"track": "false"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert [s["id"] for s in body["scenes"]] == [ready.id, later.id]
    assert body["scene_count"] == 2
    assert body["main_scene_id"] == ready.id
    assert body["settings"]["initial_scene_id"] is None

    owner_view = await user_client.get(f"/api/v1/tours/{tour.id}")
    assert owner_view.status_code == 200, owner_view.text
    assert [s["id"] for s in owner_view.json()["scenes"]] == [unready.id, ready.id, later.id]


async def test_non_owner_views_hide_unprocessed_scene(agent_client, db_session, test_user):
    tour = await _tour(db_session, test_user, published=True)
    _, ready, later = await _scenes(db_session, test_user, tour)

    detail = await agent_client.get(f"/api/v1/tours/{tour.id}")
    assert detail.status_code == 200, detail.text
    assert [s["id"] for s in detail.json()["scenes"]] == [ready.id, later.id]

    listed = await agent_client.get(
        f"/api/v1/tours/{tour.id}/scenes", params={"include_total": "true"}
    )
    assert listed.status_code == 200, listed.text
    assert [s["id"] for s in listed.json()["items"]] == [ready.id, later.id]
    assert listed.json()["total"] == 2


async def test_public_scenes_page_hides_unprocessed_scene(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user, published=True)
    unready, ready, later = await _scenes(db_session, test_user, tour)

    public = await user_client.get(
        f"/api/v1/public/tours/{tour.id}/scenes", params={"include_total": "true", "limit": 1}
    )
    assert public.status_code == 200, public.text
    assert [s["id"] for s in public.json()["items"]] == [ready.id]
    assert public.json()["total"] == 2
    cursor = public.json()["next_cursor"]
    second = await user_client.get(
        f"/api/v1/public/tours/{tour.id}/scenes", params={"cursor": cursor, "limit": 1}
    )
    assert [s["id"] for s in second.json()["items"]] == [later.id]

    owner = await user_client.get(
        f"/api/v1/tours/{tour.id}/scenes", params={"include_total": "true"}
    )
    assert owner.status_code == 200, owner.text
    assert [s["id"] for s in owner.json()["items"]] == [unready.id, ready.id, later.id]
    assert owner.json()["total"] == 3


async def test_property_cover_skips_unprocessed_scene(
    user_client, db_session, test_user, test_property
):
    tour = await _tour(db_session, test_user, published=True, property_id=test_property.id)
    await _scenes(db_session, test_user, tour)

    detail = await user_client.get(f"/api/v1/properties/{test_property.id}")

    assert detail.status_code == 200, detail.text
    assert detail.json()["tour_id"] == tour.id
    assert detail.json()["tour_cover_pano_url"] == READY_URL


async def test_share_preview_uses_the_first_ready_scene(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user, published=True)
    await _scenes(db_session, test_user, tour)

    response = await user_client.get(f"/share/tours/{tour.id}")

    assert response.status_code == 200, response.text
    assert f'content="{READY_URL}"' in response.text


async def test_unprocessed_scene_keeps_the_provenance_label(
    user_client, db_session, test_user, store
):
    tour = await _tour(db_session, test_user)
    key = await _original(store)

    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-upload",
        json={"original_key": key, "provenance": SceneProvenance.ai_generated.value},
    )

    assert response.status_code == 202, response.text
    assert response.json()["scene"]["provenance"] == "ai_generated"
