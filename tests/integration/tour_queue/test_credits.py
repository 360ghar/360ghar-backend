"""Tour credits on the job queue: lazy grant, reserve on enqueue, refund on a final failure or cancel.

These tests use real commits (``committed_session_factory``): the reserve
locks the entitlement row, and parallel reserves need two transactions.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time
from sqlalchemy import delete, func, select, update

from app.core.exceptions import QuotaExceededError
from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    AuthMethod,
    CreditLedgerReason,
    TourTier,
    UserRole,
)
from app.models.tour_credits import AICreditLedger, TourEntitlement
from app.models.tours import AIJob
from app.models.users import User
from app.services.tour_ai.jobs import (
    cancel_ai_job,
    claim_next_job,
    create_ai_job,
    enqueue_job,
    fail_job,
    recover_expired_leases,
    update_job_status,
)
from app.services.tour_credits import (
    adjust_credits,
    current_period,
    get_credit_summary,
    get_entitlement,
    grant_tier,
    refund_job_credits,
)

ALL_QUEUES = (AIJobQueue.cpu, AIJobQueue.gpu)


async def _ledger(factory, user_id: int, **filters) -> list[AICreditLedger]:
    async with factory() as db:
        query = select(AICreditLedger).where(AICreditLedger.user_id == user_id)
        for name, value in filters.items():
            query = query.where(getattr(AICreditLedger, name) == value)
        return list((await db.execute(query.order_by(AICreditLedger.id))).scalars().all())


async def _summary(factory, user_id: int):
    async with factory() as db:
        return await get_credit_summary(db, user_id)


async def _enqueue(
    factory, user_id: int, job_type=AIJobType.generate_description, **kwargs
) -> AIJob:
    async with factory() as db:
        return await enqueue_job(db, user_id=user_id, job_type=job_type, payload={"x": 1}, **kwargs)


async def _set_grant(factory, user_id: int, monthly_grant: int) -> None:
    """Commit an entitlement with a fixed monthly grant and no admin (the tier follows the role)."""
    async with factory() as db:
        db.add(TourEntitlement(user_id=user_id, tier=TourTier.free, monthly_grant=monthly_grant))
        await db.commit()


async def _claim(factory, worker_id: str = "worker-a"):
    async with factory() as db:
        return await claim_next_job(db, queues=ALL_QUEUES, worker_id=worker_id, lease_s=120)


async def _jobs_of(factory, user_id: int) -> list[AIJob]:
    async with factory() as db:
        return list(
            (await db.execute(select(AIJob).where(AIJob.user_id == user_id))).scalars().all()
        )


@pytest.fixture
async def make_user(committed_session_factory, test_engine):
    """Create committed users with a given role. Teardown deletes them (the ledger cascades)."""
    created: list[int] = []

    async def _make(role: UserRole) -> User:
        marker = uuid.uuid4()
        async with committed_session_factory() as db:
            user = User(
                supabase_user_id=str(marker),
                email=f"credits_{marker.hex[:12]}@example.com",
                phone=f"+918{marker.int % 10**9:09d}",
                full_name=f"Credits {role.value}",
                role=role.value,
                is_active=True,
                is_verified=True,
                email_verified=True,
                phone_verified=True,
                last_auth_method=AuthMethod.email_password.value,
                preferences={},
                notification_settings={},
                privacy_settings={},
            )
            db.add(user)
            await db.commit()
            await db.refresh(user)
        created.append(user.id)
        return user

    yield _make
    async with test_engine.begin() as conn:
        for user_id in created:
            await conn.execute(delete(AIJob).where(AIJob.user_id == user_id))
            await conn.execute(delete(User).where(User.id == user_id))


async def test_monthly_grant_inserted_once(committed_session_factory, committed_user):
    first = await _summary(committed_session_factory, committed_user.id)
    second = await _summary(committed_session_factory, committed_user.id)

    grants = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.monthly_grant
    )
    assert len(grants) == 1
    assert grants[0].delta == 30 and grants[0].period == current_period()
    for summary in (first, second):
        assert summary.tier is TourTier.free
        assert summary.monthly_grant == 30
        assert summary.balance == 30
        assert (summary.used, summary.refunded, summary.adjusted) == (0, 0, 0)
        assert summary.period == current_period()
        assert summary.granted_by is None
    # The entitlement row exists after the read (lazy insert, committed).
    async with committed_session_factory() as db:
        ent = await db.get(TourEntitlement, committed_user.id)
        assert ent is not None and ent.tier is TourTier.free


async def test_reserve_debits_and_sets_cost(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)

    assert job.cost_credits == 5
    reserves = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.reserve
    )
    assert [(row.delta, row.job_id, row.period) for row in reserves] == [
        (-5, job.id, current_period())
    ]
    summary = await _summary(committed_session_factory, committed_user.id)
    assert (summary.balance, summary.used) == (25, 5)


async def test_no_reserve_without_charge_or_cost(committed_session_factory, committed_user):
    free_job = await _enqueue(
        committed_session_factory, committed_user.id, AIJobType.generate_tour, charge=False
    )
    zero_cost = await _enqueue(committed_session_factory, committed_user.id, AIJobType.pano_derive)

    assert (free_job.cost_credits, zero_cost.cost_credits) == (0, 0)
    rows = await _ledger(committed_session_factory, committed_user.id)
    assert all(row.job_id is None for row in rows)


async def test_quota_exceeded_leaves_no_job_and_names_the_numbers(
    committed_session_factory, committed_user
):
    await _set_grant(committed_session_factory, committed_user.id, 3)

    with pytest.raises(QuotaExceededError) as exc:
        await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)

    error = exc.value
    assert error.status_code == 402 and error.error_code == "QUOTA_EXCEEDED"
    period = current_period()
    reset = (datetime.strptime(period, "%Y-%m").replace(tzinfo=UTC) + timedelta(days=32)).replace(
        day=1
    )
    assert error.details == {
        "reason": "insufficient_credits",
        "job_type": "spatial_connect",
        "cost": 5,
        "balance": 3,
        "tier": "free",
        "monthly_grant": 3,
        "period": period,
        "resets_at": reset.isoformat().replace("+00:00", "Z"),
    }
    assert error.detail == (
        f"Not enough tour credits for spatial_connect: needs 5, balance 3. "
        f"Credits reset on {reset.date().isoformat()}."
    )
    assert await _jobs_of(committed_session_factory, committed_user.id) == []
    assert (
        await _ledger(
            committed_session_factory, committed_user.id, reason=CreditLedgerReason.reserve
        )
        == []
    )


async def test_quota_failure_rolls_back_the_callers_pending_rows(
    committed_session_factory, committed_user
):
    """enqueue_job commits the caller's pending rows with the job; a 402 drops them too."""
    from app.models.enums import TourStatus, TourVisibility
    from app.models.tours import Tour

    await _set_grant(committed_session_factory, committed_user.id, 3)
    tour_id = str(uuid.uuid4())
    async with committed_session_factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=committed_user.id,
                title="Draft",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
            )
        )
        await db.flush()
        with pytest.raises(QuotaExceededError):
            await enqueue_job(
                db,
                user_id=committed_user.id,
                job_type=AIJobType.generate_tour,
                tour_id=tour_id,
                payload={"tour_id": tour_id},
            )
    async with committed_session_factory() as db:
        assert await db.get(Tour, tour_id) is None


