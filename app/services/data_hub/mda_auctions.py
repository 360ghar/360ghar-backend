"""MDA (Meerut Development Authority) auction scraper."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime

from bs4 import BeautifulSoup
from sqlalchemy import func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.data_hub import AuctionAlertDelivery, BankAuction
from app.models.enums import AuctionSource
from app.services.data_hub.base_scraper import BankAuctionSource
from app.services.data_hub.utils import (
    BANK_AUCTION_DEFAULT_SET,
    _parse_currency,
    address_hash,
    normalize_address,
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
    numbers: tuple[str, ...]


def _notice(headers: list[str], cells: list[str]) -> _Notice:
    """Prefer explicit fields, irrespective of how the notice orders its columns."""
    fields: dict[str, set[str]] = {}
    legacy_values = set()
    for header, value in zip(headers, cells, strict=False):
        if not value:
            continue
        header = " ".join(header.lower().split()).rstrip(".: ")
        if any(word in header for word in ("property", "description", "address", "location")):
            legacy_values.add(value)
        if "address" in header:
            field = "address"
        elif "location" in header:
            field = "location"
        elif "description" in header:
            field = "description"
        elif header in {"property no", "property number", "property id", "property #"}:
            field = "number"
        elif header in {"property name", "property details", "property", "locality", "sector"}:
            field = header
        else:
            continue
        fields.setdefault(field, set()).add(value)

    def values(*names: str) -> list[str]:
        return [value for name in names for value in sorted(fields.get(name, set()))]

    descriptions = values("description", "property name", "property details", "property")
    numbers = values("number")
    addresses = values("address", "location")
    text = (descriptions or numbers or addresses or [cells[0]])[0]
    address = addresses[0] if addresses else text

    # A building may contain multiple lots. When a number is present, edits
    # to the marketing copy must not change the lot's identity. Otherwise use
    # all unit labels. Keep the two groups distinct even for numeric addresses.
    places = addresses + values("locality", "sector")
    units = numbers or descriptions or [text]
    key = address_hash(
        "\0".join(
            [
                "mda",
                *sorted({normalize_address(v) for v in places}),
                "number" if numbers else "unit",
                *sorted({normalize_address(v) for v in units}),
            ]
        )
    )
    legacy_values.add(address)
    return _Notice(
        text, address, key, frozenset(address_hash(v) for v in legacy_values), tuple(numbers)
    )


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

        await self._reconcile(db, notice, rec.get("auction_date", date(1970, 1, 1)))
        rec["normalized_address_hash"] = notice.key
        await upsert_bank_auction(db, rec, set_fields=self.update_fields)

    @staticmethod
    async def _reconcile(db: AsyncSession, notice: _Notice, day: date) -> None:
        """Keep the canonical or oldest verified ID in the current row's savepoint."""
        # A previous title used as the legacy key may have changed since then.
        # Use the saved number to find candidates and verify the whole notice below.
        candidate = or_(
            BankAuction.normalized_address_hash.in_(notice.legacy_keys | {notice.key}),
            *(BankAuction.raw_data["cells"].contains([number]) for number in notice.numbers),
        )
        rows = await db.scalars(
            select(BankAuction)
            .where(
                BankAuction.source == AuctionSource.mda,
                BankAuction.bank_name == "MDA",
                BankAuction.auction_date == day,
                candidate,
            )
            .order_by(BankAuction.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        canonical = None
        legacy = []
        for row in rows:
            key = row.normalized_address_hash
            if key == notice.key:
                canonical = row
                continue
            # A shared address alone cannot establish that two units are the same.
            prior = _stored_notice(row.raw_data)
            if (
                prior
                and prior.key == notice.key
                and key in prior.legacy_keys
                and key == address_hash(row.full_address or row.property_description)
            ):
                legacy.append(row)
        if not legacy:
            return
        if canonical is None:
            canonical = legacy.pop(0)
            canonical.normalized_address_hash = notice.key
        for duplicate in legacy:
            duplicate.is_active = False
        await db.flush()

        # Retain the historical rows and their original delivery timestamps.
        # The matcher checks the active ID, so carry over bank receipts only.
        if legacy:
            delivery = AuctionAlertDelivery
            receipts = (
                select(
                    delivery.alert_id,
                    literal("bank"),
                    literal(canonical.id),
                    func.min(delivery.delivered_at),
                )
                .where(
                    delivery.auction_type == "bank",
                    delivery.auction_id.in_([row.id for row in legacy]),
                )
                .group_by(delivery.alert_id)
            )
            await db.execute(
                pg_insert(delivery)
                .from_select(["alert_id", "auction_type", "auction_id", "delivered_at"], receipts)
                .on_conflict_do_nothing(constraint="uq_auction_alert_deliveries_key")
            )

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
