"""One bad record costs a scraper that record only, and the counts match the table."""

from __future__ import annotations

from datetime import date
from importlib import import_module

import pytest
from sqlalchemy import func, select

from app.models.data_hub import (
    BankRate,
    CircleRate,
    GazetteNotification,
    ReraComplaint,
)


def _circle_rate(n: int, price: object) -> dict:
    return {
        "sector": f"Sector {n}",
        "property_type": "residential",
        "revision_year": 2026,
        "slug": f"sector-{n}",
        "rate_per_sqyd": price,
    }


def _bank_rate(n: int, price: object) -> dict:
    return {
        "bank_name": f"Bank {n}",
        "rate_type": "home_loan",
        "effective_date": date(2026, 1, 1),
        "rate_value": price,
    }


def _gazette(n: int, price: object) -> dict:
    return {"title": f"Notice {n}", "relevance_score": price}


def _complaint(n: int, price: object) -> dict:
    return {"order_number": f"O/{n}", "penalty_amount": price}


@pytest.mark.parametrize(
    ("scraper", "model", "record"),
    [
        ("circle_rates.CircleRateScraper", CircleRate, _circle_rate),
        ("bank_rates.BankRateScraper", BankRate, _bank_rate),
        ("gazette.GazetteScraper", GazetteNotification, _gazette),
        ("rera_complaints.ReraComplaintScraper", ReraComplaint, _complaint),
    ],
)
async def test_a_bad_record_loses_only_itself(db_session, scraper, model, record):
    module, name = scraper.split(".")
    instance = getattr(import_module(f"app.services.data_hub.{module}"), name)()
    records = [record(1, 1), record(2, "not a number"), record(3, 3)]

    stats = await instance._upsert(db_session, records)

    stored = (await db_session.execute(select(func.count()).select_from(model))).scalar_one()
    assert stored == 2
    assert stats == {"found": 3, "upserted": 2, "failed": 1}
