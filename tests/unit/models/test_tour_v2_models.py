"""Tours v2 schema: enums, new columns, new tables and the second tours→users FK."""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import configure_mappers

from app.models import AICreditLedger, PlanModel, TourEntitlement, TourWorld
from app.models.enums import (
    AIJobQueue,
    AIJobType,
    CreditLedgerReason,
    HotspotAutoSource,
    PlanSource,
    SceneProvenance,
    TourModerationAction,
    TourModerationStatus,
    TourSourceMode,
    TourTier,
    TourUploadKind,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tours import AIJob, Scene, Tour, TourLocation
from app.models.users import User

MIGRATIONS = Path(__file__).resolve().parents[3] / "supabase" / "migrations"
SCHEMA_SQL = MIGRATIONS / "20261216000000_tours_v2_schema.sql"
QUEUE_SQL = MIGRATIONS / "20261216000100_tours_v2_queue_and_credits.sql"


def _values(enum_cls) -> list[str]:
    return [member.value for member in enum_cls]


def test_new_enum_values() -> None:
    assert _values(AIJobQueue) == ["cpu", "gpu"]
    assert _values(SceneProvenance) == [
        "camera_360",
        "phone_stitch",
        "rendered_from_plan",
        "video_keyframe",
        "ai_edited",
        "ai_generated",
    ]
    assert _values(TourSourceMode) == ["capture", "upload", "video", "floor_plan", "mixed", "map"]
    assert _values(TourModerationStatus) == ["none", "flagged", "approved", "rejected"]
    assert _values(TourModerationAction) == ["flag", "approve", "reject"]
    assert _values(WorldKind) == ["splat", "mesh", "dollhouse", "massing", "exterior"]
    assert _values(WorldFormat) == ["sog", "spz", "rad", "glb"]
    assert _values(WorldStatus) == ["pending", "processing", "ready", "failed"]
    assert _values(WorldProvenance) == [
        "video_capture",
        "rendered_from_plan",
        "map_data",
        "ai_generated",
        "uploaded",
    ]
    # P1 adds panoramas (estimated plan from panoramas).
    assert _values(PlanSource) == ["image", "roomplan", "video", "panoramas"]
    assert _values(HotspotAutoSource) == ["geometry", "llm", "manual"]
    assert _values(TourTier) == ["free", "agent", "builder", "team"]
    assert _values(CreditLedgerReason) == ["monthly_grant", "reserve", "refund", "adjust"]
    assert _values(TourUploadKind) == [
        "pano_original",
        "video",
        "capture_log",
        "floor_plan",
        "roomplan",
        "capture_frame",
    ]
    # P3 appends two CPU jobs.
    assert _values(AIJobType)[-15:] == [
        "pano_derive",
        "tour_media_purge",
        "pano_stitch_v3",
        "floorplan_build",
        "floorplan_render",
        "video_to_tour",
        "video_to_world",
        "depth",
        "blur",
        "inpaint",
        "pano_preprocess",
        "floorplan_parse",
        "building_massing",
        "atlas_draft",
        "stage_room",
    ]


def test_pg_enum_type_names_match_the_plan() -> None:
    expected = {
        (AIJob, "queue"): "ai_job_queue",
        (Scene, "provenance"): "scene_provenance",
        (Tour, "source_mode"): "tour_source_mode",
        (Tour, "moderation_status"): "tour_moderation_status",
        (TourWorld, "kind"): "tour_world_kind",
        (TourWorld, "format"): "tour_world_format",
        (TourWorld, "status"): "tour_world_status",
        (TourWorld, "provenance"): "tour_world_provenance",
        (PlanModel, "source"): "plan_model_source",
        (TourEntitlement, "tier"): "tour_tier",
        (AICreditLedger, "reason"): "credit_ledger_reason",
    }
    for (model, column), type_name in expected.items():
        assert model.__table__.c[column].type.name == type_name, f"{model.__name__}.{column}"


def test_migrations_create_every_new_enum_type() -> None:
    sql = SCHEMA_SQL.read_text() + QUEUE_SQL.read_text()
    created = set(re.findall(r"CREATE TYPE (\w+) AS ENUM", sql))
    assert created == {
        "scene_provenance",
        "tour_source_mode",
        "tour_moderation_status",
        "hotspot_auto_source",
        "tour_world_kind",
        "tour_world_format",
        "tour_world_status",
        "tour_world_provenance",
        "plan_model_source",
        "ai_job_queue",
        "tour_tier",
        "credit_ledger_reason",
    }


def test_new_tables_have_rls_enabled() -> None:
    sql = SCHEMA_SQL.read_text() + QUEUE_SQL.read_text()
    for table in ("tour_worlds", "plan_models", "tour_entitlements", "ai_credit_ledger"):
        assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;" in sql, table


def test_mappers_configure_with_second_user_fk() -> None:
    """tours.moderated_by is a second FK to users. Tour.user and User.tours name user_id."""
    configure_mappers()
    assert {c.name for c in Tour.user.property.local_columns} == {"user_id"}
    assert [c.name for c in User.tours.property.remote_side] == ["user_id"]
    assert Tour.__table__.c.moderated_by.foreign_keys


def test_new_not_null_columns_on_old_tables_have_server_defaults() -> None:
    """create_all builds the test DB, so the model must carry the migration defaults."""
    for model, column in (
        (AIJob, "queue"),
        (AIJob, "attempts"),
        (AIJob, "max_attempts"),
        (AIJob, "run_after"),
        (AIJob, "cost_credits"),
        (Tour, "moderation_status"),
    ):
        col = model.__table__.c[column]
        assert col.nullable is False, column
        assert col.server_default is not None, column
        assert col.default is not None, column


def test_new_scene_hotspot_and_location_columns_are_nullable() -> None:
    from app.models.tours import Hotspot

    for model, columns in (
        (
            Scene,
            (
                "position_m",
                "heading_deg",
                "floor_index",
                "room_key",
                "assets",
                "provenance",
                "capture_meta",
            ),
        ),
        (Tour, ("source_mode", "storage_prefix", "moderation_note", "moderated_at")),
        (Hotspot, ("auto_source",)),
        (TourLocation, ("heading_deg",)),
    ):
        for column in columns:
            assert model.__table__.c[column].nullable is True, f"{model.__name__}.{column}"


async def _tour(db_session, user) -> Tour:
    tour = Tour(id=str(uuid.uuid4()), user_id=user.id, title="v2")
    db_session.add(tour)
    await db_session.flush()
    return tour


@pytest.mark.asyncio
async def test_ai_job_defaults(db_session, test_user) -> None:
    job = AIJob(user_id=test_user.id, job_type=AIJobType.analyze_scene.value)
    db_session.add(job)
    await db_session.flush()
    await db_session.refresh(job)
    assert job.queue == AIJobQueue.cpu
    assert job.attempts == 0
    assert job.max_attempts == 3
    assert job.cost_credits == 0
    assert job.run_after is not None
    assert job.payload is None
    assert job.lease_until is None and job.locked_by is None and job.external_id is None


@pytest.mark.asyncio
async def test_ai_job_gpu_cost_keeps_four_decimals(db_session, test_user) -> None:
    job = AIJob(
        user_id=test_user.id,
        job_type=AIJobType.depth.value,
        queue=AIJobQueue.gpu,
        payload={},
        gpu_seconds=12.5,
        gpu_cost_usd=Decimal("0.1234"),
    )
    db_session.add(job)
    await db_session.flush()
    await db_session.refresh(job)
    assert job.queue == AIJobQueue.gpu
    assert job.gpu_cost_usd == Decimal("0.1234")
    assert job.payload == {}


@pytest.mark.asyncio
async def test_tour_moderation_default_and_moderator_fk(db_session, test_user, test_user_2) -> None:
    tour = await _tour(db_session, test_user)
    await db_session.refresh(tour)
    assert tour.moderation_status == TourModerationStatus.none
    tour.moderated_by = test_user_2.id
    tour.moderation_status = TourModerationStatus.flagged
    await db_session.flush()
    await db_session.refresh(tour)
    assert tour.moderated_by == test_user_2.id
    assert tour.user_id == test_user.id


@pytest.mark.asyncio
async def test_storage_prefix_is_unique(db_session, test_user) -> None:
    first = await _tour(db_session, test_user)
    first.storage_prefix = "a" * 24
    await db_session.flush()
    second = await _tour(db_session, test_user)
    second.storage_prefix = "a" * 24
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.flush()


@pytest.mark.asyncio
async def test_tour_world_and_plan_model_round_trip(db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    world = TourWorld(
        tour_id=tour.id,
        kind=WorldKind.splat,
        format=WorldFormat.spz,
        url="https://media.example.com/t/abc/worlds/w1/scene.spz",
        transform_4x4=[1.0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
        geo_anchor={"lat": 28.6, "lng": 77.2, "alt_m": None, "heading_deg": 10.0},
        splat_count=1000,
        provenance=WorldProvenance.video_capture,
    )
    plan = PlanModel(
        tour_id=tour.id,
        source=PlanSource.image,
        plan={"schema": "tours360.plan-model/1", "units": "m", "walls": [], "rooms": []},
    )
    db_session.add_all([world, plan])
    await db_session.flush()
    await db_session.refresh(world)
    await db_session.refresh(plan)
    assert world.status == WorldStatus.pending
    assert world.job_id is None
    assert plan.floor_index == 0
    assert plan.verified is False


@pytest.mark.asyncio
async def test_plan_model_is_unique_per_tour_floor(db_session, test_user) -> None:
    tour = await _tour(db_session, test_user)
    db_session.add(PlanModel(tour_id=tour.id, source=PlanSource.image, plan={}))
    await db_session.flush()
    db_session.add(PlanModel(tour_id=tour.id, source=PlanSource.video, plan={}))
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.flush()


@pytest.mark.asyncio
async def test_ledger_allows_one_monthly_grant_per_period(db_session, test_user) -> None:
    db_session.add(TourEntitlement(user_id=test_user.id, tier=TourTier.free))
    db_session.add(
        AICreditLedger(
            user_id=test_user.id,
            delta=30,
            reason=CreditLedgerReason.monthly_grant,
            period="2026-12",
        )
    )
    await db_session.flush()
    db_session.add(
        AICreditLedger(
            user_id=test_user.id,
            delta=30,
            reason=CreditLedgerReason.monthly_grant,
            period="2026-12",
        )
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.flush()


@pytest.mark.asyncio
async def test_ledger_allows_one_row_per_job_and_reason(db_session, test_user) -> None:
    job = AIJob(user_id=test_user.id, job_type=AIJobType.analyze_scene.value, payload={})
    db_session.add(job)
    await db_session.flush()
    for reason in (CreditLedgerReason.reserve, CreditLedgerReason.refund):
        db_session.add(
            AICreditLedger(
                user_id=test_user.id, delta=1, reason=reason, period="2026-12", job_id=job.id
            )
        )
    await db_session.flush()
    db_session.add(
        AICreditLedger(
            user_id=test_user.id,
            delta=1,
            reason=CreditLedgerReason.refund,
            period="2026-12",
            job_id=job.id,
        )
    )
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            await db_session.flush()
