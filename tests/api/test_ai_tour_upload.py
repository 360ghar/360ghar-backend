"""Multipart generation routes every assembly choice to the private intake service."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.api_v1.dependencies.auth import get_current_active_user_short_session
from app.api.api_v1.endpoints import ai
from app.models.enums import AIJobStatus, AIJobType
from app.schemas.tour import AIJobBase, TourGenerationResponse
from app.schemas.user import SelfUser
from app.services.storage import storage_service

pytestmark = pytest.mark.asyncio
GENERATE = "/api/v1/ai/tours/generate"


@pytest.fixture
async def ai_client(test_app, test_user, monkeypatch):
    user = SelfUser.model_validate(test_user, from_attributes=True)
    monkeypatch.setitem(
        test_app.dependency_overrides, get_current_active_user_short_session, lambda: user
    )
    monkeypatch.setattr(ai, "get_bg_session_factory", MagicMock())
    monkeypatch.setattr(storage_service, "upload_batch", AsyncMock())
    job = AIJobBase(
        id="job-1",
        job_type=AIJobType.generate_tour,
        status=AIJobStatus.pending,
        progress=0,
        created_at=datetime.now(UTC),
    )
    intake = AsyncMock(
        return_value=TourGenerationResponse(
            job=job, tour_id="tour-1", scene_ids=["scene-1", "scene-2"]
        )
    )
    monkeypatch.setattr(ai, "generate_from_private_images", intake)
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        yield client, intake
    storage_service.upload_batch.assert_not_awaited()


@pytest.mark.parametrize("algorithm", [None, "v1", "v2"])
async def test_generate_preserves_form_options_and_order(ai_client, test_user, algorithm):
    client, intake = ai_client
    form = {"title": "Flat", "spatial": "false", "suggest_hotspots": "true", "language": "hi"}
    if algorithm is not None:
        form["assembly"] = algorithm
    response = await client.post(
        GENERATE,
        data=form,
        headers={"Idempotency-Key": "form-key"},
        files=[
            ("images", ("entry.jpg", b"first", "image/jpeg")),
            ("images", ("room.heic", b"second", "image/heic")),
        ],
    )

    assert response.status_code == 200, response.text
    assert response.json()["scene_ids"] == ["scene-1", "scene-2"]
    intake.assert_awaited_once()
    _, owner, images, options = intake.await_args.args
    assert owner == test_user.id
    assert [image.filename for image in images] == ["entry.jpg", "room.heic"]
    assert options.title == "Flat"
    assert options.assembly == (algorithm or "v1")
    assert options.suggest_hotspots and not options.spatial
    assert options.language == "hi"
    assert intake.await_args.kwargs == {"idempotency_key": "form-key"}


async def test_generate_rejects_a_bad_file_before_starting_intake(ai_client):
    client, intake = ai_client
    response = await client.post(
        GENERATE,
        files=[
            ("images", ("entry.jpg", b"first", "image/jpeg")),
            ("images", ("unrelated.txt", b"second", "text/plain")),
        ],
    )
    assert response.status_code == 400
    intake.assert_not_awaited()
