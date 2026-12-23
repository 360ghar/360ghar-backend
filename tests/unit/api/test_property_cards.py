from unittest.mock import AsyncMock, Mock

import pytest

from app.api.api_v1.endpoints import properties
from app.schemas.pagination import CursorPage
from app.schemas.property import PropertyCard, UnifiedPropertyFilter


@pytest.mark.asyncio
async def test_cards_share_search_normalization_and_omit_detail_fields(monkeypatch):
    row = {
        "id": 5,
        "owner_id": 1,
        "title": "Flat",
        "property_type": "apartment",
        "purpose": "rent",
        "base_price": 1000000,
        "monthly_rent": 20000,
        "area_sqft": 1000,
        "status": "available",
        "is_available": True,
        "view_count": 0,
        "like_count": 0,
        "interest_count": 0,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "description": "detail",
        "owner_contact": "private",
        "locality": "Sector 56",
        "images": [
            {"id": 1, "property_id": 5, "image_url": "plan", "image_category": "floor_plan"},
            {"id": 2, "property_id": 5, "image_url": "room", "image_category": "room"},
        ],
    }
    search = AsyncMock(return_value=([row], None, 1))
    links = AsyncMock()
    monkeypatch.setattr(properties, "run_property_search", search)
    monkeypatch.setattr(properties, "attach_tour_links", links)
    monkeypatch.setattr(properties, "load_viewer", AsyncMock(return_value=None))
    params = Mock(limit=12, include_total=True)
    params.decoded.return_value = None
    args = (UnifiedPropertyFilter(), params, None, Mock())
    result = await properties.get_property_cards(*args)
    links.assert_not_awaited()
    page = CursorPage[PropertyCard].model_validate(result)
    assert page.total == 1 and page.limit == 12
    card = page.items[0].model_dump()
    assert card["price_per_sqft"] == 20
    assert card["locality"] == "Sector 56"
    assert [photo["image_url"] for photo in card["images"]] == ["room"]
    assert {"owner_id", "owner_contact", "description", "floor_plans"}.isdisjoint(card)
    await properties.get_properties_list(*args)
    links.assert_awaited_once()
    assert search.await_args_list[0] == search.await_args_list[1]
