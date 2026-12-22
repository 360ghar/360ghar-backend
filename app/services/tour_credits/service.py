"""Tour credits: entitlements, the monthly grant, reserve on enqueue and refund on a final failure.

Rules (WS0 plan, "Quota rules"):

- The tier is ``tour_entitlements.tier`` when an admin set it (``granted_by``
  is not NULL). Otherwise it follows the role (``default_tier_for_role``).
- The monthly grant is ``monthly_grant`` when set, otherwise the tier default.
- The balance is ``SUM(delta)`` over the user's ledger rows of the current UTC
  month. Credits do not roll over.
- The ``monthly_grant`` row is written lazily, once per user and period, on a
  balance read or a reserve. A tier or grant change after that row exists
  applies from the next period; an admin uses ``adjust_credits`` to change the
  current period.
- A reserve runs in the transaction of the job insert, after a row lock on the
  user's entitlement, so parallel reserves cannot spend the same credits.
- A refund runs once, when a job ends ``failed`` or ``cancelled``, in the
  period of its reserve row. A job without a reserve row gets no refund.

Only ``get_credit_summary``, ``grant_tier`` and ``adjust_credits`` commit.
This module must not import ``app.services.tour_ai``: ``tour_ai.jobs`` imports it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, insert, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import QuotaExceededError, UserNotFoundException
from app.core.logging import get_logger
from app.models.enums import AIJobType, CreditLedgerReason, TourTier
from app.models.tour_credits import AICreditLedger, TourEntitlement
from app.models.tours import AIJob
from app.models.users import User

from .costs import (
    JOB_CREDIT_COSTS,
    credit_cost,
    current_period,
    default_tier_for_role,
    period_reset_at,
    tier_default_grant,
)

logger = get_logger(__name__)

# Literal predicates of the partial unique indexes, for ON CONFLICT inference.
_MONTHLY_GRANT_PREDICATE = text("reason = 'monthly_grant'")
_JOB_PREDICATE = text("job_id IS NOT NULL")


@dataclass(frozen=True)
class CreditSummary:
    """The credit state of one user in the current period.

    ``used`` is the sum of the reserves (a positive number), ``refunded`` the
    sum of the refunds and ``adjusted`` the sum of the admin adjustments.
    """

    user_id: int
    tier: TourTier
    monthly_grant: int
    period: str
    balance: int
    used: int
    refunded: int
    adjusted: int
    resets_at: datetime
    granted_by: int | None

    @property
    def costs(self) -> dict[str, int]:
        """The credit cost of each job type, keyed by the job type value."""
        return {job_type.value: cost for job_type, cost in JOB_CREDIT_COSTS.items()}


def effective_grant(ent: TourEntitlement) -> int:
    """The monthly grant of an entitlement: its own value, or the default of its tier."""
    if ent.monthly_grant is not None:
        return ent.monthly_grant
    return tier_default_grant(ent.tier)


async def get_entitlement(db: AsyncSession, user_id: int, *, lock: bool = False) -> TourEntitlement:
    """Return the user's entitlement. Insert it lazily (tier from the role). Does not commit.

    While no admin set the tier (``granted_by`` is NULL), the tier follows the
    role, also after a role change. ``lock=True`` takes ``FOR UPDATE`` on the
    row until the transaction ends.
    """
    row = (await db.execute(select(User.role).where(User.id == user_id))).one_or_none()
    if row is None:
        raise UserNotFoundException()
    role_tier = default_tier_for_role(row[0])
    await db.execute(
        pg_insert(TourEntitlement)
        .values(user_id=user_id, tier=role_tier)
        .on_conflict_do_nothing(index_elements=[TourEntitlement.user_id])
    )
    query = (
        select(TourEntitlement)
        .where(TourEntitlement.user_id == user_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    ent = (await db.execute(query)).scalar_one()
    if ent.granted_by is None and ent.tier != role_tier:
        ent.tier = role_tier
        await db.flush()
    return ent


async def ensure_monthly_grant(
    db: AsyncSession, user_id: int, ent: TourEntitlement, period: str
) -> None:
    """Insert the ``monthly_grant`` row of ``period`` unless it exists. Does not commit."""
    await db.execute(
        pg_insert(AICreditLedger)
        .values(
            user_id=user_id,
            delta=effective_grant(ent),
            reason=CreditLedgerReason.monthly_grant,
            period=period,
        )
        .on_conflict_do_nothing(
            index_elements=[AICreditLedger.user_id, AICreditLedger.period],
            index_where=_MONTHLY_GRANT_PREDICATE,
        )
    )


async def _period_totals(
    db: AsyncSession, user_id: int, period: str
) -> dict[CreditLedgerReason, int]:
    rows = await db.execute(
        select(AICreditLedger.reason, func.coalesce(func.sum(AICreditLedger.delta), 0))
        .where(AICreditLedger.user_id == user_id, AICreditLedger.period == period)
        .group_by(AICreditLedger.reason)
    )
    return {CreditLedgerReason(reason): int(total) for reason, total in rows.all()}


async def _read_summary(db: AsyncSession, user_id: int, *, lock: bool) -> CreditSummary:
    """Entitlement (lazy), grant row (lazy) and the period totals. Does not commit."""
    ent = await get_entitlement(db, user_id, lock=lock)
    period = current_period()
    await ensure_monthly_grant(db, user_id, ent, period)
    # A new statement after the lock: under READ COMMITTED it sees every reserve
    # that committed while this transaction waited for the lock.
    totals = await _period_totals(db, user_id, period)
    return CreditSummary(
        user_id=user_id,
        tier=TourTier(ent.tier),
        monthly_grant=effective_grant(ent),
        period=period,
        balance=sum(totals.values()),
        used=-totals.get(CreditLedgerReason.reserve, 0),
        refunded=totals.get(CreditLedgerReason.refund, 0),
        adjusted=totals.get(CreditLedgerReason.adjust, 0),
        resets_at=period_reset_at(period),
        granted_by=ent.granted_by,
    )


async def get_credit_summary(db: AsyncSession, user_id: int) -> CreditSummary:
    """The user's tier, grant and usage in the current period. Commits the lazy rows."""
    summary = await _read_summary(db, user_id, lock=False)
    await db.commit()
    return summary


