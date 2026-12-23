"""Tour worlds: the 3D worlds (splat, mesh, dollhouse, massing, exterior) of a tour.

Owner routes list, create and delete worlds. The tour detail shows every
world to the owner and only ``ready`` worlds to viewers (``tours.py``). A
world that a build job makes (``world_providers``) is ``pending`` until the
job ends; ``tour_ai.jobs._on_job_terminal`` sets it ``failed`` when the job
fails or is cancelled.

A world URL must not point into the storage of another tour. The media purge
(``tour_media/purge.py``) keeps the R2 prefix ``t/{prefix}/`` or the Cloudinary
folder ``/tours/{id}/`` of a deleted tour while a live tour of the same owner
holds it in a world URL. The purge does not count other owners' tours, so this
check is a second guard: a world file must come from the tour's own storage or
from outside the tour storage.

This module must not import ``app.services.tour.tours`` (tours.py imports it).
"""

from __future__ import annotations

import re
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, NotFoundException, ValidationException
from app.core.logging import get_logger
from app.models.enums import AIJobStatus, WorldStatus
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob
from app.schemas.pagination import keyset_filter, trim_keyset_lookahead
from app.schemas.tour import TourWorldCreate
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour_ai.jobs import cancel_ai_job

logger = get_logger(__name__)

MAX_WORLDS_PER_TOUR = 50

# Lookaheads, so overlapping references are all found. Both patterns match at
# least what the purge guard matches with LIKE '%t/{prefix}/%' and '%/tours/{id}/%'.
_R2_PREFIX_IN_URL = re.compile(r"(?=t/([0-9a-f]{24})/)")
_TOUR_FOLDER_IN_URL = re.compile(r"(?=/tours/([0-9A-Za-z-]{1,36})/)")

_ACTIVE_JOB_STATUSES = (AIJobStatus.pending.value, AIJobStatus.processing.value)


def foreign_storage_ref(url: str, *, tour_id: str, storage_prefix: str | None) -> str | None:
    """The first storage reference in ``url`` that belongs to another tour, or None."""
    for prefix in _R2_PREFIX_IN_URL.findall(url):
        if prefix != storage_prefix:
            return f"t/{prefix}/"
    for folder in _TOUR_FOLDER_IN_URL.findall(url):
        if folder != tour_id:
            return f"/tours/{folder}/"
    return None


def _world_not_found() -> NotFoundException:
    return NotFoundException(detail="World not found", error_code="WORLD_NOT_FOUND")


async def list_worlds_page(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    cursor_payload: dict[str, Any],
    limit: int,
    include_total: bool = False,
) -> tuple[list[TourWorld], dict[str, Any] | None, int | None]:
    """One keyset page of the caller's tour worlds, oldest first (created_at, id)."""
    await get_owned_live_tour(db, tour_id, user_id)

    condition = TourWorld.tour_id == tour_id
    total: int | None = None
    if include_total:
        total = int(
            (await db.execute(select(func.count(TourWorld.id)).where(condition))).scalar_one()
        )
    query = select(TourWorld).where(condition)
    predicate = keyset_filter(TourWorld.created_at, TourWorld.id, cursor_payload, descending=False)
    if predicate is not None:
        query = query.where(predicate)
    query = query.order_by(TourWorld.created_at, TourWorld.id).limit(limit + 1)

    rows = list((await db.execute(query)).scalars().all())
    items, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda world: world.created_at,
        item_id=lambda world: world.id,
    )
    return items, next_payload, total


