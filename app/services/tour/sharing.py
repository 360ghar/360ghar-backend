"""Recipient links and attribution. Serialize revoke and open against publication."""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, TourNotFoundException
from app.core.utils import utc_now
from app.models.tours import Tour, TourShareLink, TourShareOpen
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.publication import live


async def create(db: AsyncSession, tour_id: str, user_id: int, request_id: str) -> TourShareLink:
    tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)
    if not live(tour):
        raise ConflictException(detail="Publish the tour first.", error_code="TOUR_NOT_PUBLISHED")
    link = await db.scalar(
        select(TourShareLink).where(
            TourShareLink.tour_id == tour_id, TourShareLink.request_id == request_id
        )
    )
    if link:
        return link
    link = TourShareLink(tour_id=tour_id, request_id=request_id, code=secrets.token_urlsafe(24))
    db.add(link)
    await db.commit()
    await db.refresh(link)
    return link


async def revoke(db: AsyncSession, tour_id: str, user_id: int, link_id: str) -> None:
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    link = await db.scalar(
        select(TourShareLink)
        .where(TourShareLink.id == link_id, TourShareLink.tour_id == tour_id)
        .with_for_update()
    )
    if not link:
        raise TourNotFoundException()
    if not link.revoked_at:
        link.revoked_at = utc_now()
    await db.commit()


def count_opens():
    return (
        select(func.count())
        .select_from(TourShareOpen)
        .where(TourShareOpen.link_id == TourShareLink.id)
        .scalar_subquery()
    )


async def links(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    cursor: dict[str, Any],
    limit: int,
    include_total: bool,
):
    await get_owned_live_tour(db, tour_id, user_id)
    stmt = select(TourShareLink, count_opens()).where(TourShareLink.tour_id == tour_id)
    total = (
        await db.scalar(select(func.count()).select_from(stmt.subquery()))
        if include_total
        else None
    )
    predicate = keyset_filter(TourShareLink.created_at, TourShareLink.id, cursor, descending=True)
    if predicate is not None:
        stmt = stmt.where(predicate)
    rows = (
        await db.execute(
            stmt.order_by(TourShareLink.created_at.desc(), TourShareLink.id.desc()).limit(limit + 1)
        )
    ).all()
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1][0]
        next_cursor = keyset_payload(keyset_sort_value(last.created_at), last.id)
    return rows, next_cursor, total


async def record_open(
    db: AsyncSession, tour_id: str, code: str, generation: str | None, session: str
) -> None:
    tour = await db.scalar(
        select(Tour)
        .where(Tour.id == tour_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tour or not live(tour) or not generation or generation != tour.release_generation:
        raise TourNotFoundException()
    link = await db.scalar(
        select(TourShareLink.id).where(
            TourShareLink.tour_id == tour_id,
            TourShareLink.revoked_at.is_(None),
            TourShareLink.code == code,
        )
    )
    if not link:
        raise TourNotFoundException()
    digest = hashlib.sha256(f"{link}:{session}".encode()).hexdigest()
    await db.execute(
        insert(TourShareOpen).values(link_id=link, session_digest=digest).on_conflict_do_nothing()
    )
    await db.commit()


async def erase_links(db: AsyncSession, tour_id: str) -> None:
    await db.execute(delete(TourShareLink).where(TourShareLink.tour_id == tour_id))
