"""JSON shapes of the tours v2 columns (scene position and assets, capture meta, worlds, plans).

These models describe JSON columns: scenes.position_m, scenes.assets, scenes.capture_meta,
tour_worlds.geo_anchor and plan_models.plan. Unknown keys give 422 on write. On read,
app.schemas.tour.read_json drops unknown top-level keys and turns a bad row into null.

This module must not import app.schemas.tour (tour.py imports it). It holds
ALLOWED_FRAME_HOSTS, so that tour.py, stitch_v3.py and tour_pipeline.py can all
import the one set without an import cycle.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.models.enums import SceneProvenance

# Allowed hosts for user-supplied frame/scene image URLs (SSRF guard).
# app.schemas.tour imports this set and keeps the name.
ALLOWED_FRAME_HOSTS = {"res.cloudinary.com"}

# capture_meta is a free JSON object of at most 16 KB (compact UTF-8 JSON).
CAPTURE_META_MAX_BYTES = 16 * 1024

PLAN_MODEL_SCHEMA = "tours360.plan-model/1"
PLAN_MAX_WALLS = 500
PLAN_MAX_OPENINGS = 300
PLAN_MAX_ROOMS = 60
PLAN_MAX_COORDINATE_M = 1000.0


class _Shape(BaseModel):
    """Base for a JSON column shape. Unknown keys give 422."""

    model_config = ConfigDict(extra="forbid")


Finite = Annotated[float, Field(allow_inf_nan=False)]


# ====================
# Scene position (scenes.position_m)
# ====================


class ScenePosition(_Shape):
    """Scene position in metres. +y is up. The origin is the first scene.

    estimated is true for AI or sensor estimates. A person confirms a position by
    writing it with estimated=false.
    """

    x: Finite
    y: Finite
    z: Finite
    estimated: bool = True


# ====================
# Scene assets (scenes.assets)
# ====================


class TileLevel(_Shape):
    """One level of equirect tiles. cols = width / tile_size, rows = cols / 2."""

    width: int = Field(gt=0)
    cols: int = Field(gt=0)
    rows: int = Field(gt=0)


class SceneTiles(_Shape):
    """Multi-level equirect tiles. Tile URL: {base_url}/{level}/{col}_{row}.jpg (level 0 is smallest)."""

    base_url: str = Field(max_length=500)
    tile_size: int = Field(default=512, gt=0)
    format: Literal["jpg"] = "jpg"
    levels: list[TileLevel] = Field(default_factory=list)


class AssetImage(_Shape):
    """A derived image (web variant or VR texture)."""

    url: str = Field(max_length=500)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class AssetOriginal(_Shape):
    """The full-resolution original in the private bucket. Owner only; never public."""

    key: str = Field(max_length=500)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    size_bytes: int | None = Field(default=None, ge=0)
    content_type: str | None = Field(default=None, max_length=100)


class SceneVariant(_Shape):
    """An alternative look of a scene (for example a style or day and night). Carries its provenance."""

    key: str = Field(max_length=64)
    label: str = Field(max_length=100)
    url: str = Field(max_length=500)
    provenance: SceneProvenance


class PanoCoverage(_Shape):
    """The part of the sphere that a partial panorama covers, in degrees.

    Yaw uses the panorama convention: yaw 0 is the centre column and positive
    yaw turns right. A span over the ±180° seam has yaw_max_deg above 180.
    estimated is true when the angles come from the aspect ratio, not from
    GPano data. Clients build the PSV panoData from this block and the image size.
    """

    yaw_min_deg: float = Field(ge=-180, lt=180, allow_inf_nan=False)
    yaw_max_deg: float = Field(gt=-180, lt=540, allow_inf_nan=False)
    pitch_min_deg: float = Field(ge=-90, lt=90, allow_inf_nan=False)
    pitch_max_deg: float = Field(gt=-90, le=90, allow_inf_nan=False)
    estimated: bool

    @model_validator(mode="after")
    def _ordered_spans(self) -> PanoCoverage:
        if self.yaw_max_deg <= self.yaw_min_deg:
            raise ValueError("yaw_max_deg must be greater than yaw_min_deg")
        if self.yaw_max_deg - self.yaw_min_deg > 360:
            raise ValueError("the yaw span must be at most 360 degrees")
        if self.pitch_max_deg <= self.pitch_min_deg:
            raise ValueError("pitch_max_deg must be greater than pitch_min_deg")
        return self


class PublicSceneAssets(_Shape):
    """Scene assets a viewer may see. There is no original.

    coverage is null for a full sphere; a partial panorama sets it.
    """

    web: AssetImage | None = None
    vr: AssetImage | None = None
    tiles: SceneTiles | None = None
    depth_url: str | None = Field(default=None, max_length=500)
    fill_mask_url: str | None = Field(default=None, max_length=500)
    coverage: PanoCoverage | None = None
    variants: list[SceneVariant] = Field(default_factory=list)


class SceneAssets(PublicSceneAssets):
    """Scene assets for the owner: the public assets and the private original."""

    original: AssetOriginal | None = None


# ====================
# Capture metadata (scenes.capture_meta)
# ====================


def _check_capture_meta(value: dict[str, Any]) -> dict[str, Any]:
    try:
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("capture_meta must be JSON without NaN or Infinity") from exc
    if len(encoded.encode("utf-8")) > CAPTURE_META_MAX_BYTES:
        raise ValueError(f"capture_meta must be at most {CAPTURE_META_MAX_BYTES} bytes as JSON")
    return value


# Free keys. Expected: method, capture_mode, device, pose_source, quality, covered_yaw_deg.
# The server never fills capture_mode: the capture mode stays a client parameter.
CaptureMeta = Annotated[dict[str, Any], AfterValidator(_check_capture_meta)]


# ====================
# World geo anchor (tour_worlds.geo_anchor)
# ====================


class GeoAnchor(_Shape):
    """Where a world sits on the earth."""

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    alt_m: Finite | None = None
    heading_deg: float | None = Field(default=None, ge=0, lt=360)


# ====================
# Metric plan (plan_models.plan)
# ====================

PlanCoordinate = Annotated[
    float, Field(ge=-PLAN_MAX_COORDINATE_M, le=PLAN_MAX_COORDINATE_M, allow_inf_nan=False)
]
PlanPoint = tuple[PlanCoordinate, PlanCoordinate]
PlanLength = Annotated[float, Field(ge=0, le=PLAN_MAX_COORDINATE_M, allow_inf_nan=False)]


class PlanWall(_Shape):
    """A wall from a to b, in metres."""

    id: str = Field(min_length=1, max_length=64)
    a: PlanPoint
    b: PlanPoint
    thickness_m: float = Field(gt=0, le=5)


class PlanOpening(_Shape):
    """A door, window or opening on a wall. offset_m runs from the wall's a end."""

    id: str = Field(min_length=1, max_length=64)
    wall_id: str = Field(min_length=1, max_length=64)
    kind: Literal["door", "window", "opening"]
    offset_m: PlanLength
    width_m: float = Field(gt=0, le=PLAN_MAX_COORDINATE_M)
    height_m: float | None = Field(default=None, gt=0, le=PLAN_MAX_COORDINATE_M)
    sill_m: PlanLength | None = None


