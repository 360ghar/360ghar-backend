"""Run assembly against the real database and local adapters. No live AI or storage."""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import select

from app.models.enums import HotspotAutoSource, HotspotType, PlanSource
from app.models.tour_v2 import PlanModel
from app.models.tours import AIJob, Hotspot, Scene
from app.schemas.tour import TourAssembleRequest
from app.schemas.tour_pipeline import TourAssemblyReport
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour_ai import assembly, background
from app.services.tour_ai.helpers import vision_image_url
from app.services.tour_media.preprocess_ops import depth_to_png16
from app.services.tour_media.providers.depth import FakeDepthProvider
from app.services.tour_media.providers.pose import (
    FakePoseProvider,
    PanoVggtPoseProvider,
    set_pose_provider,
)
from tests.api.test_tour_v2_fields import _tour
from tests.fixtures.intake import panorama

pytestmark = pytest.mark.asyncio
PREFIX = "0123456789abcdef01234567"


class Provider:
    def __init__(self):
        self.calls = 0

    async def complete_json(self, messages, vision_input=None, **kwargs):
        assert vision_input
        self.calls += 1
        return {
            "room_type": "bedroom",
            "suggested_title": "West room",
            "suggested_description": "Quiet.",
            "openings": [],
        }


@pytest.fixture
def media():
    data = base64.b64encode(panorama((1024, 512))).decode()
    store = InMemoryObjectStore()
    set_object_store(store)
    reader = AsyncMock(return_value=(data, "image/jpeg"))
    with (
        patch.object(assembly, "_download_image_as_base64", reader),
        patch.object(store, "get_bytes", wraps=store.get_bytes) as read,
    ):
        yield store, reader, read
    set_object_store(None)
    set_pose_provider(None)


async def layout(db, user, media):
    tour = await _tour(db, user, storage_prefix=PREFIX)
    store = media[0]
    depth = depth_to_png16(FakeDepthProvider().estimate(np.zeros((512, 1024, 3), np.uint8)).depth_m)
    scenes = []
    for i in range(3):
        sid = str(uuid4())
        key = f"t/{PREFIX}/scenes/{sid}/rev/depth.png"
        await store.put_bytes(store.public_bucket, key, depth, content_type="image/png")
        scene = Scene(
            id=sid,
            tour_id=tour.id,
            title="Owner name" if i == 0 else None,
            order_index=i,
            image_url=f"https://res.cloudinary.com/demo/image/upload/legacy{i}.jpg",
            assets={
                "original": {"key": f"t/{PREFIX}/originals/never.jpg"},
                "web": {
                    "url": f"https://res.cloudinary.com/demo/image/upload/web{i}.webp",
                    "width": 4096,
                    "height": 2048,
                },
                "depth_url": store.public_url(key),
            },
        )
        db.add(scene)
        scenes.append(scene)
    await db.commit()
    set_pose_provider(
        FakePoseProvider({s.id: (0, 0, i * 4) for i, s in enumerate(scenes)}, scale=0.37)
    )
    return tour, scenes


async def run(db, tour, **options):
    result = await assembly.run_assembly_v2(
        db, tour, Provider(), TourAssembleRequest(**options).model_dump(), AsyncMock()
    )
    await db.commit()
    return TourAssemblyReport.model_validate(result)


async def links(db, rooms):
    return list(
        await db.scalars(select(Hotspot).where(Hotspot.scene_id.in_([s.id for s in rooms])))
    )


async def test_assembly_writes_room_types_positions_hotspots_and_plan(db_session, test_user, media):
    tour, rooms = await layout(db_session, test_user, media)
    report = await run(db_session, tour)
    store, read_image, read_object = media
    assert report.version == 2 and report.scenes == 3
    assert report.positions.status == "estimated" and report.positions.scale_source == "pose_depth"
    assert report.plan_model.status == "written" and report.hotspots.source == "geometry"
    assert report.hotspots.created == 4
    assert [c.args[0] for c in read_image.await_args_list] == [vision_image_url(s) for s in rooms]
    assert all("web" in c.args[0] for c in read_image.await_args_list)
    assert len(read_object.await_args_list) == 3
    assert all(
        c.args[0] == store.public_bucket and c.args[1].endswith("/depth.png")
        for c in read_object.await_args_list
    )
    for i, s in enumerate(rooms):
        await db_session.refresh(s)
        assert s.title == ("Owner name" if not i else "West room")
        assert s.scene_metadata["room_type"] == report.room_types[s.id] == "bedroom"
        assert s.position_m["z"] == pytest.approx(i * 4, abs=0.001)
        assert s.position_m["estimated"]
        assert s.heading_deg == 0
    assert [s.room_key for s in rooms] == ["bedroom", "bedroom_2", "bedroom_3"]
    assert all(h.auto_source == HotspotAutoSource.geometry for h in await links(db_session, rooms))
    model = await db_session.scalar(select(PlanModel).where(PlanModel.tour_id == tour.id))
    assert model.source == PlanSource.panoramas and not model.verified
    assert len(model.plan["rooms"]) == 3
    assert model.plan["rooms"][0]["area_m2"] == pytest.approx(12, rel=0.05)


