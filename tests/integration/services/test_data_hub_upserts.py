"""Integration tests for data hub upserts using column-based ON CONFLICT.

These tests verify that the index_elements-based upsert pattern works
against a real PostgreSQL instance — catching schema/code mismatches
(e.g., constraint name vs index name discrepancies) that unit tests miss.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.data_hub import (
    BankAuction,
    BankRate,
    CircleRate,
    CourtAuction,
    JamabandiCache,
    ZoningData,
)
from app.models.enums import AuctionSource
from app.services.data_hub.aggregator_eauctions import AggregatorEauctionsScraper
from app.services.data_hub.aggregator_misc import AggregatorMiscAuctionScraper
from app.services.data_hub.baanknet_auctions import BaankNetAuctionScraper
from app.services.data_hub.bank_auctions import BankAuctionScraper
from app.services.data_hub.bank_specific_auctions import BankSpecificAuctionScraper
from app.services.data_hub.court_auctions import CourtAuctionScraper
from app.services.data_hub.dda_auctions import DdaAuctionScraper
from app.services.data_hub.dfc_delhi_auctions import DFCDelhiAuctionScraper
from app.services.data_hub.drt_auctions import DRTAuctionScraper
from app.services.data_hub.hsvp_auctions import HsvpAuctionScraper
from app.services.data_hub.hsvp_procure247_auctions import HSVPProcure247AuctionScraper
from app.services.data_hub.ibbi_auctions import IBBIAuctionScraper
from app.services.data_hub.mda_auctions import MdaAuctionScraper
from app.services.data_hub.utils import address_hash
from app.services.data_hub.yeida_auctions import YeidaAuctionScraper

pytestmark = pytest.mark.integration


@pytest.fixture()
def _seed_data():
    """Minimal seed data for each model, respecting NOT NULL constraints."""
    return {
        "bank_auction": {
            "source": AuctionSource.sarfaesi,
            "bank_name": "Test Bank",
            "property_description": "Test property description",
            "city": "Test City",
            "normalized_address_hash": "abc123hash",
            "auction_date": date(2026, 1, 15),
            "reserve_price": 1000000,
            "is_active": True,
        },
        "court_auction": {
            "source": AuctionSource.ecourts,
            "case_number": "CA-2026-001",
            "city": "Test City",
            "auction_date": date(2026, 2, 20),
            "is_active": True,
        },
        "bank_rate": {
            "bank_name": "Test Bank",
            "rate_type": "home_loan_min",
            "rate_value": 8.5,
            "effective_date": date(2026, 1, 1),
        },
        "jamabandi_cache": {
            "tehsil": "Test Tehsil",
            "village": "Test Village",
            "khasra_number": "KH-001",
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
        },
        "circle_rate": {
            "sector": "Sector 1",
            "colony": "Test Colony",
            "property_type": "residential",
            "revision_year": 2026,
            "slug": "sector-1-test-colony-residential-2026",
            "rate_per_sqyd": 50000,
        },
        "zoning_data": {
            "sector": "Sector 1",
            "land_use": "residential",
            "slug": "sector-1-residential",
            "far_limit": 2.0,
        },
    }


class TestBankAuctionUpsert:
    """Verify column-based ON CONFLICT works for BankAuction."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["bank_auction"]
        insert_data = {
            k: v for k, v in data.items() if hasattr(BankAuction, k)
        }

        # First insert
        stmt = pg_insert(BankAuction).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["bank_name", "normalized_address_hash", "auction_date"],
            set_={"reserve_price": stmt.excluded.reserve_price},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        # Second insert (ON CONFLICT triggers update)
        insert_data["reserve_price"] = 2000000
        stmt2 = pg_insert(BankAuction).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["bank_name", "normalized_address_hash", "auction_date"],
            set_={"reserve_price": stmt2.excluded.reserve_price},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        # Verify the value was updated
        row = await db_session.execute(
            select(BankAuction).where(
                BankAuction.bank_name == "Test Bank",
                BankAuction.normalized_address_hash == "abc123hash",
                BankAuction.auction_date == date(2026, 1, 15),
            )
        )
        auction = row.scalar_one()
        assert auction.reserve_price == 2000000


