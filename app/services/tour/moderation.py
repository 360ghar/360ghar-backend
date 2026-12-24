"""Moderation of public tours: one visibility rule, flag, admin actions and the review queue.

A tour has ``moderation_status`` none, flagged, approved or rejected. A
flagged or rejected tour is hidden on every public path; the owner still sees
it. The public paths use ``is_publicly_visible`` (a loaded tour) or
``publicly_visible_clause`` (a SQL filter), so there is one rule:

- ``tours.get_tour`` (non-owner branch): ``GET /public/tours/{id}`` and its
  scenes, likes and events, and the signed-in non-owner reads of the tour, its
  scenes page and its floor plans page (a single scene or floor plan by id is
  owner only);
- ``app/api/share.py``: ``/share/tours/{id}`` and ``/v/{code}``;
- ``property/crud.attach_tour_links``: the tour link and cover of a property.

This module must not import ``app.services.tour.tours`` (tours.py imports it).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, TourNotFoundException
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import TourModerationAction, TourModerationStatus
from app.models.tours import Tour
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.tour_admin import NOTE_REQUIRED_ACTIONS
from app.services.tour.publication import sync_gallery

logger = get_logger(__name__)

HIDDEN_MODERATION_STATUSES = frozenset(
    {TourModerationStatus.flagged, TourModerationStatus.rejected}
)
_HIDDEN_VALUES = frozenset(status.value for status in HIDDEN_MODERATION_STATUSES)

ACTION_STATUS: dict[TourModerationAction, TourModerationStatus] = {
    TourModerationAction.flag: TourModerationStatus.flagged,
    TourModerationAction.approve: TourModerationStatus.approved,
    TourModerationAction.reject: TourModerationStatus.rejected,
}


def is_publicly_visible(tour: Any) -> bool:
    """True unless the tour is flagged or rejected.

    A tour that was not flushed yet has ``moderation_status`` None (the column
    default comes at flush). None counts as ``none``.
    """
    status = getattr(tour, "moderation_status", None)
    return getattr(status, "value", status) not in _HIDDEN_VALUES


def publicly_visible_clause() -> ColumnElement[bool]:
    """The SQL form of ``is_publicly_visible`` for queries on ``tours``."""
    return Tour.moderation_status.not_in(sorted(HIDDEN_MODERATION_STATUSES))


async def _live_tour_for_update(db: AsyncSession, tour_id: str) -> Tour:
    """Any tour that is not deleted, locked until the commit. Otherwise 404."""
    tour = (
        await db.execute(
            select(Tour)
            .where(Tour.id == tour_id, Tour.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tour is None:
        raise TourNotFoundException()
    return tour


async def _set_moderation(
    db: AsyncSession,
    tour_id: str,
    status: TourModerationStatus,
    *,
    note: str | None,
    actor_id: int | None,
    expected_review_revision: str | None = None,
) -> Tour:
    tour = await _live_tour_for_update(db, tour_id)
    if status == TourModerationStatus.approved and (
        expected_review_revision is not None
        or tour.reviewed_digest
        or tour.generated_media
        or tour.release_generation
        and tour.release_manifest
    ):
        from app.services.tour import delivery
        from app.services.tour.tours import get_tour

        tour = await get_tour(db, tour.id, tour.user_id, lock=True)
        media = await delivery.snapshot(db, tour)
        if not expected_review_revision or expected_review_revision != delivery.review_revision(
            tour, media
        ):
            raise ConflictException(
                detail="Preview the current tour before approval.", error_code="TOUR_REVIEW_CHANGED"
            )
        tour.reviewed_digest = delivery.fingerprint(media)
    tour.moderation_status = status
    tour.moderation_note = note
    tour.moderated_by = actor_id
    tour.moderated_at = utc_now()
    await sync_gallery(db, tour)
    await db.commit()
    await db.refresh(tour)
    logger.info("Tour %s moderation set to %s by %s", tour_id, status.value, actor_id)
    return tour


def _clean_note(note: str | None) -> str | None:
    cleaned = (note or "").strip()
    return cleaned or None


async def flag_tour(
    db: AsyncSession, tour_id: str, *, note: str, actor_id: int | None = None
) -> Tour:
    """Flag a tour for review, and commit. It is hidden on public paths until approved.

    ``actor_id`` is the user or admin who flagged it; None means the system.
    A note (the reason) is required. Raises ``ValueError`` without one.
    """
    cleaned = _clean_note(note)
    if cleaned is None:
        raise ValueError("A flag needs a note")
    return await _set_moderation(
        db, tour_id, TourModerationStatus.flagged, note=cleaned, actor_id=actor_id
    )


async def moderate_tour(
    db: AsyncSession,
    tour_id: str,
    action: TourModerationAction,
    note: str | None,
    admin_id: int,
    *,
    expected_review_revision: str | None = None,
) -> Tour:
    """Apply an admin action (flag, approve, reject) to a tour that is not deleted, and commit.

    flag and reject need a note (``ValueError`` without one); the request
    schema checks this first. The note replaces the earlier note: approve
    without a note clears it. Any status can go to any other status.
    """
    action = TourModerationAction(action)
    cleaned = _clean_note(note)
    if action in NOTE_REQUIRED_ACTIONS and cleaned is None:
        raise ValueError(f"{action.value} needs a note")
    return await _set_moderation(
        db,
        tour_id,
        ACTION_STATUS[action],
        note=cleaned,
        actor_id=admin_id,
        expected_review_revision=expected_review_revision,
    )


def _queue_sort_key() -> Any:
    # moderated_at is set by every action; tours never moderated sort by created_at.
    return func.coalesce(Tour.moderated_at, Tour.created_at)


async def list_moderation_queue(
    db: AsyncSession,
    *,
    status: TourModerationStatus,
    cursor_payload: dict[str, Any],
    limit: int,
    with_total: bool = False,
) -> tuple[list[Tour], dict[str, Any] | None, int | None]:
    """Tours that are not deleted with the given moderation status, oldest action first.

    Keyset on (moderated_at, or created_at when it is null; id).
    """
    sort_key = _queue_sort_key()
    stmt = select(Tour).where(Tour.moderation_status == status, Tour.deleted_at.is_(None))

    total: int | None = None
    if with_total:
        total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()

    predicate = keyset_filter(sort_key, Tour.id, cursor_payload, descending=False)
    if predicate is not None:
        stmt = stmt.where(predicate)
    rows = list(
        (await db.execute(stmt.order_by(sort_key, Tour.id).limit(limit + 1))).scalars().all()
    )

    next_payload: dict[str, Any] | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_payload = keyset_payload(
            keyset_sort_value(last.moderated_at or last.created_at), last.id
        )
    return rows, next_payload, total


__all__ = [
    "ACTION_STATUS",
    "HIDDEN_MODERATION_STATUSES",
    "NOTE_REQUIRED_ACTIONS",
    "flag_tour",
    "is_publicly_visible",
    "list_moderation_queue",
    "moderate_tour",
    "publicly_visible_clause",
]
