"""Make late tour media writes recoverable without holding a database connection during I/O."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import AIJobType
from app.models.tours import AIJob, Tour
from app.services.tour_ai.jobs import enqueue_job

logger = get_logger(__name__)


async def schedule_cleanup(db: AsyncSession, user_id: int, tour_id: str, prefix: str) -> str:
    """A process can stop after any storage write. A purge skips a live tour."""
    cleanup = await enqueue_job(
        db,
        user_id=user_id,
        tour_id=tour_id,
        job_type=AIJobType.tour_media_purge,
        charge=False,
        payload={"tour_id": tour_id, "storage_prefix": prefix},
        run_after=utc_now() + timedelta(days=1),
        commit=False,
    )
    cleanup_id = cleanup.id
    await db.commit()
    return cleanup_id


async def _pending(db: AsyncSession, cleanup_id: str) -> AIJob:
    cleanup = await db.scalar(
        select(AIJob)
        .where(
            AIJob.id == cleanup_id,
            AIJob.job_type == AIJobType.tour_media_purge.value,
            AIJob.status == "pending",
        )
        .with_for_update()
    )
    if cleanup is None:
        raise ConflictException("The upload expired. Try again.", error_code="UPLOAD_EXPIRED")
    return cleanup


async def retire_cleanup(db: AsyncSession, cleanup_id: str) -> None:
    """Retire only the writer's own pending job, never a purge from the owner."""
    await db.delete(await _pending(db, cleanup_id))


@asynccontextmanager
async def writing_media(
    session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    user_id: int,
    tour_id: str,
    prefix: str,
) -> AsyncIterator[None]:
    """The caller has checked ownership. Protect an entire attempt, including failed writes.

    A concurrent delete might finish before the object store receives the last
    write. Keep a second purge until all uploads have stopped. If a writer
    crashes, the delayed job survives. It uses the same guard for live copies.
    """
    async with session_factory() as db:
        cleanup_id = await schedule_cleanup(db, user_id, tour_id, prefix)
    try:
        yield
    finally:
        try:
            async with session_factory() as db:
                # Serialize retirement with the owner's soft delete. If it runs
                # later its purge will necessarily see all of this writer's files.
                live = await db.scalar(
                    select(Tour.id)
                    .where(Tour.id == tour_id, Tour.user_id == user_id, Tour.deleted_at.is_(None))
                    .with_for_update()
                )
                if live:
                    await retire_cleanup(db, cleanup_id)
                else:
                    cleanup = await _pending(db, cleanup_id)
                    cleanup.run_after = utc_now()
                await db.commit()
        except Exception:
            logger.exception("Deferred cleanup remains scheduled for tour %s", tour_id)