class TestCourtAuctionUpsert:
    """Verify column-based ON CONFLICT works for CourtAuction."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["court_auction"]
        insert_data = {
            k: v for k, v in data.items() if hasattr(CourtAuction, k)
        }

        # First insert
        stmt = pg_insert(CourtAuction).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["case_number", "auction_date"],
            set_={"reserve_price": stmt.excluded.reserve_price},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        # Second insert (ON CONFLICT triggers update)
        insert_data["reserve_price"] = 500000
        stmt2 = pg_insert(CourtAuction).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["case_number", "auction_date"],
            set_={"reserve_price": stmt2.excluded.reserve_price},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        row = await db_session.execute(
            select(CourtAuction).where(
                CourtAuction.case_number == "CA-2026-001",
                CourtAuction.auction_date == date(2026, 2, 20),
            )
        )
        auction = row.scalar_one()
        assert auction.reserve_price == 500000


class TestBankRateUpsert:
    """Verify column-based ON CONFLICT works for BankRate."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["bank_rate"]
        insert_data = {k: v for k, v in data.items() if hasattr(BankRate, k)}

        stmt = pg_insert(BankRate).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["bank_name", "rate_type", "effective_date"],
            set_={"rate_value": stmt.excluded.rate_value},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        insert_data["rate_value"] = 9.0
        stmt2 = pg_insert(BankRate).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["bank_name", "rate_type", "effective_date"],
            set_={"rate_value": stmt2.excluded.rate_value},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        row = await db_session.execute(
            select(BankRate).where(
                BankRate.bank_name == "Test Bank",
                BankRate.rate_type == "home_loan_min",
                BankRate.effective_date == date(2026, 1, 1),
            )
        )
        rate = row.scalar_one()
        assert rate.rate_value == 9.0


class TestJamabandiCacheUpsert:
    """Verify column-based ON CONFLICT works for JamabandiCache."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["jamabandi_cache"]
        insert_data = {
            k: v for k, v in data.items() if hasattr(JamabandiCache, k)
        }

        stmt = pg_insert(JamabandiCache).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["tehsil", "village", "khasra_number"],
            set_={"khewat_number": stmt.excluded.khewat_number},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        insert_data["khewat_number"] = "KW-999"
        stmt2 = pg_insert(JamabandiCache).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["tehsil", "village", "khasra_number"],
            set_={"khewat_number": stmt2.excluded.khewat_number},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        row = await db_session.execute(
            select(JamabandiCache).where(
                JamabandiCache.tehsil == "Test Tehsil",
                JamabandiCache.village == "Test Village",
                JamabandiCache.khasra_number == "KH-001",
            )
        )
        cache = row.scalar_one()
        assert cache.khewat_number == "KW-999"


class TestCircleRateUpsert:
    """Verify column-based ON CONFLICT works for CircleRate."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["circle_rate"]
        insert_data = {
            k: v for k, v in data.items() if hasattr(CircleRate, k)
        }

        stmt = pg_insert(CircleRate).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["sector", "colony", "property_type", "revision_year"],
            set_={"rate_per_sqyd": stmt.excluded.rate_per_sqyd},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        insert_data["rate_per_sqyd"] = 60000
        stmt2 = pg_insert(CircleRate).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["sector", "colony", "property_type", "revision_year"],
            set_={"rate_per_sqyd": stmt2.excluded.rate_per_sqyd},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        row = await db_session.execute(
            select(CircleRate).where(
                CircleRate.sector == "Sector 1",
                CircleRate.colony == "Test Colony",
                CircleRate.property_type == "residential",
                CircleRate.revision_year == 2026,
            )
        )
        rate = row.scalar_one()
        assert rate.rate_per_sqyd == 60000


