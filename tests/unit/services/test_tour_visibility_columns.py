"""The visibility column and the legacy is_public flag must always agree."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.models.enums import TourVisibility
from app.services.tour import tours


@pytest.mark.parametrize(
    ("visibility", "is_public"),
    [
        (TourVisibility.public, True),
        (TourVisibility.unlisted, False),
        (TourVisibility.private, False),
    ],
)
def test_visibility_columns_pair_visibility_with_is_public(
    visibility: TourVisibility, is_public: bool
) -> None:
    assert tours._visibility_columns(visibility) == {
        "visibility": visibility,
        "is_public": is_public,
    }


def test_set_visibility_writes_both_columns() -> None:
    tour = SimpleNamespace(visibility=TourVisibility.private, is_public=False)

    tours._set_visibility(tour, TourVisibility.public)  # type: ignore[arg-type]
    assert tour.visibility == TourVisibility.public
    assert tour.is_public is True

    tours._set_visibility(tour, TourVisibility.unlisted)  # type: ignore[arg-type]
    assert tour.visibility == TourVisibility.unlisted
    assert tour.is_public is False


@pytest.mark.asyncio
async def test_delete_state_uses_one_archive_timestamp(monkeypatch) -> None:
    archived_at = datetime(2026, 10, 14, tzinfo=UTC)
    tour = SimpleNamespace(
        id="tour-id",
        user_id=1,
        storage_prefix=None,
        archived_at=None,
        deleted_at=None,
        status=None,
    )
    db = SimpleNamespace()
    enqueued: list[dict] = []

    async def get_tour(*_args, **_kwargs):
        return tour

    async def enqueue_job(_db, **kwargs):
        # delete_tour commits through enqueue_job (the tour_media_purge job).
        enqueued.append(kwargs)

    monkeypatch.setattr(tours, "utc_now", lambda: archived_at)
    monkeypatch.setattr(tours, "get_tour", get_tour)
    monkeypatch.setattr(tours, "_ensure_tour_ownership", lambda *_args: None)
    monkeypatch.setattr(tours, "enqueue_job", enqueue_job)

    assert await tours.delete_tour(db, "tour-id", 1) is True

    assert tour.archived_at is tour.deleted_at
    assert len(enqueued) == 1
