"""Option and result shapes of the tours v2 media pipeline jobs (P1).

- ``pano_derive``: ``PanoDeriveResult`` (moved here from app.schemas.tour, which
  re-exports it).
- ``pano_stitch_v3``: ``StitchV3Quality`` (schema ``tours360.stitch-quality/1``)
  and ``PanoStitchV3Result``.
- ``pano_preprocess``: ``ScenePreprocessOptions`` and ``PanoPreprocessResult``.
- ``generate_tour`` (assembly v2): ``TourAssemblyReport``.

Of the app.schemas modules, this module imports only app.schemas.tour_assets.
app.schemas.tour imports this module, so this module must not import tour.py.
Result models ignore unknown keys, as the other ai_jobs.result models do. The
option model refuses unknown keys (422).
"""

from __future__ import annotations

from typing import Final, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.enums import AIJobType
from app.schemas.tour_assets import ALLOWED_FRAME_HOSTS, PanoCoverage, TileLevel

STITCH_QUALITY_SCHEMA: Final = "tours360.stitch-quality/1"
PREPROCESS_NADIR_RADIUS_DEFAULT_DEG = 20.0

NadirMode = Literal["none", "inpaint", "logo"]
DetectionStatus = Literal["blurred", "none_found", "not_run"]

# ====================
# pano_derive
# ====================


class PanoDeriveResult(BaseModel):
    """ai_jobs.result for pano_derive (web, VR and tiled assets from an R2 original)."""

    scene_id: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    web_url: str
    thumbnail_url: str
    vr_url: str
    tile_levels: list[TileLevel] = Field(default_factory=list)
    tile_count: int = Field(default=0, ge=0)


# ====================
# pano_stitch_v3
# ====================


class StitchPoseCorrection(BaseModel):
    """Angle between the seed pose and the adjusted pose, in degrees (main component)."""

    mean: float = Field(ge=0, allow_inf_nan=False)
    max: float = Field(ge=0, allow_inf_nan=False)


class StitchSeamResidual(BaseModel):
    """Reprojection residual of the kept matches, in pixels at an 8192 px wide panorama."""

    mean: float = Field(ge=0, allow_inf_nan=False)
    p95: float = Field(ge=0, allow_inf_nan=False)


class StitchTimings(BaseModel):
    """Seconds per stitch step."""

    fetch: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    align: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    compose: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    fill: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    encode: float = Field(default=0.0, ge=0, allow_inf_nan=False)


class StitchV3Quality(BaseModel):
    """Quality block of one v3 stitch (schema ``tours360.stitch-quality/1``).

    The wire key of schema_id is "schema" (a field named schema would shadow
    BaseModel.schema). ``coverage`` is measured before the nadir fill.
    ``pose_correction_deg``, ``seam_residual_px_at_8192`` and ``overlap_diff_gray``
    are null when there is nothing to measure. ``flags`` and ``problems`` are
    open vocabularies (see the P1 plan, "Stitch quality block"). ``passed`` is
    the final gate result that the job handler writes.
    """

    model_config = ConfigDict(serialize_by_alias=True, validate_by_name=True)

    schema_id: Literal["tours360.stitch-quality/1"] = Field(
        default=STITCH_QUALITY_SCHEMA, alias="schema"
    )
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    frames: int = Field(ge=0)
    frames_used: int = Field(ge=0)
    components: list[int] = Field(default_factory=list)
    main_component_fraction: float = Field(ge=0, le=1, allow_inf_nan=False)
    isolated: list[int] = Field(default_factory=list)
    pairs_kept: int = Field(default=0, ge=0)
    pairs_rejected: int = Field(default=0, ge=0)
    pose_correction_deg: StitchPoseCorrection | None = None
    seam_residual_px_at_8192: StitchSeamResidual | None = None
    overlap_diff_gray: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    coverage: float = Field(ge=0, le=1, allow_inf_nan=False)
    nadir_fill_fraction: float = Field(default=0.0, ge=0, le=1, allow_inf_nan=False)
    inpaint: Literal["opencv", "lama", "none"] = "none"
    flags: list[str] = Field(default_factory=list)
    problems: list[str] = Field(default_factory=list)
    passed: bool
    timings_s: StitchTimings = Field(default_factory=StitchTimings)