class TestZoningDataUpsert:
    """Verify column-based ON CONFLICT works for ZoningData."""

    async def test_insert_and_upsert(
        self, db_session: AsyncSession, _seed_data: dict
    ) -> None:
        data = _seed_data["zoning_data"]
        insert_data = {
            k: v for k, v in data.items() if hasattr(ZoningData, k)
        }

        stmt = pg_insert(ZoningData).values(**insert_data)
        stmt = stmt.on_conflict_do_update(
            index_elements=["sector", "land_use"],
            set_={"far_limit": stmt.excluded.far_limit},
        )
        result = await db_session.execute(stmt)
        assert result.rowcount in (1, -1)

        insert_data["far_limit"] = 3.5
        stmt2 = pg_insert(ZoningData).values(**insert_data)
        stmt2 = stmt2.on_conflict_do_update(
            index_elements=["sector", "land_use"],
            set_={"far_limit": stmt2.excluded.far_limit},
        )
        result2 = await db_session.execute(stmt2)
        assert result2.rowcount in (1, -1)

        row = await db_session.execute(
            select(ZoningData).where(
                ZoningData.sector == "Sector 1",
                ZoningData.land_use == "residential",
            )
        )
        zone = row.scalar_one()
        assert zone.far_limit == 3.5


@pytest_asyncio.fixture
async def auction_session(db_session):
    """The scraper commits each batch. Keep those commits inside the test rollback."""
    connection = await db_session.connection()
    async with AsyncSession(bind=connection, join_transaction_mode="create_savepoint") as session:
        yield session


@pytest.mark.parametrize(
    "scraper_type",
    [
        AggregatorEauctionsScraper,
        AggregatorMiscAuctionScraper,
        BaankNetAuctionScraper,
        BankAuctionScraper,
        BankSpecificAuctionScraper,
        CourtAuctionScraper,
        DdaAuctionScraper,
        DFCDelhiAuctionScraper,
        DRTAuctionScraper,
        HsvpAuctionScraper,
        HSVPProcure247AuctionScraper,
        IBBIAuctionScraper,
        MdaAuctionScraper,
        YeidaAuctionScraper,
    ],
)
async def test_bad_auction_preserves_successful_neighbors(
    auction_session, _seed_data, scraper_type
):
    """An invalid row cannot erase previously counted writes at any auction source."""
    scraper = scraper_type()
    if scraper_type is CourtAuctionScraper:
        record, key = _seed_data["court_auction"], CourtAuction.case_number
    else:
        record, key = _seed_data["bank_auction"], BankAuction.bank_name

    rows = [{**record, key.key: value} for value in ("first", None, "last")]
    assert await scraper._upsert(auction_session, rows) == {"found": 3, "upserted": 2, "failed": 1}
    assert (await auction_session.scalars(select(key).order_by(key))).all() == ["first", "last"]
    assert await scraper._upsert(auction_session, [rows[1]]) == {
        "found": 1,
        "upserted": 0,
        "failed": 1,
    }
    assert (await auction_session.scalars(select(key).order_by(key))).all() == ["first", "last"]


@pytest.mark.parametrize(
    "scraper_type,city,updates_locality",
    [
        (BankAuctionScraper, "Delhi NCR", False),
        (DdaAuctionScraper, "Delhi", True),
        (HsvpAuctionScraper, "Gurugram", True),
        (YeidaAuctionScraper, "Delhi NCR", False),
    ],
)
async def test_source_defaults_and_conflict_fields(
    auction_session, _seed_data, scraper_type, city, updates_locality
):
    row = _seed_data["bank_auction"]
    del row["city"]
    if scraper_type is not BankAuctionScraper:
        row["auction_date"] = row["auction_date"].isoformat()
    updates = [{**row, "locality": place} for place in ("old", "new")]
    assert await scraper_type()._upsert(auction_session, updates) == {
        "found": 2,
        "upserted": 2,
        "failed": 0,
    }
    stored = (await auction_session.scalars(select(BankAuction))).one()
    assert stored.city == city
    assert stored.auction_date == date(2026, 1, 15)
    assert stored.locality == ("new" if updates_locality else "old")


@pytest.mark.parametrize(
    "scraper_type",
    [
        AggregatorMiscAuctionScraper,
        BaankNetAuctionScraper,
        DFCDelhiAuctionScraper,
        DRTAuctionScraper,
        HSVPProcure247AuctionScraper,
        IBBIAuctionScraper,
    ],
)
def test_auction_source_dates_use_the_same_calendar_day(scraper_type):
    leap_day = date(2028, 2, 29)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y", "%B %d, %Y"):
        assert scraper_type._parse_date(leap_day.strftime(fmt)) == leap_day
    assert scraper_type._parse_date("2027-02-29") == date(1970, 1, 1)


