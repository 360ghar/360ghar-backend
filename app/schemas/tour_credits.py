"""Wire shapes of tour credits: the balance summary, ledger rows and entitlements.

The rules live in app/services/tour_credits/. Periods are UTC months ``YYYY-MM``.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import CreditLedgerReason, TourTier
from app.schemas.base import UtcDateTime

_PERIOD_PATTERN = r"^\d{4}-(0[1-9]|1[0-2])$"


class TourCreditSummary(BaseModel):
    """The caller's tour credits in the current UTC month.

    ``balance`` = this month's grant − ``used`` + ``refunded`` + ``adjusted``.
    ``monthly_grant`` is the grant of the tier (or the grant an admin set).
    A change of it applies from the next month when this month's grant is
    already given. ``costs`` is the credit cost of each job type.
    """

    model_config = ConfigDict(from_attributes=True)

    tier: TourTier
    monthly_grant: int = Field(ge=0, description="Credits granted each month.")
    period: str = Field(pattern=_PERIOD_PATTERN, description="Current UTC month, YYYY-MM.")
    balance: int = Field(
        description="Credits left this month. Can be negative after an adjustment."
    )
    used: int = Field(description="Credits reserved by jobs this month.")
    refunded: int = Field(description="Credits given back for failed or cancelled jobs.")
    adjusted: int = Field(description="Sum of admin adjustments this month.")
    resets_at: UtcDateTime = Field(description="Start of the next month (UTC), when credits reset.")
    costs: dict[str, int] = Field(description="Credit cost of each job type.")


class CreditLedgerEntry(BaseModel):
    """One credit change: monthly grant, job reserve, job refund or admin adjustment."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    delta: int
    reason: CreditLedgerReason
    period: str
    job_id: str | None = None
    note: str | None = None
    created_by: int | None = None
    created_at: UtcDateTime


class TourEntitlementResponse(BaseModel):
    """The credit tier of a user. ``monthly_grant`` null means the tier default."""

    model_config = ConfigDict(from_attributes=True)

    user_id: int
    tier: TourTier
    monthly_grant: int | None = None
    granted_by: int | None = None
    updated_at: UtcDateTime | None = None
