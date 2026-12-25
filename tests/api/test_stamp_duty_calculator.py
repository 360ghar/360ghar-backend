"""The stamp duty calculator shows the circle rate of the named sector, not of a similar one."""

from __future__ import annotations

import pytest

from app.models.data_hub import CircleRate


@pytest.mark.asyncio
async def test_every_sector_gets_its_own_circle_rate(client, db_session) -> None:
    db_session.add_all(
        CircleRate(
            sector=f"Sector {n}",
            property_type="residential",
            rate_per_sqyd=1000 + n,
            # The longer number has the newer revision, so a partial match takes it first.
            revision_year=2020 + len(str(n)),
            slug=f"sector-{n}",
        )
        for n in (5, 57, 15, 157)
    )
    await db_session.flush()
    for sector, rate in {
        "Sector 5": 1005,
        "sector 57 ": 1057,
        "15": 1015,
        "Sector 157": 1157,
        "Sector 1": None,
        "%": None,
        "(": None,
        "\\": None,
    }.items():
        response = await client.post(
            "/api/v1/data-hub/calculator/stamp-duty",
            json={"property_value": 5_000_000, "sector": sector, "buyer_type": "joint"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["circle_rate_per_sqyd"] == rate, sector
