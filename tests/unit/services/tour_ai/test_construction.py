from __future__ import annotations

import base64
import gzip
import io
import json
import math
import struct
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError

from app.config import settings
from app.models.tours import TourAnalyticsEvent
from app.schemas.tour_assets import PlanFurniture, PlanModelData
from app.schemas.tour_builds import AtlasDraft, Massing, Video
from app.services.tour.analytics import room_seconds
from app.services.tour_ai import massing
from app.services.tour_ai.metric_plan import layout, simple, validate_layout, validate_plan
from app.services.tour_ai.parse_plan import clean_image, roomplan
from app.services.tour_ai.world_providers.atlas import enabled, generate, private_still, splat_count
from app.services.tour_ai.world_providers.base import WorldProviderNotConfigured


def test_room_and_floor_area():
    data = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "walls": [{"id": "w", "a": [0, 0], "b": [0, 4], "thickness_m": 0.2}],
            "rooms": [{"id": "r", "polygon": [[0, 0], [4, 0], [4, 4], [0, 4]]}],
        }
    )
    plan = validate_plan(data, 16)
    assert plan.rooms[0].polygon[-1] == (0, 0)
    assert layout(plan)[0][0]["x"] == 2
    with pytest.raises(ValueError):
        validate_plan(plan, 20)
    with pytest.raises(ValueError):
        simple([(0, 0), (3, 4), (3, 0), (0, 4)])
    plan.rooms.append(plan.rooms[0].model_copy(update={"id": "other"}))
    with pytest.raises(ValueError):
        validate_plan(plan)


def test_maximum_room_polygon_remains_valid_on_round_trip():
    ring = [
        (4 * math.cos(math.tau * i / 500), 4 * math.sin(math.tau * i / 500)) for i in range(500)
    ]
    data = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "walls": [{"id": "w", "a": [-4, -4], "b": [-4, 4], "thickness_m": 0.2}],
            "rooms": [{"id": "r", "polygon": ring}],
        }
    )
    normalized = validate_plan(data, 16 * math.pi)
    saved = PlanModelData.model_validate_json(normalized.model_dump_json(by_alias=True))
    assert validate_plan(saved).rooms[0].polygon == ring
    assert layout(saved)[0][0]["x"] == pytest.approx(0, abs=0.01)


def test_apple_floor_and_elevation():
    def transform(y):
        return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, y, -8, 1]

    result = roomplan(
        {
            "walls": [{"identifier": "w", "transform": transform(8.5), "dimensions": [4, 3, 0]}],
            "floors": [
                {
                    "identifier": "r",
                    "transform": transform(7),
                    "polygonCorners": [[-2, 0, 0], [2, 0, 0], [2, 0, 4], [-2, 0, 4]],
                }
            ],
            "windows": [
                {
                    "identifier": "a",
                    "parentIdentifier": "w",
                    "transform": transform(8.5),
                    "dimensions": [1, 1, 0],
                }
            ],
        }
    )
    assert validate_plan(result, 16).openings[0].sill_m == 1
    assert result.walls[0].a == (-2, 8)
    assert result.openings[0].offset_m == 1.5
    assert layout(result)[0][0]["z"] == 6


@pytest.mark.asyncio
async def test_manual_glb_and_mapped_context():
    shape = Massing(
        kind="massing",
        lat=0,
        lng=0,
        floors=6,
        unit_floor=2,
        footprint=[(0, 0), (4, 0), (4, 5), (2, 3), (0, 4)],
    )
    data = await massing.build(shape)
    assert data[:4] == b"glTF" and struct.unpack_from("<I", data, 8)[0] == len(data)
    doc = json.loads(data[20 : 20 + struct.unpack_from("<I", data, 12)[0]])
    assert doc["accessors"][1]["min"][1] == 6 and doc["accessors"][1]["max"][1] == 9
    way = {
        "geometry": [
            {"lat": a / 100000, "lon": b / 100000}
            for a, b in [(-1, -1), (1, -1), (1, 1), (-1, 1), (-1, -1)]
        ],
        "tags": {"height": "22 m"},
    }
    assert massing.footprints({"elements": [way]}, shape)[0][1] == 22.0
    assert not massing.footprints({"elements": [way]}, shape.model_copy(update={"lng": 0.002}))


def test_video_rejects_bad_tracks_and_missing_drone_location():
    args = {"kind": "splat", "input_key": "v", "duration_s": 4, "video_mode": "phone"}
    p = {"time_s": 0, "x": 0, "y": 1, "z": 2, "qx": 0, "qy": 0, "qz": 0, "qw": 1}
    with pytest.raises(ValidationError):
        Video.model_validate({**args, "poses": [p, p]})
    with pytest.raises(ValidationError):
        Video.model_validate({**args, "kind": "exterior", "video_mode": "drone"})


