"""Tours v2 P1 result and option shapes (app/schemas/tour_pipeline.py) and the coverage block."""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.enums import AIJobType, TourUploadKind
from app.schemas import tour as tour_schemas
from app.schemas import tour_assets, tour_pipeline
from app.schemas.tour import (
    AI_RESULT_MODELS,
    AIJobStatusResponse,
    TourGenerationResult,
    validate_ai_result,
)
from app.schemas.tour_assets import PanoCoverage, PublicSceneAssets, SceneAssets
from app.schemas.tour_pipeline import (
    PanoDeriveResult,
    PanoPreprocessResult,
    PanoStitchV3Result,
    PreprocessPrivacy,
    ScenePreprocessOptions,
    StitchV3Quality,
    TourAssemblyReport,
)
from app.schemas.tour_uploads import TourUploadTicket

_NOW = datetime(2026, 12, 17, tzinfo=UTC)
_LOGO = "https://res.cloudinary.com/demo/image/upload/logo.png"

_QUALITY: dict[str, Any] = {
    "schema": "tours360.stitch-quality/1",
    "width": 1024,
    "height": 512,
    "frames": 16,
    "frames_used": 14,
    "components": [14, 1, 1],
    "main_component_fraction": 0.875,
    "isolated": [3, 12],
    "pairs_kept": 40,
    "pairs_rejected": 2,
    "pose_correction_deg": {"mean": 0.8, "max": 1.9},
    "seam_residual_px_at_8192": {"mean": 2.1, "p95": 4.4},
    "overlap_diff_gray": 6.5,
    "coverage": 0.99,
    "nadir_fill_fraction": 0.02,
    "inpaint": "opencv",
    "flags": ["isolated_frames", "nadir_filled"],
    "problems": [],
    "passed": True,
    "timings_s": {"fetch": 1.0, "align": 2.0, "compose": 3.0, "fill": 0.5, "encode": 0.25},
}

_DERIVE: dict[str, Any] = {
    "scene_id": "s1",
    "width": 8192,
    "height": 4096,
    "web_url": "https://res.cloudinary.com/demo/web.jpg",
    "thumbnail_url": "https://res.cloudinary.com/demo/thumb.jpg",
    "vr_url": "https://media.example.com/t/abc/scenes/s1/r1/vr.jpg",
    "tile_levels": [{"width": 2048, "cols": 4, "rows": 2}],
    "tile_count": 8,
}


def _coverage(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "yaw_min_deg": -60.0,
        "yaw_max_deg": 60.0,
        "pitch_min_deg": -32.5,
        "pitch_max_deg": 32.5,
        "estimated": True,
    }
    base.update(overrides)
    return base


# -----------------------------------------------------------------------------
# PanoCoverage and scene assets
# -----------------------------------------------------------------------------


def test_pano_coverage_rules() -> None:
    assert PanoCoverage.model_validate(_coverage()).yaw_max_deg == 60.0
    # A span over the ±180° seam: yaw_max_deg goes past 180.
    seam = PanoCoverage.model_validate(_coverage(yaw_min_deg=150.0, yaw_max_deg=250.0))
    assert seam.yaw_max_deg == 250.0
    # The full yaw circle is allowed.
    PanoCoverage.model_validate(_coverage(yaw_min_deg=-180.0, yaw_max_deg=180.0))

    bad = [
        _coverage(yaw_min_deg=10.0, yaw_max_deg=10.0),  # yaw_max must be above yaw_min
        _coverage(yaw_min_deg=20.0, yaw_max_deg=10.0),
        _coverage(yaw_min_deg=180.0, yaw_max_deg=200.0),  # yaw_min in [-180, 180)
        _coverage(yaw_min_deg=-181.0),
        _coverage(yaw_max_deg=540.0),  # yaw_max in (-180, 540)
        _coverage(yaw_min_deg=-170.0, yaw_max_deg=200.0),  # more than one turn
        _coverage(pitch_min_deg=10.0, pitch_max_deg=5.0),  # pitch order
        _coverage(pitch_min_deg=20.0, pitch_max_deg=20.0),
        _coverage(pitch_min_deg=90.0, pitch_max_deg=90.0),  # pitch_min in [-90, 90)
        _coverage(pitch_max_deg=91.0),
        _coverage(pitch_min_deg=-91.0),
        _coverage(yaw_min_deg=float("nan")),
        {k: v for k, v in _coverage().items() if k != "estimated"},
        _coverage(extra=1),
    ]
    for value in bad:
        with pytest.raises(ValidationError):
            PanoCoverage.model_validate(value)


