"""Featured links on cached guest responses follow current public tour membership."""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from app.core.cache import CacheManager, set_cache_manager
from app.core.cache.backends.memory import InMemoryCacheBackend
from app.models.enums import TourModerationStatus, TourStatus, TourVisibility
from app.services.tour.publication import EMBED
from tests.api.test_tour_property_link import _tour


@pytest_asyncio.fixture
async def gallery_cache():
    backend = InMemoryCacheBackend()
    cache = CacheManager(backend=backend)
    await cache.connect()
    set_cache_manager(cache)
    try:
        yield backend
    finally:
        set_cache_manager(None)
        await cache.disconnect()


@pytest.mark.asyncio
async def test_guest_links_refresh_after_cache_and_never_echo_hidden_ids(
    guest_client, db_session, test_user, test_property, gallery_cache
):
    prop = test_property
    a = await _tour(db_session, test_user, property_id=prop.id)
    b = await _tour(db_session, test_user, property_id=prop.id)
    unrelated = await _tour(db_session, test_user)
    a.published_at = datetime.now(UTC) - timedelta(days=1)
    b.published_at = datetime.now(UTC)

    async def check(raw, expected, winner):
        prop.virtual_tour_url = raw
        await db_session.flush()
        detail = await guest_client.get(f"/api/v1/properties/{prop.id}")
        listed = await guest_client.get("/api/v1/properties", params={"limit": 100})
        assert detail.status_code == listed.status_code == 200
        listing = next(row for row in listed.json()["items"] if row["id"] == prop.id)
        for row in (detail.json(), listing):
            assert row["virtual_tour_url"] == expected
            assert row["tour_id"] == (winner.id if winner else None)
            if not winner:
                assert row["tour_cover_pano_url"] is None
        assert prop.virtual_tour_url == raw

    # Warm both caches with a deliberate selection older than the default.
    await check(EMBED + a.id, EMBED + a.id, a)
    hits = gallery_cache.stats.hits
    a.visibility = TourVisibility.unlisted
    await check(EMBED + a.id, EMBED + b.id, b)
    assert gallery_cache.stats.hits >= hits + 2
    await check(EMBED + unrelated.id, EMBED + b.id, b)
    await check(f"https://api.360ghar.com/share/tours/{a.id}", EMBED + b.id, b)
    await check(None, None, b)
    external = "https://external.example/view?theme=light"
    await check(external, external, b)
    await check("HTTPS://Example.org/Tour?Case=AbC", "https://Example.org/Tour?Case=AbC", b)
    b.moderation_status = TourModerationStatus.flagged
    await check(EMBED + b.id, None, None)
    await check(external, external, None)
    a.visibility = TourVisibility.private
    await check(f"https://name:pw@TOURS.360GHAR.COM.:8443/embed/{a.id}", None, None)
    a.visibility = TourVisibility.public
    a.status = TourStatus.draft
    await check(EMBED + a.id, None, None)
    a.status = TourStatus.published
    a.deleted_at = datetime.now(UTC)
    await check(EMBED + a.id, None, None)
    await check(EMBED + unrelated.id, None, None)
