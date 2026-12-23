"""Unlinked demo rows must not accumulate or interfere with operational queries."""

from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.endpoints.data_hub.neighbourhood import get_neighbourhood_score
from app.models.core import BugReport
from app.models.data_hub import NeighbourhoodScore
from app.models.enums import PropertyType
from app.services.data_hub.neighbourhood import NeighbourhoodScraper

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_unlinked_score_does_not_exclude_unscored_listings(db_session, test_properties):
    future = datetime.now(UTC) + timedelta(days=1)
    fresh, stale, unscored, missing = test_properties[:4]
    missing.latitude = None
    test_properties[4].is_seed_data = True
    db_session.add_all(
        [
            NeighbourhoodScore(listing_id=None, stale_after=future),
            NeighbourhoodScore(listing_id=fresh.id, stale_after=future),
            NeighbourhoodScore(listing_id=stale.id, stale_after=future - timedelta(days=2)),
        ]
    )
    await db_session.flush()
    selected = {row[0] for row in await NeighbourhoodScraper()._get_listings_to_score(db_session)}
    assert {unscored.id, stale.id} <= selected
    assert not {missing.id, fresh.id, test_properties[4].id} & selected


async def test_example_bugs_are_local_and_repeatable(db_session, monkeypatch, test_user):
    loader = import_module("seed_data.loaders.03_seed_loader")
    sample = {
        "source": "mobile",
        "title": "Example report",
        "description": "Sample issue",
        "severity": "medium",
        "bug_type": "functionality_bug",
    }
    test_user.is_seed_data = True
    await db_session.flush()
    monkeypatch.setattr(loader.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(loader.settings, "DATABASE_URL", "postgresql://hosted.example/db")
    assert (await loader.load_example_bugs(db_session, [sample]))["created"] == 0
    for override in ("host=hosted.example", "hostaddr=192.0.2.1", "service=remote"):
        monkeypatch.setattr(
            loader.settings, "DATABASE_URL", f"postgresql://localhost/db?{override}"
        )
        assert (await loader.load_example_bugs(db_session, [sample]))["created"] == 0
    monkeypatch.setattr(loader.settings, "DATABASE_URL", "postgresql://localhost/test_db")
    monkeypatch.setattr(loader.settings, "ENVIRONMENT", "production")
    assert (await loader.load_example_bugs(db_session, [sample]))["created"] == 0
    monkeypatch.setattr(loader.settings, "ENVIRONMENT", "test")
    assert (await loader.load_example_bugs(db_session, [sample]))["created"] == 1
    assert (await loader.load_example_bugs(db_session, [sample]))["created"] == 0
    rows = (
        await db_session.scalars(select(BugReport).where(BugReport.title == sample["title"]))
    ).all()
    assert len(rows) == 1
    assert rows[0].tags == ["seed"]
    assert rows[0].user_id == test_user.id


async def test_failed_score_does_not_discard_other_writes(db_session, test_properties):
    first, last = test_properties[:2]
    future = datetime.now(UTC) + timedelta(days=1)
    batch = [{"listing_id": i, "stale_after": future} for i in [first.id, -1, last.id]]
    # Give the batch its own commit boundary within the fixture transaction.
    async with AsyncSession(
        bind=await db_session.connection(), join_transaction_mode="create_savepoint"
    ) as writer:
        stats = await NeighbourhoodScraper()._upsert(writer, batch)
    assert stats == {"upserted": 2, "failed": 1, "found": 3}
    assert [r["_upsert_succeeded"] for r in batch] == [True, False, True]
    for listing in (first, last):
        assert (await get_neighbourhood_score(listing.id, db_session)).listing_id == listing.id
    first.property_type = PropertyType.pg
    first.listing_preferences = {"moderation_status": "paused"}
    last.is_available = False
    await db_session.flush()
    for listing in (first, last):
        with pytest.raises(HTTPException) as exc:
            await get_neighbourhood_score(listing.id, db_session)
        assert exc.value.status_code == 404
