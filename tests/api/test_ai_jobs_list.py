"""Contract tests for the cursor-paginated AI job list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.models.enums import AIJobStatus, AIJobType
from app.models.tours import AIJob


async def _job(
    db_session,
    owner_id: int,
    *,
    job_id: str,
    tour_id: str,
    status: AIJobStatus,
    created_at: datetime,
) -> AIJob:
    job = AIJob(
        id=job_id,
        user_id=owner_id,
        tour_id=tour_id,
        job_type=AIJobType.spatial_connect.value,
        status=status.value,
        progress=100 if status is AIJobStatus.completed else 25,
        created_at=created_at,
    )
    db_session.add(job)
    await db_session.flush()
    return job


@pytest.mark.asyncio
async def test_list_ai_jobs_filters_owner_and_returns_cursor_page(
    user_client, db_session, test_user, test_user_2
):
    now = datetime.now(UTC)
    await _job(
        db_session,
        test_user.id,
        job_id="job-new",
        tour_id="tour-1",
        status=AIJobStatus.processing,
        created_at=now,
    )
    await _job(
        db_session,
        test_user.id,
        job_id="job-old",
        tour_id="tour-1",
        status=AIJobStatus.processing,
        created_at=now - timedelta(minutes=1),
    )
    await _job(
        db_session,
        test_user.id,
        job_id="job-complete",
        tour_id="tour-1",
        status=AIJobStatus.completed,
        created_at=now - timedelta(minutes=2),
    )
    await _job(
        db_session,
        test_user_2.id,
        job_id="job-foreign",
        tour_id="tour-1",
        status=AIJobStatus.processing,
        created_at=now + timedelta(minutes=1),
    )

    params = {
        "tour_id": "tour-1",
        "status": "processing",
        "limit": 1,
        "include_total": "true",
    }
    first = await user_client.get("/api/v1/ai/jobs", params=params)

    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["items"][0]["id"] == "job-new"
    assert first_body["items"][0]["job_type"] == "spatial_connect"
    assert first_body["total"] == 2
    assert first_body["has_more"] is True
    assert first_body["next_cursor"]
    assert "user_id" not in first_body["items"][0]

    second = await user_client.get(
        "/api/v1/ai/jobs",
        params={**params, "cursor": first_body["next_cursor"]},
    )

    assert second.status_code == 200, second.text
    second_body = second.json()
    assert [item["id"] for item in second_body["items"]] == ["job-old"]
    assert second_body["has_more"] is False
    assert second_body["next_cursor"] is None
    assert second_body["total"] == 2


@pytest.mark.asyncio
async def test_list_ai_jobs_tour_filter_includes_single_scene_jobs(
    user_client, db_session, test_user
):
    """analyze_scene, generate_description and suggest_hotspots store only scene_id."""
    import uuid

    from app.models.enums import TourStatus, TourVisibility
    from app.models.tours import Scene, Tour

    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=test_user.id,
        title="Jobs Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    other = Tour(
        id=str(uuid.uuid4()),
        user_id=test_user.id,
        title="Other Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    scene = Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url="https://x/a.jpg")
    other_scene = Scene(id=str(uuid.uuid4()), tour_id=other.id, image_url="https://x/b.jpg")
    db_session.add_all([tour, other, scene, other_scene])
    await db_session.flush()
    now = datetime.now(UTC)
    for job_id, tour_id, scene_id in (
        ("job-tour", tour.id, None),
        ("job-scene", None, scene.id),
        ("job-other-scene", None, other_scene.id),
    ):
        db_session.add(
            AIJob(
                id=job_id,
                user_id=test_user.id,
                tour_id=tour_id,
                scene_id=scene_id,
                job_type=AIJobType.analyze_scene.value,
                status=AIJobStatus.pending.value,
                progress=0,
                created_at=now,
            )
        )
    await db_session.flush()

    response = await user_client.get(
        "/api/v1/ai/jobs", params={"tour_id": tour.id, "include_total": "true"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert sorted(item["id"] for item in body["items"]) == ["job-scene", "job-tour"]
    assert body["total"] == 2


@pytest.mark.asyncio
async def test_list_ai_jobs_rejects_a_cursor_bound_to_other_filters(
    user_client, db_session, test_user
):
    await _job(
        db_session,
        test_user.id,
        job_id="job-processing",
        tour_id="tour-2",
        status=AIJobStatus.processing,
        created_at=datetime.now(UTC),
    )
    await _job(
        db_session,
        test_user.id,
        job_id="job-processing-old",
        tour_id="tour-2",
        status=AIJobStatus.processing,
        created_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    first = await user_client.get(
        "/api/v1/ai/jobs", params={"tour_id": "tour-2", "status": "processing", "limit": 1}
    )
    assert first.status_code == 200, first.text
    cursor = first.json()["next_cursor"]
    assert cursor

    mismatched = await user_client.get(
        "/api/v1/ai/jobs",
        params={"tour_id": "different-tour", "status": "processing", "cursor": cursor},
    )
    assert mismatched.status_code == 422
    assert mismatched.json()["error"]["code"] == "INVALID_CURSOR"


@pytest.mark.asyncio
async def test_list_ai_jobs_requires_authentication(guest_client):
    response = await guest_client.get("/api/v1/ai/jobs")

    assert response.status_code in (401, 403)