def test_old_assets_without_coverage_validate() -> None:
    old = {"web": {"url": "https://res.cloudinary.com/demo/web.jpg", "width": 4096, "height": 2048}}
    assert PublicSceneAssets.model_validate(old).coverage is None
    assert SceneAssets.model_validate(old).coverage is None


def test_assets_carry_coverage() -> None:
    assets = SceneAssets.model_validate({"coverage": _coverage(estimated=False)})
    public = PublicSceneAssets.model_validate(assets.model_dump(exclude={"original"}))
    body = public.model_dump(mode="json")
    assert body["coverage"] == _coverage(estimated=False)
    assert "coverage" in PublicSceneAssets.model_fields


def test_pano_coverage_is_one_class() -> None:
    assert tour_pipeline.PanoCoverage is tour_assets.PanoCoverage


# -----------------------------------------------------------------------------
# ScenePreprocessOptions
# -----------------------------------------------------------------------------


def test_preprocess_options_defaults() -> None:
    options = ScenePreprocessOptions()
    assert options.model_dump() == {
        "level": True,
        "blur": True,
        "nadir": "none",
        "nadir_radius_deg": 20.0,
        "nadir_logo_url": None,
        "depth": True,
    }
    assert options.any_step is True
    off = ScenePreprocessOptions(level=False, blur=False, nadir="none", depth=False)
    assert off.any_step is False
    assert ScenePreprocessOptions(level=False, blur=False, depth=False, nadir="inpaint").any_step


def test_preprocess_options_logo_needs_url() -> None:
    with pytest.raises(ValidationError, match="nadir_logo_url"):
        ScenePreprocessOptions(nadir="logo")
    options = ScenePreprocessOptions(nadir="logo", nadir_logo_url=_LOGO)
    assert options.nadir_logo_url == _LOGO


def test_preprocess_options_logo_url_host_allowlist() -> None:
    for url in (
        "https://evil.example.com/logo.png",
        "http://res.cloudinary.com/demo/logo.png",
        "ftp://res.cloudinary.com/demo/logo.png",
        "https://res.cloudinary.com.evil.example/logo.png",
        "res.cloudinary.com/demo/logo.png",
    ):
        with pytest.raises(ValidationError):
            ScenePreprocessOptions(nadir="logo", nadir_logo_url=url)