@pytest.mark.parametrize("invalid", [object(), float("nan")])
async def test_auction_json_bind_error_preserves_valid_neighbors(
    auction_session, _seed_data, invalid
):
    rows = [{**_seed_data["bank_auction"], "bank_name": name} for name in ("first", "bad", "last")]
    rows[1]["raw_data"] = {"invalid": invalid}
    result = await BankAuctionScraper()._upsert(auction_session, rows)
    assert result == {"found": 3, "upserted": 2, "failed": 1}
    names = await auction_session.scalars(
        select(BankAuction.bank_name).order_by(BankAuction.bank_name)
    )
    assert names.all() == ["first", "last"]


async def test_auction_writer_type_errors_are_not_skipped(auction_session, monkeypatch):
    async def broken_writer(db, rec):
        raise TypeError("unexpected writer bug")

    scraper = BankAuctionScraper()
    monkeypatch.setattr(scraper, "_write_auction", broken_writer)
    with pytest.raises(TypeError, match="unexpected writer bug"):
        await scraper._upsert(auction_session, [{"raw_data": {"ok": True}}])


@pytest.mark.parametrize("address_first", [False, True])
async def test_mda_refresh_preserves_id_and_corrects_description(auction_session, address_first):
    # The old parser used the first cell as the description and the last address-like
    # cell for deduplication. The saved notice also supplies its original headers.
    fields = [("Address", "Road 2, Meerut"), ("Property Description", "Flat 1")]
    if not address_first:
        fields.reverse()
    stored = BankAuction(
        bank_name="MDA",
        source=AuctionSource.mda,
        auction_date=date(2026, 1, 15),
        property_description="100000",
        full_address=fields[-1][1],
        normalized_address_hash=address_hash(fields[-1][1]),
        raw_data={
            "headers": ["emd", *(title.lower() for title, _ in fields), "auction date"],
            "cells": ["100000", *(value for _, value in fields), "15/01/2026"],
        },
    )
    auction_session.add(stored)
    await auction_session.flush()
    original_id = stored.id
    html = """<table>
        <tr><th>EMD</th><th>Property Description</th><th>Address</th><th>Auction Date</th></tr>
        <tr><td>110000</td><td>Flat 1</td><td>Road 2, Meerut</td><td>15/01/2026</td></tr>
        <tr><td>120000</td><td>Flat 1</td><td>Road 3, Meerut</td><td>15/01/2026</td></tr>
    </table>"""
    scraper = MdaAuctionScraper()
    for _ in range(2):
        notices = scraper._parse_auction_html(
            html, {"source": AuctionSource.mda, "url": "https://example.test"}
        )
        stats = await scraper._upsert(auction_session, notices)
        assert stats == {"found": 2, "upserted": 2, "failed": 0}
        rows = (await auction_session.scalars(select(BankAuction).order_by(BankAuction.id))).all()
        assert len(rows) == 2
        assert rows[0].id == original_id
        assert rows[0].property_description == "Flat 1"
        assert rows[0].full_address == "Road 2, Meerut"
        assert rows[0].normalized_address_hash == address_hash("mda\0Road 2, Meerut\0unit\0Flat 1")
        assert rows[1].normalized_address_hash == address_hash("mda\0Road 3, Meerut\0unit\0Flat 1")
        assert rows[0].emd_amount == 110000
        assert rows[1].full_address == "Road 3, Meerut"