class PlanRoom(_Shape):
    """A room polygon (at least 3 points), in metres."""

    id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=100)
    room_type: str | None = Field(default=None, max_length=100)
    polygon: list[PlanPoint] = Field(min_length=3, max_length=500)
    area_m2: float | None = Field(default=None, ge=0, le=1_000_000)


class PlanFurniture(_Shape):
    """An owner-placed item. Its floor centre is (x,z), positive yaw turns +Z toward +X."""

    model_config = ConfigDict(allow_inf_nan=False)

    id: str = Field(min_length=1, max_length=64)
    room_id: str = Field(min_length=1, max_length=64)
    kind: Literal["bed", "sofa", "table", "chair", "cabinet", "counter"]
    x: PlanCoordinate
    z: PlanCoordinate
    yaw_deg: float = Field(default=0, ge=0, lt=360)
    width_m: float = Field(ge=0.05, le=10)
    depth_m: float = Field(ge=0.05, le=10)
    height_m: float = Field(ge=0.05, le=10)


class PlanModelData(_Shape):
    """The metric plan of one floor: walls, openings and rooms in metres.

    The wire key of schema_id is "schema" (a field named schema would shadow
    BaseModel.schema). Only "schema" is accepted on input and written on output.
    """

    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    schema_id: Literal["tours360.plan-model/1"] = Field(alias="schema")
    units: Literal["m"]
    ceiling_height_m: float = Field(default=3.0, gt=0, le=20)
    north_deg: float | None = Field(default=None, ge=0, lt=360)
    declared_carpet_area_m2: float | None = Field(default=None, gt=0, le=1_000_000)
    walls: list[PlanWall] = Field(default_factory=list, max_length=PLAN_MAX_WALLS)
    openings: list[PlanOpening] = Field(default_factory=list, max_length=PLAN_MAX_OPENINGS)
    rooms: list[PlanRoom] = Field(default_factory=list, max_length=PLAN_MAX_ROOMS)

    # None leaves legacy automatic furnishing enabled. [] explicitly clears it.
    furniture: list[PlanFurniture] | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _openings_name_walls(self) -> PlanModelData:
        if self.furniture is not None:
            rooms = {room.id for room in self.rooms}
            if len(rooms) != len(self.rooms) or len({item.id for item in self.furniture}) != len(
                self.furniture
            ):
                raise ValueError("Room and furniture identifiers must be unique")
            if any(
                item.room_id not in rooms or item.height_m > self.ceiling_height_m
                for item in self.furniture
            ):
                raise ValueError("Furniture must belong to a room and fit below its ceiling")
        wall_ids = {wall.id for wall in self.walls}
        unknown = sorted({o.wall_id for o in self.openings if o.wall_id not in wall_ids})
        if unknown:
            raise ValueError(f"openings refer to unknown walls: {', '.join(unknown)}")
        return self


__all__ = [
    "ALLOWED_FRAME_HOSTS",
    "CAPTURE_META_MAX_BYTES",
    "PLAN_MODEL_SCHEMA",
    "AssetImage",
    "AssetOriginal",
    "CaptureMeta",
    "GeoAnchor",
    "PanoCoverage",
    "PlanFurniture",
    "PlanModelData",
    "PlanOpening",
    "PlanRoom",
    "PlanWall",
    "PublicSceneAssets",
    "SceneAssets",
    "ScenePosition",
    "SceneTiles",
    "SceneVariant",
    "TileLevel",
]