@pytest.mark.parametrize(
    "verified,source,status",
    [
        (True, PlanSource.panoramas, "kept_verified"),
        (False, PlanSource.roomplan, "kept_other_source"),
    ],
)
async def test_confirmed_positions_anchor_estimate_and_existing_plan_is_safe(
    db_session, test_user, media, verified, source, status
):
    tour, rooms = await layout(db_session, test_user, media)
    for i, s in enumerate(rooms[:2]):
        s.position_m = {"x": 3 + 2 * i, "y": 0, "z": -1, "estimated": False}
        s.heading_deg = 123
    plan = PlanModel(
        id=str(uuid4()),
        tour_id=tour.id,
        source=source,
        verified=verified,
        floor_index=0,
        plan={"schema": "tours360.plan-model/1", "units": "m"},
    )
    db_session.add(plan)
    await db_session.commit()
    result = await run(db_session, tour)
    assert result.positions.kept_confirmed == [r.id for r in rooms[:2]]
    assert rooms[0].heading_deg == 123 and not rooms[1].position_m["estimated"]
    assert rooms[2].position_m["x"] == pytest.approx(7) and rooms[2].heading_deg == pytest.approx(
        90
    )
    assert result.plan_model.status == status
    await db_session.refresh(plan)
    assert "rooms" not in plan.plan


@pytest.mark.parametrize("use_pose", [True, False])
async def test_manual_and_legacy_links_survive_both_paths(db_session, test_user, media, use_pose):
    tour, rooms = await layout(db_session, test_user, media)
    if not use_pose:
        set_pose_provider(PanoVggtPoseProvider())
    original = []
    for i, source in enumerate([None, HotspotAutoSource.manual, HotspotAutoSource.llm]):
        h = Hotspot(
            id=str(uuid4()),
            scene_id=rooms[i].id,
            target_scene_id=rooms[(i + 1) % 3].id,
            type=HotspotType.navigation,
            order_index=0,
            position={"yaw": 70, "pitch": -12},
            auto_source=source,
            custom_data={"spatial": True},
        )
        db_session.add(h)
        original.append(h.id)
    await db_session.commit()
    report = await run(db_session, tour)
    assert report.hotspots.source == ("geometry" if use_pose else "llm")
    assert report.hotspots.removed == 1
    after = await links(db_session, rooms)
    assert {h.id for h in after}.intersection(original) == set(original[:2])
    assert len({(h.scene_id, h.target_scene_id) for h in after}) == len(after)
    assert all(h.position["yaw"] == 70 for h in after if h.id in original[:2])
    if not use_pose:
        assert report.positions.status == "not_run" and report.plan_model.status == "not_run"
        assert any(h.auto_source == HotspotAutoSource.llm for h in after)


async def test_skipped_reasons_use_open_jobs_before_errors(db_session, test_user, media):
    tour, _ = await layout(db_session, test_user, media)
    for i, status in enumerate(["cancelled", "failed", "pending"]):
        empty = Scene(
            id=str(uuid4()),
            tour_id=tour.id,
            order_index=i + 10,
            image_url="",
            processing_error="failed" if i else None,
        )
        db_session.add(empty)
        await db_session.flush()
        db_session.add(
            AIJob(
                id=str(uuid4()),
                tour_id=tour.id,
                scene_id=empty.id,
                user_id=test_user.id,
                job_type="pano_derive",
                status=status,
                progress=0,
            )
        )
    await db_session.commit()
    result = await run(db_session, tour, skip_processing_scenes=True)
    assert [s.reason for s in result.skipped_scenes] == ["not_ready", "failed", "processing"]


async def test_worker_stores_valid_result_and_preserves_names(db_session, test_user, media):
    tour, rooms = await layout(db_session, test_user, media)
    job = await assembly.enqueue_assembly(db_session, tour.id, test_user.id, TourAssembleRequest())

    @asynccontextmanager
    async def factory():
        yield db_session

    with (
        patch.object(background, "get_bg_session_factory", return_value=factory),
        patch.object(background, "_get_ai_provider_safe", AsyncMock(return_value=Provider())),
    ):
        await background._run_tour_generation(job.id, **job.payload)
    await db_session.refresh(job)
    assert job.status == "completed", job.error_message
    assert job.result["assembly"]["version"] == 2 and job.result["tour_id"] == tour.id
    assert job.result["scenes"][0]["title"] == "Owner name"
    assert sum(s["hotspot_count"] for s in job.result["scenes"]) == 4


