"""API tests for POST /ai/tours/{tour_id}/connect-spatial.

The route only queues the work: it verifies ownership and enqueues a
`spatial_connect` row whose payload holds the runner arguments. The worker runs
the pipeline (its behaviour is covered by the spatial unit tests), so these
tests pin the route contract: path, response shape, job type, payload, tour
scoping and the ownership check.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, Tour

_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"


async def _tour(db_session, owner) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Spatial Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    await db_session.flush()
    return tour


@pytest.mark.asyncio
async def test_connect_spatial_queues_a_spatial_connect_job(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(f"/api/v1/ai/tours/{tour.id}/connect-spatial")

    assert response.status_code == 200, response.text
    job = response.json()["job"]
    assert job["job_type"] == "spatial_connect"
    assert job["status"] == "pending"
    assert job["tour_id"] == tour.id

    stored = (
        await db_session.execute(
            select(AIJob).where(AIJob.tour_id == tour.id, AIJob.user_id == test_user.id)
        )
    ).scalar_one()
    assert stored.job_type == AIJobType.spatial_connect
    assert stored.status == AIJobStatus.pending
    assert stored.queue == AIJobQueue.cpu
    assert stored.payload == {"tour_id": tour.id, "user_id": test_user.id}


@pytest.mark.asyncio
async def test_connect_spatial_is_scoped_to_the_owner(user_client, db_session, test_user_2):
    tour = await _tour(db_session, test_user_2)

    response = await user_client.post(f"/api/v1/ai/tours/{tour.id}/connect-spatial")

    assert response.status_code in (403, 404), response.text
    jobs = (await db_session.execute(select(AIJob).where(AIJob.tour_id == tour.id))).scalars().all()
    assert jobs == []


@pytest.mark.asyncio
async def test_connect_spatial_requires_authentication(client, db_session, test_user):
    tour = await _tour(db_session, test_user)

    response = await client.post(f"/api/v1/ai/tours/{tour.id}/connect-spatial")

    assert response.status_code in (401, 403), response.text
