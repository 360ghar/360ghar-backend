"""hotspots.auto_source on every write path (plan: "Hotspot auto_source rules").

The server sets auto_source. Clients show geometry and llm hotspots as estimated
until the owner moves or re-targets them, which sets manual.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.exceptions import TourNotFoundException
from app.models.enums import AIJobType, HotspotAutoSource, HotspotType
from app.models.tours import AIJob, Hotspot, Scene, Tour
from app.schemas.tour import HotspotCreate, HotspotPosition, HotspotPositionUpdate, HotspotUpdate
from app.services.tour import (
    create_hotspot,
    get_tour,
    update_hotspot,
    update_hotspot_position,
)
from app.services.tour_ai.background import (
    _apply_spatial_navigation,
    _apply_spatial_tour_plan,
    apply_hotspot_suggestions,
)
from app.services.tour_ai.helpers import _ensure_navigation_hotspots

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"


async def _tour_with_scenes(db_session, owner, count: int = 2) -> tuple[Tour, list[Scene]]:
    tour = Tour(id=str(uuid.uuid4()), user_id=owner.id, title="Auto source")
    db_session.add(tour)
    await db_session.flush()
    scenes = []
    for index in range(count):
        scene = Scene(
            id=str(uuid.uuid4()),
            tour_id=tour.id,
            title=f"Room {index}",
            image_url=_IMG,
            order_index=index,
            is_processed=True,
        )
        db_session.add(scene)
        scenes.append(scene)
    await db_session.flush()
    return tour, scenes


async def _hotspots(db_session, scene_id: str) -> list[Hotspot]:
    rows = await db_session.execute(select(Hotspot).where(Hotspot.scene_id == scene_id))
    return list(rows.scalars().all())


def _hotspot(scene: Scene, source: HotspotAutoSource | None, **extra) -> Hotspot:
    return Hotspot(
        id=str(uuid.uuid4()),
        scene_id=scene.id,
        type=HotspotType.info,
        position={"yaw": 10.0, "pitch": 0.0},
        title="Window",
        order_index=0,
        auto_source=source,
        **extra,
    )


@pytest.mark.asyncio
async def test_rest_create_sets_manual(db_session, test_user) -> None:
    _, scenes = await _tour_with_scenes(db_session, test_user, 1)
    hotspot = await create_hotspot(
        db_session,
        scenes[0].id,
        test_user.id,
        HotspotCreate(position=HotspotPosition(yaw=0, pitch=0), title="Door"),
    )
    assert hotspot.auto_source == HotspotAutoSource.manual


@pytest.mark.asyncio
async def test_apply_suggestions_sets_llm(db_session, test_user) -> None:
    _, scenes = await _tour_with_scenes(db_session, test_user)
    job = AIJob(
        user_id=test_user.id,
        job_type=AIJobType.suggest_hotspots.value,
        status="completed",
        progress=100,
        result={
            "hotspots": [
                {
                    "id": "sug-1",
                    "type": "navigation",
                    "position": {"yaw": 30, "pitch": -5},
                    "target_scene_id": scenes[1].id,
                    "suggested_title": "To room 1",
                },
                {"id": "sug-2", "type": "info", "position": {"yaw": 90, "pitch": 0}},
            ]
        },
    )
    db_session.add(job)
    await db_session.flush()

    created = await apply_hotspot_suggestions(
        db_session, scenes[0].id, test_user.id, ["sug-1", "sug-2"], job_id=job.id
    )
    assert len(created) == 2
    assert {h.auto_source for h in created} == {HotspotAutoSource.llm}


@pytest.mark.asyncio
async def test_spatial_navigation_sets_llm(db_session, test_user) -> None:
    tour, scenes = await _tour_with_scenes(db_session, test_user)
    tour = await get_tour(db_session, tour.id, test_user.id, include_scenes=True)
    graph = [
        {
            "id": "p0",
            "key": scenes[0].id,
            "hotspots": [{"target_scene_id": "p1", "position": {"yaw": 30, "pitch": -10}}],
        },
        {
            "id": "p1",
            "key": scenes[1].id,
            "hotspots": [{"target_scene_id": "p0", "position": {"yaw": -150, "pitch": -10}}],
        },
    ]
    downloaded = {scene.id: ("aGVsbG8=", "image/jpeg") for scene in scenes}
    with (
        patch(
            "app.services.tour_ai.background.analyze_and_build_scenes",
            AsyncMock(return_value=graph),
        ),
        patch("app.services.tour_ai.background.graph_summary", MagicMock(return_value={})),
    ):
        created_ids, _ = await _apply_spatial_navigation(
            db_session, tour, MagicMock(), apply_to_scenes=False, downloaded_panoramas=downloaded
        )
    await db_session.flush()
    assert len(created_ids) == 2
    rows = (await db_session.execute(select(Hotspot).where(Hotspot.id.in_(created_ids)))).scalars()
    assert {h.auto_source for h in rows} == {HotspotAutoSource.llm}


@pytest.mark.asyncio
async def test_spatial_tour_plan_sets_llm(db_session, test_user) -> None:
    tour, scenes = await _tour_with_scenes(db_session, test_user)
    tour = await get_tour(db_session, tour.id, test_user.id, include_scenes=True)
    plan = {
        "scenes": [
            {
                "id": "p0",
                "image_key": scenes[0].id,
                "hotspots": [{"target_scene_id": "p1", "position": {"yaw": 20, "pitch": -20}}],
            },
            {"id": "p1", "image_key": scenes[1].id, "hotspots": []},
        ]
    }
    with (
        patch(
            "app.services.tour_ai.background._download_image_as_base64",
            AsyncMock(return_value=("aGVsbG8=", "image/jpeg")),
        ),
        patch("app.services.tour_ai.background.settings.USE_DAYTONA_SANDBOX", True),
        patch("app.services.tour_ai.background.settings.DAYTONA_API_KEY", "test-key"),
        patch(
            "app.services.tour_ai.daytona_service.generate_tour_in_sandbox",
            AsyncMock(return_value=plan),
        ) as sandbox,
    ):
        created_ids, _, _ = await _apply_spatial_tour_plan(
            db_session, tour, MagicMock(), apply_to_scenes=False
        )
    # The prompt comes from this repository only, not from files beside the checkout.
    assert set(sandbox.await_args.kwargs) == {"images_base64", "title"}
    await db_session.flush()
    assert len(created_ids) == 1
    rows = (await db_session.execute(select(Hotspot).where(Hotspot.id.in_(created_ids)))).scalars()
    assert {h.auto_source for h in rows} == {HotspotAutoSource.llm}


@pytest.mark.asyncio
async def test_ensure_navigation_hotspots_sets_geometry(db_session, test_user) -> None:
    tour, _ = await _tour_with_scenes(db_session, test_user, 3)
    tour = await get_tour(db_session, tour.id, test_user.id, include_scenes=True)
    created = await _ensure_navigation_hotspots(db_session, tour)
    assert len(created) == 2
    assert {h.auto_source for h in created} == {HotspotAutoSource.geometry}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", [HotspotAutoSource.llm, HotspotAutoSource.geometry, None])
async def test_owner_position_update_sets_manual(db_session, test_user, source) -> None:
    _, scenes = await _tour_with_scenes(db_session, test_user, 1)
    patched = _hotspot(scenes[0], source)
    moved = _hotspot(scenes[0], source)
    db_session.add_all([patched, moved])
    await db_session.flush()

    result = await update_hotspot(
        db_session,
        patched.id,
        test_user.id,
        HotspotUpdate(position=HotspotPosition(yaw=45, pitch=-10)),
    )
    assert result.auto_source == HotspotAutoSource.manual

    result = await update_hotspot_position(
        db_session, moved.id, test_user.id, HotspotPositionUpdate(yaw=50, pitch=-5)
    )
    assert result.auto_source == HotspotAutoSource.manual


@pytest.mark.asyncio
async def test_owner_retarget_sets_manual(db_session, test_user) -> None:
    _, scenes = await _tour_with_scenes(db_session, test_user, 3)
    hotspot = Hotspot(
        id=str(uuid.uuid4()),
        scene_id=scenes[0].id,
        type=HotspotType.navigation,
        position={"yaw": 0.0, "pitch": 0.0},
        target_scene_id=scenes[1].id,
        order_index=0,
        auto_source=HotspotAutoSource.geometry,
    )
    db_session.add(hotspot)
    await db_session.flush()
    result = await update_hotspot(
        db_session, hotspot.id, test_user.id, HotspotUpdate(target_scene_id=scenes[2].id)
    )
    assert result.target_scene_id == scenes[2].id
    assert result.auto_source == HotspotAutoSource.manual


@pytest.mark.asyncio
async def test_title_only_update_keeps_auto_source(db_session, test_user) -> None:
    _, scenes = await _tour_with_scenes(db_session, test_user, 1)
    hotspot = _hotspot(scenes[0], HotspotAutoSource.llm)
    db_session.add(hotspot)
    await db_session.flush()
    result = await update_hotspot(
        db_session, hotspot.id, test_user.id, HotspotUpdate(title="Big window", icon="eye")
    )
    assert result.title == "Big window"
    assert result.auto_source == HotspotAutoSource.llm


@pytest.mark.asyncio
async def test_create_rejects_deleted_tour(db_session, test_user):
    tour, scenes = await _tour_with_scenes(db_session, test_user, 1)
    tour.deleted_at = datetime.now(UTC)
    await db_session.flush()
    with pytest.raises(TourNotFoundException):
        await create_hotspot(
            db_session,
            scenes[0].id,
            test_user.id,
            HotspotCreate(position=HotspotPosition(yaw=0, pitch=0), title="Door"),
        )
    assert not await _hotspots(db_session, scenes[0].id)
