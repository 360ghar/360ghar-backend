"""Tours admin API. Mounted at ``/admin/tours``. Every route needs the admin role (403).

- Jobs: every user's tour jobs with filters, attempts, credits, GPU cost and timing.
- Credits: a user's tier and monthly grant, and manual credit adjustments.
- Moderation: the review queue of tours and the flag, approve and reject actions.
  A flagged or rejected tour gives 404 on every public path.

Every user_id query or path value must be 1..PG_INT4_MAX (the INTEGER range of
the user_id columns). Another value gives 422 VALIDATION_ERROR.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_admin
from app.core.constants.limits import PG_INT4_MAX
from app.core.database import get_db
from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    CreditLedgerReason,
    TourModerationStatus,
)
from app.models.tour_credits import AICreditLedger
from app.schemas.pagination import (
    CursorPage,
    CursorParams,
    build_cursor_page,
    keyset_filter,
    keyset_payload,
    keyset_sort_value,
)
from app.schemas.tour_admin import (
    AdminAIJob,
    AdminCreditAdjust,
    AdminEntitlementUpdate,
    AdminTourCreditSummary,
    AdminTourModerationItem,
    AdminTourModerationRequest,
)
from app.schemas.tour_credits import CreditLedgerEntry, TourEntitlementResponse
from app.schemas.user import User as UserSchema
from app.services import tour_credits
from app.services.tour import moderation as moderation_service
from app.services.tour_ai import jobs as job_service

router = APIRouter()

_ADMIN: dict[int | str, dict[str, Any]] = {
    403: {"description": "The caller is not an admin (code ADMIN_REQUIRED)."}
}
_USER_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    **_ADMIN,
    404: {"description": "No such user (code USER_NOT_FOUND)."},
}
# INTEGER bound of the user_id columns: a larger value gives 422, not a DataError (500).
AdminUserId = Annotated[int, Path(gt=0, le=PG_INT4_MAX, description="User id (1..2147483647).")]


@router.get(
    "/jobs",
    response_model=CursorPage[AdminAIJob],
    responses=_ADMIN,
    summary="List tour jobs (admin)",
)
async def list_jobs(
    page: CursorParams = Depends(),
    status_filter: AIJobStatus | None = Query(None, alias="status", description="Job status."),
    job_type: AIJobType | None = Query(None, description="Job type."),
    user_id: int | None = Query(
        None, gt=0, le=PG_INT4_MAX, description="Owner of the job (1..2147483647)."
    ),
    queue: AIJobQueue | None = Query(None, description="cpu or gpu."),
    tour_id: str | None = Query(None, max_length=36, description="Tour of the job."),
    db: AsyncSession = Depends(get_db),
    _admin: UserSchema = Depends(get_current_admin),
):
    """List the tour jobs of every user, newest first.

    Each item has the queue state, attempts, credits, GPU time and cost, and
    queue_wait_s and run_s. The cursor is bound to the filters.
    """
    filters = {
        "status": status_filter,
        "job_type": job_type,
        "user_id": user_id,
        "queue": queue,
        "tour_id": tour_id,
    }
    jobs, next_payload, total = await job_service.list_jobs_admin(
        db,
        status=status_filter,
        job_type=job_type,
        user_id=user_id,
        queue=queue,
        tour_id=tour_id,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
    )
    return build_cursor_page(
        [AdminAIJob.model_validate(job) for job in jobs],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.get(
    "/jobs/{job_id}",
    response_model=AdminAIJob,
    responses={**_ADMIN, 404: {"description": "No such job."}},
    summary="Get a tour job (admin)",
)
async def get_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    _admin: UserSchema = Depends(get_current_admin),
):
    """Get one tour job of any user, with timing, attempts, error and GPU cost."""
    job = await job_service.get_ai_job(db, job_id)
    return AdminAIJob.model_validate(job)


@router.get(
    "/entitlements/{user_id}",
    response_model=AdminTourCreditSummary,
    responses=_USER_NOT_FOUND,
    summary="Get a user's tour credits (admin)",
)
async def get_entitlement(
    user_id: AdminUserId,
    db: AsyncSession = Depends(get_db),
    _admin: UserSchema = Depends(get_current_admin),
):
    """Get a user's tier, monthly grant and credit use in the current UTC month."""
    summary = await tour_credits.get_credit_summary(db, user_id)
    return AdminTourCreditSummary.model_validate(summary)


@router.put(
    "/entitlements/{user_id}",
    response_model=TourEntitlementResponse,
    responses=_USER_NOT_FOUND,
    summary="Set a user's tour tier (admin)",
)
async def put_entitlement(
    user_id: AdminUserId,
    body: AdminEntitlementUpdate,
    db: AsyncSession = Depends(get_db),
    admin: UserSchema = Depends(get_current_admin),
):
    """Set a user's tier and monthly grant. monthly_grant null means the tier default.

    After this call, the tier no longer follows the user's role. The grant of
    the current month is given once: when the user already has it, the new
    grant applies from the next month. To give credits now, use
    POST /credits/{user_id}/adjust.
    """
    entitlement = await tour_credits.grant_tier(
        db,
        user_id=user_id,
        tier=body.tier,
        monthly_grant=body.monthly_grant,
        admin_id=admin.id,
    )
    return TourEntitlementResponse.model_validate(entitlement)


