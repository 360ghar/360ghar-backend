"""Record the first fix and protect the owner's corrections."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.enums import TourLocationSource as Source
from app.models.tours import TourLocation
from app.schemas.tour_geo import TourLocationPatch
from app.services.tour.locations import (
    get_tour_location,
    patch_tour_location,
    public_location,
    record_location,
)
from tests.api.test_tour_v2_fields import _tour

pytestmark = pytest.mark.asyncio


async def test_capture_inserts_once_and_exif_fills_only_missing_fields(db_session, test_user):
    tour = await _tour(db_session, test_user)
    first = await record_location(
        db_session, tour.id, source=Source.capture, latitude=0, longitude=-32, heading_deg=0
    )
    await record_location(
        db_session, tour.id, source=Source.capture, latitude=4, longitude=5, heading_deg=37
    )
    await record_location(
        db_session, tour.id, source=Source.exif, latitude=5, longitude=-20, altitude_m=20
    )
    assert first is not None and first.altitude_m is None
    stored = await get_tour_location(db_session, tour.id, test_user.id)
    assert stored is not None and (
        stored.latitude,
        stored.longitude,
        stored.heading_deg,
        stored.altitude_m,
    ) == (0, -32, 0, 20)
    assert stored.source == Source.capture
    assert (
        len(
            (
                await db_session.scalars(
                    select(TourLocation).where(TourLocation.tour_id == tour.id)
                )
            ).all()
        )
        == 1
    )


async def test_owner_patch_wins_over_later_capture_and_exif(db_session, test_user):
    tour = await _tour(db_session, test_user)
    await record_location(
        db_session, tour.id, source=Source.exif, latitude=7, longitude=8, altitude_m=22
    )
    await patch_tour_location(
        db_session, tour.id, test_user.id, TourLocationPatch(heading_deg=22, altitude_m=None)
    )
    for source in (Source.exif, Source.capture):
        await record_location(
            db_session,
            tour.id,
            source=source,
            latitude=1,
            longitude=4,
            heading_deg=2,
            altitude_m=12,
        )
    loc = await get_tour_location(db_session, tour.id, test_user.id)
    assert loc.source == Source.owner and loc.altitude_m is None and loc.heading_deg == 22
    assert (loc.latitude, loc.longitude) == (7, 8)


async def test_oldest_row_is_used_when_duplicates_exist(db_session, test_user):
    tour = await _tour(db_session, test_user)
    for key in ("b", "a"):
        db_session.add(
            TourLocation(id=key, tour_id=tour.id, latitude=3, longitude=4 if key == "a" else 5)
        )
    await db_session.flush()
    anchor = await record_location(db_session, tour.id, source=Source.capture, heading_deg=23)
    assert anchor.longitude == 4
    public = await public_location(db_session, tour.id)
    assert public.model_dump() == {"latitude": 3, "longitude": 4, "heading_deg": 23}


async def test_no_fix_and_no_heading_does_not_make_an_empty_record(db_session, test_user):
    tour = await _tour(db_session, test_user)
    assert await record_location(db_session, tour.id, source=Source.capture) is None
    assert await get_tour_location(db_session, tour.id, test_user.id) is None