@pytest.mark.parametrize("has_address", [False, True])
@pytest.mark.parametrize("number_first", [False, True])
async def test_mda_numbers_disambiguate_matching_descriptions(
    auction_session, has_address, number_first
):
    description = "Residential plot"
    address = "Road 2" if has_address else description
    scraper = MdaAuctionScraper()
    source = {"source": AuctionSource.mda, "url": "https://example.test"}

    def parse(number, price, reverse):
        fields = [("Property No.", number), ("Property Description", description)]
        if not reverse:
            fields.reverse()
        if has_address:
            fields.insert(0, ("Address", address))
        fields.extend([("Reserve Price", price), ("Auction Date", "15/01/2026")])
        headers = "".join(f"<th>{label}</th>" for label, _ in fields)
        cells = "".join(f"<td>{value}</td>" for _, value in fields)
        (record,) = scraper._parse_auction_html(
            f"<table><tr>{headers}</tr><tr>{cells}</tr></table>", source
        )
        return record

    # The final property column used to supply the identity, even for a shared description.
    original = parse("7", "100", number_first)
    legacy_address = description if number_first else "7"
    stored = BankAuction(
        **{**original, "full_address": legacy_address},
        normalized_address_hash=address_hash(legacy_address),
    )
    auction_session.add(stored)
    await auction_session.flush()
    original_id = stored.id

    for index, order in enumerate([number_first, not number_first]):
        records = [parse("8", "800", order), parse("7", str(700 + index), order)]
        assert await scraper._upsert(auction_session, records) == {
            "found": 2, "upserted": 2, "failed": 0,
        }
        rows = (await auction_session.scalars(select(BankAuction).order_by(BankAuction.id))).all()
        assert len(rows) == 2
        assert rows[0].id == original_id
        assert rows[0].normalized_address_hash != rows[1].normalized_address_hash
        assert [r.reserve_price for r in rows] == [700 + index, 800]
        assert all(r.property_description == description and r.full_address == address for r in rows)
        assert "7" in rows[0].raw_data["cells"]
        assert "8" in rows[1].raw_data["cells"]


@pytest.mark.parametrize("stale", [False, True])
async def test_mda_rekey_never_moves_stale_or_rejected_rows(auction_session, stale):
    scraper = MdaAuctionScraper()
    html = """<table>
        <tr><th>Address</th><th>Property Description</th><th>Auction Date</th></tr>
        <tr><td>Road 2</td><td>Flat 1</td><td>15/01/2026</td></tr>
    </table>"""
    (record,) = scraper._parse_auction_html(
        html, {"source": AuctionSource.mda, "url": "https://example.test"}
    )
    prior_address = "Other plot" if stale else "Flat 1"
    stored = BankAuction(
        **{**record, "full_address": prior_address},
        normalized_address_hash=address_hash(prior_address),
    )
    auction_session.add(stored)
    await auction_session.flush()
    original_id = stored.id
    if not stale:
        record["reserve_price"] = 10**20  # Fails only when PostgreSQL binds numeric(15, 2).
    stats = await scraper._upsert(auction_session, [record])
    assert stats["failed"] == (0 if stale else 1)
    rows = (await auction_session.scalars(select(BankAuction).order_by(BankAuction.id))).all()
    assert len(rows) == (2 if stale else 1)
    assert rows[0].id == original_id
    assert rows[0].normalized_address_hash == address_hash(prior_address)
    assert rows[0].full_address == prior_address


async def test_mda_unnumbered_units_share_a_building_without_sharing_an_id(auction_session):
    scraper = MdaAuctionScraper()
    source = {"source": AuctionSource.mda, "url": "https://example.test"}
    headers = ["Property Description", "Property Name", "Location", "Address"]
    units = [
        ("Flat 1", "Tower A", "Sec-57", "Main Road"),
        ("Flat 2", "Tower A", "Sec-57", "Main Road"),
        ("Flat 1", "Tower B", "Sec-57", "Main Road"),
        ("Flat 1", "Tower A", "Sec-58", "Main Road"),
        ("Flat 1", "Tower A", "Sec-57", "Station Road"),
    ]

    def parse(index, refresh):
        values = list(units[index])
        if refresh:
            values = [v.upper().replace("SEC-", "SECTOR ").replace(" ", "   ") for v in values]
        fields = [
            *zip(headers, values, strict=True),
            ("Auction Date", "15/01/2026"),
            ("Reserve Price", str(100 + index + 10 * refresh)),
        ]
        if refresh:
            fields.reverse()
        titles = "".join(f"<th>{label}</th>" for label, _ in fields)
        cells = "".join(f"<td>{value}</td>" for _, value in fields)
        (record,) = scraper._parse_auction_html(
            f"<table><tr>{titles}</tr><tr>{cells}</tr></table>", source
        )
        return record

    # The old address-only key belongs to the first unit, even when it is ingested last.
    stored = BankAuction(**parse(0, False), normalized_address_hash=address_hash("Main Road"))
    auction_session.add(stored)
    await auction_session.flush()
    original_id = stored.id

    original_ids = []
    for refresh in [False, True]:
        records = [parse(i, refresh) for i in reversed(range(len(units)))]
        stats = await scraper._upsert(auction_session, records)
        assert stats == {"found": len(units), "upserted": len(units), "failed": 0}
        rows = (
            await auction_session.scalars(select(BankAuction).order_by(BankAuction.reserve_price))
        ).all()
        assert len(rows) == len(units)
        assert len({row.normalized_address_hash for row in rows}) == len(units)
        assert rows[0].id == original_id
        assert [row.reserve_price for row in rows] == [
            100 + i + 10 * refresh for i in range(len(units))
        ]
        if refresh:
            assert [row.id for row in rows] == original_ids
        else:
            original_ids = [row.id for row in rows]


