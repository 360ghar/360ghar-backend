"""Owner requests for creating a world. All positions are in metres."""

from __future__ import annotations

import math
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, FiniteFloat, model_validator


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ParsePlan(Request):
    input_key: str = Field(min_length=1, max_length=500)
    floor_index: int = Field(0, ge=0, le=200)
    area_m2: float | None = Field(None, gt=0, le=1_000_000)
    source: Literal["image", "roomplan"] = "image"
    expected_updated_at: AwareDatetime | None = None


class Dollhouse(Request):
    kind: Literal["dollhouse"]
    floor_index: int = Field(0, ge=0, le=200)
    expected_updated_at: AwareDatetime
    style: Literal["modern", "minimal", "premium"] = "modern"
    daylight: bool = True


Coord = Annotated[float, Field(ge=-1000, le=1000)]


class Massing(Request):
    kind: Literal["massing"]
    footprint: list[tuple[Coord, Coord]] | None = Field(None, min_length=3, max_length=150)
    floors: int = Field(ge=1, le=200)
    unit_floor: int = Field(ge=0, le=199)
    lat: float = Field(ge=-85, le=85)
    lng: float = Field(ge=-180, le=180)

    @model_validator(mode="after")
    def floor_in_range(self) -> Self:
        if self.unit_floor >= self.floors:
            raise ValueError("The selected floor is outside the building")
        return self


class Pose(Request):
    time_s: float = Field(ge=0, le=600)
    x: Coord
    y: Coord
    z: Coord
    qx: FiniteFloat
    qy: FiniteFloat
    qz: FiniteFloat
    qw: FiniteFloat


class Video(Request):
    kind: Literal["splat", "exterior"]
    input_key: str = Field(min_length=1, max_length=500)
    duration_s: float = Field(gt=0, le=600)
    video_mode: Literal["phone", "360", "drone"]
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    poses: list[Pose] = Field(default_factory=list, max_length=18000)

    @model_validator(mode="after")
    def validate_track(self) -> Self:
        if (
            (self.kind == "exterior") != (self.video_mode == "drone")
            or ((self.lat is None) != (self.lng is None))
            or (self.kind == "exterior" and self.lat is None)
        ):
            raise ValueError("A drone exterior needs both coordinates")
        last = -1.0
        for p in self.poses:
            if (
                p.time_s <= last
                or p.time_s > self.duration_s
                or abs(math.hypot(p.qx, p.qy, p.qz, p.qw) - 1) > 0.01
            ):
                raise ValueError("Check pose times and quaternion lengths")
            last = p.time_s
        return self


Build = Annotated[Dollhouse | Massing | Video, Field(discriminator="kind")]


class BuildReceipt(BaseModel):
    world_id: str
    job_id: str


class Queued(BaseModel):
    job_id: str


class AtlasDraft(Request):
    input_keys: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        min_length=2, max_length=12
    )
    consent: Literal[True]
    mode: Literal["draft", "restyle"]
    prompt: str | None = Field(None, min_length=1, max_length=600)

    @model_validator(mode="after")
    def distinct_views(self) -> Self:
        if len(set(self.input_keys)) != len(self.input_keys):
            raise ValueError("Each photograph must be different")
        if self.mode == "restyle" and not (self.prompt or "").strip():
            raise ValueError("Describe the requested style")
        return self


class StageRoom(Request):
    scene_id: str = Field(min_length=1, max_length=36)
    mode: Literal["stage", "declutter"]
    style: Literal["modern", "minimal", "premium"]
    consent: Literal[True]
