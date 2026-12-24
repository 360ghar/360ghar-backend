"""Pins the shared auction price parser used by the bank, MDA and aggregator scrapers."""

from __future__ import annotations

from itertools import permutations

import pytest

from app.services.data_hub import aggregator_eauctions, mda_auctions
from app.services.data_hub import utils as data_hub_utils


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("₹12,50,000", 1_250_000.0),
        ("1250000", 1_250_000.0),
        ("Rs. 12 Lakh", 1_200_000.0),
        ("12 Lac", 1_200_000.0),
        ("₹1.25 Crore", 12_500_000.0),
        ("1.5 Cr", 15_000_000.0),
        (".5 Crore", 5_000_000.0),
        ("Rs. 12.50/- Lakh", 1_250_000.0),
        ("INR 12 Lakh", 1_200_000.0),
        # A plain number followed by words must not be multiplied by a unit.
        ("500000 (Five Lakh)", 500_000.0),
        ("", None),
        ("price on request", None),
    ],
)
def test_parse_currency_values(raw: str, expected: float | None) -> None:
    assert data_hub_utils._parse_currency(raw) == expected


def test_scrapers_share_the_utils_parser() -> None:
    assert mda_auctions._parse_currency is data_hub_utils._parse_currency
    assert aggregator_eauctions._parse_currency is data_hub_utils._parse_currency
    assert not hasattr(mda_auctions, "_parse_price")
    assert not hasattr(aggregator_eauctions, "_parse_price")


def test_aggregator_card_keeps_lakh_and_crore_units() -> None:
    scraper = aggregator_eauctions.AggregatorEauctionsScraper.__new__(
        aggregator_eauctions.AggregatorEauctionsScraper
    )
    html = (
        '<div class="auction-card">Flat in Noida Reserve Price: 1.5 Crore Sale notice issued</div>'
    )
    source_cfg = {"source": "aggregator", "bank": "Test", "url": "https://example.test"}
    records = scraper._parse_auction_html(html, source_cfg)
    assert [r["reserve_price"] for r in records if "reserve_price" in r] == [15_000_000.0]


@pytest.mark.parametrize(
    "description_header", ["Property", "Property Description", "Property Name", "Description"]
)
def test_mda_auction_column_order(description_header: str) -> None:
    scraper = mda_auctions.MdaAuctionScraper()
    source = {"source": "mda", "url": "https://example.test"}
    columns = [
        (description_header, "Flat 1"),
        ("EMD Amount", "1,00,000"),
        ("Reserve Price", "10 Lakh"),
    ]
    address = ("Address", "Road 2, Meerut")
    number = ("Property No", "7")
    for extra in [
        [],
        [number],
        [address],
        [address, number],
        [address, ("Property Type", "Apartment")],
    ]:
        for order in permutations(columns + extra):
            headers = "".join(f"<th>{title}</th>" for title, _ in order)
            cells = "".join(f"<td>{value}</td>" for _, value in order)
            html = f"<table><tr>{headers}</tr><tr>{cells}</tr></table>"
            (row,) = scraper._parse_auction_html(html, source)
            assert row["emd_amount"] == 100_000.0
            assert row["reserve_price"] == 1_000_000.0
            assert row["property_description"] == "Flat 1"
            assert row["full_address"] == (address[1] if address in extra else "Flat 1")
            assert row["property_type"] == "apartment"


def test_mda_unit_keys_are_stable_under_reordering_and_numbered_title_edits() -> None:
    fields = [
        ("address", "Tower 3"),
        ("location", "Sector 57"),
        ("property description", "Residential plot"),
        ("property name", "Riverside"),
    ]

    def key(labels: list[tuple[str, str]]) -> str:
        headers, cells = zip(*labels, strict=True)
        return mda_auctions._notice(list(headers), list(cells)).key

    for labels in [fields, [*fields, ("property no", "7")]]:
        expected = key(labels)
        for order in permutations(labels):
            assert key(list(order)) == expected
    assert key([("property no", "7"), ("description", "Plot")]) == key(
        [("property number", "7"), ("description", "Residential plot")]
    )
    assert key([("address", "A"), ("description", "Flat 1")]) != key(
        [("address", "A"), ("description", "Flat 2")]
    )