@pytest.mark.parametrize("has_canonical", [False, True])
async def test_mda_duplicate_notices_preserve_delivery_history(
    auction_session, test_user, has_canonical
):
    from app.models.data_hub import AuctionAlert, AuctionAlertDelivery
    from app.services.data_hub.alerts import AlertMatcherService

    source = {"source": AuctionSource.mda, "url": "https://example.test"}
    scraper = MdaAuctionScraper()
    html = """<table>
        <tr><th>Address</th><th>Property Description</th><th>Auction Date</th></tr>
        <tr><td>Main Road</td><td>Flat 1</td><td>15/01/2026</td></tr>
    </table>"""
    (record,) = scraper._parse_auction_html(html, source)
    if has_canonical:
        await scraper._upsert(auction_session, [record.copy()])
        canonical_id = await auction_session.scalar(select(BankAuction.id))
    first, duplicate = [
        BankAuction(
            **{**record, "full_address": value}, normalized_address_hash=address_hash(value)
        )
        for value in ("Flat 1", "Main Road")
    ]
    alert = AuctionAlert(user_id=test_user.id, bank_name="MDA")
    auction_session.add_all([first, duplicate, alert])
    await auction_session.flush()
    survivor_id = canonical_id if has_canonical else first.id
    prior_id, duplicate_id = first.id, duplicate.id
    delivered_at = datetime(2026, 1, 5, tzinfo=timezone.utc)
    for kind in ["bank", "court"]:
        auction_session.add(
            AuctionAlertDelivery(
                alert_id=alert.id,
                auction_id=duplicate_id,
                auction_type=kind,
                delivered_at=delivered_at,
            )
        )
    await auction_session.flush()

    for _ in range(2):
        assert (await scraper._upsert(auction_session, [record.copy()]))["upserted"] == 1
        rows = (await auction_session.scalars(select(BankAuction))).all()
        assert {row.id for row in rows} == {survivor_id, prior_id, duplicate_id}
        assert [row.id for row in rows if row.is_active] == [survivor_id]
        assert await AlertMatcherService()._find_matches(auction_session) == []
        deliveries = (await auction_session.scalars(select(AuctionAlertDelivery))).all()
        assert {(d.auction_id, d.auction_type, d.delivered_at) for d in deliveries} == {
            (duplicate_id, "bank", delivered_at),
            (survivor_id, "bank", delivered_at),
            (duplicate_id, "court", delivered_at),
        }


async def test_mda_title_edit_preserves_a_numbered_property_under_a_legacy_title_key(
    auction_session,
):
    scraper = MdaAuctionScraper()
    source = {"source": AuctionSource.mda, "url": "https://example.test"}
    html = """<table>
        <tr><th>Property No</th><th>Property Description</th><th>Auction Date</th></tr>
        <tr><td>7</td><td>Plot</td><td>15/01/2026</td></tr>
    </table>"""
    (prior,) = scraper._parse_auction_html(html, source)
    original = BankAuction(**prior, normalized_address_hash=address_hash("Plot"))
    auction_session.add(original)
    await auction_session.flush()
    original_id = original.id
    for title in ["Residential plot", "Building plot"]:
        records = scraper._parse_auction_html(html.replace("Plot", title), source)
        assert (await scraper._upsert(auction_session, records))["upserted"] == 1
        row = (await auction_session.scalars(select(BankAuction))).one()
        assert row.id == original_id
        assert row.property_description == title
