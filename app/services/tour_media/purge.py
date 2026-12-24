"""Delete the media of a deleted tour (DPDP): R2 objects and the Cloudinary folder.

``delete_tour`` queues a ``tour_media_purge`` job (no credits). The worker runs
``purge_tour_media``. It has two parts that run separately:

- **Cloudinary:** every asset under ``360ghar/tours/{tour_id}/``. It needs no R2.
- **R2:** every object under ``t/{prefix}/`` in both buckets.

A part is skipped when a live tour of the same owner still uses its media
(for example a duplicate, which copies the scene, thumbnail and floor plan
URLs; only the owner can duplicate a tour). A tour of another user never
stops the purge: the owner writes the scene, thumbnail and floor plan URLs, so
a user could otherwise name another user's tour folder or prefix and keep its
media. After the deletes, the purge queues a new purge for each soft-deleted
tour of the same owner whose media this tour used, so the media of an
original that was deleted before its copy is deleted when the copy goes.

Out of scope: wizard uploads in ``uploads/{user_id}``, media library rows and
Cloudinary backups.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable, Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import Select, String, Text, cast, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_bg_session_factory
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import AIJobStatus, AIJobType
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, FloorPlan, Scene, Tour
from app.schemas.tour import TourMediaPurgeResult
from app.services.cloudinary.service import CLOUDINARY_ROOT, get_cloudinary_service
from app.services.r2 import R2NotConfiguredError, get_object_store, keys
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import enqueue_job

logger = get_logger(__name__)

REFERENCED_BY_LIVE_TOUR = "referenced_by_live_tour"
NO_STORAGE_PREFIX = "no_storage_prefix"
TOUR_NOT_DELETED = "tour_not_deleted"

# Single PUTs last 15 min, GPU writes up to 5 h and multipart parts 6 h.
# Leave time for transfers already in flight. Never slide this deadline.
_LATE_WRITE_WINDOW = timedelta(days=1)

_TOUR_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{0,35}")
# Tour folders that a media reference points at.
_CLOUDINARY_TOUR_RE = re.compile(r"/tours/([0-9A-Za-z-]{1,36})/")
_R2_PREFIX_RE = re.compile(r"(?<![0-9A-Za-z_.-])t/([0-9a-f]{24})/")
_ACTIVE_STATUSES = (AIJobStatus.pending.value, AIJobStatus.processing.value)
# A purge that ended in these states did not delete all media.
_UNFINISHED_STATUSES = (AIJobStatus.failed.value, AIJobStatus.cancelled.value)


class R2MediaRemainsError(RuntimeError):
    """R2 is not configured, but the tour has a prefix. The job retries, then fails."""


def cloudinary_tour_prefix(tour_id: str) -> str:
    return f"{CLOUDINARY_ROOT}/tours/{tour_id}/"


def _cloudinary_needle(tour_id: str) -> str:
    return f"/tours/{tour_id}/"


def _ref_columns() -> list[tuple[Any, Any]]:
    """(column, tour id column) pairs of every place that holds a tour media URL."""
    return [
        (Scene.image_url, Scene.tour_id),
        (Scene.thumbnail_url, Scene.tour_id),
        (Scene.vr_url, Scene.tour_id),
        (cast(Scene.assets, Text), Scene.tour_id),
        (Tour.thumbnail_url, Tour.id),
        (FloorPlan.image_url, FloorPlan.tour_id),
        (TourWorld.url, TourWorld.tour_id),
    ]


async def _tour_media_refs(db: AsyncSession, tour_ids: Sequence[str]) -> list[str]:
    """Every media reference of the given tours: scene URLs and assets, tour thumbnails,
    floor plan images and world URLs."""
    refs: list[str] = []
    for column, tour_column in _ref_columns():
        rows = await db.execute(
            select(cast(column, String)).where(tour_column.in_(tour_ids), column.is_not(None))
        )
        refs.extend(value for value in rows.scalars() if value)
    for registry in await db.scalars(
        select(Tour.generated_media).where(Tour.id.in_(tour_ids), Tour.generated_media.is_not(None))
    ):
        refs.extend(key for url, key in (registry or {}).items() if any(url in ref for ref in refs))
    return refs


async def _live_tour_uses(
    db: AsyncSession, tour_id: str, owner_id: int | None, needle: str
) -> bool:
    """True when a live tour of ``owner_id``, other than ``tour_id``, has a media
    reference that holds ``needle``.

    Only tours of the same owner count. With no known owner, no tour counts.
    """
    if owner_id is None:
        return False
    for column, tour_column in _ref_columns():
        query: Select[Any] = select(tour_column).where(
            column.contains(needle, autoescape=True), tour_column != tour_id
        )
        if tour_column is not Tour.id:
            query = query.join(Tour, Tour.id == tour_column)
        query = query.where(Tour.deleted_at.is_(None), Tour.user_id == owner_id).limit(1)
        if (await db.execute(query)).first() is not None:
            return True
    # Registries can outlive a removed world. Count only URLs still in use.
    if needle.startswith("t/"):
        matching = await db.scalars(
            select(Tour.id).where(
                Tour.id != tour_id,
                Tour.user_id == owner_id,
                Tour.deleted_at.is_(None),
                cast(Tour.generated_media, Text).contains(needle, autoescape=True),
            )
        )
        for candidate in matching:
            if any(needle in ref for ref in await _tour_media_refs(db, [candidate])):
                return True
    return False


async def _referenced_tours(
    db: AsyncSession, refs: Iterable[str], tour_id: str, prefix: str | None
) -> set[str]:
    """Ids of the other tours whose Cloudinary folder or R2 prefix these references use.

    The ids can belong to any owner; ``_queue_cascade`` keeps only the owner's tours.
    """
    tour_ids: set[str] = set()
    prefixes: set[str] = set()
    for ref in refs:
        tour_ids.update(_CLOUDINARY_TOUR_RE.findall(ref))
        prefixes.update(_R2_PREFIX_RE.findall(ref))
    prefixes.discard(prefix or "")
    if prefixes:
        rows = await db.execute(select(Tour.id).where(Tour.storage_prefix.in_(sorted(prefixes))))
        tour_ids.update(rows.scalars())
    tour_ids.discard(tour_id)
    return tour_ids


async def _needs_new_purge(db: AsyncSession, tour_id: str) -> bool:
    """True when a soft-deleted tour should be purged again.

    Not when a purge of it is queued or running. Otherwise only when it has no
    purge yet, its last purge did not complete (it failed after its retries or
    was cancelled, so media can remain), or its last completed purge skipped a
    part because a live tour used the media. A completed purge that skipped
    nothing is final. This stops a loop between tours that use each other's
    media: a purge that fails raises before its cascade, so it queues nothing.
    """
    jobs = (
        await db.execute(
            select(AIJob.status, AIJob.result)
            .where(AIJob.tour_id == tour_id, AIJob.job_type == AIJobType.tour_media_purge.value)
            .order_by(AIJob.created_at.desc(), AIJob.id.desc())
        )
    ).all()
    if any(status in _ACTIVE_STATUSES for status, _ in jobs):
        return False
    if not jobs:
        return True
    status, result = jobs[0]
    if status in _UNFINISHED_STATUSES:
        return True
    if status != AIJobStatus.completed.value or not isinstance(result, dict):
        return False
    return REFERENCED_BY_LIVE_TOUR in (
        result.get("r2_skipped_reason"),
        result.get("cloudinary_skipped_reason"),
    )


async def _queue_cascade(db: AsyncSession, tour_ids: set[str], owner_id: int | None) -> list[str]:
    """Queue a purge for each soft-deleted tour of ``owner_id`` in ``tour_ids`` that needs one.

    A tour of another owner is not queued: its guard does not count this
    owner's tours, so this delete cannot change its result.
    """
    queued: list[str] = []
    if owner_id is None:
        await db.commit()
        return queued
    # Never enter the cascade with a lock on the originating tour. Acquire
    # all eligible source locks in a single global order and commit once.
    rows = await db.execute(
        select(Tour.id, Tour.storage_prefix)
        .where(
            Tour.id.in_(tour_ids),
            Tour.user_id == owner_id,
            Tour.deleted_at.is_not(None),
        )
        .order_by(Tour.id)
        .with_for_update()
    )
    for other_id, storage_prefix in rows:
        if not await _needs_new_purge(db, other_id):
            continue
        await enqueue_media_purge(
            db, tour_id=other_id, user_id=owner_id, storage_prefix=storage_prefix, commit=False
        )
        queued.append(other_id)
    await db.commit()
    return queued


async def enqueue_media_purge(
    db: AsyncSession, *, tour_id: str, user_id: int, storage_prefix: str | None, commit: bool = True
) -> AIJob:
    """Queue a purge without charging. Cascades commit their whole batch."""
    return await enqueue_job(
        db,
        user_id=user_id,
        job_type=AIJobType.tour_media_purge,
        tour_id=tour_id,
        payload={"tour_id": tour_id, "storage_prefix": storage_prefix},
        charge=False,
        commit=commit,
    )


def _payload_target(ctx: JobContext) -> tuple[str, str | None]:
    tour_id = ctx.payload.get("tour_id") or ctx.tour_id
    if not isinstance(tour_id, str) or _TOUR_ID_RE.fullmatch(tour_id) is None:
        raise NonRetryableJobError(f"tour_media_purge payload has no valid tour_id: {tour_id!r}")
    prefix = ctx.payload.get("storage_prefix")
    if prefix is not None and not keys.is_storage_prefix(prefix):
        raise NonRetryableJobError(f"tour_media_purge payload has an invalid prefix: {prefix!r}")
    return tour_id, prefix


async def purge_tour_media(ctx: JobContext) -> dict[str, Any]:
    """Queue handler of ``tour_media_purge``. Payload ``{tour_id, storage_prefix|None}``.

    Returns a ``TourMediaPurgeResult``. An error that a retry can fix (a
    Cloudinary or R2 failure, or R2 not configured for a tour with a prefix)
    raises, so the worker retries the job.
    """
    tour_id, payload_prefix = _payload_target(ctx)
    async with get_bg_session_factory()() as db:
        result = await _purge(db, tour_id, payload_prefix, ctx.user_id)
    return result.model_dump(mode="json")


async def _purge(
    db: AsyncSession, tour_id: str, payload_prefix: str | None, job_user_id: int | None
) -> TourMediaPurgeResult:
    started = utc_now()
    row = (
        await db.execute(
            # queue_copy holds this same row while attaching a shared key.
            select(Tour.deleted_at, Tour.storage_prefix, Tour.user_id)
            .where(Tour.id == tour_id)
            .with_for_update()
        )
    ).one_or_none()
    if row is not None and row[0] is None:
        await db.commit()
        logger.info("Media purge skipped: tour %s is not deleted", tour_id)
        return TourMediaPurgeResult(tour_id=tour_id, skipped_reason=TOUR_NOT_DELETED)
    # The row value wins: an upload ticket that raced the delete can set the
    # prefix after the payload was written. A missing row uses the payload.
    prefix = row[1] if row is not None and row[1] else payload_prefix
    if prefix is not None and not keys.is_storage_prefix(prefix):
        raise NonRetryableJobError(f"tour {tour_id} has an invalid storage prefix: {prefix!r}")
    # The guard counts only the owner's tours. A missing row uses the job's
    # user: delete_tour and the cascade queue the purge as the tour owner.
    owner_id = row[2] if row is not None else job_user_id

    others = await _referenced_tours(db, await _tour_media_refs(db, [tour_id]), tour_id, prefix)
    result = TourMediaPurgeResult(tour_id=tour_id)
    if await _live_tour_uses(db, tour_id, owner_id, _cloudinary_needle(tour_id)):
        result.cloudinary_skipped_reason = REFERENCED_BY_LIVE_TOUR
    if prefix is None:
        result.r2_skipped_reason = NO_STORAGE_PREFIX
    elif await _live_tour_uses(db, tour_id, owner_id, keys.tour_root(prefix)):
        result.r2_skipped_reason = REFERENCED_BY_LIVE_TOUR
    if REFERENCED_BY_LIVE_TOUR in (result.cloudinary_skipped_reason, result.r2_skipped_reason):
        await db.execute(update(Tour).where(Tour.id == tour_id).values(purge_recheck_at=utc_now()))
    # End the read transaction: the deletes below are network calls, and the
    # session must not hold a connection while they run.
    await db.commit()

    if result.cloudinary_skipped_reason is None:
        result.cloudinary_deleted = await asyncio.to_thread(
            get_cloudinary_service().delete_by_prefix, cloudinary_tour_prefix(tour_id)
        )
    if result.r2_skipped_reason is None and prefix is not None:
        try:
            store = get_object_store()
        except R2NotConfiguredError as exc:
            raise R2MediaRemainsError(
                f"R2 not configured; objects under {keys.tour_root(prefix)} remain"
            ) from exc
        root = keys.tour_root(prefix)
        result.r2_private_deleted = await store.delete_prefix(store.private_bucket, root)
        result.r2_public_deleted = await store.delete_prefix(store.public_bucket, root)

    if REFERENCED_BY_LIVE_TOUR not in (result.cloudinary_skipped_reason, result.r2_skipped_reason):
        # A presigned upload can arrive after the initial prefix listing. Use
        # start time even if this cleanup crossed the deadline during I/O.
        deadline = row[0] + _LATE_WRITE_WINDOW if row and row[0] and prefix else None
        recheck = deadline if deadline and started < deadline else None
        await db.execute(update(Tour).where(Tour.id == tour_id).values(purge_recheck_at=recheck))
    # An A→B and B→A purge must not hold A or B before the ordered batch.
    await db.commit()
    queued = await _queue_cascade(db, others, owner_id)
    logger.info(
        "Media purge of tour %s: r2 %d+%d (%s), cloudinary %d (%s), cascade %s",
        tour_id,
        result.r2_private_deleted,
        result.r2_public_deleted,
        result.r2_skipped_reason or "done",
        result.cloudinary_deleted,
        result.cloudinary_skipped_reason or "done",
        queued or "none",
    )
    return result


__all__ = [
    "NO_STORAGE_PREFIX",
    "REFERENCED_BY_LIVE_TOUR",
    "TOUR_NOT_DELETED",
    "R2MediaRemainsError",
    "cloudinary_tour_prefix",
    "enqueue_media_purge",
    "purge_tour_media",
]


async def reconcile_deferred_purges(db: AsyncSession, *, batch: int = 8) -> int:
    """Revisit shared sources and clean up writes made with earlier upload tickets.

    The marker survives concurrent removals, a crash before job finalization and
    worker restarts. A retry rechecks both guards before any storage deletion.
    """
    now = utc_now()
    sources = list(
        await db.scalars(
            select(Tour)
            .where(Tour.deleted_at.is_not(None), Tour.purge_recheck_at <= now)
            .order_by(Tour.purge_recheck_at, Tour.id)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
    )
    queued = 0
    for source in sources:
        source.purge_recheck_at = now + timedelta(minutes=5)
        # A due marker requires a fresh pass even after a completed purge.
        # A currently queued or running purge still takes precedence.
        active = await db.scalar(
            select(AIJob.id)
            .where(
                AIJob.tour_id == source.id,
                AIJob.job_type == AIJobType.tour_media_purge.value,
                AIJob.status.in_(_ACTIVE_STATUSES),
            )
            .limit(1)
        )
        if active:
            continue
        if await _live_tour_uses(db, source.id, source.user_id, _cloudinary_needle(source.id)):
            continue
        if source.storage_prefix and await _live_tour_uses(
            db, source.id, source.user_id, keys.tour_root(source.storage_prefix)
        ):
            continue
        await enqueue_job(
            db,
            user_id=source.user_id,
            job_type=AIJobType.tour_media_purge,
            tour_id=source.id,
            payload={"tour_id": source.id, "storage_prefix": source.storage_prefix},
            charge=False,
            commit=False,
        )
        # Transfer responsibility to the durable job in the same transaction.
        # A skipped or early pass will set its own next check.
        source.purge_recheck_at = None
        queued += 1
    await db.commit()
    return queued
