from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.api.api_v1.endpoints.customer import encode_read, private
from app.core.database import get_db
from app.models.users import User
from app.schemas import customer_reads as reads
from app.schemas.operations import Operation
from app.services import operations

router = APIRouter(dependencies=[Depends(private)])


@router.get("/{section}", response_model=reads.OperationsRead)
async def read_operations(
    section: str,
    user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
    q: str = Query("", max_length=100),
    city: str = "",
    agent: int | None = Query(None, ge=1, le=9223372036854775807),
    product: str = "",
    state: str = "",
    source: str = "",
    platform: str = "",
    start: date | None = None,
    end: date | None = None,
    target: int | None = Query(None, ge=1, le=9223372036854775807),
    offset: int = Query(0, ge=0, le=1000000),
    limit: int = Query(25, ge=1, le=100),
) -> dict:
    return encode_read(
        await operations.read(
            db,
            user,
            section,
            {
                "q": q,
                "city": city,
                "agent": agent,
                "product": product,
                "state": state,
                "source": source,
                "platform": platform,
                "start": start,
                "end": end,
                "target": target,
                "offset": offset,
                "limit": limit,
            },
        )
    )


@router.post("", response_model=reads.OperationsResult)
async def change_operations(
    body: Operation,
    user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return encode_read(await operations.change(db, user, body))
