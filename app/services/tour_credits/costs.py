"""Pure tour credit rules: the cost of each job type, tier defaults and the UTC month period.

The numbers are provisional. The launch numbers are an open decision of the
product owner (WS0 plan, "Open items").
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType

from app.config import settings
from app.core.utils import utc_now
from app.models.enums import AIJobType, TourTier, UserRole

# Credits that one job of each type costs. A cost of 0 reserves nothing.
JOB_CREDIT_COSTS: Mapping[AIJobType, int] = MappingProxyType(
    {
        AIJobType.analyze_scene: 1,
        AIJobType.analyze_scenes: 3,
        AIJobType.generate_description: 1,
        AIJobType.generate_descriptions: 2,
        AIJobType.generate_tour: 10,
        AIJobType.optimize_tour: 5,
        AIJobType.spatial_connect: 5,
        AIJobType.analyze_floor_plan: 3,
        AIJobType.suggest_hotspots: 1,
        AIJobType.suggest_tour_hotspots: 3,
        AIJobType.panorama_stitch: 2,
        AIJobType.pano_derive: 0,
        AIJobType.tour_media_purge: 0,
        AIJobType.pano_stitch_v3: 5,
        AIJobType.floorplan_parse: 3,
        AIJobType.building_massing: 0,
        AIJobType.atlas_draft: 100,
        AIJobType.stage_room: 18,
        AIJobType.floorplan_build: 20,
        AIJobType.floorplan_render: 30,
        AIJobType.video_to_tour: 60,
        AIJobType.video_to_world: 100,
        AIJobType.depth: 2,
        AIJobType.blur: 2,
        AIJobType.inpaint: 3,
        # P1 (provisional): privacy steps should not need credits.
        AIJobType.pano_preprocess: 0,
    }
)

_ROLE_TIERS: Mapping[str, TourTier] = MappingProxyType(
    {UserRole.agent.value: TourTier.agent, UserRole.admin.value: TourTier.team}
)
_PERIOD_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


def credit_cost(job_type: AIJobType | str) -> int:
    """Credits for one job of ``job_type``. An unknown type raises ``ValueError``."""
    return JOB_CREDIT_COSTS[AIJobType(job_type)]


def default_tier_for_role(role: UserRole | str | None) -> TourTier:
    """The tier of a user that no admin has set: agent → agent, admin → team, other → free."""
    value = role.value if isinstance(role, UserRole) else role
    return _ROLE_TIERS.get(value or "", TourTier.free)


def tier_default_grant(tier: TourTier) -> int:
    """The monthly grant of a tier, from the ``TOUR_CREDITS_GRANT_*`` settings."""
    grants = {
        TourTier.free: settings.TOUR_CREDITS_GRANT_FREE,
        TourTier.agent: settings.TOUR_CREDITS_GRANT_AGENT,
        TourTier.builder: settings.TOUR_CREDITS_GRANT_BUILDER,
        TourTier.team: settings.TOUR_CREDITS_GRANT_TEAM,
    }
    return grants[TourTier(tier)]


def current_period(now: datetime | None = None) -> str:
    """The UTC month ``YYYY-MM`` of ``now`` (default: the current time). A naive time is UTC."""
    moment = now if now is not None else utc_now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).strftime("%Y-%m")


def period_reset_at(period: str) -> datetime:
    """The first instant (UTC) after ``period``: 00:00 on the first day of the next month."""
    match = _PERIOD_RE.match(period)
    if match is None:
        raise ValueError(f"Invalid credit period: {period!r} (expected YYYY-MM)")
    year, month = int(match.group(1)), int(match.group(2))
    if month == 12:
        return datetime(year + 1, 1, 1, tzinfo=UTC)
    return datetime(year, month + 1, 1, tzinfo=UTC)
