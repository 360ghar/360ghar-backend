"""Map coordinates, elevation and compass bearings. Addresses stay in the owner view."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enums import TourLocationSource
from app.schemas.base import PatchModel, UtcDateTime, WriteModel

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
