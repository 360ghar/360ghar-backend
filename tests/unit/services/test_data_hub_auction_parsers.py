"""The area, city and date parsers of the auction scrapers."""

from __future__ import annotations

from datetime import date

import pytest
from bs4 import BeautifulSoup
from hypothesis import given
from hypothesis import strategies as st

from app.models.enums import AuctionSource
from app.services.data_hub.aggregator_eauctions import AggregatorEauctionsScraper
from app.services.data_hub.hsvp_auctions import HsvpAuctionScraper
from app.services.data_hub.utils import (
    _CITY_NAMES,
    _detect_city,
    _parse_area_sqft,
    _parse_date,
    _parse_notice_list_items,
)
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
        ("2 Kanal", 10890),
        ("10 marla", 2722.5),
        ("900 sft", 900),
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
    ("text", "city"),
    [
        ("Plot 9, Sector 62, Noida", "Noida"),
        ("Plot 9, Sector 62", ""),
        ("Shop in Alpha 1, GREATER NOIDA", "Greater Noida"),
        ("Flat in Sector 78, Noida, Delhi NCR", "Noida"),
        ("Tower B, Dwarka Expressway, Gurgaon", "Gurugram"),
        ("Dwarka Sector 10, New Delhi", "Delhi"),
        ("DDA flat, Rohini", "Delhi"),
        ("Indirapuram", "Ghaziabad"),
        ("Plot at Thanesar", ""),
        ("Plot 5, Mehrauli-Gurgaon Road, New Delhi", "Delhi"),
        ("Kapashera, Old Delhi Gurgaon Road, New Delhi", "Delhi"),
        ("Noida Mor, Patparganj, Delhi", "Delhi"),
        ("Flat 3, Lucknow Road, Timarpur, Delhi", "Delhi"),
        ("Jaipur House, India Gate, New Delhi", "Delhi"),
        ("Bank of India, Nariman Point, Mumbai. Property: Shop 4, Saket, New Delhi", "Delhi"),
        ("Shop 2, Delhi Road, Saket, Meerut", "Meerut"),
        ("Flat in Indirapuram, Delhi NCR", "Ghaziabad"),
        ("Sector 150, Noida-Greater Noida Expressway", "Greater Noida"),
        ("Farm house, Mehrauli-Gurgaon Road", "Gurugram"),
        ("Residential plot, Delhi NCR", "Delhi"),
    ],
)
def test_city_text(text: str, city: str) -> None:
    assert _detect_city(text) == city


CITIES = {
    "Greater Noida": "Greater Noida",
    "Noida": "Noida",
    "Gurgaon": "Gurugram",
    "Faridabad": "Faridabad",
    "Meerut": "Meerut",
    "Mumbai": "Mumbai",
    "Jaipur": "Jaipur",
    "New Delhi": "Delhi",
}


@given(
    named=st.sampled_from(sorted(CITIES)),
    home=st.sampled_from(sorted(CITIES)),
    road=st.sampled_from(["Road", "road", "Marg", "Mor", "House", "Expressway", "Link Road"]),
)
def test_a_road_named_after_a_city_does_not_move_the_listing(
    named: str, home: str, road: str
) -> None:
    assert _detect_city(f"Plot 5, {named} {road}, {home}") == CITIES[home]
    assert _detect_city(f"Plot 5, {home}, near {named} {road}") == CITIES[home]
    assert _detect_city(f"Plot 5, Mehrauli-{named} {road}, {home}") == CITIES[home]


def test_a_size_without_a_unit_is_not_guessed_when_asked() -> None:
    assert _parse_area_sqft("250", "size", assume_sqft=False) is None
    assert _parse_area_sqft("250", "size (sqm)", assume_sqft=False) == pytest.approx(2690.975)


@pytest.mark.parametrize(
    "text", ["05/03/2026", "5-3-2026", "2026-03-05", "05.03.2026", "5 Mar 2026", "5 March 2026",
             "March 5, 2026", "Mar 5, 2026", " 2026-03-05 ", "05-Mar-2026", "5-MAR-2026",
             "05-March-2026"]
)
def test_date_text(text: str) -> None:
    assert _parse_date(text) == date(2026, 3, 5)


@given(
    day=st.dates(date(2000, 1, 1), date(2099, 12, 31)),
    fmt=st.sampled_from(["%d/%m/%Y", "%d-%m-%Y", "%d-%b-%Y", "%d-%B-%Y", "%d %b %Y", "%d %B %Y"]),
)
def test_a_date_inside_a_notice_is_read_by_every_text_parser(day: date, fmt: str) -> None:
    text = f"e-Auction of property lot 7, Auction Date: {day.strftime(fmt)} Reserve Price: 50,00,000"
    cfg = {"source": AuctionSource.sbi, "bank": "SBI", "bank_name": "SBI", "url": "https://x.test/"}

    card = AggregatorEauctionsScraper()._parse_auction_html(
        f"<div class='card'>{text}</div>", cfg
    )
    notice = _parse_notice_list_items(
        BeautifulSoup(f"<li><a href='/n'>{text}</a></li>", "html.parser"),
        cfg,
        ["auction"],
        "https://x.test",
    )
    elem = BeautifulSoup(f"<p><b>{text}</b></p>", "html.parser").b
    hsvp = HsvpAuctionScraper()._extract_from_location_context(elem, cfg, "Gurugram")

    assert [r["auction_date"] for r in (*card, *notice, hsvp)] == [day] * 3


@pytest.mark.parametrize("text", ["", "30/02/2026", "To be announced"])
def test_a_date_that_cannot_be_read_is_none(text: str) -> None:
    assert _parse_date(text) is None


@given(
    city=st.sampled_from(sorted(_CITY_NAMES)),
    sector=st.integers(1, 140),
    write=st.sampled_from([str.title, str.upper, str.lower]),
    text=st.sampled_from(["Plot 4, Sector {s}, {c}", "Sector-{s} {c} 122001", "{c} Sec {s}"]),
)
def test_the_only_city_in_a_text_is_found_whatever_the_sector(city, sector, write, text) -> None:
    assert _detect_city(text.format(s=sector, c=write(city))) == _CITY_NAMES[city]
