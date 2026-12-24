"""Plan models: the metric plan (walls, openings, rooms in metres) of one tour floor.

One row per (tour, floor_index). A PUT stores the plan as unverified, also
when the floor had a confirmed plan before: a person confirms AI geometry, so
any new plan needs a new confirm (``confirm_plan_model``). Owner only; a tour
of another user is 404.

The plan JSON keeps the wire key ``schema`` (``PlanModelData`` dumps by alias).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, NotFoundException, ValidationException
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import PlanSource
from app.models.tour_v2 import PlanModel
from app.models.tours import FloorPlan
from app.schemas.tour import PlanModelPut, PlanModelResponse
from app.schemas.tour_assets import PlanModelData
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.publication import invalidate_media
from app.services.tour.request_keys import identify_request

logger = get_logger(__name__)


def _plan_not_found() -> NotFoundException:
    return NotFoundException(detail="Plan model not found", error_code="PLAN_MODEL_NOT_FOUND")


async def _load(
    db: AsyncSession, tour_id: str, floor_index: int, *, lock: bool = False
) -> PlanModel:
    query = (
        select(PlanModel)
        .where(PlanModel.tour_id == tour_id, PlanModel.floor_index == floor_index)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update()
    plan = (await db.execute(query)).scalar_one_or_none()
    if plan is None:
        raise _plan_not_found()
    return plan


async def get_plan_model(
    db: AsyncSession, tour_id: str, user_id: int, floor_index: int = 0
) -> PlanModel:
    """The plan model of one floor of the caller's tour. 404 ``PLAN_MODEL_NOT_FOUND``."""
    await get_owned_live_tour(db, tour_id, user_id)
    return await _load(db, tour_id, floor_index)


async def put_plan_model(
    db: AsyncSession, tour_id: str, user_id: int, data: PlanModelPut, *, commit: bool = True
) -> PlanModel:
    """Insert or replace the plan of one floor as unverified, and commit.

    ``floor_plan_id`` must name a floor plan of the same tour, else 422
    ``FLOOR_PLAN_NOT_IN_TOUR``.
    """
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    if "expected_updated_at" in data.model_fields_set:
        # Lock the parent first, including creates where there is no child row
        # to lock yet. All writes and confirmation share this ordering.
        previous = await db.scalar(
            select(PlanModel.updated_at)
            .where(PlanModel.tour_id == tour_id, PlanModel.floor_index == data.floor_index)
            .with_for_update()
        )
        if previous != data.expected_updated_at:
            raise ConflictException(
                detail="Reload the latest plan before saving.", error_code="PLAN_MODEL_CHANGED"
            )
    if data.floor_plan_id is not None:
        plan_tour = (
            await db.execute(select(FloorPlan.tour_id).where(FloorPlan.id == data.floor_plan_id))
        ).scalar_one_or_none()
        if plan_tour != tour_id:
            raise ValidationException(
                detail="floor_plan_id must name a floor plan of this tour.",
                error_code="FLOOR_PLAN_NOT_IN_TOUR",
                details={"floor_plan_id": data.floor_plan_id},
            )

    from app.services.tour_ai.metric_plan import validate_layout

    try:
        validate_layout(data.plan)
    except ValueError as exc:
        raise ValidationException(detail=str(exc), error_code="PLAN_GEOMETRY_INVALID") from exc
    await invalidate_media(db, tour_id)
    plan_json = data.plan.model_dump(mode="json")
    changes = {
        "floor_plan_id": data.floor_plan_id,
        "source": data.source,
        "plan": plan_json,
        "verified": False,
        "verified_by": None,
        "verified_at": None,
    }
    await db.execute(
        pg_insert(PlanModel)
        .values(id=str(uuid4()), tour_id=tour_id, floor_index=data.floor_index, **changes)
        .on_conflict_do_update(
            constraint="uq_plan_models_tour_floor",
            # ON CONFLICT does not run the Python onupdate of updated_at.
            set_={**changes, "updated_at": func.clock_timestamp()},
        )
    )
    # Capture our own revision while the parent is still locked. Re-reading
    # after commit could return a different editor's write.
    saved = await _load(db, tour_id, data.floor_index)
    if commit:
        await db.commit()
    logger.info("Plan model of tour %s floor %s stored", tour_id, data.floor_index)
    return saved