def test_room_seconds_from_interleaved_sessions():
    t = datetime.now(UTC)

    def event(second, kind, sid="a", scene=None, duration=None):
        return TourAnalyticsEvent(
            session_id=sid,
            event_type=kind,
            scene_id=scene,
            created_at=t + timedelta(seconds=second),
            event_data={"duration_seconds": duration},
        )

    events = [
        event(0, "session_start"),
        event(1, "scene_view", scene="r"),
        event(2, "scene_view", "b", "t"),
        event(4, "scene_view", scene="s"),
        event(5, "session_end", "b"),
        event(11, "session_duration", duration=9),
        event(12, "session_end"),
    ]
    assert room_seconds(events) == {"r": 3, "s": 5, "t": 3}


def test_image_metadata_and_atlas_privacy(monkeypatch):
    monkeypatch.setattr(settings, "TOUR_PRIVACY_DETECTOR", "fake")
    monkeypatch.setattr(settings, "ENVIRONMENT", "test")
    buf = io.BytesIO()
    Image.new("RGB", (320, 240)).save(buf, "JPEG")
    raw = buf.getvalue() + b"private location"
    assert b"private location" not in clean_image(raw, "image/jpeg")
    with pytest.raises(ValueError, match="real privacy"):
        private_still(raw)
    from app.services.tour_media.providers.privacy import FakePrivacyDetector

    detector = FakePrivacyDetector()
    detector.name = "test-spy"
    monkeypatch.setattr(
        "app.services.tour_ai.world_providers.atlas.get_privacy_detector", lambda: detector
    )
    assert b"private location" not in base64.b64decode(private_still(raw).split(",")[1])
    with pytest.raises(ValueError):
        clean_image(raw, "image/png")
    with pytest.raises(ValueError):
        private_still(raw + b"GPano:")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["draft", "restyle"])
async def test_atlas_explicit_account_gate_and_fake(monkeypatch, mode):
    monkeypatch.setattr(settings, "WORLD_PROVIDER", "atlas")
    monkeypatch.setattr(settings, "ATLAS_API_KEY", "fake")
    monkeypatch.setattr(settings, "ATLAS_DOWNLOAD_HOSTS", "cdn.example.org")
    monkeypatch.setattr(settings, "ATLAS_PAID_NO_TRAINING", False)
    with pytest.raises(WorldProviderNotConfigured):
        enabled()
    monkeypatch.setattr(settings, "ATLAS_PAID_NO_TRAINING", True)
    calls = []

    def reply(request: httpx.Request):
        assert request.headers["WLT-Api-Key"] == "fake"
        calls.append(request.headers["Idempotency-Key"])
        body = json.loads(request.content)
        assert body["purgeContentOnOperationCompletion"] is True
        if request.url.path.endswith("images2PosedRGBD"):
            assert body.get("targetResolution") == ([1280, 720] if mode == "restyle" else None)
        if request.url.path.endswith("atlasChisel"):
            assert all(set(frame["depth"]) == {"depthAsset"} for frame in body["targetFrames"])

        response = {
            "frames": [
                {
                    "imageAsset": {"assetId": id_},
                    "camera": {"extrinsics": {"position": [float(id_), 0, 0]}},
                    "depth": {
                        "depthAsset": {"assetId": "depth"},
                        "confidenceAsset": {"assetId": "confidence"},
                    },
                }
                for id_ in ["1", "2"]
            ]
        }
        if request.url.path.endswith("posedImages2Splats"):
            assert body["refine"] is False
            assert body["targetSplatCounts"] == [500000]
            response = {"draftSplat": {"base64": base64.b64encode(b"NGSP-fixture").decode()}}
        return httpx.Response(200, json={"done": True, "response": response})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        params = AtlasDraft(mode=mode, consent=True, prompt="Oak", input_keys=["a", "b"])
        guard = AsyncMock()
        assert await generate(client, "job", params, ["one", "two"], guard=guard) == b"NGSP-fixture"
        assert guard.await_count == len(calls)
    assert len(calls) == len(set(calls)) == (3 if mode == "restyle" else 2)


def test_spz_header():
    raw = struct.pack("<4sIII", b"NGSP", 4, 123, 0)
    for bad in (
        raw,
        gzip.compress(raw),
        b"bad",
        gzip.compress(b"not a splat" * 5000),
        struct.pack("<4sIII", b"NGSP", 2, 0, 0),
    ):
        with pytest.raises(ValueError):
            splat_count(bad)