async def test_parallel_reserves_respect_balance(committed_session_factory, committed_user):
    await _set_grant(committed_session_factory, committed_user.id, 10)
    # Commit the period's grant row first. Otherwise the second transaction waits on
    # the unique index of that row, which hides a missing entitlement lock.
    assert (await _summary(committed_session_factory, committed_user.id)).balance == 10

    results = await asyncio.gather(
        _enqueue(committed_session_factory, committed_user.id, AIJobType.generate_tour),
        _enqueue(committed_session_factory, committed_user.id, AIJobType.generate_tour),
        return_exceptions=True,
    )

    jobs = [r for r in results if isinstance(r, AIJob)]
    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(jobs) == 1 and len(errors) == 1
    assert isinstance(errors[0], QuotaExceededError)
    assert errors[0].details["balance"] == 0
    stored = await _jobs_of(committed_session_factory, committed_user.id)
    assert [job.id for job in stored] == [jobs[0].id]
    reserves = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.reserve
    )
    assert [(row.job_id, row.delta) for row in reserves] == [(jobs[0].id, -10)]
    assert (await _summary(committed_session_factory, committed_user.id)).balance == 0


async def test_final_failure_refunds_once(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)
    await _claim(committed_session_factory)

    async with committed_session_factory() as db:
        assert await fail_job(db, job.id, "worker-a", "boom", retryable=False) is not None
    async with committed_session_factory() as db:
        assert await fail_job(db, job.id, "worker-a", "boom again", retryable=False) is None
    # A direct second refund call is a no-op as well.
    async with committed_session_factory() as db:
        stored = await db.get(AIJob, job.id)
        assert await refund_job_credits(db, stored) is False
        await db.commit()

    refunds = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
    )
    assert [(row.job_id, row.delta, row.period) for row in refunds] == [
        (job.id, 5, current_period())
    ]
    summary = await _summary(committed_session_factory, committed_user.id)
    assert (summary.balance, summary.used, summary.refunded) == (30, 5, 5)


