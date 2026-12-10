from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.enums import PropertyType, UserRole


class _AsyncContext:
    async def __aenter__(self):
        return None

    async def __aexit__(self, exc_type, exc, tb):
        return None


class _PropertyStub:
    property_type = PropertyType.apartment
    listing_preferences = None
    owner_id = 2

    def model_copy(self, *, update):
        self.update = update
        return self


@pytest.mark.asyncio
async def test_property_detail_view_count_failure_does_not_skip_user_enrichment():
    from app.api.api_v1.endpoints.properties import get_property_details

    db = MagicMock()
    db.begin_nested = MagicMock(side_effect=lambda: _AsyncContext())
    request = SimpleNamespace(headers={"user-agent": "Mozilla/5.0"})
    current_user = SimpleNamespace(id=1, role=UserRole.user.value)
    property_data = _PropertyStub()

    with patch(
        "app.api.api_v1.endpoints.properties.get_property",
        new=AsyncMock(return_value=property_data),
    ), patch(
        "app.api.api_v1.endpoints.properties.attach_tour_links",
        new=AsyncMock(),
    ), patch(
        "app.api.api_v1.endpoints.properties.increment_property_view_count",
        new=AsyncMock(side_effect=Exception("statement timeout")),
    ), patch(
        "app.api.api_v1.endpoints.properties.get_user_like_for_property",
        new=AsyncMock(return_value=True),
    ) as mock_like, patch(
        "app.api.api_v1.endpoints.properties.get_user_property_visit_stats",
        new=AsyncMock(return_value={"count": 0, "next_date": None}),
    ) as mock_visit_stats:
        result = await get_property_details(
            property_id=123,
            request=request,
            current_user=current_user,
            db=db,
        )

    assert result is property_data
    mock_like.assert_awaited_once_with(db, current_user.id, 123)
    mock_visit_stats.assert_awaited_once_with(db, current_user.id, 123)
    assert db.begin_nested.call_count == 2


@pytest.mark.asyncio
async def test_cosmetic_view_counter_uses_nonblocking_postgres_row_lock():
    from sqlalchemy.dialects import postgresql

    from app.services.property.crud import increment_property_view_count

    db = AsyncMock()
    db.execute.return_value.scalar_one_or_none = MagicMock(return_value=None)
    assert await increment_property_view_count(db, 123) is False

    statement = db.execute.await_args.args[0]
    query = str(statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in query
    assert "properties.id = unlocked_property_view.id" in query
    assert "updated_at=properties.updated_at" in query