@pytest.mark.parametrize("change", ["replace", "cancel", "lease"])
async def test_late_assembly_never_commits_over_a_new_image_or_cancelled_job(
    db_session, test_user, media, change
):
    from app.core.exceptions import ConflictException
    from app.services.tour_ai.jobs import AIJobCancelledError, cancel_ai_job, run_as_worker

    tour, rooms = await layout(db_session, test_user, media)
    job = await assembly.enqueue_assembly(db_session, tour.id, test_user.id, TourAssembleRequest())
    job.status = "processing"
    job.locked_by = "first"
    await db_session.commit()

    async def intervene(progress):
        if progress != 85:
            return
        if change == "replace":
            rooms[0].image_url = "https://res.cloudinary.com/demo/image/upload/new.jpg"
            rooms[0].assets = None
        elif change == "cancel":
            assert await cancel_ai_job(db_session, job.id, test_user.id)
        else:
            job.locked_by = "other-worker"
        await db_session.commit()

    with (
        run_as_worker(job.id, "first"),
        pytest.raises(ConflictException if change == "replace" else AIJobCancelledError),
    ):
        await assembly.run_assembly_v2(db_session, tour, Provider(), {}, intervene, job_id=job.id)
    for room in rooms:
        await db_session.refresh(room)
        assert room.position_m is None and room.room_key is None
    assert not await links(db_session, rooms)


async def test_relink_existing_tour_after_rename_retarget_and_confirmation(
    db_session, test_user, media, monkeypatch
):
    from app.schemas.tour import HotspotUpdate
    from app.services.tour.hotspots import update_hotspot

    tour, rooms = await layout(db_session, test_user, media)
    monkeypatch.setattr(background.settings, "USE_DAYTONA_SANDBOX", False)
    ids = []
    for i, source in enumerate(
        [None, HotspotAutoSource.llm, HotspotAutoSource.geometry, HotspotAutoSource.llm]
    ):
        link = Hotspot(
            id=str(uuid4()),
            scene_id=rooms[i % 3].id,
            target_scene_id=rooms[(i + 1) % 3].id,
            type=HotspotType.navigation,
            position={"yaw": 4, "pitch": 2},
            auto_source=source,
            custom_data={"spatial": True},
            order_index=i,
        )
        db_session.add(link)
        ids.append(link.id)
    await db_session.commit()
    for i, patch_body in enumerate(
        (
            {"target_scene_id": rooms[0].id},
            {"position": {"yaw": 75, "pitch": -32}},
            {"title": "Name only"},
        ),
        1,
    ):
        updated = await update_hotspot(
            db_session, ids[i], test_user.id, HotspotUpdate.model_validate(patch_body)
        )
        assert updated.auto_source == ("manual" if i < 3 else "llm")
    job = await background.spatial_connect_existing_tour(db_session, tour.id, test_user.id)

    @asynccontextmanager
    async def factory():
        yield db_session

    with (
        patch.object(background, "get_bg_session_factory", return_value=factory),
        patch.object(background, "_get_ai_provider_safe", AsyncMock(return_value=Provider())),
        patch.object(background, "_download_image_as_base64", media[1]),
    ):
        await background._run_spatial_connect(job.id, **job.payload)
    await db_session.refresh(job)
    assert job.status == "completed", job.error_message
    after = await links(db_session, rooms)
    assert {link.id for link in after}.intersection(ids) == set(ids[:3])
    assert len({(link.scene_id, link.target_scene_id) for link in after}) == len(after)
    assert next(h for h in after if h.id == ids[2]).position["yaw"] == 75


async def test_provider_disabled_uses_doorways_without_depth_or_private_files(
    db_session, test_user, media
):
    tour, rooms = await layout(db_session, test_user, media)
    set_pose_provider(None)
    report = await run(db_session, tour, positions=False, plan=False)
    assert report.hotspots.source == "llm" and report.hotspots.created > 0
    assert report.plan_model.status == report.positions.status == "not_run"
    media[2].assert_not_awaited()
    for room in rooms:
        assert room.position_m is None


async def test_assembly_blocks_untrusted_image_before_download(db_session, test_user, media):
    tour, rooms = await layout(db_session, test_user, media)
    rooms[0].assets = None
    rooms[0].image_url = "https://media.example.invalid/image"
    await db_session.commit()
    with pytest.raises(ValueError, match="trusted web"):
        await run(db_session, tour)
    media[1].assert_not_awaited()


async def test_plan_north_uses_same_first_location_as_owner_routes(db_session, test_user, media):
    from datetime import UTC, datetime, timedelta

    from app.models.tours import TourLocation

    tour, rooms = await layout(db_session, test_user, media)
    now = datetime.now(UTC)
    # A legacy duplicate inserted first has a later recorded timestamp.
    db_session.add_all(
        [
            TourLocation(tour_id=tour.id, heading_deg=90, created_at=now),
            TourLocation(tour_id=tour.id, heading_deg=17, created_at=now - timedelta(days=1)),
        ]
    )
    rooms[-1].floor_index = 1
    await db_session.commit()
    await run(db_session, tour)
    model = await db_session.scalar(select(PlanModel).where(PlanModel.tour_id == tour.id))
    assert model.plan["north_deg"] == 343
    assert len(model.plan["rooms"]) == 2
