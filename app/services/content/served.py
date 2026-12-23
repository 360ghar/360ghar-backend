"""The (entity_type, slug, locale) keys of served content blocks, cached in process.

The public read answers most lookups with 404 (most entities have no block). Checking this set
first keeps those 404s off the DB: a crawler burst over thousands of slugs then costs one query
per refresh, not one pool connection per request. Every content write runs in this process
(production has one instance) and calls ``invalidate_served_keys``.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ServiceUnavailableException
from app.models.content import SERVED_STATUSES, ContentBlock
from app.schemas.content import ContentManifest

SERVED_TTL_S = 300.0
# Bound the hot, unfiltered manifest independently of the longer-lived key set.
MANIFEST_TTL_S = 15
_manifest: tuple[float, ContentManifest] | None = None
_manifest_lock = asyncio.Lock()
# After a failed refresh (for example a full pool), waiters fail fast for this long instead of
# each waiting through another pool timeout.
FAILED_REFRESH_HOLD_S = 5.0

_cache: tuple[float, frozenset[tuple[str, str, str]]] | None = None
_generation = 0
_failed_at: float | None = None
_lock = asyncio.Lock()


def invalidate_served_keys() -> None:
    global _cache, _generation, _manifest
    _cache = None
    _manifest = None
    _generation += 1


def _fresh() -> frozenset[tuple[str, str, str]] | None:
    if _cache is not None and time.monotonic() - _cache[0] < SERVED_TTL_S:
        return _cache[1]
    return None


async def _load(db: AsyncSession) -> frozenset[tuple[str, str, str]]:
    rows = (
        await db.execute(
            select(ContentBlock.entity_type, ContentBlock.slug, ContentBlock.locale).where(
                ContentBlock.review_status.in_(SERVED_STATUSES)
            )
        )
    ).all()
    return frozenset((r[0], r[1], r[2]) for r in rows)


async def served_keys(db: AsyncSession) -> frozenset[tuple[str, str, str]]:
    """Every served key. One query per TTL; concurrent callers at expiry share it."""
    global _cache, _failed_at
    if (keys := _fresh()) is not None:
        return keys
    async with _lock:
        if (keys := _fresh()) is not None:
            return keys
        if _failed_at is not None and time.monotonic() - _failed_at < FAILED_REFRESH_HOLD_S:
            raise ServiceUnavailableException(
                detail="Content is temporarily unavailable. Please retry shortly.",
                headers={"Retry-After": "5"},
            )
        # A write that commits during the query invalidates its snapshot: query once more,
        # and never cache a snapshot older than the latest invalidation.
        loaded: frozenset[tuple[str, str, str]] = frozenset()
        for _ in range(2):
            generation = _generation
            try:
                loaded = await _load(db)
            except Exception:
                _failed_at = time.monotonic()
                raise
            _failed_at = None
            if generation == _generation:
                _cache = (time.monotonic(), loaded)
                break
        return loaded


async def default_manifest(
    load: Callable[[], Awaitable[ContentManifest]],
) -> tuple[ContentManifest, int]:
    """Share only complete, public default reads. Invalidation wins over an in-flight load."""
    global _manifest
    async with _manifest_lock:
        if _manifest is not None:
            at, snapshot = _manifest
            age = time.monotonic() - at
            if age < MANIFEST_TTL_S:
                return snapshot, int(age)
        generation = _generation
        snapshot = await load()
        if generation == _generation and not snapshot.truncated:
            _manifest = (time.monotonic(), snapshot)
        return snapshot, 0
