"""Replace only generated navigation. Use current scene and link state under row locks."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.enums import HotspotAutoSource, HotspotType
from app.models.tours import Hotspot, Scene
from app.schemas.tour_pipeline import AssemblyHotspots
from app.services.tour_ai.assembly_layout import position
from app.services.tour_ai.doorway_angles import coverage_of, visible_marker
from app.services.tour_ai.geometry_links import hotspot_yaw_pitch, link_pairs


def _geometry(scenes: dict[str, Scene]) -> Iterable[tuple[str, str, float, float]]:
    points = {key: position(scene) for key, scene in scenes.items() if scene.position_m}
    for a, b in link_pairs(points):
        for source, target in ((a, b), (b, a)):
            yaw, pitch = hotspot_yaw_pitch(
                points[source],
                scenes[source].heading_deg or 0,
                points[target],
                settings.TOUR_CAMERA_HEIGHT_M,
            )
            yield source, target, yaw, pitch


def _doors(graph: list[dict[str, Any]]) -> Iterable[tuple[str, str, float, float]]:
    mapping = {node["id"]: node["key"] for node in graph}
    for node in graph:
        for edge in node.get("hotspots", []):
            dest = mapping.get(edge.get("target_scene_id"))
            if not dest:
                continue
            pos = edge.get("position") or {}
            yield node["key"], dest, pos.get("yaw", 0), pos.get("pitch", 0)


async def replace_links(
    db: AsyncSession,
    rooms: list[Scene],
    graph: list[dict[str, Any]] | None,
    *,
    replace: bool,
    created_ids: list[str],
    sequential: bool = False,
) -> AssemblyHotspots:
    """A manual or legacy link always wins in its direction. Never replace a link to a skipped scene."""
    scenes = {s.id: s for s in rooms}
    source = HotspotAutoSource.llm if graph is not None else HotspotAutoSource.geometry
    if sequential:
        candidates = [(a.id, b.id, 0.0, 0.0) for a, b in zip(rooms, rooms[1:], strict=False)]
    else:
        candidates = list(_doors(graph) if graph is not None else _geometry(scenes))
    report = AssemblyHotspots(source="llm" if graph is not None else "geometry")
    if not candidates and not replace:
        return report
    links = await db.scalars(
        select(Hotspot)
        .where(Hotspot.scene_id.in_(scenes.keys()))
        .order_by(Hotspot.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    seen = set()
    order = dict.fromkeys(scenes, 0)
    for link in links:
        if link.type == HotspotType.navigation and link.target_scene_id in scenes:
            if replace and link.auto_source in (HotspotAutoSource.geometry, HotspotAutoSource.llm):
                await db.delete(link)
                report.removed += 1
                continue
            seen.add((link.scene_id, link.target_scene_id))
        order[link.scene_id] = max(order[link.scene_id], (link.order_index or 0) + 1)
    for a, b, yaw, pitch in candidates:
        if (a, b) in seen or a == b or a not in scenes or b not in scenes:
            continue
        seen.add((a, b))
        hotspot = Hotspot(
            id=str(uuid4()),
            scene_id=a,
            target_scene_id=b,
            type=HotspotType.navigation,
            position=visible_marker(coverage_of(scenes[a].assets), yaw, pitch),
            title=scenes[b].title or "Go here",
            custom_data={"auto_generated": True, "spatial": not sequential},
            is_active=True,
            auto_source=source,
            order_index=order[a],
        )
        db.add(hotspot)
        order[a] += 1
        created_ids.append(hotspot.id)
        report.created += 1
    return report


async def prepare_spatial_relink(
    db: AsyncSession,
    job_id: str,
    tour_id: str,
    owner: int,
    analyzed: dict[str, str],
) -> None:
    """Refresh links after analysis without losing legacy links or intervening owner edits."""
    from sqlalchemy import delete
    from sqlalchemy.orm import selectinload

    from app.services.tour.helpers import get_owned_live_tour
    from app.services.tour_ai.helpers import vision_image_url
    from app.services.tour_ai.jobs import lock_runner_output

    await lock_runner_output(db, job_id, owner, tour_id)
    await get_owned_live_tour(db, tour_id, owner, lock=True)
    current = list(
        await db.scalars(
            select(Scene)
            .where(Scene.tour_id == tour_id, Scene.id.in_(analyzed.keys()))
            .order_by(Scene.order_index, Scene.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    if {s.id: vision_image_url(s) for s in current} != analyzed:
        raise ValueError("A scene changed during spatial linking.")
    await db.execute(
        delete(Hotspot).where(
            Hotspot.scene_id.in_(analyzed.keys()),
            Hotspot.target_scene_id.in_(analyzed.keys()),
            Hotspot.type == HotspotType.navigation,
            Hotspot.auto_source.in_((HotspotAutoSource.geometry, HotspotAutoSource.llm)),
            Hotspot.custom_data["spatial"].as_string() == "true",
        )
    )
    # The caller has these scenes in the identity map. Reload the relationships
    # so the generator sees a renamed, retargeted or newly created manual link.
    await db.execute(
        select(Scene)
        .where(Scene.id.in_(analyzed.keys()))
        .options(selectinload(Scene.hotspots))
        .execution_options(populate_existing=True)
    )
