"""Owner, quota, readiness and retransmission checks for existing-tour assembly."""

from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.models.tour_credits import AICreditLedger
from app.models.tours import AIJob, Scene
from app.schemas.tour import TourGenerationRequest
from app.services.tour_ai import background
from tests.api.test_tour_ai_limits_and_credits import _set_grant, _tour

pytestmark = pytest.mark.asyncio


async def setup(db, user, *, ready=True, other=None, error=False):
    tour = await _tour(db, user)
    if ready:
        db.add(
            Scene(
                id=str(uuid4()),
                tour_id=tour.id,
                image_url="https://res.cloudinary.com/demo/web.jpg",
                order_index=0,
            )
        )
    scene = Scene(
        id=str(uuid4()),
        tour_id=tour.id,
        image_url="",
        order_index=1,
        processing_error="STITCH_QUALITY_FAILED: low overlap" if error else None,
    )
    db.add(scene)
    if other:
        await db.flush()
        db.add(
            AIJob(
                id=str(uuid4()),
                scene_id=scene.id,
                tour_id=tour.id,
                user_id=user.id,
                status=other,
                job_type="pano_preprocess",
                progress=0,
            )
        )
    await db.commit()
    return tour, scene, f"/api/v1/ai/tours/{tour.id}/assemble"


async def test_assemble_enqueues_generate_tour_v2_and_charges_10(
    user_client, db_session, test_user
):
    tour, _, url = await setup(db_session, test_user)
    header = {"Idempotency-Key": "phone-assembly-1"}
    first = await user_client.post(url, json={}, headers=header)
    assert first.status_code == 202, first.text
    data = first.json()["job"]
    assert data["job_type"] == "generate_tour" and data["cost_credits"] == 10
    response = await user_client.post(url, json={}, headers=header)
    assert response.status_code == 202 and response.json()["job"]["id"] == data["id"]
    assert (
        await db_session.scalar(select(func.count(AIJob.id)).where(AIJob.tour_id == tour.id)) == 1
    )
    assert (
        await db_session.scalars(
            select(AICreditLedger.delta).where(AICreditLedger.job_id == data["id"])
        )
    ).all() == [-10]
    job = await db_session.get(AIJob, data["id"])
    assert job.payload["options"]["assembly"] == "v2" and job.payload["options"]["positions"]
    mismatch = await user_client.post(url, json={"positions": False}, headers=header)
    assert (
        mismatch.status_code == 409
        and mismatch.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    )


@pytest.mark.parametrize("status,error", [("pending", False), ("processing", True)])
async def test_assemble_409_when_scenes_processing(
    user_client, db_session, test_user, status, error
):
    _, scene, url = await setup(db_session, test_user, other=status, error=error)
    result = await user_client.post(url, json={})
    assert result.status_code == 409, result.text
    detail = result.json()["error"]
    assert detail["code"] == "SCENES_PROCESSING" and detail["details"]["scene_ids"] == [scene.id]
    accepted = await user_client.post(url, json={"skip_processing_scenes": True})
    assert accepted.status_code == 202, accepted.text


@pytest.mark.parametrize("status,error", [(None, True), ("cancelled", False), ("failed", True)])
async def test_closed_or_failed_scene_does_not_block(
    user_client, db_session, test_user, status, error
):
    _, _, url = await setup(db_session, test_user, other=status, error=error)
    response = await user_client.post(url, json={})
    assert response.status_code == 202, response.text


async def test_assemble_no_ready_scene_409(user_client, db_session, test_user):
    _, _, url = await setup(db_session, test_user, ready=False)
    response = await user_client.post(url, json={})
    assert response.status_code == 409 and response.json()["error"]["code"] == "SCENE_NOT_READY"


async def test_assemble_checks_ownership_and_quota(user_client, db_session, test_user, test_user_2):
    _, _, foreign = await setup(db_session, test_user_2)
    _, _, url = await setup(db_session, test_user)
    await _set_grant(db_session, test_user.id, 9)
    assert (await user_client.post(foreign, json={})).status_code == 404
    response = await user_client.post(url, json={})
    assert response.status_code == 402, response.text
    assert response.json()["error"]["details"]["cost"] == 10


async def test_generate_accepts_assembly_v2(db_session, test_user):
    args = TourGenerationRequest(
        title="House", image_urls=["https://res.cloudinary.com/demo/example.jpg"], assembly="v2"
    )
    job, _, _ = await background.generate_tour(db_session, test_user.id, args)
    assert job.payload["options"]["assembly"] == "v2"
