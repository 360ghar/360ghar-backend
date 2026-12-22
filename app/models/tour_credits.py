"""Tour credit models: per-user entitlement and the credit ledger.

Mirrors supabase/migrations/20261216000100_tours_v2_queue_and_credits.sql.
The balance of a user is SUM(delta) over the ledger rows of the current UTC
month (period 'YYYY-MM'). The rules live in app/services/tour_credits/.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func, text

from app.core.database import Base, db_enum
from app.models.enums import CreditLedgerReason, TourTier


class TourEntitlement(Base):
    """The credit tier of a user. Created lazily.

    monthly_grant NULL means the tier default. granted_by is set when an admin set
    the tier; while it is NULL, the tier follows the user's role.
    """

    __tablename__ = "tour_entitlements"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    tier: Mapped[TourTier] = mapped_column(db_enum(TourTier, "tour_tier"), nullable=False)
    monthly_grant: Mapped[int | None] = mapped_column(Integer, nullable=True)
    granted_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AICreditLedger(Base):
    """One credit change: monthly grant, job reserve, job refund or admin adjust."""

    __tablename__ = "ai_credit_ledger"
    __table_args__ = (
        Index("idx_ai_credit_ledger_user_period", "user_id", "period"),
        # One monthly grant per user and period.
        Index(
            "uq_ai_credit_ledger_monthly_grant",
            "user_id",
            "period",
            unique=True,
            postgresql_where=text("reason = 'monthly_grant'"),
        ),
        # One reserve and one refund per job at most.
        Index(
            "uq_ai_credit_ledger_job_reason",
            "job_id",
            "reason",
            unique=True,
            postgresql_where=text("job_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[CreditLedgerReason] = mapped_column(
        db_enum(CreditLedgerReason, "credit_ledger_reason"), nullable=False
    )
    # UTC month, 'YYYY-MM'.
    period: Mapped[str] = mapped_column(String(7), nullable=False)
    job_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("ai_jobs.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


__all__ = ["AICreditLedger", "TourEntitlement"]
