from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.api_v1.endpoints import properties


def test_cards_share_search_normalization_and_omit_detail_fields(monkeypatch):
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
        "full_address": "Apartment, Sector 56",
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
    app = FastAPI()
    app.include_router(properties.router, prefix="/api/v1/properties")
    db = Mock()
    app.dependency_overrides[properties.get_db] = lambda: db
    app.dependency_overrides[properties.get_current_user_optional] = lambda: None
    params = {"limit": 12, "include_total": "true", "purpose": "rent"}
    with TestClient(app) as client:
        response = client.get("/api/v1/properties/cards", params=params)
        assert response.status_code == 200, response.text
        links.assert_not_awaited()
        page = response.json()
        assert page["total"] == 1 and page["limit"] == 12
        card = page["items"][0]
        inventory = client.get("/api/v1/properties/locality-inventory?limit=100")
        assert inventory.status_code == 200
        item = inventory.json()["items"][0]
        assert item.pop("full_address") == row["full_address"]
        assert item.pop("created_at").startswith("2026-01-01")
        assert item == card
        assert search.await_args.args[2] is None
        assert search.await_args.kwargs["endpoint_name"] == "get_locality_inventory"
        assert client.get("/api/v1/properties/landing-counts?city=%20").status_code == 422
        full = client.get("/api/v1/properties", params=params)
        assert full.status_code == 200, full.text
        assert full.json()["items"][0]["description"] == "detail"
    assert card["price_per_sqft"] == 20
    assert card["locality"] == "Sector 56"
    assert [photo["image_url"] for photo in card["images"]] == ["room"]
    assert {"owner_id", "owner_contact", "description", "floor_plans", "liked"}.isdisjoint(card)
    links.assert_awaited_once()
    cards_call, _, full_call = search.await_args_list
    assert cards_call.args == full_call.args
    assert cards_call.kwargs["endpoint_name"] == "get_property_cards"
    assert full_call.kwargs["endpoint_name"] == "get_properties_list"
    assert cards_call.kwargs == {**full_call.kwargs, "endpoint_name": "get_property_cards"}