class PanoStitchV3Result(BaseModel):
    """ai_jobs.result for pano_stitch_v3.

    A failed gate keeps the scene as it was: original_key, width, height and
    next_job_id are then null. ``passed`` equals ``quality.passed`` (the final
    gate). Clients follow next_job_id (pano_preprocess or pano_derive) to know
    when the scene is ready.
    """

    scene_id: str
    passed: bool
    quality: StitchV3Quality
    original_key: str | None = Field(default=None, max_length=500)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    fill_mask_url: str | None = Field(default=None, max_length=500)
    next_job_id: str | None = None
    next_job_type: AIJobType | None = None

    @model_validator(mode="after")
    def _failed_gate_has_no_output(self) -> PanoStitchV3Result:
        if not self.passed:
            kept = [
                name
                for name in ("original_key", "width", "height", "next_job_id")
                if getattr(self, name) is not None
            ]
            if kept:
                raise ValueError(f"a failed gate needs null {', '.join(kept)}")
        if self.quality.passed != self.passed:
            raise ValueError("quality.passed must equal passed")
        return self


# ====================
# pano_preprocess
# ====================


class ScenePreprocessOptions(BaseModel):
    """Steps of the per-scene preprocess job. Unknown keys give 422.

    Order: level, blur, nadir, depth, then the derive code in the same job.
    nadir="logo" needs nadir_logo_url (https on an allowed host).
    """

    model_config = ConfigDict(extra="forbid")

    level: bool = True
    blur: bool = True
    nadir: NadirMode = "none"
    nadir_radius_deg: float = Field(
        default=PREPROCESS_NADIR_RADIUS_DEFAULT_DEG, ge=5, le=45, allow_inf_nan=False
    )
    nadir_logo_url: str | None = Field(default=None, max_length=500)
    depth: bool = True

    @field_validator("nadir_logo_url")
    @classmethod
    def _logo_on_allowed_host(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ALLOWED_FRAME_HOSTS
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or any(ch.isspace() or ch == "\\" for ch in value)
        ):
            raise ValueError("nadir_logo_url must be an https URL on an allowed host")
        return value

    @model_validator(mode="after")
    def _logo_needs_url(self) -> ScenePreprocessOptions:
        if self.nadir == "logo" and self.nadir_logo_url is None:
            raise ValueError('nadir_logo_url is required when nadir is "logo"')
        return self

    @property
    def any_step(self) -> bool:
        """False when every step is off (from-uploads then queues pano_derive)."""
        return self.level or self.blur or self.depth or self.nadir != "none"


class PreprocessLevel(BaseModel):
    """Horizon levelling. The angles are null when no tilt was measured (source none)."""

    applied: bool
    source: Literal["gpano", "lines", "none"]
    pitch_deg: float | None = Field(default=None, allow_inf_nan=False)
    roll_deg: float | None = Field(default=None, allow_inf_nan=False)
    confidence: float = Field(default=0.0, ge=0, le=1, allow_inf_nan=False)


class PreprocessDetections(BaseModel):
    """Result of one privacy class. blurred needs at least one detection."""

    status: DetectionStatus
    count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _count_follows_status(self) -> PreprocessDetections:
        if self.status == "blurred" and self.count < 1:
            raise ValueError("status blurred needs count >= 1")
        if self.status != "blurred" and self.count != 0:
            raise ValueError(f"status {self.status} needs count 0")
        return self


