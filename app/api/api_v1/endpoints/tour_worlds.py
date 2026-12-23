"""Tour worlds and plan models (tours v2). Mounted at ``/tours``.

Owner routes. A tour of another user, or a deleted tour, gives 404. Viewers
get the ready worlds of a public tour in the tour detail
(``GET /public/tours/{id}``), not here.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Response, status
from pydantic import AwareDatetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.tour import PlanModelPut, PlanModelResponse, TourWorld, TourWorldCreate
from app.schemas.user import User as UserSchema
from app.services.tour import plan_models as plan_service
from app.services.tour import worlds as world_service

router = APIRouter()

_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {"description": "Not a tour of the caller (code TOUR_NOT_FOUND)."}
}
_PLAN_NOT_FOUND: dict[int | str, dict[str, Any]] = {
    404: {
        "description": "Not a tour of the caller (code TOUR_NOT_FOUND), or the floor has "
        "no plan (code PLAN_MODEL_NOT_FOUND)."
    }
}
_FLOOR_INDEX = Query(0, ge=0, le=200, description="Floor of the plan model (0 = ground).")


@router.get(
    "/{tour_id}/worlds",
    response_model=CursorPage[TourWorld],
    responses=_NOT_FOUND,
    summary="List tour worlds",
)
async def list_tour_worlds(
    tour_id: str,
    page: CursorParams = Depends(),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """List the 3D worlds of the caller's tour, oldest first, in any status."""
    # The cursor is bound to the tour: a cursor of another tour is refused.
    binding = {"tour_id": tour_id}
    items, next_payload, total = await world_service.list_worlds_page(
        db,
        tour_id,
        current_user.id,
        page.decoded(binding),
        page.limit,
        include_total=page.include_total,
    )
    from app.services.tour.delivery import owner_page

    return build_cursor_page(
        await owner_page(
            db, tour_id, current_user.id, [TourWorld.model_validate(world) for world in items]
        ),
        limit=page.limit,
        next_payload=next_payload,
        total=total,
        filters=binding,
    )


@router.post(
    "/{tour_id}/worlds",
    response_model=TourWorld,
    status_code=status.HTTP_201_CREATED,
    responses={
        **_NOT_FOUND,
        409: {"description": "The tour has the most worlds it can have (WORLD_LIMIT_REACHED)."},
        422: {
            "description": "Invalid body, or the URL points into the storage of another tour "
            "(WORLD_URL_NOT_ALLOWED)."
        },
    },
    summary="Add a tour world",
)
async def create_tour_world(
    tour_id: str,
    body: TourWorldCreate,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """Add a 3D world file (https URL) to the caller's tour.

    Send the provenance of a ready file. Only a build job can create a pending world.
    A ready world lets the tour be published without a scene.
    """
    world = await world_service.create_world(db, tour_id, current_user.id, body)
    return TourWorld.model_validate(world)


@router.delete(
    "/{tour_id}/worlds/{world_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses={404: {"description": "No such world in the caller's tour (WORLD_NOT_FOUND)."}},
    summary="Delete a tour world",
)
async def delete_tour_world(
    tour_id: str,
    world_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
) -> Response:
    """Delete a world of the caller's tour. A build job that still runs is cancelled."""
    await world_service.delete_world(db, tour_id, world_id, current_user.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{tour_id}/plan-model",
    response_model=PlanModelResponse,
    responses=_PLAN_NOT_FOUND,
    summary="Get the plan model of a floor",
)
async def get_plan_model(
    tour_id: str,
    floor_index: int = _FLOOR_INDEX,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """Get the metric plan (walls, openings, rooms in metres) of one floor."""
    plan = await plan_service.get_plan_model(db, tour_id, current_user.id, floor_index)
    return PlanModelResponse.model_validate(plan)


@router.put(
    "/{tour_id}/plan-model",
    response_model=PlanModelResponse,
    responses={
        **_NOT_FOUND,
        422: {
            "description": "Invalid plan, or floor_plan_id is not a floor plan of this tour "
            "(FLOOR_PLAN_NOT_IN_TOUR)."
        },
    },
    summary="Store the plan model of a floor",
)
async def put_plan_model(
    tour_id: str,
    body: PlanModelPut,
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """Insert or replace the plan of one floor. The stored plan is unverified.

    A plan that an AI made stays estimated until a person confirms it with
    POST /plan-model/confirm. A new PUT clears an earlier confirm.
    """
    plan = await plan_service.put_plan_model(db, tour_id, current_user.id, body)
    return PlanModelResponse.model_validate(plan)


@router.post(
    "/{tour_id}/plan-model/confirm",
    response_model=PlanModelResponse,
    responses={
        **_PLAN_NOT_FOUND,
        409: {"description": "The plan has changed since review (PLAN_MODEL_CHANGED)."},
    },
    summary="Confirm the plan model of a floor",
)
async def confirm_plan_model(
    tour_id: str,
    floor_index: int = _FLOOR_INDEX,
    expected_updated_at: AwareDatetime | None = Query(
        None, description="Exact updated_at of the reviewed plan, including its UTC offset."
    ),
    idempotency_key: str | None = Header(
        None, alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[!-~]+$"
    ),
    db: AsyncSession = Depends(get_db),
    current_user: UserSchema = Depends(get_current_active_user),
):
    """Mark the plan of one floor as checked by the caller (verified = true)."""
    plan = await plan_service.confirm_plan_model(
        db,
        tour_id,
        current_user.id,
        floor_index,
        expected_updated_at=expected_updated_at,
        idempotency_key=idempotency_key,
    )
    return PlanModelResponse.model_validate(plan)
