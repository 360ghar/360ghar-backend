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
_ManifestRead = tuple[ContentManifest, int | None]
_pending: asyncio.Future[_ManifestRead | None] | None = None
# After a failed refresh (for example a full pool), waiters fail fast for this long instead of
# each waiting through another pool timeout.
FAILED_REFRESH_HOLD_S = 5.0

_cache: tuple[float, frozenset[tuple[str, str, str]]] | None = None
_generation = 0
_failed_at: float | None = None
_lock = asyncio.Lock()


def invalidate_served_keys() -> None:
    global _cache, _generation, _manifest, _pending
    _pending = None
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
) -> _ManifestRead:
    """Coalesce concurrent reads. Only complete, current results have a cacheable age."""
    generation = _generation
    result = await _manifest_once(load)
    # Retry one overlapping write. Under continuous writes, return no-store
    # instead of keeping the connection busy indefinitely.
    if generation != _generation:
        return await _manifest_once(load)
    return result


async def _manifest_once(load: Callable[[], Awaitable[ContentManifest]]) -> _ManifestRead:
    global _manifest, _pending
    # Only the owning request touches its session. A cancelled waiter must not
    # cancel the read. If the owner disconnects, another request takes over.
    while _pending is not None:
        shared = await asyncio.shield(_pending)
        if shared is not None:
            return shared
    now = time.monotonic()
    if _manifest is not None:
        at, snapshot = _manifest
        if now - at < MANIFEST_TTL_S:
            return snapshot, int(now - at)

    pending: asyncio.Future[_ManifestRead | None] = asyncio.get_running_loop().create_future()
    _pending = pending
    try:
        snapshot = await load()
        age: int | None = None
        # A write detaches this read so subsequent requests see the new generation.
        if _pending is pending and not snapshot.truncated:
            _manifest = (time.monotonic(), snapshot)
            age = 0
        pending.set_result((snapshot, age))
        return snapshot, age
    except asyncio.CancelledError:
        pending.set_result(None)
        raise
    except Exception as exc:
        pending.set_exception(exc)
        pending.exception()  # observe the exception even when there are no waiters
        raise
    finally:
        if _pending is pending:
            _pending = None
