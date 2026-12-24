"""The area and city parsers of the auction scrapers."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.models.enums import AuctionSource
from app.services.data_hub.aggregator_eauctions import AggregatorEauctionsScraper
from app.services.data_hub.aggregator_misc import AggregatorMiscAuctionScraper
from app.services.data_hub.baanknet_auctions import BaankNetAuctionScraper
from app.services.data_hub.bank_specific_auctions import BankSpecificAuctionScraper
from app.services.data_hub.utils import _parse_area_sqft
from app.services.data_hub.yeida_auctions import YeidaAuctionScraper

SQFT_PER_UNIT = {
    "ft": 1,
    "ft.": 1,
    "feet": 1,
    "yd": 9,
    "yds.": 9,
    "yards": 9,
    "m": 10.7639,
    "mt": 10.7639,
    "mtrs": 10.7639,
    "meter": 10.7639,
    "metres": 10.7639,
}


@given(
    number=st.integers(1, 9_999_999),
    grouped=st.booleans(),
    gap=st.sampled_from(["", " "]),
    square=st.sampled_from(["sq", "sq ", "sq.", "sq. ", "Sq. ", "SQ", "square "]),
    unit=st.sampled_from(sorted(SQFT_PER_UNIT)),
)
def test_every_spelling_of_a_square_unit_converts(number, grouped, gap, square, unit) -> None:
    text = f"{number:,}" if grouped else str(number)
    area = _parse_area_sqft(f"{text}{gap}{square}{unit}")
    assert area == pytest.approx(number * SQFT_PER_UNIT[unit])


@pytest.mark.parametrize(
    ("text", "sqft"),
    [
        ("1200.5 sqft", 1200.5),
        ("200 yards", 1800),
        ("200 gaj", 1800),
        (".5 acre", 21780),
        ("2 hectares", 215278),
        # The unit belongs to the number beside it, not to the first number in the text.
        ("Plot 45, 100 sqm", 1076.39),
        ("100 sqm (119.6 sq yd)", 1076.39),
        ("100 (sqm)", 1076.39),
        ("1,200", 1200),
        ("", None),
        ("As per notice", None),
    ],
)
def test_area_text(text: str, sqft: float | None) -> None:
    assert _parse_area_sqft(text) == pytest.approx(sqft)


@pytest.mark.parametrize(
    ("header", "cell", "sqft"),
    [
        ("area (sqm)", "1,000", 10763.9),
        ("size in sq. yards", "200", 1800),
        ("area (sqft)", "1200", 1200),
        ("area (sqm)", "1200 sqft", 1200),
    ],
)
def test_a_bare_number_takes_the_unit_of_its_column(header: str, cell: str, sqft: float) -> None:
    record = YeidaAuctionScraper()._parse_table_row(
        {"source": AuctionSource.yeida, "url": "https://example.com"},
        ["scheme", header],
        ["Industrial plots", cell],
    )

    assert record["area_sqft"] == pytest.approx(sqft)


def test_the_eauction_aggregator_reads_the_unit() -> None:
    record = AggregatorEauctionsScraper()._build_record(
        ["Plot 9", "100 sq. m"],
        ["property", "area"],
        {"source": AuctionSource.bank_eauctions, "bank": "X", "url": "https://example.com"},
    )

    assert record["area_sqft"] == pytest.approx(1076.39)


@pytest.mark.parametrize(
    "scraper", [AggregatorMiscAuctionScraper, BankSpecificAuctionScraper, BaankNetAuctionScraper]
)
@pytest.mark.parametrize("city", ["Noida", "Faridabad", "Ghaziabad", "Gurugram"])
def test_a_sector_number_does_not_decide_the_city(scraper, city: str) -> None:
    assert scraper._detect_city(f"Plot 9, Sector 62, {city}") == city