async def create_world(
    db: AsyncSession, tour_id: str, user_id: int, data: TourWorldCreate
) -> TourWorld:
    """Add a world to the caller's tour, and commit.

    422 ``WORLD_URL_NOT_ALLOWED`` when the URL points into the storage of
    another tour. 409 ``WORLD_LIMIT_REACHED`` when the tour has
    ``MAX_WORLDS_PER_TOUR`` worlds. The tour row is locked, so two parallel
    calls cannot pass the limit.
    """
    tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)
    ref = foreign_storage_ref(data.url, tour_id=tour.id, storage_prefix=tour.storage_prefix)
    if ref is not None:
        await db.rollback()
        raise ValidationException(
            detail="The world URL points into the storage of another tour.",
            error_code="WORLD_URL_NOT_ALLOWED",
            details={"reference": ref},
        )
    count = int(
        (
            await db.execute(select(func.count(TourWorld.id)).where(TourWorld.tour_id == tour.id))
        ).scalar_one()
    )
    if count >= MAX_WORLDS_PER_TOUR:
        await db.rollback()
        raise ConflictException(
            detail=f"A tour can have at most {MAX_WORLDS_PER_TOUR} worlds.",
            error_code="WORLD_LIMIT_REACHED",
            details={"limit": MAX_WORLDS_PER_TOUR},
        )

    world = TourWorld(
        id=str(uuid4()),
        tour_id=tour.id,
        kind=data.kind,
        format=data.format,
        url=data.url,
        transform_4x4=list(data.transform_4x4) if data.transform_4x4 is not None else None,
        geo_anchor=data.geo_anchor.model_dump(mode="json") if data.geo_anchor else None,
        splat_count=data.splat_count,
        provenance=data.provenance,
        status=data.status,
    )
    from app.services.tour.publication import invalidate_media

    await invalidate_media(db, tour_id)
    db.add(world)
    await db.commit()
    await db.refresh(world)
    logger.info("World %s added to tour %s", world.id, tour_id)
    return world


async def delete_world(db: AsyncSession, tour_id: str, world_id: str, user_id: int) -> None:
    """Delete a world of the caller's tour, and commit.

    When the world's build job is still pending or processing, the job is
    cancelled first (its credits come back; a GPU job is stopped). The world's
    files in R2 stay until the tour purge deletes the tour prefix.
    """
    await get_owned_live_tour(db, tour_id, user_id)
    job_id = (
        await db.execute(
            select(TourWorld.job_id).where(TourWorld.id == world_id, TourWorld.tour_id == tour_id)
        )
    ).one_or_none()
    if job_id is None:
        raise _world_not_found()

    if job_id[0] is not None:
        status = (
            await db.execute(select(AIJob.status).where(AIJob.id == job_id[0]))
        ).scalar_one_or_none()
        if status in _ACTIVE_JOB_STATUSES:
            # cancel_ai_job commits (or rolls back) itself; this session has no pending writes.
            try:
                await cancel_ai_job(db, job_id[0], user_id)
            except NotFoundException:
                logger.warning("Build job %s of world %s is not the caller's", job_id[0], world_id)

    from app.services.tour.publication import invalidate_media

    await invalidate_media(db, tour_id)
    await db.execute(
        delete(TourWorld).where(TourWorld.id == world_id, TourWorld.tour_id == tour_id)
    )
    await db.commit()
    logger.info("World %s deleted from tour %s", world_id, tour_id)


async def list_tour_worlds(
    db: AsyncSession, tour_id: str, *, ready_only: bool = False
) -> list[TourWorld]:
    """Every world of a tour (or only the ready ones), oldest first. For the tour detail."""
    query = select(TourWorld).where(TourWorld.tour_id == tour_id)
    if ready_only:
        query = query.where(TourWorld.status == WorldStatus.ready)
    query = query.order_by(TourWorld.created_at, TourWorld.id)
    return list((await db.execute(query)).scalars().all())


async def ready_world_exists(db: AsyncSession, tour_id: str) -> bool:
    """True when the tour has at least one ready world (the publish rule)."""
    found = await db.execute(
        select(TourWorld.id)
        .where(TourWorld.tour_id == tour_id, TourWorld.status == WorldStatus.ready)
        .limit(1)
    )
    return found.first() is not None


__all__ = [
    "MAX_WORLDS_PER_TOUR",
    "create_world",
    "delete_world",
    "foreign_storage_ref",
    "list_tour_worlds",
    "list_worlds_page",
    "ready_world_exists",
]