class _Confirmation(BaseModel):
    floor_index: int
    expected_updated_at: datetime | None


def _confirmation_revision(plan: PlanModel) -> str:
    # resource_id is varchar(36). Bind the actual saved revision, including
    # verified_at, so replacing the contents in a single transaction is detectable.
    snapshot = PlanModelResponse.model_validate(plan).model_dump(mode="json")
    # Rows written before editable furniture shipped omitted this optional
    # field. Preserve the exact bytes of their pre-deployment receipts.
    if "furniture" not in plan.plan:
        snapshot["plan"].pop("furniture", None)
    return sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()[:36]


async def confirm_plan_model(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    floor_index: int = 0,
    *,
    expected_updated_at: datetime | None = None,
    idempotency_key: str | None = None,
) -> PlanModel:
    """Mark the plan of one floor as verified by the caller, and commit."""
    identity = await identify_request(
        db,
        user_id,
        f"plan-confirm/{tour_id}",
        idempotency_key,
        _Confirmation(
            floor_index=floor_index,
            expected_updated_at=expected_updated_at.astimezone(UTC)
            if expected_updated_at
            else None,
        ),
    )
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    try:
        plan = await _load(db, tour_id, floor_index, lock=True)
    except NotFoundException:
        if not identity.resource_id:
            raise
        raise ConflictException(
            detail="This plan has been removed.", error_code="PLAN_MODEL_CHANGED"
        ) from None
    if identity.resource_id:
        if (
            plan.verified
            and plan.verified_by == user_id
            and identity.resource_id == _confirmation_revision(plan)
        ):
            return plan
        raise ConflictException(
            detail="This plan has changed since confirmation.", error_code="PLAN_MODEL_CHANGED"
        )
    if expected_updated_at is not None and plan.updated_at != expected_updated_at:
        raise ConflictException(
            detail="The plan has changed. Review the latest plan before confirming.",
            error_code="PLAN_MODEL_CHANGED",
        )
    if not plan.verified:
        await invalidate_media(db, tour_id)
        plan.verified = True
        plan.verified_by = user_id
        plan.verified_at = utc_now()
        plan.updated_at = plan.verified_at
        await db.flush()
        await db.refresh(plan)
    if identity.row is not None:
        identity.bind(db, _confirmation_revision(plan))
    await db.commit()
    logger.info("Plan model of tour %s floor %s confirmed by %s", tour_id, floor_index, user_id)
    return plan


__all__ = ["confirm_plan_model", "get_plan_model", "put_plan_model"]


async def upsert_estimated_plan_model(
    db: AsyncSession,
    tour_id: str,
    plan: PlanModelData,
) -> Literal["written", "kept_verified", "kept_other_source"]:
    """Write only a new estimate or replace another unconfirmed panorama estimate.

    Test the conflict row in the upsert itself. A concurrent plan confirmation
    or import that took the row lock before this worker takes precedence.
    """
    value = plan.model_dump(mode="json")
    result = await db.scalar(
        pg_insert(PlanModel)
        .values(
            id=str(uuid4()),
            tour_id=tour_id,
            floor_index=0,
            source=PlanSource.panoramas,
            plan=value,
            verified=False,
        )
        .on_conflict_do_update(
            constraint="uq_plan_models_tour_floor",
            set_={"plan": value, "updated_at": func.clock_timestamp()},
            where=PlanModel.verified.is_(False) & (PlanModel.source == PlanSource.panoramas),
        )
        .returning(PlanModel.id)
    )
    if result:
        # Assembly holds the tour lock. Revoke only when a revision was written.
        await invalidate_media(db, tour_id)
        return "written"
    existing = await _load(db, tour_id, 0, lock=True)
    return "kept_verified" if existing.verified else "kept_other_source"
