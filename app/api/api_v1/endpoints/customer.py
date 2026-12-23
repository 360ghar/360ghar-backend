from __future__ import annotations

from typing import TypeVar, cast

from fastapi import APIRouter, Depends, Query, Response
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user, get_current_admin
from app.core.database import get_db
from app.models.users import User
from app.schemas import customer_reads as reads
from app.schemas.customer import CustomerAction, CustomerId, Touch
from app.services import customer as service

T = TypeVar("T", dict, list[dict])


def encode_read(value: T) -> T:
    """Normalize SQL date and decimal values before validating the JSON projections."""
    return cast(T, jsonable_encoder(value))


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(private)])
admin = APIRouter(dependencies=[Depends(get_current_admin)])


@router.post("/events", status_code=204)
async def track_touch(
    event: Touch, user: User = Depends(get_current_active_user), db: AsyncSession = Depends(get_db)
):
    await service.track(db, user.id, event)


@admin.get("/access", response_model=reads.CustomerAccess)
async def customer_access(user: User = Depends(get_current_admin)) -> dict:
    return service.access(user.id)


@admin.get("/overview", response_model=reads.CustomerOverview)
async def customer_overview(
    days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)
) -> dict:
    return encode_read(await service.overview(db, days))


@admin.get(
    "/reports",
    response_model=dict[str, list[dict[str, str | float | None]]],
)
async def customer_reports(
    days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)
) -> dict:
    return encode_read(await service.report(db, days))


@admin.get("/directory", response_model=list[reads.DirectoryCustomer])
async def customer_directory(
    q: str = Query("", max_length=100),
    queue: str = "",
    stage: str = "",
    sort: str = "score",
    offset: int = Query(0, ge=0, le=1000000),
    source: str = "",
    platform: str = "",
    city: str = "",
    intent: str = "",
    campaign: str = "",
    agent: str = "",
    verified: bool | None = None,
    onboarded: bool | None = None,
    active: bool | None = None,
    joined_days: int | None = Query(None, ge=1, le=3650),
    budget: int | None = Query(None, ge=0, le=10**12),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return encode_read(
        await service.directory(
            db,
            q,
            queue,
            stage,
            sort,
            offset,
            source=source,
            platform=platform,
            city=city,
            intent=intent,
            campaign=campaign,
            agent=agent,
            verified=verified,
            active=active,
            onboarded=onboarded,
            joined_days=joined_days,
            budget=budget,
        )
    )


@admin.get("/activity", response_model=list[reads.CustomerActivity])
async def customer_activity(
    uid: CustomerId | None = None,
    product: str = "",
    kind: str = "",
    days: int = Query(0, ge=0, le=365),
    offset: int = Query(0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return encode_read(await service.timeline(db, uid, product, kind, days, offset))


@admin.get("/audit", response_model=list[reads.CustomerChange])
async def customer_audit(
    uid: CustomerId | None = None,
    offset: int = Query(0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return encode_read(await service.audit(db, uid, offset))


@admin.get("/profile/{uid}", response_model=reads.CustomerProfile)
async def customer_profile(uid: CustomerId, db: AsyncSession = Depends(get_db)) -> dict:
    return encode_read(await service.profile(db, uid))


@admin.post("/brief/{uid}", response_model=reads.CustomerSummary)
async def customer_brief(
    uid: CustomerId, user: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)
) -> dict:
    service.require_permission(user.id, "Brief")
    return encode_read(await service.brief(db, uid))


@admin.post("/actions", response_model=reads.CustomerActionResult)
async def customer_action(
    action: CustomerAction,
    user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return encode_read(await service.act(db, user.id, action))


router.include_router(admin)
