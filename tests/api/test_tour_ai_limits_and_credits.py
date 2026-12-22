"""Tour AI routes: per-IP burst limits, the 402 QUOTA_EXCEEDED envelope and GET /ai/credits."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.api_v1.dependencies.auth import get_current_active_user_short_session
from app.api.api_v1.endpoints import ai as ai_endpoints
from app.api.api_v1.endpoints import capture as capture_endpoints
from app.api.api_v1.endpoints import scenes as scenes_endpoints
from app.api.api_v1.endpoints import tour_intake as tour_intake_endpoints
from app.api.api_v1.endpoints import tours as tours_endpoints
from app.core.exceptions import QuotaExceededError
from app.middleware.ai_limits import AILimit
from app.models.enums import AIJobStatus, AIJobType, TourStatus, TourTier, TourVisibility
from app.models.tour_credits import AICreditLedger, TourEntitlement
from app.models.tours import AIJob, Tour
from app.schemas.tour import (
    AIJobBase,
    AIJobResponse,
    SceneDeriveResponse,
    TourGenerationResponse,
)
from app.schemas.tour_intake import SceneBatchDeriveResponse
from app.schemas.user import SelfUser
from app.services.storage import storage_service
from app.services.tour_credits import JOB_CREDIT_COSTS, current_period, period_reset_at

pytestmark = pytest.mark.asyncio

DETAIL_KEYS = {
    "reason",
    "job_type",
    "cost",
    "balance",
    "tier",
    "monthly_grant",
    "period",
    "resets_at",
}

ROUTERS = {
    "tour_intake": tour_intake_endpoints.router,
    "ai": ai_endpoints.router,
    "scenes": scenes_endpoints.router,
    "tours": tours_endpoints.router,
}
# (router name, path) of every route that enqueues a tour AI job, and its limit.
EXPECTED_LIMITS = {
    ("ai", "/tours/{tour_id}/assemble"): ("tours-ai:assemble", {60: 3, 3600: 20}),
    ("scenes", "/{scene_id}/preprocess"): ("tours-media:preprocess", {60: 30}),
    ("tour_intake", "/{tour_id}/scenes/from-uploads"): ("tours-media:derive-batch", {60: 10}),
    ("ai", "/tours/{tour_id}/analyze"): ("tours-ai:analyze", {60: 10}),
    ("ai", "/tours/{tour_id}/connect-spatial"): ("tours-ai:connect-spatial", {60: 5}),
    ("ai", "/tours/generate"): ("tours-ai:generate", {60: 3, 3600: 20}),
    ("ai", "/scenes/{scene_id}/hotspots"): ("tours-ai:scene-hotspots", {60: 10}),
    ("ai", "/tours/{tour_id}/descriptions"): ("tours-ai:descriptions", {60: 10}),
    ("scenes", "/{scene_id}/stitch"): ("tours-ai:stitch", {60: 6}),
    ("tours", "/{tour_id}/scenes/from-upload"): ("tours-media:derive", {60: 30}),
}
JOB_RESPONSE_MODELS = (
    AIJobResponse,
    TourGenerationResponse,
    SceneDeriveResponse,
    SceneBatchDeriveResponse,
)
# POST routes of ai.router that do not create a job.
NON_JOB_POSTS = {"/jobs/{job_id}/cancel"}


def _limits(route: APIRoute) -> list[AILimit]:
    return [dep.call for dep in route.dependant.dependencies if isinstance(dep.call, AILimit)]


def _job_routes() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for name, router in ROUTERS.items():
        for route in router.routes:
            if not isinstance(route, APIRoute) or "POST" not in route.methods:
                continue
            creates_job = route.response_model in JOB_RESPONSE_MODELS
            if name == "ai" and route.path not in NON_JOB_POSTS:
                creates_job = True
            if creates_job:
                found.add((name, route.path))
    return found


async def _tour(db_session, owner) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Credits Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    await db_session.flush()
    return tour


async def _set_grant(db_session, user_id: int, monthly_grant: int) -> None:
    db_session.add(
        TourEntitlement(user_id=user_id, tier=TourTier.free, monthly_grant=monthly_grant)
    )
    # Commit: a quota failure rolls the session back, and under ``db_session`` that also
    # drops rows that were only flushed (the user, the tour).
    await db_session.commit()


def _job() -> AIJobBase:
    return AIJobBase(
        id="job-1",
        job_type=AIJobType.analyze_scenes,
        status=AIJobStatus.pending,
        progress=0,
        created_at=datetime.now(UTC),
    )


def test_every_tour_ai_route_has_ai_limit():
    assert _job_routes() == set(EXPECTED_LIMITS)
    for (router_name, path), (name, windows) in EXPECTED_LIMITS.items():
        route = next(
            r
            for r in ROUTERS[router_name].routes
            if isinstance(r, APIRoute) and r.path == path and "POST" in r.methods
        )
        limits = _limits(route)
        assert len(limits) == 1, path
        assert limits[0].name == name
        assert {period: limiter.calls for limiter, period in limits[0].windows} == windows


async def test_quota_exceeded_envelope(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)
    # Read the id now: the quota failure rolls the session back, which expires ``tour``.
    tour_id = tour.id
    await _set_grant(db_session, test_user.id, 3)

    response = await user_client.post(f"/api/v1/ai/tours/{tour_id}/connect-spatial")

    assert response.status_code == 402, response.text
    error = response.json()["error"]
    assert error["code"] == "QUOTA_EXCEEDED"
    period = current_period()
    resets = period_reset_at(period)
    assert error["message"] == (
        "Not enough tour credits for spatial_connect: needs 5, balance 3. "
        f"Credits reset on {resets.date().isoformat()}."
    )
    assert set(error["details"]) == DETAIL_KEYS
    assert error["details"] == {
        "reason": "insufficient_credits",
        "job_type": "spatial_connect",
        "cost": 5,
        "balance": 3,
        "tier": "free",
        "monthly_grant": 3,
        "period": period,
        "resets_at": resets.isoformat().replace("+00:00", "Z"),
    }
    jobs = (await db_session.execute(select(AIJob).where(AIJob.tour_id == tour_id))).scalars().all()
    assert jobs == []


async def test_route_reserves_credits_on_enqueue(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)

    response = await user_client.post(f"/api/v1/ai/tours/{tour.id}/connect-spatial")

    assert response.status_code == 200, response.text
    assert response.json()["job"]["cost_credits"] == 5
    reserve = (
        await db_session.execute(
            select(AICreditLedger).where(AICreditLedger.job_id == response.json()["job"]["id"])
        )
    ).scalar_one()
    assert reserve.delta == -5


async def test_get_credits_endpoint(user_client, test_user):
    response = await user_client.get("/api/v1/ai/credits")

    assert response.status_code == 200, response.text
    body = response.json()
    period = current_period()
    assert body == {
        "tier": "free",
        "monthly_grant": 30,
        "period": period,
        "balance": 30,
        "used": 0,
        "refunded": 0,
        "adjusted": 0,
        "resets_at": period_reset_at(period).isoformat().replace("+00:00", "Z"),
        "costs": {job_type.value: cost for job_type, cost in JOB_CREDIT_COSTS.items()},
    }


async def test_get_credits_shows_usage(user_client, db_session, test_user):
    tour = await _tour(db_session, test_user)
    assert (
        await user_client.post(f"/api/v1/ai/tours/{tour.id}/connect-spatial")
    ).status_code == 200

    body = (await user_client.get("/api/v1/ai/credits")).json()

    assert (body["balance"], body["used"]) == (25, 5)


async def test_get_credits_for_agent_role(agent_client):
    body = (await agent_client.get("/api/v1/ai/credits")).json()

    assert (body["tier"], body["monthly_grant"], body["balance"]) == ("agent", 200, 200)


async def test_get_credits_requires_authentication(client):
    response = await client.get("/api/v1/ai/credits")

    assert response.status_code in (401, 403)


async def test_burst_limit_returns_429(user_client):
    analyze = AsyncMock(return_value=_job())
    with patch("app.api.api_v1.endpoints.ai.tour_ai.analyze_tour_scenes", analyze):
        codes = [
            (await user_client.post("/api/v1/ai/tours/t-1/analyze")).status_code for _ in range(11)
        ]

    assert codes[:10] == [200] * 10
    assert codes[10] == 429
    assert analyze.await_count == 10


async def test_stitch_burst_limit_returns_429(user_client):
    body = {"frame_urls": ["https://res.cloudinary.com/demo/image/upload/a.jpg"] * 2}
    with (
        patch(
            "app.api.api_v1.endpoints.scenes.tour_service.get_scene",
            AsyncMock(return_value=type("S", (), {"tour_id": "t-1"})()),
        ),
        patch(
            "app.api.api_v1.endpoints.scenes.tour_ai.request_scene_stitch",
            AsyncMock(return_value=_job()),
        ),
    ):
        codes = [
            (await user_client.post("/api/v1/scenes/s-1/stitch", json=body)).status_code
            for _ in range(7)
        ]

    assert codes[:6] == [202] * 6
    assert codes[6] == 429


@pytest.fixture
async def generate_client(test_app, test_user):
    user_schema = SelfUser.model_validate(test_user, from_attributes=True)

    async def _override():
        return user_schema

    test_app.dependency_overrides[get_current_active_user_short_session] = _override
    try:
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as c:
            yield c
    finally:
        test_app.dependency_overrides.pop(get_current_active_user_short_session, None)


def _factory_for(db_session):
    """A session factory that hands out the test session and does not close it."""

    @asynccontextmanager
    async def _session():
        yield db_session

    return lambda: _session()


async def test_generate_checks_quota_before_upload(generate_client, db_session, test_user):
    user_id = test_user.id
    await _set_grant(db_session, user_id, 5)
    upload = AsyncMock()

    with (
        patch(
            "app.api.api_v1.endpoints.ai.get_bg_session_factory", lambda: _factory_for(db_session)
        ),
        patch.object(storage_service, "upload_batch", upload),
    ):
        response = await generate_client.post(
            "/api/v1/ai/tours/generate",
            files=[("images", ("a.jpg", BytesIO(b"\xff\xd8\xff\xe0" + b"0" * 64), "image/jpeg"))],
        )

    assert response.status_code == 402, response.text
    error = response.json()["error"]
    assert error["code"] == "QUOTA_EXCEEDED"
    assert (error["details"]["job_type"], error["details"]["cost"]) == ("generate_tour", 10)
    upload.assert_not_awaited()
    jobs = (await db_session.execute(select(AIJob).where(AIJob.user_id == user_id))).scalars()
    assert list(jobs) == []


async def test_generate_deletes_the_uploads_when_the_enqueue_gives_402(
    generate_client, db_session, test_user
):
    """A parallel request can use the credits between the check and the enqueue."""
    await _set_grant(db_session, test_user.id, 50)
    upload = AsyncMock(
        return_value=[
            {
                "index": 0,
                "filename": "a.jpg",
                "status": "uploaded",
                "result": {
                    "file_path": "360ghar/uploads/a",
                    "public_url": "https://res.cloudinary.com/demo/a.jpg",
                },
            }
        ]
    )
    enqueue = AsyncMock(side_effect=QuotaExceededError(detail="Not enough credits"))
    delete = MagicMock(return_value=True)

    with (
        patch(
            "app.api.api_v1.endpoints.ai.get_bg_session_factory", lambda: _factory_for(db_session)
        ),
        patch.object(storage_service, "upload_batch", upload),
        patch.object(storage_service, "delete_file", delete),
        patch("app.api.api_v1.endpoints.ai.tour_ai.generate_tour", enqueue),
    ):
        response = await generate_client.post(
            "/api/v1/ai/tours/generate",
            files=[("images", ("a.jpg", BytesIO(b"\xff\xd8\xff\xe0" + b"0" * 64), "image/jpeg"))],
        )

    assert response.status_code == 402, response.text
    delete.assert_called_once_with("360ghar/uploads/a")


def test_capture_complete_has_ai_limit():
    route = next(
        r
        for r in capture_endpoints.router.routes
        if isinstance(r, APIRoute) and r.path == "/{session_id}/complete"
    )
    [limit] = _limits(route)
    assert limit.name == "tours-capture:complete"
    assert {period: limiter.calls for limiter, period in limit.windows} == {60: 10}
