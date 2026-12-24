from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.models.enums import AuctionPropertyType

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


def normalize_address(addr: str) -> str:
    """Lowercase, collapse whitespace, standardize 'sector', 'gurgaon'/'gurugram'."""
    addr = addr.lower().strip()
    addr = unicodedata.normalize("NFKD", addr)
    addr = re.sub(r"\s+", " ", addr)
    # Standardize gurgaon/gurugram
    addr = re.sub(r"\bgurgaon\b", "gurugram", addr)
    # Standardize sector notation: sec-57, sec 57 → sector 57
    addr = re.sub(r"\bsec(?:tor)?[\s\-\.]+(\d+)", r"sector \1", addr)
    return addr


def address_hash(addr: str) -> str:
    """SHA-256 of normalized address for dedup."""
    return hashlib.sha256(normalize_address(addr).encode()).hexdigest()


def generate_slug(*parts: str) -> str:
    """Kebab-case URL slug from parts."""
    combined = " ".join(str(p) for p in parts if p is not None)
    slug = combined.lower()
    slug = unicodedata.normalize("NFKD", slug)
    slug = re.sub(r"[^\w\s-]", "", slug)
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"-+", "-", slug)
    return slug.strip("-")


def canonical_city(value: str | None) -> str:
    """The stored spelling of a filed district, and therefore its identity.

    The district is the city on both derived surfaces (``micro_market`` and
    ``market_pulse``), and the registers spell one district inconsistently —
    ``Gurugram`` in one filing, ``gurugram`` in the next. Case is not identity, so
    every write and every lookup that means "which place is this" goes through
    here. Both unique constraints that key on the city
    (``uq_micro_markets_city_slug``, ``uq_market_pulse_snapshots_city_day``) are
    case-sensitive, and the read side matches a city case-insensitively, so
    leaving the filed spelling alone let one place occupy two rows and two public
    pages with different numbers on them.

    Lowercase is the spelling the public URL already uses: the site 301s any path
    carrying an uppercase letter to its lowercase form, and the micro-market page
    links ``market.city.toLowerCase()``. Lowercasing cannot change what
    ``derive_locality`` derives either — it upper-cases the district before
    comparing it to an address component, so that parse is already case-blind.

    This is the same normalisation ``normalize_address`` already applies to the
    auction addresses in this package.
    """
    return str(value or "").strip().lower()


# Columns excluded from the upsert values dict.
_BANK_AUCTION_SKIP = {"id", "created_at", "updated_at"}

# Unique constraint columns for BankAuction upserts.
BANK_AUCTION_INDEX_ELEMENTS = ["bank_name", "normalized_address_hash", "auction_date"]

# Default set_ fields for BankAuction upsert (5 columns).
BANK_AUCTION_DEFAULT_SET: dict[str, Any] = {
    "reserve_price": "excluded",
    "emd_amount": "excluded",
    "raw_data": "excluded",
    "is_active": True,
    "source_url": "excluded",
}

# Extended set_ fields for BankAuction upsert (8 columns, used by DDA/HSVP).
BANK_AUCTION_EXTENDED_SET: dict[str, Any] = {
    **BANK_AUCTION_DEFAULT_SET,
    "property_type": "excluded",
    "area_sqft": "excluded",
    "locality": "excluded",
}


# Keyword rules that map scraper free text to an AuctionPropertyType. The first match wins.
_AUCTION_PROPERTY_TYPE_RULES: tuple[tuple[str, AuctionPropertyType], ...] = (
    ("industrial", AuctionPropertyType.industrial),
    ("factory", AuctionPropertyType.industrial),
    ("warehouse", AuctionPropertyType.industrial),
    ("godown", AuctionPropertyType.industrial),
    ("commercial", AuctionPropertyType.commercial),
    ("shop", AuctionPropertyType.commercial),
    ("office", AuctionPropertyType.commercial),
    ("showroom", AuctionPropertyType.commercial),
    ("residential", AuctionPropertyType.residential),
    ("flat", AuctionPropertyType.residential),
    ("apartment", AuctionPropertyType.residential),
    ("house", AuctionPropertyType.residential),
    ("villa", AuctionPropertyType.residential),
    ("plot", AuctionPropertyType.plot),
)


