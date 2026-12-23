"""Tours v2 P1 schema: enum values, new columns, migrations and the capture_frame upload kind."""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from app.core.constants.limits import PG_INT4_MAX
from app.models import PlanModel
from app.models.capture import CaptureFrame, CaptureSession
from app.models.enums import (
    AIJobType,
    CaptureTrackingBackend,
    PlanSource,
    TourLocationSource,
    TourUploadKind,
)
from app.models.tours import Tour, TourLocation
from app.services.r2 import keys
from app.services.tour_media.uploads import MIB, UPLOAD_RULES, check_upload

MIGRATIONS = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
PLAN_SOURCE_SQL = MIGRATIONS / "20261217000000_plan_model_source_panoramas.sql"
P1_SQL = MIGRATIONS / "20261217000100_tours_v2_p1_capture_and_location.sql"
PREFIX = "0123456789abcdef01234567"
UPLOAD_ID = "0123456789abcdef0123456789abcdef"


def _values(enum_cls) -> list[str]:
    return [member.value for member in enum_cls]


def _sql_statements(path: Path) -> list[str]:
    """SQL statements of a migration file, without comment lines."""
    body = "\n".join(
        line for line in path.read_text().splitlines() if not line.lstrip().startswith("--")
    )
    return [part.strip() for part in body.split(";") if part.strip()]


def test_p1_enum_values() -> None:
    assert len(AIJobType) == 26
    assert _values(AIJobType)[-5:] == [
        "pano_preprocess",
        "floorplan_parse",
        "building_massing",
        "atlas_draft",
        "stage_room",
    ]
    assert _values(PlanSource) == ["image", "roomplan", "video", "panoramas"]
    assert _values(TourLocationSource) == ["capture", "exif", "owner"]
    assert _values(TourUploadKind) == [
        "pano_original",
        "video",
        "capture_log",
        "floor_plan",
        "roomplan",
        "capture_frame",
    ]
    assert _values(CaptureTrackingBackend) == [
        "none",
        "imu_pdr",
        "arkit",
        "arcore",
        "coremotion",
        "game_rotation_vector",
        "synthetic",
    ]


def test_capture_and_location_columns() -> None:
    sessions = CaptureSession.__table__.c
    assert sessions.capture_meta.nullable is True
    assert sessions.processing.nullable is True
    assert sessions.created_tour.nullable is False
    assert sessions.created_tour.server_default is not None
    assert "false" in str(sessions.created_tour.server_default.arg).lower()
    assert sessions.created_tour.default is not None
    assert sessions.created_tour.default.arg is False

    r2_key = CaptureFrame.__table__.c.r2_key
    assert r2_key.nullable is True
    assert r2_key.type.length == 500

    locations = TourLocation.__table__.c
    for column in ("source", "accuracy_m", "heading_accuracy_deg"):
        assert locations[column].nullable is True, column
    assert locations.source.type.name == "tour_location_source"
    assert list(locations.source.type.enums) == _values(TourLocationSource)


def test_plan_source_migration_only_adds_the_value() -> None:
    statements = _sql_statements(PLAN_SOURCE_SQL)
    assert statements == ["ALTER TYPE plan_model_source ADD VALUE IF NOT EXISTS 'panoramas'"]


def test_p1_migration_adds_columns_and_enum() -> None:
    sql = P1_SQL.read_text()
    assert set(re.findall(r"CREATE TYPE (\w+) AS ENUM", sql)) == {"tour_location_source"}
    labels = re.search(r"CREATE TYPE tour_location_source AS ENUM \(([^)]*)\)", sql)
    assert labels is not None
    assert re.findall(r"'(\w+)'", labels.group(1)) == _values(TourLocationSource)
    assert "WHEN duplicate_object THEN NULL" in sql
    expected = [
        ("capture_sessions", "capture_meta JSONB"),
        ("capture_sessions", "processing JSONB"),
        ("capture_sessions", "created_tour BOOLEAN NOT NULL DEFAULT false"),
        ("capture_frames", "r2_key VARCHAR(500)"),
        ("tour_locations", "source tour_location_source"),
        ("tour_locations", "accuracy_m DOUBLE PRECISION"),
        ("tour_locations", "heading_accuracy_deg DOUBLE PRECISION"),
    ]
    for table, column in expected:
        assert f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column};" in sql, column
    # Additive only (D12: no unique index on tour_locations.tour_id).
    code = " ".join(_sql_statements(P1_SQL)).upper()
    assert not re.search(r"\b(DROP|RENAME)\b", code)
    assert "UNIQUE" not in code


def test_capture_frame_upload_rule_and_folder() -> None:
    rule = UPLOAD_RULES[TourUploadKind.capture_frame]
    assert rule.max_bytes == 50 * MIB
    assert rule.content_types == {"image/jpeg": "jpg"}
    assert check_upload(TourUploadKind.capture_frame, "image/jpeg", 50 * MIB) == (
        "image/jpeg",
        "jpg",
    )
    assert keys.UPLOAD_FOLDERS[TourUploadKind.capture_frame] == "frames"
    key = keys.upload_key(PREFIX, TourUploadKind.capture_frame, UPLOAD_ID, "jpg")
    assert key == f"t/{PREFIX}/frames/{UPLOAD_ID}.jpg"
    assert keys.parse_upload_key(key) == (PREFIX, TourUploadKind.capture_frame)


def test_pg_int4_max() -> None:
    assert PG_INT4_MAX == 2**31 - 1 == 2147483647


@pytest.mark.asyncio
async def test_p1_columns_round_trip(db_session, test_user) -> None:
    tour = Tour(id=str(uuid.uuid4()), user_id=test_user.id, title="p1")
    db_session.add(tour)
    await db_session.flush()

    session = CaptureSession(user_id=test_user.id, title="walk", tour_id=tour.id)
    location = TourLocation(
        tour_id=tour.id,
        latitude=28.6,
        longitude=77.2,
        heading_deg=12.5,
        source=TourLocationSource.capture,
        accuracy_m=4.0,
        heading_accuracy_deg=9.5,
    )
    plan = PlanModel(tour_id=tour.id, source=PlanSource.panoramas, plan={})
    db_session.add_all([session, location, plan])
    await db_session.flush()
    frame = CaptureFrame(
        session_id=session.id,
        room_id="kitchen",
        waypoint_id="w1",
        r2_key=f"t/{PREFIX}/frames/{UPLOAD_ID}.jpg",
    )
    db_session.add(frame)
    await db_session.flush()
    for row in (session, location, plan, frame):
        await db_session.refresh(row)

    assert session.created_tour is False
    assert session.capture_meta is None and session.processing is None
    assert location.source is TourLocationSource.capture
    assert location.accuracy_m == 4.0 and location.heading_accuracy_deg == 9.5
    assert plan.source is PlanSource.panoramas
    assert frame.r2_key.endswith(".jpg")
