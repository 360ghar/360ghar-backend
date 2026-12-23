from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user, get_current_admin
from app.core.database import get_db
from app.models.users import User
from app.schemas.customer import CustomerAction, CustomerId, Touch
from app.services import customer as service


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(private)])
admin = APIRouter(dependencies=[Depends(get_current_admin)])


@router.post("/events", status_code=204)
async def track_touch(
    event: Touch, user: User = Depends(get_current_active_user), db: AsyncSession = Depends(get_db)
):
    await service.track(db, user.id, event)


@admin.get("/access")
async def customer_access(user: User = Depends(get_current_admin)) -> dict:
    return service.access(user.id)


@admin.get("/overview")
async def customer_overview(
    days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)
) -> dict:
    return await service.overview(db, days)


@admin.get("/reports")
async def customer_reports(
    days: int = Query(30, ge=1, le=365), db: AsyncSession = Depends(get_db)
) -> dict:
    return await service.report(db, days)


@admin.get("/directory")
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
    return await service.directory(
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


@admin.get("/activity")
async def customer_activity(
    uid: CustomerId | None = None,
    product: str = "",
    kind: str = "",
    days: int = Query(0, ge=0, le=365),
    offset: int = Query(0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await service.timeline(db, uid, product, kind, days, offset)


@admin.get("/audit")
async def customer_audit(
    uid: CustomerId | None = None,
    offset: int = Query(0, ge=0, le=1000000),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    return await service.audit(db, uid, offset)


@admin.get("/profile/{uid}")
async def customer_profile(uid: CustomerId, db: AsyncSession = Depends(get_db)) -> dict:
    return await service.profile(db, uid)


@admin.post("/brief/{uid}")
async def customer_brief(
    uid: CustomerId, user: User = Depends(get_current_admin), db: AsyncSession = Depends(get_db)
) -> dict:
    service.require_permission(user.id, "Brief")
    return await service.brief(db, uid)


@admin.post("/actions")
async def customer_action(
    action: CustomerAction,
    user: User = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await service.act(db, user.id, action)


router.include_router(admin)