class PreprocessPrivacy(BaseModel):
    """Face and plate blur. A class that no detector checked is not_run, never blurred."""

    detector: str = Field(max_length=32)
    faces: PreprocessDetections
    plates: PreprocessDetections
    reason: str | None = Field(default=None, max_length=200)


class PreprocessNadir(BaseModel):
    """Nadir patch. fill_fraction is the part of the fill mask that was filled."""

    mode: NadirMode
    applied: bool
    radius_deg: float = Field(ge=0, le=90, allow_inf_nan=False)
    fill_fraction: float = Field(default=0.0, ge=0, le=1, allow_inf_nan=False)


class PreprocessDepth(BaseModel):
    """Depth map (assets.depth_url) status."""

    status: Literal["written", "not_run"]
    reason: str | None = Field(default=None, max_length=200)


class PanoPreprocessResult(BaseModel):
    """ai_jobs.result for pano_preprocess.

    Level, nadir and depth do not run on a partial scene: they are null then.
    derive is the result of the derive code that runs in the same job.
    """

    scene_id: str
    kind: Literal["full", "partial"]
    level: PreprocessLevel | None = None
    privacy: PreprocessPrivacy
    nadir: PreprocessNadir | None = None
    depth: PreprocessDepth | None = None
    derive: PanoDeriveResult

    @model_validator(mode="after")
    def _partial_skips_level_nadir_and_depth(self) -> PanoPreprocessResult:
        if self.kind == "partial":
            ran = [name for name in ("level", "nadir", "depth") if getattr(self, name) is not None]
            if ran:
                raise ValueError(f"a partial scene needs null {', '.join(ran)}")
        return self


# ====================
# generate_tour (assembly v2)
# ====================


class AssemblyPositions(BaseModel):
    """Position step. kept_confirmed lists scenes whose confirmed position was kept."""

    status: Literal["estimated", "not_run"]
    method: str | None = Field(default=None, max_length=64)
    scale_source: Literal["pose_depth", "assumed"] | None = None
    kept_confirmed: list[str] = Field(default_factory=list)


class AssemblyHotspots(BaseModel):
    """Navigation hotspot step: who placed the links, how many were made and removed."""

    source: Literal["geometry", "llm", "none"]
    created: int = Field(default=0, ge=0)
    removed: int = Field(default=0, ge=0)


class AssemblyPlanModel(BaseModel):
    """Estimated plan model step (plan_models, source=panoramas, verified=false)."""

    status: Literal["written", "kept_verified", "kept_other_source", "not_run"]
    reason: str | None = Field(default=None, max_length=200)


class AssemblySkippedScene(BaseModel):
    """A scene that the assembly did not use, and why."""

    scene_id: str
    reason: Literal["failed", "not_ready", "processing"]


class TourAssemblyReport(BaseModel):
    """Report of assembly v2 (TourGenerationResult.assembly).

    scenes is the number of ready scenes that the assembly used. room_types
    maps a scene id to its room type.
    """

    version: Literal[2] = 2
    scenes: int = Field(ge=0)
    room_types: dict[str, str] = Field(default_factory=dict)
    positions: AssemblyPositions
    hotspots: AssemblyHotspots
    plan_model: AssemblyPlanModel
    skipped_scenes: list[AssemblySkippedScene] = Field(default_factory=list)


__all__ = [
    "STITCH_QUALITY_SCHEMA",
    "AssemblyHotspots",
    "AssemblyPlanModel",
    "AssemblyPositions",
    "AssemblySkippedScene",
    "PanoCoverage",
    "PanoDeriveResult",
    "PanoPreprocessResult",
    "PanoStitchV3Result",
    "PreprocessDepth",
    "PreprocessDetections",
    "PreprocessLevel",
    "PreprocessNadir",
    "PreprocessPrivacy",
    "ScenePreprocessOptions",
    "StitchPoseCorrection",
    "StitchSeamResidual",
    "StitchTimings",
    "StitchV3Quality",
    "TourAssemblyReport",
]
