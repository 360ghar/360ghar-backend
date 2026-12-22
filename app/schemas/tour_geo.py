"""Map coordinates, elevation and compass bearings. Addresses stay in the owner view."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import TourLocationSource
from app.schemas.base import PatchModel, UtcDateTime, WriteModel
from app.schemas.tour_assets import ScenePosition

LinkedPropertyId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
Latitude = Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
Longitude = Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
Heading = Annotated[float, Field(ge=0, lt=360, allow_inf_nan=False)]
Accuracy = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Elevation = Annotated[float, Field(allow_inf_nan=False)]


class CaptureLocation(WriteModel):
    """One GPS fix. The compass reading is clockwise from true north."""

    latitude: Latitude
    longitude: Longitude
    altitude_m: Elevation | None = None
    accuracy_m: Accuracy | None = None
    heading_deg: Heading | None = None
    heading_accuracy_deg: Accuracy | None = None


class TourLocationPatch(PatchModel):
    """The owner can clear a value by sending null."""

    latitude: Latitude | None = None
    longitude: Longitude | None = None
    altitude_m: Elevation | None = None
    accuracy_m: Accuracy | None = None
    heading_deg: Heading | None = None
    heading_accuracy_deg: Accuracy | None = None
    address: str | None = Field(default=None, max_length=4096)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=100)
    country: str | None = Field(default=None, max_length=100)
    postal_code: str | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def _check_fix(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("send at least one field")
        if ("latitude" in self.model_fields_set) != ("longitude" in self.model_fields_set) or (
            self.latitude is None
        ) != (self.longitude is None):
            raise ValueError("set or clear latitude and longitude together")
        return self


class PublicTourLocation(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    latitude: Latitude
    longitude: Longitude
    heading_deg: Heading | None = None


class TourLocation(BaseModel):
    """The owner also sees accuracy, address and the origin of the fix."""

    model_config = ConfigDict(from_attributes=True)
    latitude: float | None = None
    longitude: float | None = None
    altitude_m: float | None = Field(default=None, validation_alias="elevation")
    accuracy_m: float | None = None
    heading_deg: float | None = None
    heading_accuracy_deg: float | None = None
    source: TourLocationSource | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None
    postal_code: str | None = None
    updated_at: UtcDateTime


class TourLocationResponse(BaseModel):
    location: TourLocation | None


SceneIdentifier = Annotated[str, Field(min_length=1, max_length=64)]
Coordinate = Annotated[float, Field(ge=-1000, le=1000, allow_inf_nan=False)]


class ScenePositionItem(WriteModel):
    scene_id: SceneIdentifier
    x: Coordinate
    y: Coordinate
    z: Coordinate
    heading_deg: Heading | None = None
    floor_index: int | None = Field(default=None, ge=0, le=200)


class ScenePositionsPut(WriteModel):
    items: list[ScenePositionItem] = Field(min_length=1, max_length=200)
    recompute_hotspots: bool = True

    @model_validator(mode="after")
    def unique_scenes(self) -> Self:
        if len({item.scene_id for item in self.items}) != len(self.items):
            raise ValueError("Send each scene only once.")
        return self


class ScenePositionsConfirm(WriteModel):
    scene_ids: list[SceneIdentifier] | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def unique_scenes(self) -> Self:
        if self.scene_ids and len(set(self.scene_ids)) != len(self.scene_ids):
            raise ValueError("Send each scene only once.")
        return self


class StoredScenePosition(BaseModel):
    scene_id: str
    position_m: ScenePosition
    heading_deg: float | None
    floor_index: int | None


class ScenePositionsResponse(BaseModel):
    items: list[StoredScenePosition]


class TourPropertyLinkPut(WriteModel):
    """Use an explicit null to unlink."""

    property_id: LinkedPropertyId | None


class TourPropertyLinkResponse(BaseModel):
    tour_id: str
    property_id: int | None