def normalize_auction_property_type(raw: object) -> str | None:
    """Map scraper text to an AuctionPropertyType value. Returns None when no rule matches."""
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text:
        return None
    if text in {member.value for member in AuctionPropertyType}:
        return text
    for keyword, kind in _AUCTION_PROPERTY_TYPE_RULES:
        if keyword in text:
            return kind.value
    return None


def auction_property_type(raw: object) -> AuctionPropertyType | None:
    """Enum form of normalize_auction_property_type, for response models."""
    value = normalize_auction_property_type(raw)
    return AuctionPropertyType(value) if value is not None else None


async def upsert_bank_auction(
    db: AsyncSession,
    rec: dict[str, Any],
    set_fields: dict[str, Any] | None = None,
) -> None:
    """Upsert a single BankAuction record.

    Args:
        db: Database session.
        rec: Record dict with BankAuction column values.
        set_fields: Fields to update on conflict. Values of "excluded" map to
            stmt.excluded.<col>; other values are used as literals.
            Defaults to BANK_AUCTION_DEFAULT_SET.

    Raises:
        Exception: On database errors (caller should handle rollback).
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models.data_hub import BankAuction

    if set_fields is None:
        set_fields = BANK_AUCTION_DEFAULT_SET

    rec.setdefault("is_active", True)
    rec.setdefault("auction_date", date(1970, 1, 1))
    if "property_type" in rec:
        rec["property_type"] = normalize_auction_property_type(rec["property_type"])

    stmt = pg_insert(BankAuction).values(
        **{k: v for k, v in rec.items() if hasattr(BankAuction, k) and k not in _BANK_AUCTION_SKIP}
    )

    resolved_set: dict[str, Any] = {}
    for key, val in set_fields.items():
        if val == "excluded":
            resolved_set[key] = getattr(stmt.excluded, key)
        else:
            resolved_set[key] = val

    stmt = stmt.on_conflict_do_update(
        index_elements=BANK_AUCTION_INDEX_ELEMENTS,
        set_=resolved_set,
    )
    await db.execute(stmt)


def extract_pdf_text(pdf_bytes: bytes) -> str:
    """Extract text from PDF bytes using pdfplumber."""
    try:
        import io

        import pdfplumber

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            return "\n".join(page.extract_text() or "" for page in pdf.pages)
    except Exception as e:
        logger.warning("PDF text extraction failed: %s", e)
        return ""


# Keywords for gazette relevance classification
_GAZETTE_KEYWORDS: dict[str, list[str]] = {
    "land_acquisition": ["land acquisition", "section 4", "section 6", "compensation", "award"],
    "rate_revision": ["circle rate", "collector rate", "revised rate", "dlc rate"],
    "policy": ["master plan", "policy", "regulation", "act", "ordinance", "amendment"],
    "clu_change": ["change of land use", "clu", "zoning", "land use change", "conversion"],
}


def classify_gazette_relevance(text: str) -> tuple[list[str], float]:
    """
    Keyword-match gazette text to categories.
    Returns (tags: list[str], relevance_score: float 0.0-1.0).
    """
    text_lower = text.lower()
    matched_tags = []
    total_hits = 0
    for tag, keywords in _GAZETTE_KEYWORDS.items():
        hits = sum(1 for kw in keywords if kw in text_lower)
        if hits:
            matched_tags.append(tag)
            total_hits += hits
    # Score: capped at 1.0, scales with keyword density
    score = min(1.0, total_hits / 5.0)
    return matched_tags, round(score, 2)


# Haryana stamp duty rates
_STAMP_DUTY_RATES = {
    "male": 0.07,  # 7%
    "female": 0.05,  # 5%
    "joint": 0.06,  # 6%
}
_REGISTRATION_FEE_RATE = 0.01  # 1%


def calculate_stamp_duty(value: float, buyer_type: str) -> float:
    """Calculate Haryana stamp duty. buyer_type: 'male'|'female'|'joint'."""
    rate = _STAMP_DUTY_RATES.get(buyer_type.lower(), _STAMP_DUTY_RATES["male"])
    return round(value * rate, 2)


def calculate_registration_fee(value: float) -> float:
    """Registration fee = 1% of property value."""
    return round(value * _REGISTRATION_FEE_RATE, 2)


def calculate_builder_score(total_complaints: int, total_projects: int) -> float:
    """
    0-100 composite builder score.
    Starts at 100, deducted by complaint ratio.
    Zero projects → score of 50 (unknown).
    """
    if total_projects == 0:
        return 50.0
    complaint_ratio = total_complaints / total_projects
    # Each complaint per project deducts 15 points, capped at 0
    score = max(0.0, 100.0 - (complaint_ratio * 15.0))
    return round(score, 1)


# =============================================================================
# Shared auction parsing utilities
# =============================================================================


# A price written as "12 Lakh", ".5 Crore" or "12.50/- Lakh". Anchored to the start, so a
# plain number followed by words ("500000 (Five Lakh)") is read as the number.
_LAKH_CRORE_PRICE = re.compile(
    r"^\s*(\d*\.?\d+)\s*(?:/-)?\s*(lakhs?|lacs?|crores?|cr)\b", re.IGNORECASE
)


def _parse_currency(val: str) -> float | None:
    """Extract a numeric price from a string like '₹ 1,25,00,000', '1.25 Crore' or '12500000'."""
    if not val:
        return None
    cleaned = re.sub(r"INR", "", val, flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    unit = _LAKH_CRORE_PRICE.match(cleaned)
    if unit:
        multiplier = 10_000_000 if unit.group(2).lower().startswith("cr") else 100_000
        return float(unit.group(1)) * multiplier
    # Remove any remaining non-numeric chars except dot
    cleaned = re.sub(r"[^\d.]", "", cleaned)
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_date(val: str) -> date | None:
    """Try common Indian date formats."""
    for fmt in (
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%Y-%m-%d",
        "%d.%m.%Y",
        "%d %b %Y",
        "%d %B %Y",
        "%B %d, %Y",
        "%b %d, %Y",
    ):
        try:
            return datetime.strptime(val.strip(), fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


def _infer_property_type(text: str, category_map: dict[str, str]) -> str | None:
    """Guess property_type from description text using provided category map."""
    text_lower = text.lower()
    # Check multi-word phrases first (longer match wins)
    for keyword in sorted(category_map.keys(), key=len, reverse=True):
        if keyword in text_lower:
            return category_map[keyword]
    return None


_CITY_NAMES = {
    "greater noida": "Greater Noida",
    "noida": "Noida",
    "gurugram": "Gurugram",
    "gurgaon": "Gurugram",
    "faridabad": "Faridabad",
    "ghaziabad": "Ghaziabad",
    "meerut": "Meerut",
    "chandigarh": "Chandigarh",
    "mohali": "Chandigarh",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
    "thane": "Mumbai",
    "bangalore": "Bangalore",
    "bengaluru": "Bangalore",
    "pune": "Pune",
    "hyderabad": "Hyderabad",
    "chennai": "Chennai",
    "kolkata": "Kolkata",
    "calcutta": "Kolkata",
    "ahmedabad": "Ahmedabad",
    "jaipur": "Jaipur",
    "lucknow": "Lucknow",
    "delhi": "Delhi",
}
_LOCALITY_CITIES = {
    "indirapuram": "Ghaziabad",
    "vaishali": "Ghaziabad",
    "narela": "Delhi",
    "jhilmil": "Delhi",
    "nangloi": "Delhi",
    "dwarka": "Delhi",
    "rohini": "Delhi",
    "saket": "Delhi",
    "karol bagh": "Delhi",
    "lajpat nagar": "Delhi",
}
_CITY = "|".join(_CITY_NAMES)
_CITY_RE = re.compile(rf"\b(?:{_CITY})\b", re.IGNORECASE)
_LOCALITY_RE = re.compile(rf"\b(?:{'|'.join(_LOCALITY_CITIES)})\b", re.IGNORECASE)
# "Mehrauli-Gurgaon Road", "Jaipur House" and "Delhi NCR" do not say where the property is.
_NOT_A_CITY_RE = re.compile(
    rf"\b(?:(?:{_CITY})[\s/-]+)*(?:{_CITY})\s+(?:link\s+)?"
    r"(?:road|rd|marg|mor|house|expressway|highway|bypass)\b(?!\s*(?:no\b|number\b|\d))"
    r"|\bdelhi[\s/(-]*ncr\b",
    re.IGNORECASE,
)


def _detect_city(text: str) -> str:
    """The city a listing names, or an empty string.

    The last city wins, because an address ends with its city and a bank branch comes
    before the property. A locality counts only without a city name, and a road,
    landmark or region name only when the text has nothing better.
    """
    address = _NOT_A_CITY_RE.sub(" ", text)
    for source in (address, text):
        for pattern, cities in ((_CITY_RE, _CITY_NAMES), (_LOCALITY_RE, _LOCALITY_CITIES)):
            if names := pattern.findall(source):
                return cities[names[-1].lower()]
    return ""


def _extract_city_from_text(text: str, known_cities: list[str]) -> str | None:
    """Extract city name from text by matching known city names."""
    text_lower = text.lower()
    for city in known_cities:
        if city.lower() in text_lower:
            return city
    return None


# "sq ft", "Sq. Yds.", "sqmtr", "square metres": the letters after "sq" name the unit.
_AREA_UNIT = re.compile(
    r"sq(?:uare)?[\s.-]*(ft|feet|foot|yd|yard|m)|(sft|gaj|yard|kanal|marla|acre|hectare)", re.IGNORECASE
)
_AREA = re.compile(rf"(\d[\d,]*\.?\d*|\.\d+)\s*(?:{_AREA_UNIT.pattern})", re.IGNORECASE)
_SQFT_PER_UNIT = {
    "yd": 9,
    "yard": 9,
    "gaj": 9,
    "m": 10.7639,
    "kanal": 5445,
    "marla": 272.25,
    "acre": 43560,
    "hectare": 107639,
}


def _parse_area_sqft(val: str, header: str = "", assume_sqft: bool = True) -> float | None:
    """The first area in a cell, in sqft.

    A cell without a unit takes the one in its column header, as in "Area (sqm)".
    With no unit in either, assume sqft (common in Indian auctions), or give None when
    ``assume_sqft`` is False.
    """
    match = _AREA.search(val)
    if match:
        return _to_sqft(match.group(1), match.group(2) or match.group(3))
    number = re.search(r"\d[\d,]*\.?\d*|\.\d+", val)
    if not number:
        return None
    unit = _AREA_UNIT.search(val) or _AREA_UNIT.search(header)
    if not unit and not assume_sqft:
        return None
    return _to_sqft(number.group(), unit.group(1) or unit.group(2) if unit else "ft")


def _to_sqft(number: str, unit: str) -> float:
    return float(number.replace(",", "")) * _SQFT_PER_UNIT.get(unit.lower(), 1)


def _parse_notice_list_items(
    soup: BeautifulSoup,
    source_cfg: dict,
    keywords: list[str],
    base_url: str,
    city: str | None = None,
    known_cities: list[str] | None = None,
) -> list[dict]:
    """
    Parse auction notices from list-style HTML (common in DDA, YEIDA, etc.).
    Looks for anchor tags or list items containing auction-related keywords.
    """
    records: list[dict] = []

    # Find all links that might be auction notices
    for link in soup.find_all("a", href=True):
        text = link.get_text(strip=True)
        if not text or len(text) < 10:
            continue

        text_lower = text.lower()
        # Check if text contains any auction keywords
        if not any(kw in text_lower for kw in keywords):
            continue

        href = link["href"]
        if isinstance(href, list):
            href = href[0] if href else ""
        full_url = urljoin(base_url, href)

        # Try to extract details from the link text
        record = {
            "source": source_cfg["source"],
            "bank_name": source_cfg.get("bank_name", source_cfg["source"].value.upper()),
            "property_description": text,
            "source_url": full_url,
            "raw_data": {"link_text": text, "link_href": href},
        }

        # Try to extract city from text if not provided
        if city:
            record["city"] = city
        elif known_cities:
            extracted_city = _extract_city_from_text(text, known_cities)
            if extracted_city:
                record["city"] = extracted_city

        # Parse auction_date, reserve_price, emd_amount, area_sqft, locality from text
        # These patterns are common in notice list items
        date_patterns = [
            r"(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})",
            r"(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})",
        ]
        for pattern in date_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                parsed = _parse_date(match.group(1))
                if parsed:
                    record["auction_date"] = parsed
                    break

        # Price patterns
        price_match = re.search(
            r"(?:reserve|base|price|amount)[\s:]*[₹Rs]?\s*([\d,]+\.?\d*(?:\s*(?:lakhs?|lacs?|crores?|cr)\b)?)",
            text,
            re.IGNORECASE,
        )
        if price_match:
            record["reserve_price"] = _parse_currency(price_match.group(1))

        emd_match = re.search(
            r"emd[\s:]*[₹Rs]?\s*([\d,]+\.?\d*(?:\s*(?:lakhs?|lacs?|crores?|cr)\b)?)",
            text,
            re.IGNORECASE,
        )
        if emd_match:
            record["emd_amount"] = _parse_currency(emd_match.group(1))

        # Area patterns
        area_match = re.search(
            r"(?:area|size)[\s:]*([\d,]+\.?\d*\s*(?:sq\.?\s*(?:ft|yd|m|yd|meter|yard|acre|hectare)))",
            text,
            re.IGNORECASE,
        )
        if area_match:
            record["area_sqft"] = _parse_area_sqft(area_match.group(1))

        # Locality/sector patterns
        sector_match = re.search(
            r"(?:sector|scheme|locality|zone)[\s:]*([A-Za-z0-9\s\-]+)", text, re.IGNORECASE
        )
        if sector_match:
            record["locality"] = sector_match.group(1).strip()

        if record.get("property_description"):
            records.append(record)

    return records


def _parse_auction_with_fallback(
    html: str,
    source_cfg: dict,
    strategies: list[Callable[[BeautifulSoup, dict], list[dict]]],
) -> list[dict]:
    """
    Multi-strategy parsing with fallback.

    Args:
        html: HTML content to parse
        source_cfg: Source configuration
        strategies: List of parsing functions to try in order.
                   Each function receives (soup, source_cfg) and returns list of records.
                   First strategy that returns non-empty results wins.
    """
    soup = BeautifulSoup(html, "html.parser")

    for strategy in strategies:
        try:
            records = strategy(soup, source_cfg)
            if records:
                logger.info(
                    "Strategy %s returned %d records for %s",
                    strategy.__name__,
                    len(records),
                    source_cfg.get("url"),
                )
                return records
        except Exception as e:
            logger.warning(
                "Strategy %s failed for %s: %s", strategy.__name__, source_cfg.get("url"), e
            )
            continue

    logger.warning("All strategies failed for %s", source_cfg.get("url"))
    return []
