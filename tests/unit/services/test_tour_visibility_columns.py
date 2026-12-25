"""The visibility column and the legacy is_public flag must always agree."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.models.enums import TourVisibility
from app.models.tours import Tour
from app.schemas.tour import TourCreate, TourUpdate
from app.services.tour import publication, tours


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


async def test_no_step_leaves_visibility_and_is_public_apart(db_session, test_user) -> None:
    """Every visibility, then every PATCH of the two fields, publish, unpublish and media change."""
    changes = [
        {name: value for name, value in (("visibility", new), ("is_public", flag)) if value != "-"}
        for new in ("-", *TourVisibility)
        for flag in ("-", True, False)
    ]
    for start in TourVisibility:
        for step in (*changes, "publish", "unpublish", "media"):
            made = await tours.create_tour(
                db_session, test_user.id, TourCreate(title="Flat", visibility=start)
            )
            tour = await db_session.get(Tour, made.id)
            assert tour.is_public == (tour.visibility == TourVisibility.public)
            if step == "publish":
                tours._apply_publish_state(tour)
            elif step == "unpublish":
                await tours.unpublish_tour(db_session, tour.id, test_user.id)
            elif step == "media":
                tour.release_generation = "g1"
                await db_session.flush()
                await publication.invalidate_media(db_session, tour.id)
            else:
                await tours.update_tour(db_session, tour.id, test_user.id, TourUpdate(**step))
            await db_session.flush()
            await db_session.refresh(tour)
            assert tour.is_public == (tour.visibility == TourVisibility.public), (start, step)
            if start == TourVisibility.unlisted and isinstance(step, str):
                assert tour.visibility == TourVisibility.unlisted
