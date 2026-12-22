"""Tour credits: per-user entitlements, the monthly grant and the credit ledger.

``costs`` holds the pure rules (job costs, tier defaults, the UTC month
period). ``service`` holds the database work (lazy entitlement and grant,
reserve, refund, admin grant and adjust).
"""

from __future__ import annotations

from .costs import (
    JOB_CREDIT_COSTS,
    credit_cost,
    current_period,
    default_tier_for_role,
    period_reset_at,
    tier_default_grant,
)
from .service import (
    CreditSummary,
    adjust_credits,
    assert_can_afford,
    effective_grant,
    ensure_monthly_grant,
    get_credit_summary,
    get_entitlement,
    grant_tier,
    quota_exceeded,
    refund_job_credits,
    reserve_credits,
)

__all__ = [
    "JOB_CREDIT_COSTS",
    "CreditSummary",
    "adjust_credits",
    "assert_can_afford",
    "credit_cost",
    "current_period",
    "default_tier_for_role",
    "effective_grant",
    "ensure_monthly_grant",
    "get_credit_summary",
    "get_entitlement",
    "grant_tier",
    "period_reset_at",
    "quota_exceeded",
    "refund_job_credits",
    "reserve_credits",
    "tier_default_grant",
]
