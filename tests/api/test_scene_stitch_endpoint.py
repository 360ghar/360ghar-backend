"""
API tests for POST /api/v1/scenes/{scene_id}/stitch.

The route only enqueues a ``panorama_stitch`` row; the worker runs the stitch.
These tests cover the queued row and its payload, ownership gating (404 on
foreign or missing scenes), and request validation.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.models.enums import AIJobQueue, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, Scene, Tour

FRAME_URLS = ["https://res.cloudinary.com/demo/f1.jpg", "https://res.cloudinary.com/demo/f2.jpg"]


async def _make_scene(db_session, user) -> Scene:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=user.id,
        title="Stitch Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        image_url="https://res.cloudinary.com/pano.jpg",
        order_index=0,
    )
    db_session.add(scene)
    await db_session.flush()
    return scene


async def _queued_jobs(db_session, scene: Scene) -> list[AIJob]:
    rows = await db_session.execute(
        select(AIJob)
        .where(AIJob.scene_id == scene.id)
        .execution_options(populate_existing=True)
    )
    return list(rows.scalars().all())


class TestSceneStitchEndpoint:
    @pytest.mark.asyncio
    async def test_stitch_endpoint_enqueues_payload(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        response = await user_client.post(
            f"/api/v1/scenes/{scene.id}/stitch", json={"frame_urls": FRAME_URLS}
        )

        assert response.status_code == 202
        job = response.json()["job"]
        assert job["job_type"] == "panorama_stitch"
        assert job["status"] == "pending"
        assert job["scene_id"] == scene.id
        assert job["tour_id"] == scene.tour_id
        [stored] = await _queued_jobs(db_session, scene)
        assert stored.id == job["id"]
        assert stored.job_type == AIJobType.panorama_stitch.value
        assert stored.status == "pending"
        assert stored.queue == AIJobQueue.cpu
        assert stored.payload == {
            "tour_id": scene.tour_id,
            "scene_id": scene.id,
            "user_id": test_user.id,
            "frame_urls": FRAME_URLS,
            "frames": None,
            "camera_profile": None,
        }

    @pytest.mark.asyncio
    async def test_foreign_scene_returns_404(self, user_client, db_session, test_user, test_user_2):
        foreign_scene = await _make_scene(db_session, test_user_2)

        response = await user_client.post(
            f"/api/v1/scenes/{foreign_scene.id}/stitch", json={"frame_urls": FRAME_URLS}
        )

        assert response.status_code == 404
        assert await _queued_jobs(db_session, foreign_scene) == []

    @pytest.mark.asyncio
    async def test_missing_scene_returns_404(self, user_client, db_session, test_user):
        response = await user_client.post(
            f"/api/v1/scenes/{uuid.uuid4()}/stitch", json={"frame_urls": FRAME_URLS}
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_rejects_fewer_than_two_frames(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        response = await user_client.post(
            f"/api/v1/scenes/{scene.id}/stitch",
            json={"frame_urls": ["https://res.cloudinary.com/f1.jpg"]},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_rejects_more_than_32_frames(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)
        urls = [f"https://res.cloudinary.com/f{i}.jpg" for i in range(33)]

        response = await user_client.post(
            f"/api/v1/scenes/{scene.id}/stitch", json={"frame_urls": urls}
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_rejects_non_http_urls(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        response = await user_client.post(
            f"/api/v1/scenes/{scene.id}/stitch",
            json={"frame_urls": ["ftp://example.com/f1.jpg", "https://res.cloudinary.com/f2.jpg"]},
        )

        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_accepts_frame_metadata_and_camera_profile(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        payload = {
            "frame_urls": FRAME_URLS,
            "frames": [
                {"url": FRAME_URLS[0], "yaw": 10.5, "pitch": 0.0, "roll": 1.5, "target_index": 4, "low_quality": False},
                {"url": FRAME_URLS[1], "yaw": 46.5, "pitch": 0.0, "roll": -2.0, "target_index": 5, "low_quality": True},
            ],
            "camera_profile": {"horizontal_fov": 55.0, "vertical_fov": 69.0},
        }
        response = await user_client.post(f"/api/v1/scenes/{scene.id}/stitch", json=payload)

        assert response.status_code == 202
        assert response.json()["job"]["status"] == "pending"
        # The worker gets the metadata through the job payload.
        [stored] = await _queued_jobs(db_session, scene)
        assert stored.payload["frames"] == payload["frames"]
        assert stored.payload["camera_profile"] == payload["camera_profile"]
        assert stored.payload["frame_urls"] == FRAME_URLS

    @pytest.mark.asyncio
    async def test_rejects_frame_metadata_from_unallowed_host(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        payload = {
            "frame_urls": FRAME_URLS,
            "frames": [
                {"url": "https://evil.example.com/f1.jpg", "yaw": 0.0, "pitch": 0.0, "roll": 0.0},
                {"url": FRAME_URLS[1], "yaw": 36.0, "pitch": 0.0, "roll": 0.0},
            ],
        }
        response = await user_client.post(f"/api/v1/scenes/{scene.id}/stitch", json=payload)

        assert response.status_code == 422
        assert await _queued_jobs(db_session, scene) == []

    @pytest.mark.asyncio
    async def test_rejects_single_frame_metadata(self, user_client, db_session, test_user):
        scene = await _make_scene(db_session, test_user)

        payload = {
            "frame_urls": FRAME_URLS,
            "frames": [{"url": FRAME_URLS[0], "yaw": 0.0, "pitch": 0.0, "roll": 0.0}],
        }
        response = await user_client.post(f"/api/v1/scenes/{scene.id}/stitch", json=payload)

        assert response.status_code == 422
        assert await _queued_jobs(db_session, scene) == []
