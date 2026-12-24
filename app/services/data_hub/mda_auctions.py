"""MDA (Meerut Development Authority) auction scraper."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime

from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.data_hub import BankAuction
from app.models.enums import AuctionSource
from app.services.data_hub.base_scraper import BankAuctionSource
from app.services.data_hub.utils import (
    BANK_AUCTION_DEFAULT_SET,
    _parse_currency,
    address_hash,
    upsert_bank_auction,
)

logger = logging.getLogger(__name__)

_SOURCES = [
    {
        "url": "https://mdameerut.in/auctions.php",
        "source": AuctionSource.mda,
    },
]

# MDA category mapping: EWS/LIG/MIG/HIG plots → "plot", shops → "commercial"
_MDA_CATEGORY_MAP = {
    "ews": "plot",
    "lig": "plot",
    "mig": "plot",
    "hig": "plot",
    "plot": "plot",
    "shop": "commercial",
    "commercial": "commercial",
    "flat": "apartment",
    "apartment": "apartment",
    "house": "house",
    "villa": "villa",
    "industrial": "industrial",
    "institutional": "institutional",
}


def _infer_property_type(text: str) -> str | None:
    """Guess property_type from description text using MDA categories."""
    text_lower = text.lower()
    for keyword, ptype in _MDA_CATEGORY_MAP.items():
        if keyword in text_lower:
            return ptype
    return None


def _parse_date(val: str) -> date | None:
    """Try common Indian date formats."""
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y", "%B %d, %Y"):
        try:
            return datetime.strptime(val.strip(), fmt).replace(tzinfo=UTC).date()
        except ValueError:
            continue
    return None


@dataclass(frozen=True)
class _Notice:
    description: str
    address: str
    key: str
    legacy_keys: frozenset[str]


def _notice(headers: list[str], cells: list[str]) -> _Notice:
    """Prefer explicit fields, irrespective of how the notice orders its columns."""
    address = location = description = name = number = ""
    legacy_values = set()
    for header, value in zip(headers, cells, strict=False):
        if not value:
            continue
        if any(word in header for word in ("property", "description", "address", "location")):
            legacy_values.add(value)
        if "address" in header:
            address = value
        elif "location" in header:
            location = value
        elif "description" in header:
            description = value
        elif header in {"property", "property details", "property name"}:
            name = value
        elif header.rstrip(".: ") in {
            "property no",
            "property number",
            "property id",
            "property #",
        }:
            number = value
    text = description or name or number or address or location or cells[0]
    address = address or location or text
    # A building (or a generic description) can contain several lots on one date.
    # Keep the number out of the display text and separate the key parts unambiguously.
    key = address_hash(f"{address}\0{number}" if number else address)
    return _Notice(text, address, key, frozenset(address_hash(v) for v in legacy_values))


def _stored_notice(raw: object) -> _Notice | None:
    if not isinstance(raw, dict):
        return None
    headers, cells = raw.get("headers"), raw.get("cells")
    if not (isinstance(headers, list) and isinstance(cells, list) and cells):
        return None
    if not all(isinstance(value, str) for value in headers + cells):
        return None
    return _notice(headers, cells)


class MdaAuctionScraper(BankAuctionSource):
    name = "mda_auctions"
    update_fields = {
        **BANK_AUCTION_DEFAULT_SET,
        "property_description": "excluded",
        "full_address": "excluded",
    }

    async def _write_auction(self, db: AsyncSession, rec: dict) -> None:
        notice = _stored_notice(rec.get("raw_data"))
        if not notice or rec.get("source") != AuctionSource.mda or rec.get("bank_name") != "MDA":
            await super()._write_auction(db, rec)
            return

        # The previous parser keyed on the last property-like cell. Only rekey
        # a verified match, inside the same savepoint as the replacement data.
        if notice.legacy_keys - {notice.key}:
            rows = (
                await db.scalars(
                    select(BankAuction)
                    .where(
                        BankAuction.source == AuctionSource.mda,
                        BankAuction.bank_name == "MDA",
                        BankAuction.auction_date == rec.get("auction_date", date(1970, 1, 1)),
                        BankAuction.normalized_address_hash.in_(notice.legacy_keys | {notice.key}),
                    )
                    .order_by(BankAuction.id)
                    .with_for_update()
                )
            ).all()
            if not any(row.normalized_address_hash == notice.key for row in rows):
                for row in rows:
                    previous = _stored_notice(row.raw_data)
                    if (
                        previous
                        and previous.key == notice.key
                        and row.normalized_address_hash in previous.legacy_keys
                        and row.normalized_address_hash
                        == address_hash(row.full_address or row.property_description)
                    ):
                        row.normalized_address_hash = notice.key
                        await db.flush()
                        break
        rec["normalized_address_hash"] = notice.key
        await upsert_bank_auction(db, rec, set_fields=self.update_fields)

    async def _scrape(self) -> list[dict]:
        results = []
        for source_cfg in _SOURCES:
            try:
                html = await self._fetch_url(source_cfg["url"])
                parsed = self._parse_auction_html(html, source_cfg)
                results.extend(parsed)
                await asyncio.sleep(2)
            except Exception as e:
                logger.warning("Failed to scrape MDA %s: %s", source_cfg["url"], e)
        return results

    def _parse_auction_html(self, html: str, source_cfg: dict) -> list[dict]:
        """Best-effort parse of MDA auction table rows."""
        soup = BeautifulSoup(html, "html.parser")
        records = []

        for table in soup.find_all("table"):
            headers = [th.get_text(strip=True).lower() for th in table.find_all("th")]
            for row in table.find_all("tr")[1:]:  # skip header
                cells = [td.get_text(strip=True) for td in row.find_all("td")]
                if len(cells) < 2:
                    continue

                notice = _notice(headers, cells)
                record = {
                    "source": source_cfg["source"],
                    "bank_name": "MDA",
                    "property_description": notice.description,
                    "full_address": notice.address,
                    "source_url": source_cfg["url"],
                    "city": "Meerut",
                    "raw_data": {"headers": headers, "cells": cells},
                }

                # Try to map common column names
                for i, h in enumerate(headers):
                    if i >= len(cells):
                        break
                    val = cells[i]

                    if "emd" in h or "earnest" in h:
                        price = _parse_currency(val)
                        if price is not None:
                            record["emd_amount"] = price
                    elif "reserve" in h or "base" in h or "price" in h or "amount" in h:
                        price = _parse_currency(val)
                        if price is not None:
                            record["reserve_price"] = price
                    elif "date" in h and ("auction" in h or "bid" in h or "sale" in h):
                        parsed = _parse_date(val)
                        if parsed:
                            record["auction_date"] = parsed
                    elif "sector" in h or "locality" in h or ("area" in h and "sq" not in h):
                        record["locality"] = val
                    elif (
                        ("area" in h and "sq" in h)
                        or "sqft" in h
                        or "sqm" in h
                        or "sqyd" in h
                        or "size" in h
                    ):
                        area_val = re.sub(r"[^\d.]", "", val.replace(",", ""))
                        try:
                            record["area_sqft"] = float(area_val)
                        except ValueError:
                            pass
                    elif "type" in h or "category" in h:
                        ptype = _infer_property_type(val)
                        if ptype:
                            record["property_type"] = ptype

                # Fallback: infer property_type from description if not set
                if not record.get("property_type") and record.get("property_description"):
                    ptype = _infer_property_type(record["property_description"])
                    if ptype:
                        record["property_type"] = ptype

                if record.get("property_description"):
                    records.append(record)

        return records