async def test_retry_does_not_refund(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)
    await _claim(committed_session_factory)

    async with committed_session_factory() as db:
        retried = await fail_job(db, job.id, "worker-a", "flaky", retryable=True)
    assert retried is not None and retried.status == AIJobStatus.pending.value

    assert (
        await _ledger(
            committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
        )
        == []
    )
    assert (await _summary(committed_session_factory, committed_user.id)).balance == 25


async def test_expired_lease_on_last_attempt_refunds_once(
    committed_session_factory, committed_user
):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)
    async with committed_session_factory() as db:
        await db.execute(update(AIJob).where(AIJob.id == job.id).values(max_attempts=1))
        await db.commit()
    await _claim(committed_session_factory)
    async with committed_session_factory() as db:
        await db.execute(
            update(AIJob)
            .where(AIJob.id == job.id)
            .values(lease_until=func.now() - timedelta(seconds=5))
        )
        await db.commit()

    for _ in range(2):
        async with committed_session_factory() as db:
            await recover_expired_leases(db)

    async with committed_session_factory() as db:
        assert (await db.get(AIJob, job.id)).status == AIJobStatus.failed.value
    refunds = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
    )
    assert [(row.job_id, row.delta) for row in refunds] == [(job.id, 5)]


async def test_runner_failed_status_refunds(committed_session_factory, committed_user):
    """The runners end a job with update_job_status(..., "failed"); that path refunds too."""
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)

    async with committed_session_factory() as db:
        await update_job_status(db, job.id, "failed", error_message="provider down")

    refunds = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
    )
    assert [(row.job_id, row.delta) for row in refunds] == [(job.id, 5)]


async def test_completed_job_keeps_the_charge(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.spatial_connect)

    async with committed_session_factory() as db:
        await update_job_status(db, job.id, "completed", progress=100)

    assert (
        await _ledger(
            committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
        )
        == []
    )
    assert (await _summary(committed_session_factory, committed_user.id)).balance == 25


async def test_no_refund_without_reserve(committed_session_factory, committed_user, monkeypatch):
    from app.config import settings

    free_job = await _enqueue(
        committed_session_factory, committed_user.id, AIJobType.generate_tour, charge=False
    )
    await _claim(committed_session_factory)
    async with committed_session_factory() as db:
        assert await fail_job(db, free_job.id, "worker-a", "boom", retryable=False) is not None

    # A legacy row (no payload, written before the queue) has no reserve row either.
    async with committed_session_factory() as db:
        legacy = await create_ai_job(db, committed_user.id, AIJobType.generate_tour)
    monkeypatch.setattr(settings, "JOB_STALE_PROCESSING_S", 0)
    async with committed_session_factory() as db:
        await db.execute(
            update(AIJob)
            .where(AIJob.id == legacy.id)
            .values(updated_at=func.now() - timedelta(seconds=5))
        )
        await db.commit()
    async with committed_session_factory() as db:
        await recover_expired_leases(db)
    async with committed_session_factory() as db:
        assert (await db.get(AIJob, legacy.id)).status == AIJobStatus.failed.value

    async with committed_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(AICreditLedger).where(
                        AICreditLedger.job_id.in_([free_job.id, legacy.id])
                    )
                )
            )
            .scalars()
            .all()
        )
    assert rows == []


async def test_cancel_refunds(committed_session_factory, committed_user):
    job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.generate_tour)

    async with committed_session_factory() as db:
        assert await cancel_ai_job(db, job.id, committed_user.id) is True
    async with committed_session_factory() as db:
        assert await cancel_ai_job(db, job.id, committed_user.id) is False

    refunds = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
    )
    assert [(row.job_id, row.delta) for row in refunds] == [(job.id, 10)]
    assert (await _summary(committed_session_factory, committed_user.id)).balance == 30


