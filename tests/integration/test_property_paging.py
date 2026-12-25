"""Every property sort: the pages put together are the whole list, in order, without a repeat."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.models.enums import PropertyPurpose
from app.schemas.pagination import decode_cursor, encode_cursor
from app.schemas.property import SortBy, UnifiedPropertyFilter
from app.services.property import get_unified_properties_optimized
from tests.fixtures.factories import PropertyFactory

HERE = (19.07, 72.88)
# A trigger keeps this column up to date in production. The test schema has no triggers.
FILL_SEARCH_COLUMN = "UPDATE properties SET \"__ts_vector__\" = to_tsvector('english', title)"


@pytest.mark.asyncio
@pytest.mark.parametrize("sort_by", list(SortBy))
@pytest.mark.parametrize("limit", [1, 2, 5])
async def test_pages_put_together_are_the_whole_list(
    db_session, test_user, test_user_2, sort_by, limit
) -> None:
    now = datetime.now(UTC)
    # Values repeat in every sort key, so most page breaks fall inside a tie.
    listings = [
        await PropertyFactory.create(
            db_session,
            owner=test_user,
            title=["Sunny garden flat", "Garden garden flat", "Garden"][n % 3],
            description="Quiet lane",
            purpose=PropertyPurpose.rent,
            base_price=Decimal(["19999.99", "20000.10"][n % 2]),
            location=f"SRID=4326;POINT({HERE[1]} {HERE[0] + (n % 2) / 90})",
            like_count=n % 2,
            view_count=n % 3,
            created_at=now - timedelta(microseconds=n % 4),
        )
        for n in range(10)
    ]
    await db_session.execute(text(FILL_SEARCH_COLUMN))
    filters = UnifiedPropertyFilter(
        search_query="garden", sort_by=sort_by, latitude=HERE[0], longitude=HERE[1], radius_km=50
    )

    async def page(cursor: dict, size: int):
        rows, following, _ = await get_unified_properties_optimized(
            db_session, filters, user_id=test_user_2.id, cursor_payload=cursor, limit=size
        )
        return [row.id for row in rows], following and decode_cursor(encode_cursor(following))

    whole, end = await page({}, 50)
    assert set(whole) == {listing.id for listing in listings} and end is None
    ids, cursor = [], {}
    while cursor is not None and len(ids) <= len(whole):
        rows, cursor = await page(cursor, limit)
        ids += rows
    assert ids == whole