@router.post(
    "/credits/{user_id}/adjust",
    response_model=CreditLedgerEntry,
    status_code=status.HTTP_201_CREATED,
    responses=_USER_NOT_FOUND,
    summary="Adjust a user's tour credits (admin)",
)
async def adjust_credits(
    user_id: AdminUserId,
    body: AdminCreditAdjust,
    db: AsyncSession = Depends(get_db),
    admin: UserSchema = Depends(get_current_admin),
):
    """Add or take away credits in the current UTC month. The note is the reason.

    The balance can go below 0 after a negative adjustment; jobs then get 402
    QUOTA_EXCEEDED until the next month's grant.
    """
    entry = await tour_credits.adjust_credits(
        db, user_id=user_id, delta=body.delta, note=body.note, admin_id=admin.id
    )
    return CreditLedgerEntry.model_validate(entry)


@router.get(
    "/moderation",
    response_model=CursorPage[AdminTourModerationItem],
    responses=_ADMIN,
    summary="List the tour moderation queue (admin)",
)
async def list_moderation(
    page: CursorParams = Depends(),
    status_filter: TourModerationStatus = Query(
        TourModerationStatus.flagged, alias="status", description="Moderation status."
    ),
    db: AsyncSession = Depends(get_db),
    _admin: UserSchema = Depends(get_current_admin),
):
    """List tours (not deleted) with one moderation status, oldest action first.

    The default is the review queue: flagged tours.
    """
    filters = {"status": status_filter}
    tours, next_payload, total = await moderation_service.list_moderation_queue(
        db,
        status=status_filter,
        cursor_payload=page.decoded(filters),
        limit=page.limit,
        with_total=page.include_total,
    )
    return build_cursor_page(
        [AdminTourModerationItem.from_tour(tour) for tour in tours],
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=filters,
    )


@router.post(
    "/{tour_id}/moderation",
    response_model=AdminTourModerationItem,
    responses={
        **_ADMIN,
        404: {"description": "No such tour, or the tour is deleted (TOUR_NOT_FOUND)."},
        422: {"description": "flag and reject need a note."},
    },
    summary="Moderate a tour (admin)",
)
async def moderate_tour(
    tour_id: str,
    body: AdminTourModerationRequest,
    db: AsyncSession = Depends(get_db),
    admin: UserSchema = Depends(get_current_admin),
):
    """Flag, approve or reject a tour.

    flagged and rejected tours give 404 on every public path, and a property
    does not link to them; the owner still sees the tour and its moderation
    state. approved makes the tour public again. The note replaces the earlier
    note.
    """
    tour = await moderation_service.moderate_tour(
        db,
        tour_id,
        body.action,
        body.note,
        admin.id,
        expected_review_revision=body.expected_review_revision,
    )
    return AdminTourModerationItem.from_tour(tour)


@router.get(
    "/credits/{user_id}/ledger", responses=_ADMIN, summary="List tour credit ledger entries"
)
async def list_credit_ledger(
    user_id: AdminUserId,
    page: CursorParams = Depends(),
    period: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    reason: CreditLedgerReason | None = None,
    db: AsyncSession = Depends(get_db),
    _admin: UserSchema = Depends(get_current_admin),
) -> CursorPage[CreditLedgerEntry]:
    """Read posted entries only. This never grants or reserves credits."""
    filters = {"user_id": user_id, "period": period, "reason": reason}
    ledger = AICreditLedger
    stmt = select(ledger).where(ledger.user_id == user_id)
    if period:
        stmt = stmt.where(ledger.period == period)
    if reason:
        stmt = stmt.where(ledger.reason == reason)
    total = (
        await db.scalar(select(func.count()).select_from(stmt.subquery()))
        if page.include_total
        else None
    )
    predicate = keyset_filter(ledger.created_at, ledger.id, page.decoded(filters))
    if predicate is not None:
        stmt = stmt.where(predicate)
    rows = list(
        await db.scalars(
            stmt.order_by(ledger.created_at.desc(), ledger.id.desc()).limit(page.limit + 1)
        )
    )
    cursor = None
    if len(rows) > page.limit:
        rows = rows[: page.limit]
        cursor = keyset_payload(keyset_sort_value(rows[-1].created_at), rows[-1].id)
    return CursorPage[CreditLedgerEntry].model_validate(
        build_cursor_page(
            [CreditLedgerEntry.model_validate(r) for r in rows],
            limit=page.limit,
            next_payload=cursor,
            total=total,
            filters=filters,
        )
    )
