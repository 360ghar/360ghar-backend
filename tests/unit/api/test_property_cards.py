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
        links.assert_awaited_once()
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
    assert [call.kwargs["embed_linked"] for call in links.await_args_list] == [True, True, False]
    cards_call, _, full_call = search.await_args_list
    assert cards_call.args == full_call.args
    assert cards_call.kwargs["endpoint_name"] == "get_property_cards"
    assert full_call.kwargs["endpoint_name"] == "get_properties_list"
    assert cards_call.kwargs == {**full_call.kwargs, "endpoint_name": "get_property_cards"}


def test_cached_cards_refresh_and_resolve_tours(monkeypatch):
    from app.schemas.property import Property
    from app.services.property.search import _parse_cached_page
    from app.services.tour.publication import EMBED, public_gallery_url

    cases = [
        (
            "linked",
            None,
            "5ddd107a-6b92-4937-ac61-e1250b833564",
            EMBED + "5ddd107a-6b92-4937-ac61-e1250b833564",
        ),
        ("http", "http://example.org/tour", "public-2", EMBED + "public-2"),
        ("withdrawn", None, None, None),
        ("external", "https://example.org/view?v=1", "public-3", "https://example.org/view?v=1"),
        ("none", None, None, None),
        ("replacement", EMBED + "new", "new", EMBED + "new"),
        ("invalid", "http://example.org/view", "bad/id", None),
        ("private", EMBED + "private", None, None),
        ("masked-host", "https://user@TOURS.360ghar.com.:444/embed/hidden", None, None),
        ("share", "https://api.360ghar.com/share/tours/unlisted", None, None),
        ("short", "https://api.360ghar.com/v/revoked", None, None),
        ("public", EMBED + "public", "public", EMBED + "public"),
    ]
    items = [
        Property.model_validate(
            {
                "id": i,
                "title": name,
                "owner_id": 1,
                "property_type": "apartment",
                "purpose": "rent",
                "base_price": 1000000,
                "status": "available",
                "is_available": True,
                "view_count": 0,
                "like_count": 0,
                "interest_count": 0,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "virtual_tour_url": None if name == "none" else EMBED + "old",
            }
        ).cache_payload()
        for i, (name, *_) in enumerate(cases, 1)
    ]

    def cached(*_, **kwargs):
        return _parse_cached_page({"items": items}, 12, with_total=False)

    def fresh(db, rows, *, embed_linked=False):
        for row, (_, url, linked, _) in zip(rows, cases, strict=True):
            row.virtual_tour_url = public_gallery_url(url, linked, embed_linked=embed_linked)
            row.tour_id = linked

    links = AsyncMock(side_effect=fresh)
    monkeypatch.setattr(properties, "run_property_search", AsyncMock(side_effect=cached))
    monkeypatch.setattr(properties, "attach_tour_links", links)
    monkeypatch.setattr(properties, "load_viewer", AsyncMock(return_value=None))
    app = FastAPI()
    app.include_router(properties.router, prefix="/api/v1/properties")
    app.dependency_overrides[properties.get_db] = lambda: Mock()
    app.dependency_overrides[properties.get_current_user_optional] = lambda: None
    with TestClient(app) as client:
        response = client.get("/api/v1/properties/cards", params={"limit": 12})
        assert response.status_code == 200, response.text
        cards = response.json()["items"]
        assert [c["virtual_tour_url"] for c in cards] == [t[-1] for t in cases]
        assert all({"tour_id", "tour_cover_pano_url", "owner_id"}.isdisjoint(c) for c in cards)
        links.assert_awaited_once()
        assert items[0]["virtual_tour_url"] == EMBED + "old"

        # A temporarily unavailable live projection cannot block the cached
        # page or leak the old, potentially revoked first-party link.
        links.side_effect = TimeoutError()
        response = client.get("/api/v1/properties/cards", params={"limit": 12})
        assert response.status_code == 200
        cards = response.json()["items"]
        assert len(cards) == len(cases)
        assert all(c["virtual_tour_url"] is None for c in cards)
        assert items[0]["virtual_tour_url"] == EMBED + "old"
