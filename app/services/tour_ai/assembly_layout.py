"""Scale inferred camera positions, anchor them to user measurements and trace rooms."""

from __future__ import annotations

from collections.abc import Mapping
from math import cos, isfinite, radians, sin
from statistics import median
from typing import Literal

import cv2
import numpy as np
import numpy.typing as npt
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.tours import Scene
from app.schemas.tour_assets import (
    PLAN_MAX_COORDINATE_M,
    PLAN_MAX_ROOMS,
    PlanModelData,
    PlanRoom,
    ScenePosition,
)
from app.schemas.tour_pipeline import AssemblyPlanModel, AssemblyPositions
from app.services.tour_ai.geometry_links import Point, room_polygon_from_depth, umeyama_2d
from app.services.tour_media.preprocess_ops import floor_height_from_depth
from app.services.tour_media.providers.pose import PoseEstimate

Depths = Mapping[str, npt.NDArray[np.float32]]


def position(scene: Scene) -> Point:
    pos = ScenePosition.model_validate(scene.position_m)
    return pos.x, pos.y, pos.z


def valid_estimate(pose: PoseEstimate | None, ids: list[str]) -> bool:
    """Do not persist a partial coordinate frame or non-finite model values."""
    if pose is None or not isfinite(pose.confidence) or pose.confidence <= 0:
        return False
    return all(
        key in pose.positions
        and len(pose.positions[key]) == 3
        and all(isfinite(v) for v in pose.positions[key])
        and isfinite(pose.headings_deg.get(key, 0.0))
        for key in ids
    )


def apply_pose(scenes: list[Scene], pose: PoseEstimate | None, depths: Depths) -> AssemblyPositions:
    anchors = [s for s in scenes if s.position_m and s.position_m.get("estimated") is False]
    skipped = AssemblyPositions(status="not_run", kept_confirmed=[s.id for s in anchors])
    if not pose or not valid_estimate(pose, [s.id for s in scenes]):
        return skipped
    heights = [
        v
        for key, v in (pose.camera_height or {}).items()
        if key in pose.positions and isfinite(v) and v > 0
    ]
    metric = [
        h for depth in depths.values() if (h := floor_height_from_depth(depth)) and 0.3 <= h <= 4.0
    ]
    height = median(metric) if metric else settings.TOUR_CAMERA_HEIGHT_M
    scale = height / median(heights) if heights else 1.0
    scale_source: Literal["pose_depth", "assumed"] = "pose_depth" if heights else "assumed"
    # First orient the free frame with the first panorama. One anchor can
    # translate it. Two independent anchors also fix scale and bearing.
    origin = pose.positions[scenes[0].id]
    angle = radians(-pose.headings_deg.get(scenes[0].id, 0.0))
    local: dict[str, Point] = {}
    for s in scenes:
        x, y, z = (a - b for a, b in zip(pose.positions[s.id], origin, strict=True))
        local[s.id] = (
            scale * (cos(angle) * x + sin(angle) * z),
            scale * y,
            scale * (-sin(angle) * x + cos(angle) * z),
        )
    factor, turn, tx, tz, ty = 1.0, 0.0, 0.0, 0.0, 0.0
    if anchors:
        src = [(local[s.id][0], local[s.id][2]) for s in anchors]
        dst = [(position(s)[0], position(s)[2]) for s in anchors]
        factor, turn, (tx, tz) = umeyama_2d(src, dst)
        ty = median(position(s)[1] - factor * local[s.id][1] for s in anchors)
    a = radians(turn)
    changes = []
    for s in scenes:
        if s in anchors:
            continue
        x, y, z = local[s.id]
        out = (
            tx + factor * (cos(a) * x + sin(a) * z),
            ty + factor * y,
            tz + factor * (-sin(a) * x + cos(a) * z),
        )
        if any(not isfinite(v) or abs(v) > PLAN_MAX_COORDINATE_M for v in out):
            return skipped
        heading = (
            pose.headings_deg.get(s.id, 0) - pose.headings_deg.get(scenes[0].id, 0) + turn
        ) % 360
        changes.append((s, out, heading))
    for s, (x, y, z), heading in changes:
        s.position_m = ScenePosition(x=x, y=y, z=z, estimated=True).model_dump()
        s.heading_deg = heading
    return AssemblyPositions(
        status="estimated" if changes else "not_run",
        method=pose.method[:64],
        scale_source=scale_source,
        kept_confirmed=skipped.kept_confirmed,
    )


async def write_estimated_plan(
    db: AsyncSession, tour_id: str, scenes: list[Scene], depths: Depths
) -> AssemblyPlanModel:
    from app.services.tour.locations import plan_north_deg
    from app.services.tour.plan_models import upsert_estimated_plan_model

    rooms = []
    for scene in scenes:
        if (
            scene.floor_index not in (None, 0)
            or not scene.position_m
            or not scene.room_key
            or scene.id not in depths
        ):
            continue
        points = room_polygon_from_depth(depths[scene.id], position(scene), scene.heading_deg or 0)
        if not points or any(abs(v) > PLAN_MAX_COORDINATE_M for p in points for v in p):
            continue
        area = cv2.contourArea(np.asarray(points, dtype=np.float32))
        rooms.append(
            PlanRoom(
                id=scene.room_key,
                name=scene.title[:100] if scene.title else None,
                room_type=(scene.scene_metadata or {}).get("room_type"),
                polygon=[(p[0], p[1]) for p in points],
                area_m2=area,
            )
        )
    if not rooms:
        return AssemblyPlanModel(
            status="not_run", reason="No room on floor 0 has both a position and usable depth."
        )
    if len(rooms) > PLAN_MAX_ROOMS or len({r.id for r in rooms}) != len(rooms):
        return AssemblyPlanModel(
            status="not_run", reason="The floor needs distinct room keys and at most 60 rooms."
        )
    plan = PlanModelData(
        schema="tours360.plan-model/1",
        units="m",
        north_deg=await plan_north_deg(db, tour_id),
        rooms=rooms,
    )
    return AssemblyPlanModel(status=await upsert_estimated_plan_model(db, tour_id, plan))