def test_video_plan_requires_supported_ranges_and_merges_repeat_views():
    from app.services.tour_ai.metric_plan import video_plan

    cam = {"x": 2.0, "z": 3.0, "key": "hall", "title": "Hall"}
    assert video_plan([cam], [[0] * 72]) is None
    result = video_plan([cam, cam], [[2000] * 72, [2000] * 72])
    assert result and len(result.rooms) == 1 and 11 < result.rooms[0].area_m2 < 13
    assert result.rooms[0].polygon[0] == result.rooms[0].polygon[-1]
    with pytest.raises(ValueError):
        video_plan([cam], [[-200] * 72])
    # The central panorama rays face forward, along increasing plan Z.
    forward = video_plan([cam], [[1000] * 18 + [3500] * 36 + [1000] * 18])
    assert forward and max(z for _, z in forward.rooms[0].polygon) > 6
    assert min(z for _, z in forward.rooms[0].polygon) >= 1.99


def test_plan_score_counts_missing_invalid_extra_and_duplicate_rooms(tmp_path):
    from scripts.eval_floor_plans import evaluate

    seeds = tmp_path / "seed"
    predictions = tmp_path / "predicted"
    predictions.mkdir()
    with pytest.raises(ValueError, match="did not run"):
        evaluate(seeds, predictions)
    for name in ("first", "missing", "bad"):
        folder = seeds / name
        folder.mkdir(parents=True)
        (folder / "floor_plan.png").touch()
        (folder / "floor_plan.truth.json").write_text(
            json.dumps({"room_types": ["bedroom", "kitchen"], "area_m2": 12})
        )
    (predictions / "first.json").write_text(
        json.dumps(
            {
                "schema": "tours360.plan-model/1",
                "units": "m",
                "walls": [{"id": "w", "a": [0, 0], "b": [0, 4], "thickness_m": 0.1}],
                "rooms": [
                    {
                        "id": str(i),
                        "room_type": "bedroom",
                        "polygon": [[i, 0], [i + 1, 0], [i + 1, 4], [i, 4]],
                    }
                    for i in range(3)
                ],
            }
        )
    )
    (predictions / "bad.json").write_text("{}")
    assert evaluate(seeds, predictions) == {
        "properties": 3,
        "invalid_or_missing": 2,
        "exact_room_count": 0,
        "area_within_10_percent": 1 / 3,
        "room_type_multiset_accuracy": 1 / 7,
        "passes": False,
    }


def test_door_connects_rooms_separated_by_wall_thickness():
    plan = validate_plan(
        PlanModelData.model_validate(
            {
                "schema": "tours360.plan-model/1",
                "units": "m",
                "walls": [{"id": "middle", "a": [4, 0], "b": [4, 4], "thickness_m": 0.2}],
                "rooms": [
                    {"id": "a", "polygon": [[0, 0], [3.9, 0], [3.9, 4], [0, 4]]},
                    {"id": "b", "polygon": [[4.1, 0], [8, 0], [8, 4], [4.1, 4]]},
                ],
                "openings": [
                    {
                        "id": "door",
                        "wall_id": "middle",
                        "kind": "door",
                        "offset_m": 1.5,
                        "width_m": 1,
                    }
                ],
            }
        )
    )
    assert layout(plan)[1] == [(0, 1, (4, 2))]


