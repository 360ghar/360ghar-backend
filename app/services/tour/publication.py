"""Property gallery selection. All writers lock tour first, then properties by ID."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from pydantic import AnyHttpUrl, ValidationError
from sqlalchemy import false, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.config import settings
from app.core.exceptions import (
    ConflictException,
    PropertyNotFoundException,
    PropertyOwnershipError,
    TourNotFoundException,
)
from app.models.enums import TourModerationStatus, TourStatus, TourVisibility
from app.models.properties import Property
from app.models.tours import Tour

EMBED = "https://tours.360ghar.com/embed/"


def public_gallery_url(
    raw: str | None, eligible_id: str | None, *, embed_linked: bool = False
) -> str | None:
    """Project the stored link using the freshly joined public winner, never a cached ID."""
    value = (raw or "").strip()
    linked = (
        EMBED + eligible_id
        if eligible_id and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", eligible_id)
        else None
    )
    if not value:
        # Legacy full responses use tour_id alone when no explicit URL was stored.
        return linked if embed_linked else None
    # Parse like a browser, including escaped hostnames and Unicode dot separators.
    # Never copy a managed path, credentials, query or fragment into the response.
    try:
        url = AnyHttpUrl(value)
    except ValidationError:
        pass
    else:
        host = (url.host or "").rstrip(".")
        # The API's short links and share previews also accept unlisted tours.
        share = host == "api.360ghar.com" and unquote(url.path or "").lstrip("/").startswith(
            ("v/", "share/tours/")
        )
        if (
            url.scheme == "https"
            and value[:8].lower() == "https://"
            and not value[8:].startswith("/")
            and "\\" not in value
            and not any(c.isspace() or ord(c) < 32 for c in value)
            and host
            and host != "tours.360ghar.com"
            and not share
            and url.username is None
            and url.password is None
        ):
            # Property's legacy absolute URL validator requires a lowercase scheme.
            return "https://" + value[8:]
    return linked


def managed(url: str | None) -> bool:
    if not url:
        return True
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in ("https", "http")
            and parts.netloc.lower() in ("tours.360ghar.com", "tours.360ghar.com:443")
            and not any(c.isspace() or ord(c) < 32 for c in url)
        )
    except ValueError:
        return False


def gallery_release_clause() -> ColumnElement[bool]:
    """Match delivery.for_public for production and locked media galleries.

    JSONB can store JSON null separately from SQL NULL. Only a released
    manifest object is valid when the media origin must be locked.
    """
    if settings.TOUR_MEDIA_ORIGIN_LOCKED:
        return (
            Tour.release_generation.is_not(None)
            & (Tour.release_generation != "")
            & (Tour.release_manifest != {})
            & (func.jsonb_typeof(Tour.release_manifest) == "object")
        )
    if settings.ENVIRONMENT == "production":
        return false()
    # Unlocked previews can only serve original, non-generated media.
    no_manifest = func.coalesce(func.jsonb_typeof(Tour.release_manifest), "null") == "null"
    no_generated = func.coalesce(func.jsonb_typeof(Tour.generated_media), "null") == "null"
    return no_manifest & (no_generated | (Tour.generated_media == {}))


def live(tour: Tour) -> bool:
    return (
        tour.deleted_at is None
        and tour.status == TourStatus.published
        and tour.visibility != TourVisibility.private
        and tour.moderation_status
        not in (TourModerationStatus.flagged, TourModerationStatus.rejected)
    )


async def locked_properties(db: AsyncSession, *ids: int | None) -> dict[int, Property]:
    keys = sorted({i for i in ids if i is not None})
    if not keys:
        return {}
    rows = await db.scalars(
        select(Property)
        .where(Property.id.in_(keys))
        .order_by(Property.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {p.id: p for p in rows}


async def winner(db: AsyncSession, property_id: int, selected: str | None = None) -> str | None:
    stmt = select(Tour.id).where(
        Tour.property_id == property_id,
        gallery_release_clause(),
        Tour.deleted_at.is_(None),
        Tour.status == TourStatus.published,
        Tour.visibility == TourVisibility.public,
        Tour.moderation_status.not_in(
            [TourModerationStatus.flagged, TourModerationStatus.rejected]
        ),
    )
    if selected is not None:
        stmt = stmt.where(Tour.id == selected)
    value: str | None = await db.scalar(
        stmt.order_by(Tour.published_at.desc().nulls_last(), Tour.id).limit(1)
    )
    return value


async def sync_gallery(
    db: AsyncSession,
    tour: Tour,
    old_id: int | None = None,
    *,
    promote: bool = False,
    allow_admin: bool = False,
    relink: bool = False,
) -> None:
    current = getattr(tour, "property_id", None)
    if current is None and old_id is None:
        return
    props = await locked_properties(db, old_id, current)
    if current is not None and relink:
        if current not in props:
            raise PropertyNotFoundException()
        if props[current].owner_id != tour.user_id and not allow_admin:
            raise PropertyOwnershipError(detail="You can only link a tour to your own property")
    await db.flush()
    own_url = EMBED + tour.id
    for pid, prop in props.items():
        if not managed(prop.virtual_tour_url):
            continue
        if pid == current and live(tour) and tour.visibility == TourVisibility.public:
            # Delivery can be temporarily disabled. Keep the owner's preference
            # while the read projection filters out unplayable tours.
            if not tour.media_release_ready:
                continue
            if allow_admin or prop.owner_id == tour.user_id:
                if promote:
                    prop.virtual_tour_url = own_url
                elif not prop.virtual_tour_url:
                    candidate = await winner(db, pid)
                    prop.virtual_tour_url = EMBED + candidate if candidate else None
        elif prop.virtual_tour_url == own_url:
            candidate = await winner(db, pid)
            prop.virtual_tour_url = EMBED + candidate if candidate else None


async def select_featured(
    db: AsyncSession, property_id: int, selected: str | None, user_id: int, admin: bool
) -> str | None:
    prop = (await locked_properties(db, property_id)).get(property_id)
    if not prop:
        raise PropertyNotFoundException()
    if prop.owner_id != user_id and not admin:
        raise PropertyOwnershipError(detail="Only the owner can choose a featured tour")
    if not managed(prop.virtual_tour_url):
        raise ConflictException(
            detail="An external tour is already linked.", error_code="PROPERTY_EXTERNAL_TOUR"
        )
    choice = await winner(db, property_id, selected)
    if selected is not None and not choice:
        raise ConflictException(
            detail="Select a public tour linked to this property.", error_code="TOUR_NOT_ELIGIBLE"
        )
    prop.virtual_tour_url = EMBED + choice if choice else None
    await db.commit()
    return choice


async def check_conversion(db: AsyncSession, tour_id: str, property_id: int | None) -> int:
    tour = await db.scalar(
        select(Tour)
        .where(Tour.id == tour_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tour or not live(tour):
        raise TourNotFoundException()
    if tour.property_id is None or property_id is not None and property_id != tour.property_id:
        raise ConflictException(detail="Tour property changed.", error_code="TOUR_PROPERTY_CHANGED")
    return tour.property_id


async def invalidate_media(db: AsyncSession, tour_id: str) -> None:
    """Suspend an active release before changed bytes can be exposed."""
    tour = await db.scalar(
        select(Tour)
        .where(Tour.id == tour_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tour or not tour.release_generation:
        return
    tour.release_generation = None
    tour.release_manifest = None
    tour.reviewed_digest = None
    tour.status = TourStatus.draft
    if tour.visibility != TourVisibility.unlisted:
        tour.visibility = TourVisibility.private
    tour.is_public = False
    await sync_gallery(db, tour)
