from __future__ import annotations

import asyncio
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response
from sqlalchemy.dialects import postgresql
from starlette.datastructures import MutableHeaders

from app.api.api_v1.endpoints import content
from app.schemas.content import ContentManifest, EntityType
from app.schemas.pagination import keyset_payload
from app.schemas.property import UnifiedPropertyFilter
from app.services.content import runner, served
from app.services.property import search


@pytest.fixture(autouse=True)
def fresh_manifest() -> Iterator[None]:
    served.invalidate_served_keys()
    yield
    served.invalidate_served_keys()


async def test_coalesce_expire_invalidate_and_skip_non_default_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1.0]
    monkeypatch.setattr(served, "time", MagicMock(monotonic=lambda: now[0]))
    monkeypatch.setattr(content.settings, "HRERA_DATA_ENABLED", True)

    async def read(*args: object) -> ContentManifest:
        await asyncio.sleep(0)
        return ContentManifest(items=[], truncated=False)

    load = AsyncMock(side_effect=read)
    monkeypatch.setattr(content, "_read_manifest", load)
    db = AsyncMock()

    async def fetch(kind: EntityType | None = None, limit: int = 5000) -> MutableHeaders:
        response = Response()
        await content.content_manifest(response, kind, limit, db)
        return response.headers

    await asyncio.gather(fetch(), fetch(), fetch())
    assert load.await_count == 1
    now[0] += 14
    assert (await fetch())["Age"] == "14"
    assert load.await_count == 1
    now[0] += 1
    await fetch()
    assert load.await_count == 2
    served.invalidate_served_keys()
    await fetch()
    await fetch("property")
    await fetch(None, 1)
    assert load.await_count == 5
    monkeypatch.setattr(content.settings, "HRERA_DATA_ENABLED", False)
    assert (await fetch())["Cache-Control"] == "no-store"
    assert load.await_count == 6


async def test_no_negative_cache_for_failed_truncated_or_invalidated_read() -> None:
    async def publish() -> ContentManifest:
        served.invalidate_served_keys()
        return ContentManifest(items=[], truncated=False)

    await served.default_manifest(publish)
    assert served._manifest is None
    read = AsyncMock(side_effect=[
        RuntimeError("offline"),
        ContentManifest(items=[], truncated=True),
        ContentManifest(items=[], truncated=False),
    ])
    with pytest.raises(RuntimeError):
        await served.default_manifest(read)
    assert (await served.default_manifest(read))[0].truncated
    assert not (await served.default_manifest(read))[0].truncated
    assert read.await_count == 3


@pytest.mark.parametrize("later", [False, True])
async def test_zero_rows_only_implies_zero_total_on_first_page(monkeypatch: pytest.MonkeyPatch, later: bool) -> None:
    result = MagicMock()
    result.all.return_value = []
    result.scalar.return_value = 31
    calls = AsyncMock(return_value=result)
    monkeypatch.setattr(search, "execute_with_transient_retry", calls)
    monkeypatch.setattr(search, "apply_statement_timeout", AsyncMock())
    monkeypatch.setattr(search.PropertyCacheManager, "get_cached_properties", AsyncMock(return_value=None))
    monkeypatch.setattr(search.PropertyCacheManager, "cache_properties", AsyncMock())
    cursor = keyset_payload(["2026-01-02T00:00:00+00:00"], 31) if later else {}
    _, _, total = await search.get_unified_properties_optimized(
        AsyncMock(), UnifiedPropertyFilter(sort_by="newest"), None, cursor, 12, with_total=True
    )
    assert total == (31 if later else 0)
    assert calls.await_count == (2 if later else 1)


