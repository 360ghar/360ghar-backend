"""Service tests for the BE-tours fix round 2 (review items 8, 9, 21).

Rows are written in db_session, which rolls back at the end of each test.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.models.enums import HotspotType, TourStatus, TourVisibility
from app.models.tours import Tour
from app.services.tour.tours import _apply_publish_state
from app.services.tour_ai.helpers import _ensure_navigation_hotspots

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"


# Review item 8: the publish retry and the first publish share one rule.
def test_publish_state_keeps_an_unlisted_tour_unlisted():
    tour = Tour(
        id="t", user_id=1, title="T", status=TourStatus.draft, visibility=TourVisibility.unlisted
    )
    _apply_publish_state(tour)
    assert tour.status == TourStatus.published
    assert tour.visibility == TourVisibility.unlisted
    assert tour.is_public is False


def test_publish_state_makes_a_private_tour_public():
    tour = Tour(
        id="t", user_id=1, title="T", status=TourStatus.draft, visibility=TourVisibility.private
    )
    _apply_publish_state(tour)
    assert tour.visibility == TourVisibility.public
    assert tour.is_public is True


# Review item 21: AI hotspots get order_index after the scene's last hotspot.
@pytest.mark.asyncio
async def test_ai_navigation_hotspot_order_index_follows_the_last_hotspot():
    existing = SimpleNamespace(order_index=3, type=HotspotType.info, target_scene_id=None)
    # Both scenes are ready (image_url set): the fallback links ready scenes only.
    scene = SimpleNamespace(
        id="scene-a", order_index=0, title="A", image_url="https://x/a.jpg", hotspots=[existing]
    )
    next_scene = SimpleNamespace(
        id="scene-b", order_index=1, title="B", image_url="https://x/b.jpg", hotspots=[]
    )
    tour = SimpleNamespace(scenes=[scene, next_scene])
    db = MagicMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    created = await _ensure_navigation_hotspots(db, tour)

    assert len(created) == 1
    assert created[0].order_index == 4
    assert created[0].target_scene_id == "scene-b"
