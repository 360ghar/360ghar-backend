"""Tours v2 optional fields through the REST API.

The owner uses ``user_client``, another signed-in user ``other_user_client`` and an
anonymous viewer ``guest_client``. Rows are written with ``db_session``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.models.enums import (
    AIJobQueue,
    AIJobType,
    HotspotAutoSource,
    HotspotType,
    SceneProvenance,
    TourModerationStatus,
    TourSourceMode,
    TourStatus,
    TourVisibility,
)
from app.models.tours import AIJob, FloorPlan, Hotspot, Scene, Tour
from app.schemas.tour_assets import CAPTURE_META_MAX_BYTES

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"
_THUMB = "https://res.cloudinary.com/demo/image/upload/room_thumb.jpg"
_ASSETS: dict[str, Any] = {
    "original": {"key": "t/0123456789abcdef01234567/originals/u1.jpg", "width": 8192},
    "web": {"url": _IMG, "width": 4096, "height": 2048},
    "tiles": {
        "base_url": "https://media.example.com/t/0123456789abcdef01234567/scenes/s/r/tiles",
        "levels": [{"width": 2048, "cols": 4, "rows": 2}],
    },
}
_V2_SCENE = {
    "position_m": {"x": 2.5, "y": 0.0, "z": -1.25, "estimated": True},
    "heading_deg": 135.0,
    "floor_index": 1,
    "room_key": "living-room",
    "provenance": "phone_stitch",
    "capture_meta": {"method": "guided", "capture_mode": "B", "covered_yaw_deg": 350},
}


@pytest_asyncio.fixture
async def other_user_client(test_app, test_user_2):
    """Authenticated as a user who does not own the tour."""
    from app.api.api_v1.dependencies.auth import (
        get_current_active_user,
        get_current_cached_active_user,
        get_current_user,
        get_current_user_optional,
    )
    from app.schemas.user import SelfUser as UserSchema

    schema = UserSchema.model_validate(test_user_2, from_attributes=True)

    async def _user():
        return schema

    test_app.dependency_overrides[get_current_user] = _user
    test_app.dependency_overrides[get_current_active_user] = _user
    test_app.dependency_overrides[get_current_cached_active_user] = _user
    test_app.dependency_overrides[get_current_user_optional] = _user
    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as ac:
        yield ac
    test_app.dependency_overrides.clear()


async def _tour(db_session, owner, *, published: bool = False, **extra) -> Tour:
    visibility = TourVisibility.public if published else TourVisibility.private
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="V2 tour",
        status=TourStatus.published if published else TourStatus.draft,
        is_public=published,
        visibility=visibility,
        **extra,
    )
    db_session.add(tour)
    await db_session.flush()
    return tour


async def _scene(db_session, tour: Tour, **extra) -> Scene:
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        title="Hall",
        image_url=_IMG,
        thumbnail_url=_THUMB,
        order_index=0,
        is_processed=True,
        **extra,
    )
    db_session.add(scene)
    await db_session.flush()
    return scene


@pytest.mark.asyncio
async def test_scene_v2_round_trip(user_client, db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    # thumbnail_url is sent so create_scene starts no background image task.
    created = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes",
        json={"image_url": _IMG, "thumbnail_url": _THUMB, **_V2_SCENE},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    for key, value in _V2_SCENE.items():
        assert body[key] == value, key
    assert body["assets"] is None

    fetched = await user_client.get(f"/api/v1/tours/{tour.id}")
    assert fetched.status_code == 200, fetched.text
    stored = fetched.json()["scenes"][0]
    assert stored["id"] == body["id"]
    for key, value in _V2_SCENE.items():
        assert stored[key] == value, key

    listed = await user_client.get(f"/api/v1/tours/{tour.id}/scenes")
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["capture_meta"] == _V2_SCENE["capture_meta"]


@pytest.mark.asyncio
async def test_scene_v2_patch_updates_and_clears(user_client, db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    scene = await _scene(db_session, tour, provenance=SceneProvenance.camera_360, room_key="hall")

    response = await user_client.patch(
        f"/api/v1/scenes/{scene.id}",
        json={
            "position_m": {"x": 1, "y": 0, "z": 1, "estimated": False},
            "room_key": None,
            "provenance": "ai_edited",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["position_m"] == {"x": 1.0, "y": 0.0, "z": 1.0, "estimated": False}
    assert body["room_key"] is None
    assert body["provenance"] == "ai_edited"

    rejected = await user_client.patch(f"/api/v1/scenes/{scene.id}", json={"assets": {}})
    assert rejected.status_code == 422, rejected.text


_DERIVED_ASSETS = {
    "original": {"key": "t/0123456789abcdef01234567/originals/a.jpg", "size_bytes": 10},
    "web": {
        "url": "https://res.cloudinary.com/demo/image/upload/web.webp",
        "width": 4096,
        "height": 2048,
    },
    "vr": {"url": "https://media.example.com/t/x/scenes/s/r/vr.jpg", "width": 8192, "height": 4096},
}


@pytest.mark.asyncio
async def test_scene_patch_of_the_image_drops_the_old_derived_files(
    user_client, db_session, test_user
) -> None:
    """The derived files show the old panorama (the VR client prefers vr_url)."""
    tour = await _tour(db_session, test_user)
    scene = await _scene(
        db_session, tour, assets=_DERIVED_ASSETS, vr_url=_DERIVED_ASSETS["vr"]["url"]
    )

    kept = await user_client.patch(f"/api/v1/scenes/{scene.id}", json={"title": "Hall 2"})
    assert kept.status_code == 200, kept.text
    assert kept.json()["vr_url"] == _DERIVED_ASSETS["vr"]["url"]
    assert kept.json()["assets"]["web"] is not None

    same = await user_client.patch(f"/api/v1/scenes/{scene.id}", json={"image_url": _IMG})
    assert same.status_code == 200, same.text
    assert same.json()["vr_url"] == _DERIVED_ASSETS["vr"]["url"]

    assert same.json()["thumbnail_url"] == _THUMB

    new_image = "https://res.cloudinary.com/demo/image/upload/new.jpg"
    replaced = await user_client.patch(f"/api/v1/scenes/{scene.id}", json={"image_url": new_image})
    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["image_url"] == new_image
    assert body["vr_url"] is None
    assert body["assets"] is None
    assert body["thumbnail_url"] is None  # the old thumbnail shows the old panorama

    # A thumbnail sent with the new image is kept.
    newer = "https://res.cloudinary.com/demo/image/upload/newer.jpg"
    new_thumb = "https://res.cloudinary.com/demo/image/upload/newer-thumb.jpg"
    both = await user_client.patch(
        f"/api/v1/scenes/{scene.id}", json={"image_url": newer, "thumbnail_url": new_thumb}
    )
    assert both.status_code == 200, both.text
    assert both.json()["thumbnail_url"] == new_thumb


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_media_writes_check_the_tour_row_on_postgres(db_session, test_user, deleted) -> None:
    """The stitch and thumbnail writes lock the tour row FOR SHARE (real SQL)."""
    from contextlib import asynccontextmanager
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock, MagicMock

    from app.services.tour import scenes as scene_service
    from app.services.tour_ai import stitch

    tour = await _tour(db_session, test_user)
    scene = await _scene(db_session, tour)
    scene.thumbnail_url = None
    if deleted:
        tour.deleted_at = datetime.now(UTC)
    await db_session.flush()

    @asynccontextmanager
    async def _session():
        yield db_session

    storage = MagicMock()
    storage.process_existing_scene_image = AsyncMock(
        return_value={"thumbnail_url": "https://res.cloudinary.com/demo/t.jpg"}
    )
    with (
        patch("app.core.database.get_bg_session_factory", return_value=_session),
        patch("app.services.storage.storage_service", storage),
    ):
        await scene_service.process_scene_image_background(scene.id, tour.id, _IMG, test_user.id)
        if deleted:
            with pytest.raises(ValueError, match="deleted"):
                await stitch._live_scene_or_discard(db_session, scene.id, "https://x/s.jpg")
        else:
            assert (
                await stitch._live_scene_or_discard(db_session, scene.id, "https://x/s.jpg")
            ) is scene

    await db_session.refresh(scene)
    if deleted:
        assert scene.thumbnail_url is None
        assert storage.delete_file.call_count == 2  # the thumbnail and the stitch upload
    else:
        assert scene.thumbnail_url == "https://res.cloudinary.com/demo/t.jpg"
        storage.delete_file.assert_not_called()


@pytest.mark.asyncio
async def test_capture_meta_over_16kb_rejected(user_client, db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    big = {"note": "a" * CAPTURE_META_MAX_BYTES}
    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes",
        json={"image_url": _IMG, "thumbnail_url": _THUMB, "capture_meta": big},
    )
    assert response.status_code == 422, response.text
    assert "capture_meta" in response.text
    count = await db_session.execute(select(Scene.id).where(Scene.tour_id == tour.id))
    assert count.first() is None


@pytest.mark.asyncio
async def test_public_scene_hides_original_and_capture_meta(
    guest_client, db_session, test_user
) -> None:
    tour = await _tour(db_session, test_user, published=True, source_mode=TourSourceMode.capture)
    await _scene(
        db_session,
        tour,
        assets=_ASSETS,
        capture_meta={"device": "iPhone 15 Pro"},
        **{
            "provenance": SceneProvenance.phone_stitch,
            "position_m": {"x": 0, "y": 0, "z": 0, "estimated": True},
        },
    )

    detail = await guest_client.get(f"/api/v1/public/tours/{tour.id}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["source_mode"] == "capture"
    assert "moderation_status" not in body
    scene = body["scenes"][0]
    assert "original" not in scene["assets"]
    assert scene["assets"]["tiles"]["levels"] == [{"width": 2048, "cols": 4, "rows": 2}]
    assert "capture_meta" not in scene
    assert scene["provenance"] == "phone_stitch"
    assert scene["position_m"]["estimated"] is True

    page = await guest_client.get(f"/api/v1/public/tours/{tour.id}/scenes")
    assert page.status_code == 200, page.text
    item = page.json()["items"][0]
    assert "original" not in item["assets"]
    assert "capture_meta" not in item


@pytest.mark.asyncio
async def test_non_owner_scene_list_hides_original_and_capture_meta(
    other_user_client, db_session, test_user
) -> None:
    tour = await _tour(db_session, test_user, published=True)
    await _scene(db_session, tour, assets=_ASSETS, capture_meta={"device": "x"})

    response = await other_user_client.get(f"/api/v1/tours/{tour.id}/scenes")
    assert response.status_code == 200, response.text
    item = response.json()["items"][0]
    assert item["capture_meta"] is None
    assert item["assets"]["original"] is None
    assert item["assets"]["web"]["width"] == 4096

    detail = await other_user_client.get(f"/api/v1/tours/{tour.id}")
    assert detail.status_code == 200, detail.text
    assert "original" not in detail.json()["scenes"][0]["assets"]


@pytest.mark.asyncio
async def test_owner_detail_shows_original_and_moderation(
    user_client, db_session, test_user
) -> None:
    tour = await _tour(
        db_session,
        test_user,
        moderation_status=TourModerationStatus.flagged,
        moderation_note="Check the photos",
    )
    await _scene(db_session, tour, assets=_ASSETS, capture_meta={"device": "x"})

    detail = await user_client.get(f"/api/v1/tours/{tour.id}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["moderation_status"] == "flagged"
    assert body["moderation_note"] == "Check the photos"
    assert body["scenes"][0]["assets"]["original"]["key"].startswith("t/")
    assert body["scenes"][0]["capture_meta"] == {"device": "x"}

    listed = await user_client.get("/api/v1/tours")
    assert listed.status_code == 200, listed.text
    row = next(item for item in listed.json()["items"] if item["id"] == tour.id)
    assert row["moderation_status"] == "flagged"
    assert row["source_mode"] is None


@pytest.mark.asyncio
async def test_tour_source_mode_round_trip(user_client) -> None:
    created = await user_client.post("/api/v1/tours", json={"title": "Map", "source_mode": "map"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["source_mode"] == "map"
    assert body["moderation_status"] == "none"

    patched = await user_client.patch(f"/api/v1/tours/{body['id']}", json={"source_mode": "mixed"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["source_mode"] == "mixed"

    bad = await user_client.post("/api/v1/tours", json={"title": "X", "source_mode": "drone"})
    assert bad.status_code == 422, bad.text
    no_moderation = await user_client.patch(
        f"/api/v1/tours/{body['id']}", json={"moderation_status": "approved"}
    )
    assert no_moderation.status_code == 422, no_moderation.text


@pytest.mark.asyncio
async def test_hotspot_rest_create_sets_manual(user_client, db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    scene = await _scene(db_session, tour)
    response = await user_client.post(
        f"/api/v1/scenes/{scene.id}/hotspots",
        json={"type": "info", "position": {"yaw": 10, "pitch": 0}, "title": "Window"},
    )
    assert response.status_code == 201, response.text
    assert response.json()["auto_source"] == "manual"

    refused = await user_client.post(
        f"/api/v1/scenes/{scene.id}/hotspots",
        json={"position": {"yaw": 0, "pitch": 0}, "auto_source": "llm"},
    )
    assert refused.status_code == 422, refused.text


@pytest.mark.asyncio
async def test_owner_patch_and_put_position_set_manual(user_client, db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    scene = await _scene(db_session, tour)
    hotspots = []
    for _ in range(3):
        hotspot = Hotspot(
            id=str(uuid.uuid4()),
            scene_id=scene.id,
            type=HotspotType.info,
            position={"yaw": 0.0, "pitch": 0.0},
            order_index=0,
            auto_source=HotspotAutoSource.llm,
        )
        db_session.add(hotspot)
        hotspots.append(hotspot)
    await db_session.flush()

    patched = await user_client.patch(
        f"/api/v1/hotspots/{hotspots[0].id}", json={"position": {"yaw": 20, "pitch": 5}}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["auto_source"] == "manual"

    moved = await user_client.put(
        f"/api/v1/hotspots/{hotspots[1].id}/position", json={"yaw": 30, "pitch": 5}
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["auto_source"] == "manual"

    renamed = await user_client.patch(f"/api/v1/hotspots/{hotspots[2].id}", json={"title": "Sofa"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["auto_source"] == "llm"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_start", [False, True])
async def test_duplicate_remaps_scene_links_without_editing_source(
    user_client, db_session, test_user, missing_start
) -> None:
    tour = await _tour(db_session, test_user)
    hall = await _scene(db_session, tour)
    kitchen = await _scene(db_session, tour)
    kitchen.title, kitchen.order_index = "Kitchen", 1
    missing = str(uuid.uuid4())
    start = missing if missing_start else kitchen.id
    tour.settings = {"initial_scene_id": start, "initial_view": {"yaw": 27}}
    # The label deliberately contains a source ID as free text.
    pin = {"scene_id": kitchen.id, "x": 8, "y": 27, "label": hall.id}
    floor = FloorPlan(
        tour_id=tour.id,
        name="Ground",
        image_url=_IMG,
        markers=[dict(pin), {**pin, "scene_id": missing}],
    )
    db_session.add(floor)
    db_session.add(
        Hotspot(
            scene_id=hall.id,
            target_scene_id=kitchen.id,
            type=HotspotType.navigation,
            position={"yaw": 0, "pitch": 0},
        )
    )
    await db_session.flush()

    response = await user_client.post(f"/api/v1/tours/{tour.id}/duplicate")
    assert response.status_code == 201, response.text
    detail = await user_client.get(f"/api/v1/tours/{response.json()['id']}")
    assert detail.status_code == 200, detail.text
    copy = detail.json()
    scenes = {scene["title"]: scene for scene in copy["scenes"]}
    target = scenes["Kitchen"]["id"]
    assert target not in {hall.id, kitchen.id}
    assert copy["settings"]["initial_scene_id"] == (None if missing_start else target)
    assert copy["settings"]["initial_view"]["yaw"] == 27
    assert scenes["Hall"]["hotspots"][0]["target_scene_id"] == target
    assert copy["floor_plans"][0]["markers"] == [{**pin, "scene_id": target}]

    await db_session.refresh(tour)
    await db_session.refresh(floor)
    assert tour.settings == {"initial_scene_id": start, "initial_view": {"yaw": 27}}
    assert floor.markers == [pin, {**pin, "scene_id": missing}]


@pytest.mark.asyncio
async def test_duplicate_tour_copies_v2_fields(user_client, db_session, test_user) -> None:
    tour = await _tour(
        db_session,
        test_user,
        source_mode=TourSourceMode.capture,
        storage_prefix="0123456789abcdef01234567",
        moderation_status=TourModerationStatus.approved,
        moderation_note="ok",
    )
    v2 = {
        "vr_url": "https://media.example.com/t/0123456789abcdef01234567/scenes/s/r/vr.jpg",
        "assets": _ASSETS,
        "provenance": SceneProvenance.phone_stitch,
        "position_m": {"x": 1.0, "y": 0.0, "z": 2.0, "estimated": False},
        "heading_deg": 45.0,
        "floor_index": 2,
        "room_key": "bedroom-1",
        "capture_meta": {"method": "guided"},
    }
    scene = await _scene(db_session, tour, **v2)
    db_session.add(
        Hotspot(
            id=str(uuid.uuid4()),
            scene_id=scene.id,
            type=HotspotType.info,
            position={"yaw": 0.0, "pitch": 0.0},
            order_index=0,
            auto_source=HotspotAutoSource.llm,
        )
    )
    await db_session.flush()

    response = await user_client.post(f"/api/v1/tours/{tour.id}/duplicate")
    assert response.status_code == 201, response.text
    copy_id = response.json()["id"]
    assert response.json()["source_mode"] == "capture"
    assert response.json()["moderation_status"] == "none"

    copy = (await db_session.execute(select(Tour).where(Tour.id == copy_id))).scalar_one()
    assert copy.storage_prefix is None
    assert copy.moderation_status == TourModerationStatus.none
    assert copy.moderation_note is None and copy.moderated_by is None
    assert copy.moderated_at is None
    assert copy.source_mode == TourSourceMode.capture

    copied = (await db_session.execute(select(Scene).where(Scene.tour_id == copy_id))).scalar_one()
    for key, value in v2.items():
        assert getattr(copied, key) == value, key
    copied_hotspot = (
        await db_session.execute(select(Hotspot).where(Hotspot.scene_id == copied.id))
    ).scalar_one()
    assert copied_hotspot.auto_source == HotspotAutoSource.llm


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moderation", "allowed"),
    [
        (TourModerationStatus.none, True),
        (TourModerationStatus.approved, True),
        (TourModerationStatus.flagged, False),
        (TourModerationStatus.rejected, False),
    ],
)
async def test_duplicate_refuses_a_flagged_or_rejected_tour(
    user_client, db_session, test_user, moderation, allowed
) -> None:
    """A copy starts at moderation none, so a hidden tour must not be copied."""
    tour = await _tour(
        db_session,
        test_user,
        moderation_status=moderation,
        moderation_note=None if moderation == TourModerationStatus.none else "note",
    )
    await _scene(db_session, tour)

    response = await user_client.post(f"/api/v1/tours/{tour.id}/duplicate")

    count = select(func.count()).select_from(Tour).where(Tour.user_id == test_user.id)
    if allowed:
        assert response.status_code == 201, response.text
        assert (await db_session.execute(count)).scalar_one() == 2
        return
    assert response.status_code == 409, response.text
    body = response.json()
    assert body["error"]["code"] == "TOUR_UNDER_MODERATION"
    assert body["error"]["details"] == {"moderation_status": moderation.value}
    assert (await db_session.execute(count)).scalar_one() == 1


@pytest.mark.asyncio
async def test_duplicate_sees_a_flag_that_came_before_its_lock(db_session, test_user) -> None:
    """The tour is flagged after duplicate_tour loaded it and before it took the row
    lock. The loaded object is stale, so the check must read the locked row."""
    from sqlalchemy import update

    from app.core.exceptions import TourUnderModerationError
    from app.services.tour import tours as tour_service

    tour = await _tour(db_session, test_user)
    await _scene(db_session, tour)
    real_lock = tour_service.get_owned_live_tour

    async def flag_then_lock(db, tour_id, user_id, *, lock=False):
        # Another request flags the tour; the identity-mapped object does not change.
        await db.execute(
            update(Tour)
            .where(Tour.id == tour_id)
            .values(moderation_status=TourModerationStatus.flagged, moderation_note="note")
            .execution_options(synchronize_session=False)
        )
        return await real_lock(db, tour_id, user_id, lock=lock)

    with (
        patch.object(tour_service, "get_owned_live_tour", flag_then_lock),
        pytest.raises(TourUnderModerationError),
    ):
        await tour_service.duplicate_tour(db_session, tour.id, test_user.id)


@pytest.mark.asyncio
async def test_ai_job_response_has_queue_fields(user_client, db_session, test_user) -> None:
    job = AIJob(
        user_id=test_user.id,
        job_type=AIJobType.analyze_scene.value,
        status="pending",
        progress=0,
    )
    db_session.add(job)
    await db_session.flush()

    response = await user_client.get(f"/api/v1/ai/jobs/{job.id}")
    assert response.status_code == 200, response.text
    body = response.json()["job"]
    assert body["queue"] == AIJobQueue.cpu.value
    assert (body["attempts"], body["max_attempts"], body["cost_credits"]) == (0, 3, 0)
    assert body["run_after"] is not None
