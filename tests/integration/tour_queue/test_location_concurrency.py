"""A tour lock serializes the first GPS fix and the heading."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.models.enums import TourLocationSource
from app.models.tours import TourLocation
from app.services.tour.locations import record_location
from tests.api.test_tour_worlds import _tour


@pytest.mark.asyncio
async def test_two_parallel_writers_make_one_row(committed_session_factory, committed_user):
    async with committed_session_factory() as db:
        tour_id = await _tour(db, committed_user)
    barrier = asyncio.Barrier(2)

    async def save(**fields):
        async with committed_session_factory() as db:
            await barrier.wait()
            await record_location(db, tour_id, **fields)
            await db.commit()

    await asyncio.wait_for(
        asyncio.gather(
            save(source=TourLocationSource.capture, heading_deg=8),
            save(source=TourLocationSource.exif, latitude=9, longitude=4),
        ),
        10,
    )
    async with committed_session_factory() as db:
        [only] = list(await db.scalars(select(TourLocation).where(TourLocation.tour_id == tour_id)))
        assert (only.latitude, only.longitude, only.heading_deg) == (9, 4, 8)