async def test_refund_uses_reserve_period(committed_session_factory, committed_user):
    with freeze_time("2026-12-31 23:59:00", real_asyncio=True):
        job = await _enqueue(committed_session_factory, committed_user.id, AIJobType.generate_tour)

    with freeze_time("2027-01-01 00:01:00", real_asyncio=True):
        async with committed_session_factory() as db:
            await update_job_status(db, job.id, "failed", error_message="boom")
        january = await _summary(committed_session_factory, committed_user.id)

    refunds = await _ledger(
        committed_session_factory, committed_user.id, reason=CreditLedgerReason.refund
    )
    assert [(row.period, row.delta) for row in refunds] == [("2026-12", 10)]
    # December: grant 30, reserve −10, refund +10. January starts again at the grant.
    by_period: dict[str, int] = {}
    for row in await _ledger(committed_session_factory, committed_user.id):
        by_period[row.period] = by_period.get(row.period, 0) + row.delta
    assert by_period == {"2026-12": 30, "2027-01": 30}
    assert (january.period, january.balance, january.refunded) == ("2027-01", 30, 0)
    assert january.resets_at == datetime(2027, 2, 1, tzinfo=UTC)


async def test_entitlement_follows_role_until_an_admin_grants(committed_session_factory, make_user):
    agent = await make_user(UserRole.agent)
    admin = await make_user(UserRole.admin)

    agent_summary = await _summary(committed_session_factory, agent.id)
    admin_summary = await _summary(committed_session_factory, admin.id)
    assert (agent_summary.tier, agent_summary.monthly_grant) == (TourTier.agent, 200)
    assert (admin_summary.tier, admin_summary.monthly_grant) == (TourTier.team, 10000)

    # A role change moves the tier while no admin set it.
    async with committed_session_factory() as db:
        await db.execute(update(User).where(User.id == agent.id).values(role=UserRole.user.value))
        await db.commit()
    async with committed_session_factory() as db:
        ent = await get_entitlement(db, agent.id)
        assert ent.tier is TourTier.free
        await db.commit()


async def test_admin_grant_overrides_role(committed_session_factory, committed_user, make_user):
    admin = await make_user(UserRole.admin)

    async with committed_session_factory() as db:
        ent = await grant_tier(
            db,
            user_id=committed_user.id,
            tier=TourTier.builder,
            monthly_grant=None,
            admin_id=admin.id,
        )
    assert (ent.tier, ent.monthly_grant, ent.granted_by) == (TourTier.builder, None, admin.id)

    summary = await _summary(committed_session_factory, committed_user.id)
    assert (summary.tier, summary.monthly_grant, summary.balance) == (TourTier.builder, 1000, 1000)
    assert summary.granted_by == admin.id

    # The role stays "user", but the admin tier wins.
    async with committed_session_factory() as db:
        ent = await get_entitlement(db, committed_user.id)
        assert ent.tier is TourTier.builder
        await db.commit()

    async with committed_session_factory() as db:
        ent = await grant_tier(
            db, user_id=committed_user.id, tier=TourTier.team, monthly_grant=50, admin_id=admin.id
        )
    assert (ent.tier, ent.monthly_grant) == (TourTier.team, 50)
    # The period's grant row stays as it was; the new grant applies from the next period.
    summary = await _summary(committed_session_factory, committed_user.id)
    assert (summary.tier, summary.monthly_grant, summary.balance) == (TourTier.team, 50, 1000)


async def test_adjust_credits_writes_a_ledger_row(
    committed_session_factory, committed_user, make_user
):
    admin = await make_user(UserRole.admin)

    async with committed_session_factory() as db:
        row = await adjust_credits(
            db, user_id=committed_user.id, delta=-12, note="refund of a bad job", admin_id=admin.id
        )
    assert (row.delta, row.reason, row.period, row.created_by, row.note) == (
        -12,
        CreditLedgerReason.adjust,
        current_period(),
        admin.id,
        "refund of a bad job",
    )
    summary = await _summary(committed_session_factory, committed_user.id)
    assert (summary.balance, summary.adjusted) == (18, -12)

    async with committed_session_factory() as db:
        with pytest.raises(ValueError):
            await adjust_credits(db, user_id=committed_user.id, delta=0, note="none", admin_id=None)
