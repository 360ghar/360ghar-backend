"""Owner-only construction routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.api.api_v1.dependencies.tour_request import TourRequestHeader
from app.core.database import get_db
from app.schemas.tour import PlanModelResponse
from app.schemas.tour_builds import AtlasDraft, Build, BuildReceipt, ParsePlan, Queued, StageRoom
from app.schemas.user import User as UserSchema
from app.services.tour_ai import analyze_floor_plan_ai, builds, parse_plan

router = APIRouter()
Db = Annotated[AsyncSession, Depends(get_db)]
Owner = Annotated[UserSchema, Depends(get_current_active_user)]


@router.post("/{tour_id}/builds", response_model=BuildReceipt, status_code=202)
async def build_tour(
    tour_id: str,
    body: Build,
    db: Db,
    owner: Owner,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
) -> BuildReceipt:
    """Create one build and reserve credits once per key."""
    return await builds.start(db, tour_id, owner.id, body, idempotency_key)


@router.post("/{tour_id}/plan-model/parse", response_model=PlanModelResponse)
async def parse_tour_plan(
    tour_id: str,
    body: ParsePlan,
    db: Db,
    owner: Owner,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"),
    ] = None,
) -> PlanModelResponse:
    """Trace an uploaded drawing or import RoomPlan. Review the result before rendering."""
    return PlanModelResponse.model_validate(
        await parse_plan.parse_now(db, tour_id, owner.id, body, idempotency_key=idempotency_key)
    )


@router.post(
    "/{tour_id}/floor-plans/{floor_plan_id}/analyze", response_model=Queued, status_code=202
)
async def analyze_tour_plan(
    tour_id: str,
    floor_plan_id: str,
    db: Db,
    owner: Owner,
    idempotency_key: TourRequestHeader = None,
) -> Queued:
    """Match labelled rooms to scenes in the existing tour."""
    job = await analyze_floor_plan_ai(
        db, tour_id, floor_plan_id, owner.id, idempotency_key=idempotency_key
    )
    return Queued(job_id=job.id)


@router.post("/{tour_id}/atlas", response_model=BuildReceipt, status_code=202)
async def create_atlas_draft(
    tour_id: str,
    body: AtlasDraft,
    db: Db,
    owner: Owner,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
) -> BuildReceipt:
    """Opt into paid, no-training processing for normal stills. No video or panoramic uploads."""
    from app.models.enums import WorldKind
    from app.services.tour_ai.world_providers import AtlasProvider, WorldBuildRequest

    request = WorldBuildRequest(
        tour_id=tour_id,
        user_id=owner.id,
        source="photos",
        kind=WorldKind.splat,
        input_keys=body.input_keys,
        params={**body.model_dump(exclude={"input_keys"}), "key": idempotency_key},
    )
    world, job = await AtlasProvider().start_build(db, request)
    return BuildReceipt(world_id=world.id, job_id=job.id)


@router.post("/{tour_id}/staging", response_model=Queued, status_code=202)
async def stage_draft_scene(
    tour_id: str,
    body: StageRoom,
    db: Db,
    owner: Owner,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128, pattern=r"^[!-~]+$")],
) -> Queued:
    """Retain the original and create a labelled, buyer-selectable AI edit."""
    from app.services.tour_ai.staging import submit

    return Queued(job_id=await submit(db, tour_id, owner.id, body, idempotency_key))