def _utc_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def quota_exceeded(job_type: str, cost: int, summary: CreditSummary) -> QuotaExceededError:
    """Build the 402 ``QUOTA_EXCEEDED`` error for a job that the balance cannot pay."""
    message = (
        f"Not enough tour credits for {job_type}: needs {cost}, balance {summary.balance}. "
        f"Credits reset on {summary.resets_at.date().isoformat()}."
    )
    return QuotaExceededError(
        detail=message,
        details={
            "reason": "insufficient_credits",
            "job_type": job_type,
            "cost": cost,
            "balance": summary.balance,
            "tier": summary.tier.value,
            "monthly_grant": summary.monthly_grant,
            "period": summary.period,
            # A string: the error handler writes details into JSON as they are.
            "resets_at": _utc_iso(summary.resets_at),
        },
    )


async def assert_can_afford(db: AsyncSession, user_id: int, job_type: AIJobType | str) -> None:
    """Raise ``QuotaExceededError`` when the balance is below the cost of ``job_type``.

    No row lock: this is an early check (for example before an upload). The
    reserve in ``enqueue_job`` checks again under the lock. It can write the
    lazy entitlement and grant rows, but it does not commit them.
    """
    job_type_value = AIJobType(job_type).value
    cost = credit_cost(job_type_value)
    if cost <= 0:
        return
    summary = await _read_summary(db, user_id, lock=False)
    if summary.balance < cost:
        raise quota_exceeded(job_type_value, cost, summary)


