"""Owner corrections in plan metres. Lock tour, scenes and affected links in that order."""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import SceneNotFoundException
from app.models.enums import HotspotAutoSource, HotspotType
from app.models.tours import Hotspot, Scene
from app.schemas.tour_assets import ScenePosition
from app.schemas.tour_geo import (
    ScenePositionsConfirm,
    ScenePositionsPut,
    ScenePositionsResponse,
    StoredScenePosition,
)
from app.services.tour.helpers import get_owned_live_tour


async def _lock_scenes(
    db: AsyncSession, tour_id: str, user_id: int, ids: Iterable[str]
) -> dict[str, Scene]:
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    rows = await db.scalars(
        select(Scene)
        .where(Scene.tour_id == tour_id)
        .order_by(Scene.order_index, Scene.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    scenes = {s.id: s for s in rows}
    if set(ids) - scenes.keys():
        raise SceneNotFoundException()
    return scenes


def _response(scenes: Iterable[Scene]) -> ScenePositionsResponse:
    return ScenePositionsResponse(
        items=[
            StoredScenePosition(
                scene_id=s.id,
                position_m=ScenePosition.model_validate(s.position_m),
                heading_deg=s.heading_deg,
                floor_index=s.floor_index,
            )
            for s in scenes
            if s.position_m
        ]
    )


async def recompute_geometry_hotspots(
    db: AsyncSession, scenes: dict[str, Scene], moved: set[str]
) -> None:
    from app.services.tour_ai.doorway_angles import coverage_of, visible_marker
    from app.services.tour_ai.geometry_links import hotspot_yaw_pitch

    if not moved:
        return
    links = await db.scalars(
        select(Hotspot)
        .where(
            Hotspot.type == HotspotType.navigation,
            Hotspot.auto_source == HotspotAutoSource.geometry,
            Hotspot.scene_id.in_(scenes.keys()),
            Hotspot.target_scene_id.in_(scenes.keys()),
            or_(Hotspot.scene_id.in_(moved), Hotspot.target_scene_id.in_(moved)),
        )
        .order_by(Hotspot.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for link in links:
        source = scenes[link.scene_id]
        target = scenes[link.target_scene_id or ""]
        if not source.position_m or not target.position_m:
            continue
        a = ScenePosition.model_validate(source.position_m)
        b = ScenePosition.model_validate(target.position_m)
        yaw, pitch = hotspot_yaw_pitch(
            (a.x, a.y, a.z), source.heading_deg or 0, (b.x, b.y, b.z), settings.TOUR_CAMERA_HEIGHT_M
        )
        link.position = visible_marker(coverage_of(source.assets), yaw, pitch)


async def put_scene_positions(
    db: AsyncSession, tour_id: str, user_id: int, data: ScenePositionsPut
) -> ScenePositionsResponse:
    scenes = await _lock_scenes(db, tour_id, user_id, (i.scene_id for i in data.items))
    moved = set()
    for item in data.items:
        scene = scenes[item.scene_id]
        previous = scene.position_m or {}
        point = ScenePosition(x=item.x, y=item.y, z=item.z, estimated=False).model_dump()
        if any(previous.get(axis) != point[axis] for axis in ("x", "y", "z")):
            moved.add(scene.id)
        scene.position_m = point
        if "heading_deg" in item.model_fields_set and item.heading_deg != scene.heading_deg:
            scene.heading_deg = item.heading_deg
            moved.add(scene.id)
        if "floor_index" in item.model_fields_set:
            scene.floor_index = item.floor_index
    if data.recompute_hotspots:
        await recompute_geometry_hotspots(db, scenes, moved)
    response = _response(scenes[item.scene_id] for item in data.items)
    await db.commit()
    return response


async def confirm_scene_positions(
    db: AsyncSession, tour_id: str, user_id: int, data: ScenePositionsConfirm
) -> ScenePositionsResponse:
    scenes = await _lock_scenes(db, tour_id, user_id, data.scene_ids or [])
    targets = [scenes[sid] for sid in data.scene_ids] if data.scene_ids else list(scenes.values())
    for scene in targets:
        if scene.position_m and scene.position_m.get("estimated", True):
            scene.position_m = {**scene.position_m, "estimated": False}
    response = _response(targets)
    await db.commit()
    return response
