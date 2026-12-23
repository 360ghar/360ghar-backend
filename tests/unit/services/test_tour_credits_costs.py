"""Pure tour credit rules: job costs, tier defaults and the UTC month period."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models.enums import AIJobType, TourTier, UserRole
from app.services.tour_credits import (
    JOB_CREDIT_COSTS,
    credit_cost,
    current_period,
    default_tier_for_role,
    period_reset_at,
    tier_default_grant,
)

# The provisional cost table of the WS0 plan ("Quota rules").
PLAN_COSTS = {
    "analyze_scene": 1,
    "analyze_scenes": 3,
    "generate_description": 1,
    "generate_descriptions": 2,
    "generate_tour": 10,
    "optimize_tour": 5,
    "spatial_connect": 5,
    "analyze_floor_plan": 3,
    "suggest_hotspots": 1,
    "suggest_tour_hotspots": 3,
    "panorama_stitch": 2,
    "pano_derive": 0,
    "tour_media_purge": 0,
    "pano_stitch_v3": 5,
    "floorplan_build": 20,
    "floorplan_render": 30,
    "video_to_tour": 60,
    "video_to_world": 100,
    "depth": 2,
    "blur": 2,
    "inpaint": 3,
    # P1 plan ("Job types"): privacy steps cost no credits (provisional).
    "pano_preprocess": 0,
    "floorplan_parse": 3,
    "building_massing": 0,
    "atlas_draft": 100,
    "stage_room": 18,
}


def test_every_job_type_has_a_cost():
    assert set(JOB_CREDIT_COSTS) == set(AIJobType)
    assert all(isinstance(cost, int) and cost >= 0 for cost in JOB_CREDIT_COSTS.values())


def test_costs_match_the_plan_table():
    assert {job_type.value: cost for job_type, cost in JOB_CREDIT_COSTS.items()} == PLAN_COSTS


def test_pano_preprocess_costs_zero():
    assert JOB_CREDIT_COSTS[AIJobType.pano_preprocess] == 0
    assert credit_cost("pano_preprocess") == 0


def test_cost_table_is_read_only():
    with pytest.raises(TypeError):
        JOB_CREDIT_COSTS[AIJobType.generate_tour] = 0  # type: ignore[index]


def test_credit_cost_accepts_enum_and_string():
    assert credit_cost(AIJobType.generate_tour) == 10
    assert credit_cost("spatial_connect") == 5
    with pytest.raises(ValueError):
        credit_cost("not_a_job_type")


@pytest.mark.parametrize(
    ("role", "tier"),
    [
        (UserRole.agent, TourTier.agent),
        (UserRole.admin, TourTier.team),
        (UserRole.user, TourTier.free),
        ("agent", TourTier.agent),
        ("admin", TourTier.team),
        ("user", TourTier.free),
        (None, TourTier.free),
        ("unknown-role", TourTier.free),
    ],
)
def test_role_defaults(role, tier):
    assert default_tier_for_role(role) is tier


def test_tier_default_grants_follow_settings(monkeypatch):
    assert tier_default_grant(TourTier.free) == settings.TOUR_CREDITS_GRANT_FREE
    assert tier_default_grant(TourTier.agent) == settings.TOUR_CREDITS_GRANT_AGENT
    assert tier_default_grant(TourTier.builder) == settings.TOUR_CREDITS_GRANT_BUILDER
    assert tier_default_grant(TourTier.team) == settings.TOUR_CREDITS_GRANT_TEAM
    monkeypatch.setattr(settings, "TOUR_CREDITS_GRANT_BUILDER", 7)
    assert tier_default_grant(TourTier.builder) == 7


def test_default_grants_are_the_plan_values():
    assert (
        settings.TOUR_CREDITS_GRANT_FREE,
        settings.TOUR_CREDITS_GRANT_AGENT,
        settings.TOUR_CREDITS_GRANT_BUILDER,
        settings.TOUR_CREDITS_GRANT_TEAM,
    ) == (30, 200, 1000, 10000)


def test_current_period_is_the_utc_month():
    assert current_period(datetime(2026, 12, 31, 23, 59, 59, tzinfo=UTC)) == "2026-12"
    # 05:00 on 1 January in India is still 31 December in UTC.
    ist = timezone(timedelta(hours=5, minutes=30))
    assert current_period(datetime(2027, 1, 1, 5, 0, tzinfo=ist)) == "2026-12"
    # A naive time is read as UTC.
    assert current_period(datetime(2027, 1, 1, 0, 0)) == "2027-01"
    assert len(current_period()) == 7


def test_period_reset_at_is_the_next_utc_month_start():
    assert period_reset_at("2026-12") == datetime(2027, 1, 1, tzinfo=UTC)
    assert period_reset_at("2026-01") == datetime(2026, 2, 1, tzinfo=UTC)
    for bad in ("2026-13", "2026-1", "26-01", "2026/01", ""):
        with pytest.raises(ValueError):
            period_reset_at(bad)