async def reserve_credits(db: AsyncSession, *, user_id: int, job: AIJob, cost: int) -> None:
    """Reserve ``cost`` credits for ``job`` (added to the session, not flushed). Does not commit.

    Locks the user's entitlement row, then reads the balance. When the balance
    is below ``cost``, raises ``QuotaExceededError`` and writes no reserve row;
    the caller rolls back. Otherwise it sets ``job.cost_credits``, flushes the
    job (the ledger row refers to it) and adds the reserve row ``delta = −cost``.
    """
    if cost <= 0:
        raise ValueError("A reserve needs a cost above 0")
    summary = await _read_summary(db, user_id, lock=True)
    if summary.balance < cost:
        raise quota_exceeded(job.job_type, cost, summary)
    job.cost_credits = cost
    await db.flush()
    await db.execute(
        insert(AICreditLedger).values(
            user_id=user_id,
            delta=-cost,
            reason=CreditLedgerReason.reserve,
            period=summary.period,
            job_id=job.id,
        )
    )


async def refund_job_credits(db: AsyncSession, job: AIJob) -> bool:
    """Give back the reserve of ``job``, once. Returns True when it wrote a refund row.

    The refund row has ``delta = +cost`` and the period of the reserve row, so a
    job reserved in one month and failed in the next refunds the first month.
    A job without a reserve row (cost 0, ``charge=False``, or a row from before
    the credits) gets nothing. The unique index on ``(job_id, reason)`` makes a
    second call a no-op. Takes no entitlement lock. Does not commit.
    """
    reserve = (
        await db.execute(
            select(AICreditLedger.user_id, AICreditLedger.delta, AICreditLedger.period).where(
                AICreditLedger.job_id == job.id,
                AICreditLedger.reason == CreditLedgerReason.reserve,
            )
        )
    ).one_or_none()
    if reserve is None:
        return False
    user_id, delta, period = reserve
    inserted = (
        await db.execute(
            pg_insert(AICreditLedger)
            .values(
                user_id=user_id,
                delta=-delta,
                reason=CreditLedgerReason.refund,
                period=period,
                job_id=job.id,
            )
            .on_conflict_do_nothing(
                index_elements=[AICreditLedger.job_id, AICreditLedger.reason],
                index_where=_JOB_PREDICATE,
            )
            .returning(AICreditLedger.id)
        )
    ).scalar_one_or_none()
    if inserted is not None:
        logger.info("Tour credits refunded: job %s, %d credits, period %s", job.id, -delta, period)
    return inserted is not None


async def grant_tier(
    db: AsyncSession,
    *,
    user_id: int,
    tier: TourTier,
    monthly_grant: int | None,
    admin_id: int,
) -> TourEntitlement:
    """Set the user's tier and grant as an admin, and commit.

    ``monthly_grant`` NULL means the tier default. The tier then no longer
    follows the role. When this period's grant row exists already, the new
    grant applies from the next period.
    """
    if monthly_grant is not None and monthly_grant < 0:
        raise ValueError("monthly_grant must be 0 or more")
    ent = await get_entitlement(db, user_id, lock=True)
    ent.tier = TourTier(tier)
    ent.monthly_grant = monthly_grant
    ent.granted_by = admin_id
    await db.commit()
    await db.refresh(ent)
    logger.info(
        "Tour tier of user %s set to %s (grant %s) by admin %s",
        user_id,
        ent.tier.value,
        monthly_grant,
        admin_id,
    )
    return ent


async def adjust_credits(
    db: AsyncSession,
    *,
    user_id: int,
    delta: int,
    note: str,
    admin_id: int | None,
) -> AICreditLedger:
    """Add an admin adjustment (positive or negative) to the current period, and commit."""
    if delta == 0:
        raise ValueError("delta must not be 0")
    # The lock orders the adjustment with parallel reserves.
    ent = await get_entitlement(db, user_id, lock=True)
    period = current_period()
    await ensure_monthly_grant(db, user_id, ent, period)
    row = AICreditLedger(
        user_id=user_id,
        delta=delta,
        reason=CreditLedgerReason.adjust,
        period=period,
        note=note,
        created_by=admin_id,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    logger.info("Tour credits of user %s adjusted by %d (admin %s)", user_id, delta, admin_id)
    return row
