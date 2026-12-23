"""Public read API for generated content: one entity, and a manifest of what is served."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path, Query, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_db
from app.core.exceptions import NotFoundException
from app.models.content import SERVED_STATUSES, ContentBlock
from app.schemas.content import ContentBlockOut, ContentManifest, EntityType, Locale
from app.services.content.served import default_manifest, served_keys

router = APIRouter()

# Edge caches may hold a block for an hour and serve it stale for a day while revalidating.
CACHE_HEADER = "public, max-age=300, s-maxage=3600, stale-while-revalidate=86400"
# A missing block may be generated later: edges keep that 404 for 5 minutes only.
MISSING_CACHE_HEADER = "public, max-age=300"


@router.get("/manifest", response_model=ContentManifest, summary="List served content")
async def content_manifest(
    response: Response,
    entity_type: EntityType | None = Query(None),
    limit: int = Query(5000, ge=1, le=20000),
    db: AsyncSession = Depends(get_db),
) -> ContentManifest:
    """Every served (entity, locale) with its indexable flag and last update. For sitemaps and builds.

    Returns at most ``limit`` rows (default 5,000). ``truncated`` is true when there are more."""
    hrera_disabled = not settings.HRERA_DATA_ENABLED
    # Only the manifests the flag changes (unfiltered and locality) skip the edge
    # cache; a property manifest is the same with the flag on or off.
    flag_sensitive = entity_type is None or entity_type == "locality"
    response.headers["Cache-Control"] = (
        "no-store" if hrera_disabled and flag_sensitive else CACHE_HEADER
    )
    if entity_type == "locality" and hrera_disabled:
        return ContentManifest(items=[], truncated=False)
    if not hrera_disabled and entity_type is None and limit == 5000:
        manifest, age = await default_manifest(lambda: _read_manifest(db, entity_type, limit))
        if age is None:
            response.headers["Cache-Control"] = "no-store"
        else:
            response.headers["Age"] = str(age)
        return manifest
    return await _read_manifest(db, entity_type, limit)


async def _read_manifest(
    db: AsyncSession, entity_type: EntityType | None, limit: int
) -> ContentManifest:
    stmt = (
        select(
            ContentBlock.entity_type, ContentBlock.slug, ContentBlock.locale,
            ContentBlock.indexable, ContentBlock.updated_at,
        )
        .where(ContentBlock.review_status.in_(SERVED_STATUSES))
        .order_by(ContentBlock.entity_type, ContentBlock.slug, ContentBlock.locale)
        .limit(limit + 1)
    )
    if entity_type:
        stmt = stmt.where(ContentBlock.entity_type == entity_type)
    elif not settings.HRERA_DATA_ENABLED:
        stmt = stmt.where(ContentBlock.entity_type != "locality")
    rows = [dict(r._mapping) for r in (await db.execute(stmt)).all()]
    return ContentManifest.model_validate({"items": rows[:limit], "truncated": len(rows) > limit})


@router.get("/{entity_type}/{slug}", response_model=ContentBlockOut, summary="Get generated content")
async def get_content(
    response: Response,
    entity_type: EntityType,
    slug: str = Path(..., max_length=200),
    locale: Locale = Query("en"),
    db: AsyncSession = Depends(get_db),
) -> ContentBlock:
    if entity_type == "locality" and not settings.HRERA_DATA_ENABLED:
        response.headers["Cache-Control"] = "no-store"
        raise NotFoundException(
            "No content for this entity",
            headers={"Cache-Control": "no-store"},
            error_code="CONTENT_NOT_FOUND",
        )
    # Most entities have no block: answer those 404s from the in-process key set, not the DB.
    if (entity_type, slug, locale) not in await served_keys(db):
        raise NotFoundException(
            "No content for this entity",
            headers={"Cache-Control": MISSING_CACHE_HEADER},
            error_code="CONTENT_NOT_FOUND",
        )
    row = (
        await db.execute(
            select(ContentBlock).where(
                ContentBlock.entity_type == entity_type,
                ContentBlock.slug == slug,
                ContentBlock.locale == locale,
                ContentBlock.review_status.in_(SERVED_STATUSES),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundException("No content for this entity", error_code="CONTENT_NOT_FOUND")
    response.headers["Cache-Control"] = CACHE_HEADER
    return row