def test_apple_objects_use_floor_coordinates_yaw_and_keep_native_doors():
    def matrix(x, y, z):
        return [[0, 0, -1, 0], [0, 1, 0, 0], [1, 0, 0, 0], [x, y, z, 1]]

    def fixture(i, kind, x=2):
        return {
            "identifier": f"object-{i}",
            "category": {kind: {}},
            "transform": matrix(x, 4.4, -3),
            "dimensions": [1.8, 0.8, 0.5],
        }

    origin = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 2, 4, -1, 1]
    source = {
        "walls": [{"identifier": "wall", "dimensions": [4, 3, 0.12], "transform": origin}],
        "doors": [
            {
                "identifier": "door",
                "parentIdentifier": "wall",
                "dimensions": [1, 2, 0],
                "transform": origin,
            }
        ],
        "floors": [
            {
                "identifier": "floor",
                "transform": origin,
                "polygonCorners": [[-2, 0, 0], [2, 0, 0], [2, 0, -4], [-2, 0, -4]],
            }
        ],
        "objects": [
            fixture(i, kind)
            for i, kind in enumerate(["table", "chair", "bed", "sofa", "storage", "kitchenCounter"])
        ]
        + [
            fixture(7, "television"),
            fixture(8, "bed", x=4.1),
            fixture(1, "chair"),
            {**fixture(9, "sofa"), "transform": [0] * 16},
            {**fixture(10, "storage"), "transform": matrix(2, 6, -3)},
            None,
            {"category": {"bed": {}}},
        ],
    }
    plan = validate_plan(roomplan(source))
    assert plan.walls[0].id == "wall" and plan.openings[0].offset_m == 1.5
    assert [p.kind for p in plan.furniture] == [
        "table",
        "chair",
        "bed",
        "sofa",
        "cabinet",
        "counter",
    ]
    item = plan.furniture[0]
    assert (item.x, item.z, item.yaw_deg) == (2, 3, 270)
    assert (item.width_m, item.depth_m, item.height_m) == (1.8, 0.5, 0.8)
    assert item.room_id == "floor"
    # The rotated long face extends along Z, so the thin edge fits beside the wall.
    source["objects"] = [fixture(1, "sofa", x=0.3)]
    assert len(roomplan(source).furniture) == 1
    source["objects"] = [fixture(1, "sofa", x=0.2)]
    assert roomplan(source).furniture == []
    source["objects"] = [
        {**fixture(1, "storage"), "transform": matrix(2, 5, -3), "dimensions": [2, 2, 1]}
    ]
    camera = layout(roomplan(source))[0][0]
    assert abs(camera["x"] - 2) >= 0.6 or abs(camera["z"] - 3) >= 1.1
    source["objects"][0]["dimensions"] = [4, 2, 4]
    with pytest.raises(ValueError, match="No clear panorama"):
        layout(roomplan(source))
    source.pop("objects")
    assert roomplan(source).furniture is None


def test_panorama_avoids_dividers_inside_a_room():
    plan = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "rooms": [{"id": "r", "polygon": [[0, 0], [6, 0], [6, 4], [0, 4]]}],
            "walls": [{"id": "w", "a": [0, 2], "b": [6, 2], "thickness_m": 0.12}],
            "openings": [
                {"id": "d", "wall_id": "w", "kind": "door", "offset_m": 0.9, "width_m": 0.9}
            ],
        }
    )
    camera = layout(validate_plan(plan))[0][0]
    assert abs(camera["z"] - 2) > 0.16
    wall = plan.walls[0]
    plan.walls.append(
        wall.model_copy(update={"id": "cross", "a": (3, 0), "b": (3, 4), "thickness_m": 0.6})
    )
    camera = layout(validate_plan(plan))[0][0]
    assert abs(camera["z"] - 2) > 0.16 and abs(camera["x"] - 3) > 0.4


def test_panorama_checks_a_thin_diagonal_only_along_its_length():
    plan = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "rooms": [{"id": "r", "polygon": [[0, 0], [4, 0], [4, 4], [0, 4]]}],
            "walls": [{"id": "w", "a": [4, 4], "b": [0, 0], "thickness_m": 0.02}],
        }
    )
    camera = layout(validate_plan(plan))[0][0]
    assert abs(camera["x"] - camera["z"]) > 0.11 * 2**0.5
    plan.walls[0].b = (3, 3)
    camera = layout(validate_plan(plan))[0][0]
    assert (camera["x"], camera["z"]) == (2, 2)


def test_panorama_clears_door_trim_beyond_the_wall_face():
    # 10.5 cm from the flat wall, but only 9 cm from the jamb. That puts
    # the jamb inside Blender's 10 cm near clipping distance.
    plan = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "rooms": [{"id": "r", "polygon": [[0, 0], [6, 0], [6, 4], [0, 4]]}],
            "walls": [{"id": "w", "a": [0, 2.165], "b": [6, 2.165], "thickness_m": 0.12}],
            "openings": [
                {"id": "d", "wall_id": "w", "kind": "door", "offset_m": 3, "width_m": 0.9}
            ],
        }
    )
    camera = layout(validate_plan(plan))[0][0]
    assert abs(camera["z"] - 2.165) - 0.075 > 0.1


def test_editable_layout_rejects_overlapping_room_edges_without_furniture():
    plan = PlanModelData.model_validate(
        {
            "schema": "tours360.plan-model/1",
            "units": "m",
            "rooms": [{"id": "r", "polygon": [[0, 0], [5, 3], [0, 4], [4, 0]]}],
        }
    )
    with pytest.raises(ValueError, match="intersects"):
        validate_layout(plan)


@pytest.mark.parametrize("field", ["width_m", "depth_m", "height_m", "yaw_deg"])
def test_furniture_rejects_non_finite_measurements(field):
    values = {
        "id": "f",
        "room_id": "r",
        "kind": "bed",
        "x": 0,
        "z": 0,
        "width_m": 1,
        "height_m": 1,
        "depth_m": 1,
    }
    values[field] = float("nan")
    with pytest.raises(ValidationError):
        PlanFurniture.model_validate(values)
