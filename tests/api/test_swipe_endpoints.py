"""
Tests for swipe endpoints.

These tests verify the swipe-related API endpoints work correctly.
They mock the service layer to isolate endpoint testing.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient


class TestRecordSwipeEndpoint:
    """Tests for POST /api/v1/swipes/ endpoint."""

    @pytest.mark.asyncio
    async def test_record_swipe_like(self, authenticated_client: AsyncClient):
        """Test recording a like swipe."""
        with patch(
            "app.api.api_v1.endpoints.swipes.upsert_property_swipe",
            new_callable=AsyncMock,
        ) as mock_swipe:
            mock_swipe.return_value = (SimpleNamespace(id=7, is_liked=True), True)

            response = await authenticated_client.post(
                "/api/v1/swipes/",
                json={
                    "property_id": 1,
                    "is_liked": True,
                },
            )

            assert response.status_code == 201
            assert response.json() == {"id": 7, "property_id": 1, "is_liked": True}

    @pytest.mark.asyncio
    async def test_record_swipe_dislike(self, authenticated_client: AsyncClient):
        """Test recording a dislike swipe."""
        with patch(
            "app.api.api_v1.endpoints.swipes.upsert_property_swipe",
            new_callable=AsyncMock,
        ) as mock_swipe:
            mock_swipe.return_value = (SimpleNamespace(id=8, is_liked=False), False)

            response = await authenticated_client.post(
                "/api/v1/swipes/",
                json={
                    "property_id": 1,
                    "is_liked": False,
                },
            )

            assert response.status_code == 200
            assert response.json() == {"id": 8, "property_id": 1, "is_liked": False}

    @pytest.mark.asyncio
    async def test_record_swipe_unauthorized(self, client: AsyncClient):
        """Test swipe without auth."""
        response = await client.post(
            "/api/v1/swipes/",
            json={
                "property_id": 1,
                "is_liked": True,
            },
        )

        assert response.status_code == 401


class TestGetSwipeHistoryEndpoint:
    """Tests for GET /api/v1/swipes/ endpoint."""

    @pytest.mark.asyncio
    async def test_get_swipe_history(self, authenticated_client: AsyncClient):
        """Test getting swipe history."""
        with patch(
            "app.api.api_v1.endpoints.swipes.get_swipe_history",
            new_callable=AsyncMock,
        ) as mock_history:
            mock_history.return_value = ([], None, None)

            response = await authenticated_client.get("/api/v1/swipes/")

            assert response.status_code == 200
            data = response.json()
            assert "items" in data
            assert "has_more" in data

    @pytest.mark.asyncio
    async def test_get_swipe_history_liked_only(self, authenticated_client: AsyncClient):
        """Test getting only liked swipes."""
        with patch(
            "app.api.api_v1.endpoints.swipes.get_swipe_history",
            new_callable=AsyncMock,
        ) as mock_history:
            mock_history.return_value = ([], None, None)

            response = await authenticated_client.get(
                "/api/v1/swipes/",
                params={"is_liked": "true"},
            )

            assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_get_swipe_history_unauthorized(self, client: AsyncClient):
        """Test swipe history requires auth."""
        response = await client.get("/api/v1/swipes/")

        assert response.status_code == 401


class TestToggleSwipeEndpoint:
    """Tests for PUT /api/v1/swipes/{swipe_id}/toggle/ endpoint."""

    @pytest.mark.asyncio
    async def test_toggle_swipe_success(self, authenticated_client: AsyncClient):
        """Test toggling swipe status."""
        with patch(
            "app.api.api_v1.endpoints.swipes.toggle_swipe",
            new_callable=AsyncMock,
        ) as mock_toggle:
            mock_toggle.return_value = {"id": 1, "new_status": True, "property_id": 1}

            response = await authenticated_client.put("/api/v1/swipes/1/toggle/")

            assert response.status_code == 200
            assert response.json() == {"id": 1, "property_id": 1, "is_liked": True}

    @pytest.mark.asyncio
    async def test_toggle_swipe_not_found(self, authenticated_client: AsyncClient):
        """Test toggling non-existent swipe."""
        with patch(
            "app.api.api_v1.endpoints.swipes.toggle_swipe",
            new_callable=AsyncMock,
        ) as mock_toggle:
            mock_toggle.return_value = None

            response = await authenticated_client.put("/api/v1/swipes/99999/toggle/")

            assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_toggle_swipe_unauthorized(self, client: AsyncClient):
        """Test toggle swipe requires auth."""
        response = await client.put("/api/v1/swipes/1/toggle/")

        assert response.status_code == 401