async def test_counts_share_public_predicates_and_city_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    result = MagicMock()
    result.mappings.return_value = [
        {"property_type": "apartment", "purpose": "buy", "total": 5, "city_total": 3}
    ]
    db = AsyncMock()
    db.execute.return_value = result
    monkeypatch.setattr(search, "apply_statement_timeout", AsyncMock())
    rows = await search.landing_counts(db, "Gurugram")
    db.execute.assert_awaited_once()
    sql = str(db.execute.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )).lower()
    assert "gurugram" in sql and "gurgaon" in sql
    assert "is_available" in sql and "filter (where" in sql and "group by" in sql
    assert rows[0].city_total == 3 and rows[0].total == 5


async def test_truncated_requests_share_only_the_active_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(content.settings, "HRERA_DATA_ENABLED", True)

    async def truncated(*args: object) -> ContentManifest:
        await asyncio.sleep(0)
        return ContentManifest(items=[], truncated=True)

    read = AsyncMock(side_effect=truncated)
    monkeypatch.setattr(content, "_read_manifest", read)
    responses = [Response() for _ in range(3)]
    await asyncio.gather(*(content.content_manifest(r, None, 5000, AsyncMock()) for r in responses))
    assert read.await_count == 1
    assert all(r.headers["Cache-Control"] == "no-store" for r in responses)
    await content.content_manifest(Response(), None, 5000, AsyncMock())
    assert read.await_count == 2


async def test_cancelled_manifest_owner_releases_waiters() -> None:
    started = asyncio.Event()

    async def blocked() -> ContentManifest:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError

    owner = asyncio.create_task(served.default_manifest(blocked))
    await started.wait()
    read = AsyncMock(return_value=ContentManifest(items=[], truncated=False))
    waiter = asyncio.create_task(served.default_manifest(read))
    await asyncio.sleep(0)
    owner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await owner
    assert (await asyncio.wait_for(waiter, 1))[1] == 0
    read.assert_awaited_once()


@pytest.mark.parametrize("status", ["auto", "approved", "rejected", "failed", "needs_review"])
async def test_only_public_commits_invalidate_manifest(status: str) -> None:
    db = AsyncMock()
    read = AsyncMock(return_value=ContentManifest(items=[], truncated=False))
    await served.default_manifest(read)
    await runner._store(
        db, {"entity_type": "property", "slug": "1", "locale": "en", "review_status": status}
    )
    db.commit.assert_awaited_once()
    await served.default_manifest(read)
    public = status in ("auto", "approved")
    assert read.await_count == (2 if public else 1)
    sql = str(db.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert ("review_status NOT IN" in sql) is not public


async def test_counts_reapply_timeout_after_transient_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import db_resilience

    db = AsyncMock()
    result = MagicMock()
    result.mappings.return_value = []
    db.execute.side_effect = [ConnectionError("disconnected"), result]
    monkeypatch.setattr(db_resilience, "is_transient_db_error", lambda _: True)
    timeout = AsyncMock()
    monkeypatch.setattr(search, "apply_statement_timeout", timeout)
    assert await search.landing_counts(db, "Gurugram") == []
    assert timeout.await_count == db.execute.await_count == 2


async def test_invalidation_retries_once_and_serves_fresh_snapshot() -> None:
    stale = ContentManifest(items=[], truncated=True)
    fresh = ContentManifest(items=[], truncated=False)

    async def read() -> ContentManifest:
        if load.await_count == 1:
            served.invalidate_served_keys()
            return stale
        return fresh

    load = AsyncMock(side_effect=read)
    assert await served.default_manifest(load) == (fresh, 0)
    assert load.await_count == 2


async def test_landing_timeout_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.api.api_v1.endpoints import properties
    from app.core.exceptions import ServiceUnavailableException
    from app.services.property import search_orchestration

    monkeypatch.setattr(properties, "landing_counts", AsyncMock(side_effect=TimeoutError()))
    monkeypatch.setattr(search_orchestration, "is_statement_timeout", lambda _: True)
    with pytest.raises(ServiceUnavailableException) as failure:
        await properties.get_landing_counts("Gurgaon", AsyncMock())
    assert failure.value.status_code == 503
    assert failure.value.headers and int(failure.value.headers["Retry-After"]) > 0