@pytest.mark.parametrize(
    "body",
    [
        {"nadir_radius_deg": 4.9},
        {"nadir_radius_deg": 45.1},
        {"nadir": "blur"},
        {"colour": "red"},
        {"nadir_logo_url": "https://res.cloudinary.com/" + "x" * 500},
    ],
)
def test_preprocess_options_reject_bad_values(body: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ScenePreprocessOptions.model_validate(body)


# -----------------------------------------------------------------------------
# Stitch v3 result
# -----------------------------------------------------------------------------


def _stitch_result(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "scene_id": "s1",
        "passed": True,
        "quality": _QUALITY,
        "original_key": "t/abc/originals/u1.jpg",
        "width": 8192,
        "height": 4096,
        "fill_mask_url": None,
        "next_job_id": "job-2",
        "next_job_type": "pano_preprocess",
    }
    base.update(overrides)
    return base


def test_stitch_quality_keeps_the_schema_key() -> None:
    quality = StitchV3Quality.model_validate(_QUALITY)
    assert quality.schema_id == "tours360.stitch-quality/1"
    assert quality.model_dump(mode="json") == _QUALITY
    # The same dump that validate_ai_result stores: the nested block keeps "schema".
    stored = PanoStitchV3Result.model_validate(_stitch_result()).model_dump(mode="json")
    assert stored["quality"]["schema"] == "tours360.stitch-quality/1"
    assert "schema_id" not in stored["quality"]
    assert PanoStitchV3Result.model_validate(stored).model_dump(mode="json") == stored


def test_stitch_quality_metrics_can_be_null() -> None:
    quality = dict(_QUALITY)
    quality.update(pose_correction_deg=None, seam_residual_px_at_8192=None, overlap_diff_gray=None)
    parsed = StitchV3Quality.model_validate(quality)
    assert parsed.pose_correction_deg is None and parsed.seam_residual_px_at_8192 is None


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "tours360.stitch-quality/2"},
        {"coverage": 1.2},
        {"main_component_fraction": -0.1},
        {"inpaint": "photoshop"},
        {"frames": -1},
    ],
)
def test_stitch_quality_rejects_bad_values(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StitchV3Quality.model_validate({**_QUALITY, **change})


def test_failed_stitch_result_has_no_original() -> None:
    failed = PanoStitchV3Result.model_validate(
        _stitch_result(
            passed=False,
            quality={**_QUALITY, "passed": False, "problems": ["low main component"]},
            original_key=None,
            width=None,
            height=None,
            next_job_id=None,
            next_job_type=None,
        )
    )
    assert failed.original_key is None and failed.next_job_type is None
    assert PanoStitchV3Result.model_validate(_stitch_result()).next_job_type is (
        AIJobType.pano_preprocess
    )


@pytest.mark.parametrize("kept", ["original_key", "width", "height", "next_job_id"])
def test_failed_stitch_result_refuses_an_output(kept: str) -> None:
    failed = _stitch_result(
        passed=False,
        quality={**_QUALITY, "passed": False},
        original_key=None,
        width=None,
        height=None,
        next_job_id=None,
        next_job_type=None,
    )
    failed[kept] = _stitch_result()[kept]
    with pytest.raises(ValidationError, match=kept):
        PanoStitchV3Result.model_validate(failed)


@pytest.mark.parametrize("passed", [True, False])
def test_stitch_result_gate_matches_the_quality_block(passed: bool) -> None:
    """``quality.passed`` is the final gate that the handler writes, so both are equal."""
    outputs: dict[str, Any] = (
        {}
        if passed
        else {
            "original_key": None,
            "width": None,
            "height": None,
            "next_job_id": None,
            "next_job_type": None,
        }
    )
    body = _stitch_result(passed=passed, quality={**_QUALITY, "passed": not passed}, **outputs)
    with pytest.raises(ValidationError, match="quality.passed"):
        PanoStitchV3Result.model_validate(body)


# -----------------------------------------------------------------------------
# Preprocess result
# -----------------------------------------------------------------------------


def _preprocess_result(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "scene_id": "s1",
        "kind": "full",
        "level": {
            "applied": True,
            "source": "lines",
            "pitch_deg": 1.2,
            "roll_deg": -0.4,
            "confidence": 0.8,
        },
        "privacy": {
            "detector": "cpu",
            "faces": {"status": "blurred", "count": 2},
            "plates": {"status": "not_run", "count": 0},
        },
        "nadir": {"mode": "inpaint", "applied": True, "radius_deg": 20.0, "fill_fraction": 0.03},
        "depth": {"status": "not_run", "reason": "provider disabled"},
        "derive": _DERIVE,
    }
    base.update(overrides)
    return base


def test_pano_preprocess_result_is_registered() -> None:
    assert AI_RESULT_MODELS[AIJobType.pano_preprocess.value] is PanoPreprocessResult
    stored = validate_ai_result(AIJobType.pano_preprocess.value, _preprocess_result())
    assert stored["derive"]["tile_count"] == 8
    assert stored["privacy"]["faces"] == {"status": "blurred", "count": 2}
    assert stored["privacy"]["reason"] is None


def test_partial_preprocess_result_skips_level_nadir_and_depth() -> None:
    partial = PanoPreprocessResult.model_validate(
        _preprocess_result(
            kind="partial",
            level=None,
            nadir=None,
            depth=None,
            derive={**_DERIVE, "tile_levels": [], "tile_count": 0},
        )
    )
    assert partial.level is None and partial.nadir is None and partial.depth is None


@pytest.mark.parametrize("ran", ["level", "nadir", "depth"])
def test_partial_preprocess_result_refuses_level_nadir_and_depth(ran: str) -> None:
    body = _preprocess_result(kind="partial", level=None, nadir=None, depth=None)
    body[ran] = _preprocess_result()[ran]
    with pytest.raises(ValidationError, match=ran):
        PanoPreprocessResult.model_validate(body)


def test_privacy_counts_follow_the_status() -> None:
    def privacy(faces: dict[str, Any]) -> dict[str, Any]:
        return {"detector": "cpu", "faces": faces, "plates": {"status": "not_run"}}

    assert PreprocessPrivacy.model_validate(privacy({"status": "none_found"})).faces.count == 0
    for faces in (
        {"status": "blurred", "count": 0},  # blurred needs a detection
        {"status": "none_found", "count": 1},
        {"status": "not_run", "count": 3},
        {"status": "masked", "count": 0},
    ):
        with pytest.raises(ValidationError):
            PreprocessPrivacy.model_validate(privacy(faces))


def test_pano_derive_result_moved_and_reexported() -> None:
    assert tour_schemas.PanoDeriveResult is PanoDeriveResult
    assert PanoDeriveResult.__module__ == "app.schemas.tour_pipeline"
    assert AI_RESULT_MODELS[AIJobType.pano_derive.value] is PanoDeriveResult


# -----------------------------------------------------------------------------
# Tour assembly report
# -----------------------------------------------------------------------------


def _tour() -> dict[str, Any]:
    return {
        "id": "t1",
        "user_id": 1,
        "title": "Flat",
        "status": "draft",
        "is_public": False,
        "visibility": "private",
        "is_featured": False,
        "view_count": 0,
        "like_count": 0,
        "share_count": 0,
        "created_at": _NOW,
        "updated_at": _NOW,
    }


def test_tour_generation_result_without_assembly_validates() -> None:
    result = TourGenerationResult.model_validate({"tour_id": "t1", "tour": _tour()})
    assert result.assembly is None
    stored = validate_ai_result(
        AIJobType.generate_tour.value, {"tour_id": "t1", "tour": _tour(), "scenes": []}
    )
    assert stored["assembly"] is None


def test_tour_generation_result_with_assembly() -> None:
    report = {
        "version": 2,
        "scenes": 3,
        "room_types": {"s1": "kitchen", "s2": "bedroom"},
        "positions": {
            "status": "estimated",
            "method": "fake",
            "scale_source": "pose_depth",
            "kept_confirmed": ["s3"],
        },
        "hotspots": {"source": "geometry", "created": 4, "removed": 2},
        "plan_model": {"status": "kept_verified"},
        "skipped_scenes": [
            {"scene_id": "s4", "reason": "failed"},
            {"scene_id": "s5", "reason": "not_ready"},
        ],
    }
    stored = validate_ai_result(
        AIJobType.generate_tour.value, {"tour_id": "t1", "tour": _tour(), "assembly": report}
    )
    assert stored["assembly"]["hotspots"] == {"source": "geometry", "created": 4, "removed": 2}
    assert stored["assembly"]["plan_model"] == {"status": "kept_verified", "reason": None}
    not_run = TourAssemblyReport.model_validate(
        {
            "scenes": 1,
            "positions": {"status": "not_run"},
            "hotspots": {"source": "llm"},
            "plan_model": {"status": "not_run", "reason": "no depth maps"},
        }
    )
    assert not_run.version == 2 and not_run.positions.kept_confirmed == []
    with pytest.raises(ValidationError):
        TourAssemblyReport.model_validate({**report, "version": 1})


def test_ai_status_openapi_lists_the_p1_result_models() -> None:
    schema = AIJobStatusResponse.model_json_schema()
    refs = {option.get("$ref", "") for option in schema["properties"]["result"]["anyOf"]}
    assert "#/$defs/PanoPreprocessResult" in refs
    assert "#/$defs/PanoDeriveResult" in refs


# -----------------------------------------------------------------------------
# Module rules
# -----------------------------------------------------------------------------


def test_allowed_frame_hosts_same_object_in_tour_and_tour_assets() -> None:
    from app.services.content import property_summary

    assert tour_schemas.ALLOWED_FRAME_HOSTS is tour_assets.ALLOWED_FRAME_HOSTS
    assert property_summary.ALLOWED_FRAME_HOSTS is tour_assets.ALLOWED_FRAME_HOSTS
    assert "res.cloudinary.com" in tour_assets.ALLOWED_FRAME_HOSTS


def test_tour_pipeline_imports_only_tour_assets_of_app_schemas() -> None:
    tree = ast.parse(Path(tour_pipeline.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    schema_modules = {name for name in imported if name.startswith("app.schemas")}
    assert schema_modules == {"app.schemas.tour_assets"}


@pytest.mark.parametrize(
    "authority", ["a@res.cloudinary.com", "res.cloudinary.com:8080", "res.cloudinary.com:abc"]
)
def test_logo_requires_plain_https_authority(authority):
    with pytest.raises(ValidationError):
        ScenePreprocessOptions(nadir="logo", nadir_logo_url=f"https://{authority}/logo.png")


@pytest.mark.parametrize(
    "expires_at",
    [
        datetime(2026, 12, 24, 10, 0),  # naive: read as UTC
        datetime(2026, 12, 24, 10, 0, tzinfo=UTC),
        datetime(2026, 12, 24, 15, 30, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    ],
)
def test_upload_ticket_expiry_is_utc_with_z(expires_at: datetime) -> None:
    ticket = TourUploadTicket(
        key="tours/t/a.jpg", kind=TourUploadKind.pano_original, multipart=False, expires_at=expires_at
    )
    assert ticket.model_dump(mode="json")["expires_at"] == "2026-12-24T10:00:00Z"
