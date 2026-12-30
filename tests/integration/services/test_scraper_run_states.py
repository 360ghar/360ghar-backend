"""A scraper run that a crash left "running" is closed when the same scraper starts again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.models.data_hub import ScraperRun
from app.models.enums import ScraperStatus
from app.services.data_hub.base_scraper import BaseScraper

pytestmark = pytest.mark.asyncio


class _Scraper(BaseScraper):
    name = "test_scraper"

    async def _scrape(self):
        return []

    async def _upsert(self, db, records):
        return {}


async def test_the_next_run_closes_only_stale_runs_of_the_same_scraper(db_session):
    now = datetime.now(UTC)
    runs = {
        (name, status, hours): ScraperRun(
            scraper_name=name, status=status, started_at=now - timedelta(hours=hours)
        )
        for name in ("test_scraper", "other_scraper")
        for status in ScraperStatus
        for hours in (0, 11, 13, 24 * 30)
    }
    db_session.add_all(runs.values())
    await db_session.flush()

    scraper = _Scraper()
    new_id = await scraper._start_run(db_session, "cron", None)

    for (name, status, hours), run in runs.items():
        await db_session.refresh(run)
        stale = name == "test_scraper" and status == ScraperStatus.running and hours > 12
        assert run.status == (ScraperStatus.failed if stale else status), (name, status, hours)
        assert bool(run.finished_at and run.error_message) == stale, (name, status, hours)
    assert (await db_session.get(ScraperRun, new_id)).status == ScraperStatus.running

    # A slow run that was closed too early still records how it ended.
    slow = runs["test_scraper", ScraperStatus.running, 13]
    await scraper._finish_run(db_session, slow.id, "success", {"found": 3})
    assert (slow.status, slow.records_found, slow.error_message) == (ScraperStatus.success, 3, None)
