import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import Response
from sqlalchemy.dialects import postgresql

from app.api.api_v1.endpoints import content
from app.schemas.content import ContentManifest
from app.schemas.pagination import keyset_payload
from app.schemas.property import UnifiedPropertyFilter
from app.services.content import served
from app.services.property import search


@pytest.fixture(autouse=True)
def fresh_manifest(monkeypatch):
    monkeypatch.setattr(served, "_manifest_lock", asyncio.Lock())
    served.invalidate_served_keys()
    yield
    served.invalidate_served_keys()


async def test_coalesce_expire_invalidate_and_skip_non_default_manifest(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(served, "time", MagicMock(monotonic=lambda: now[0]))
    monkeypatch.setattr(content.settings, "HRERA_DATA_ENABLED", True)

    async def read(*args):
        await asyncio.sleep(0)
        return ContentManifest(items=[], truncated=False)

    load = AsyncMock(side_effect=read)
    monkeypatch.setattr(content, "_read_manifest", load)
    db = AsyncMock()

    async def fetch(kind=None, limit=5000):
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


async def test_no_negative_cache_for_failed_truncated_or_invalidated_read():
    async def publish():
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
async def test_zero_rows_only_implies_zero_total_on_first_page(monkeypatch, later):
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


async def test_counts_share_public_predicates_and_city_aliases(monkeypatch):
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
