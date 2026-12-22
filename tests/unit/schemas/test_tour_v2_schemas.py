"""Tours v2 JSON shapes and the optional response fields (backward compatible)."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.enums import (
    AIJobQueue,
    HotspotAutoSource,
    SceneProvenance,
    TourModerationStatus,
)
from app.schemas.tour import (
    AIJobBase,
    Hotspot,
    PublicScene,
    PublicTourWithScenes,
    Scene,
    SceneCreate,
    SceneUpdate,
    Tour,
    TourCreate,
    TourUpdate,
)
from app.schemas.tour_assets import (
    CAPTURE_META_MAX_BYTES,
    GeoAnchor,
    PlanModelData,
    PublicSceneAssets,
    SceneAssets,
    ScenePosition,
)

_NOW = datetime(2026, 12, 16, tzinfo=UTC)

_ASSETS = {
    "original": {
        "key": "t/abc/originals/u1.jpg",
        "width": 8192,
        "height": 4096,
        "size_bytes": 1000,
        "content_type": "image/jpeg",
    },
    "web": {"url": "https://res.cloudinary.com/demo/web.jpg", "width": 4096, "height": 2048},
    "vr": {
        "url": "https://media.example.com/t/abc/scenes/s1/r1/vr.jpg",
        "width": 8192,
        "height": 4096,
    },
    "tiles": {
        "base_url": "https://media.example.com/t/abc/scenes/s1/r1/tiles",
        "levels": [{"width": 2048, "cols": 4, "rows": 2}],
    },
    "variants": [
        {"key": "night", "label": "Night", "url": "https://x/n.jpg", "provenance": "ai_edited"}
    ],
}


def _v1_scene(**extra: Any) -> dict[str, Any]:
    return {
        "id": "s1",
        "tour_id": "t1",
        "image_url": "https://res.cloudinary.com/demo/room.jpg",
        "order_index": 0,
        "is_processed": True,
        "created_at": _NOW,
        "updated_at": _NOW,
        **extra,
    }


def _v1_tour(**extra: Any) -> dict[str, Any]:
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
        **extra,
    }


def test_old_payloads_still_validate() -> None:
    """A v1 scene, hotspot, tour or job without the new keys validates and serialises with null."""
    scene = Scene.model_validate(_v1_scene()).model_dump(mode="json")
    for key in (
        "position_m",
        "heading_deg",
        "floor_index",
        "room_key",
        "assets",
        "provenance",
        "capture_meta",
        "vr_url",
    ):
        assert scene[key] is None, key

    public = PublicScene.model_validate(_v1_scene()).model_dump(mode="json")
    assert public["assets"] is None and public["position_m"] is None
    assert "capture_meta" not in public

    tour = Tour.model_validate(_v1_tour()).model_dump(mode="json")
    assert tour["source_mode"] is None
    assert tour["moderation_status"] == TourModerationStatus.none.value
    assert tour["moderation_note"] is None

    hotspot = Hotspot.model_validate(
        {
            "id": "h1",
            "scene_id": "s1",
            "type": "info",
            "icon_size": 32,
            "order_index": 0,
            "is_active": True,
            "created_at": _NOW,
            "updated_at": _NOW,
        }
    )
    assert hotspot.auto_source is None

    job = AIJobBase.model_validate(
        {
            "id": "j1",
            "job_type": "analyze_scene",
            "status": "pending",
            "progress": 0,
            "created_at": _NOW,
        }
    )
    assert job.queue == AIJobQueue.cpu
    assert (job.attempts, job.max_attempts, job.cost_credits, job.run_after) == (0, 3, 0, None)

    # v1 write bodies stay valid.
    SceneCreate.model_validate({"image_url": "https://res.cloudinary.com/demo/room.jpg"})
    SceneUpdate.model_validate({"title": "Hall"})
    TourCreate.model_validate({"title": "Flat"})
    TourUpdate.model_validate({"title": "Flat 2"})


def test_unflushed_orm_objects_read_column_defaults() -> None:
    """An ORM object gets its Python defaults only at flush. The response reads None as the default."""
    from app.models.tours import AIJob as AIJobModel
    from app.models.tours import Tour as TourModel

    tour = TourModel(**{**_v1_tour(), "status": "draft", "visibility": "private"})
    assert tour.moderation_status is None
    assert Tour.model_validate(tour).moderation_status == TourModerationStatus.none

    job = AIJobModel(
        id="j1", user_id=1, job_type="analyze_scene", status="pending", progress=0, created_at=_NOW
    )
    out = AIJobBase.model_validate(job)
    assert (out.queue, out.attempts, out.max_attempts, out.cost_credits) == (
        AIJobQueue.cpu,
        0,
        3,
        0,
    )


def test_scene_v2_fields_validate_and_round_trip() -> None:
    scene = Scene.model_validate(
        _v1_scene(
            position_m={"x": 1.5, "y": 0.0, "z": -2.0, "estimated": False},
            heading_deg=90.0,
            floor_index=1,
            room_key="kitchen",
            assets=_ASSETS,
            provenance="phone_stitch",
            capture_meta={"method": "guided", "covered_yaw_deg": 360},
        )
    )
    body = scene.model_dump(mode="json")
    assert body["position_m"] == {"x": 1.5, "y": 0.0, "z": -2.0, "estimated": False}
    assert body["assets"]["original"]["key"] == "t/abc/originals/u1.jpg"
    assert body["assets"]["tiles"]["tile_size"] == 512
    assert body["assets"]["tiles"]["format"] == "jpg"
    assert body["provenance"] == SceneProvenance.phone_stitch.value
    assert body["capture_meta"] == {"method": "guided", "covered_yaw_deg": 360}


def test_public_scene_hides_original_and_capture_meta() -> None:
    public = PublicScene.model_validate(
        _v1_scene(assets=_ASSETS, capture_meta={"device": "iPhone"}, provenance="camera_360")
    ).model_dump(mode="json")
    assert "original" not in public["assets"]
    assert public["assets"]["web"]["width"] == 4096
    assert "capture_meta" not in public
    assert public["provenance"] == "camera_360"
    assert "original" not in PublicSceneAssets.model_fields
    assert "original" in SceneAssets.model_fields


def test_public_tour_scenes_hide_original() -> None:
    tour = PublicTourWithScenes.model_validate(
        _v1_tour(scenes=[_v1_scene(assets=_ASSETS, capture_meta={"device": "x"})])
    ).model_dump(mode="json")
    assert "original" not in tour["scenes"][0]["assets"]
    assert "capture_meta" not in tour["scenes"][0]
    assert "moderation_status" not in tour


def test_bad_stored_assets_read_as_null() -> None:
    scene = Scene.model_validate(_v1_scene(assets={"web": {"url": "x"}}, position_m={"x": "a"}))
    assert scene.assets is None
    assert scene.position_m is None


def test_capture_meta_over_16kb_rejected() -> None:
    small = {"note": "a" * 100}
    assert SceneCreate.model_validate({"image_url": "https://x/y.jpg", "capture_meta": small})
    big = {"note": "a" * CAPTURE_META_MAX_BYTES}
    with pytest.raises(ValidationError, match="capture_meta"):
        SceneCreate.model_validate({"image_url": "https://x/y.jpg", "capture_meta": big})
    with pytest.raises(ValidationError, match="capture_meta"):
        SceneUpdate.model_validate({"capture_meta": big})
    with pytest.raises(ValidationError, match="NaN"):
        SceneUpdate.model_validate({"capture_meta": {"q": math.nan}})


def test_scene_write_ranges() -> None:
    for bad in (
        {"floor_index": 201},
        {"floor_index": -1},
        {"heading_deg": 360.0},
        {"heading_deg": -1.0},
        {"room_key": "x" * 65},
        {"provenance": "camera"},
        {"position_m": {"x": 1, "y": 2}},
        {"position_m": {"x": math.inf, "y": 0, "z": 0}},
        {"assets": {}},  # server-owned
    ):
        with pytest.raises(ValidationError):
            SceneUpdate.model_validate(bad)
    patch = SceneUpdate.model_validate({"position_m": None, "provenance": None})
    assert patch.model_fields_set == {"position_m", "provenance"}


def test_scene_position_defaults_to_estimated() -> None:
    assert ScenePosition(x=0, y=0, z=0).estimated is True


def test_geo_anchor_ranges() -> None:
    GeoAnchor(lat=28.6, lng=77.2, heading_deg=359.9)
    for bad in (
        {"lat": 91, "lng": 0},
        {"lat": 0, "lng": -181},
        {"lat": 0, "lng": 0, "heading_deg": 360},
    ):
        with pytest.raises(ValidationError):
            GeoAnchor.model_validate(bad)


def _plan(**extra: Any) -> dict[str, Any]:
    return {
        "schema": "tours360.plan-model/1",
        "units": "m",
        "walls": [{"id": "w1", "a": [0, 0], "b": [4, 0], "thickness_m": 0.2}],
        "openings": [
            {"id": "o1", "wall_id": "w1", "kind": "door", "offset_m": 1.0, "width_m": 0.9}
        ],
        "rooms": [{"id": "r1", "name": "Hall", "polygon": [[0, 0], [4, 0], [4, 3]]}],
        **extra,
    }


def test_plan_model_data_round_trip_keeps_schema_key() -> None:
    plan = PlanModelData.model_validate(_plan())
    dumped = plan.model_dump(mode="json")
    assert dumped["schema"] == "tours360.plan-model/1"
    assert "schema_id" not in dumped
    assert dumped["ceiling_height_m"] == 3.0
    assert PlanModelData.model_validate(dumped) == plan
    assert "schema" in PlanModelData.model_json_schema()["properties"]


def test_plan_model_data_rejects_unknown_wall_ref() -> None:
    bad = _plan(
        openings=[{"id": "o1", "wall_id": "w9", "kind": "window", "offset_m": 0, "width_m": 1}]
    )
    with pytest.raises(ValidationError, match="unknown walls: w9"):
        PlanModelData.model_validate(bad)


def test_plan_model_data_limits() -> None:
    for bad in (
        _plan(schema="tours360.plan-model/2"),
        {k: v for k, v in _plan().items() if k != "schema"},
        {
            **{k: v for k, v in _plan().items() if k != "schema"},
            "schema_id": "tours360.plan-model/1",
        },
        _plan(units="ft"),
        _plan(walls=[{"id": "w1", "a": [0, 1001], "b": [0, 0], "thickness_m": 0.2}]),
        _plan(rooms=[{"id": "r1", "polygon": [[0, 0], [1, 1]]}]),
        _plan(rooms=[{"id": f"r{i}", "polygon": [[0, 0], [1, 0], [1, 1]]} for i in range(61)]),
    ):
        with pytest.raises(ValidationError):
            PlanModelData.model_validate(bad)


def test_hotspot_auto_source_is_read_only() -> None:
    from app.schemas.tour import HotspotCreate, HotspotUpdate

    with pytest.raises(ValidationError):
        HotspotCreate.model_validate({"position": {"yaw": 0, "pitch": 0}, "auto_source": "manual"})
    with pytest.raises(ValidationError):
        HotspotUpdate.model_validate({"auto_source": "llm"})
    assert HotspotAutoSource.manual.value == "manual"
