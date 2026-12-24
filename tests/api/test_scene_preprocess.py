"""Only owners can request private-original processing."""

import uuid

import pytest

from app.models.tours import AIJob, Scene
from tests.api.test_scene_from_upload import _original, _tour
from tests.api.test_scene_from_upload import store as store

pytestmark = pytest.mark.asyncio
OFF = {"level": False, "blur": False, "nadir": "none", "depth": False}


@pytest.mark.parametrize(("options", "name"), [(None, "pano_preprocess"), (OFF, "pano_derive")])
async def test_from_upload_options(user_client, db_session, test_user, store, options, name):
    tour = await _tour(db_session, test_user)
    key = await _original(store)
    response = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-uploads",
        json={"items": [{"original_key": key, "preprocess": options}]},
    )
    assert response.status_code == 202, response.text
    job = response.json()["items"][0]["job"]
    assert job["job_type"] == name and job["cost_credits"] == 0
    row = await db_session.get(AIJob, job["id"])
    assert row.payload["options"]["blur"] == (options is None)


@pytest.mark.parametrize("foreign", [False, True])
async def test_rerun_preprocess_owner_only(
    user_client, db_session, test_user, test_user_2, store, foreign
):
    tour = await _tour(db_session, test_user_2 if foreign else test_user)
    key = await _original(store)
    current = "https://res.cloudinary.com/demo/visible.webp"
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        image_url=current,
        assets={"original": {"key": key}},
        processing_error="old",
    )
    db_session.add(scene)
    await db_session.commit()
    response = await user_client.post(f"/api/v1/scenes/{scene.id}/preprocess", json={})
    if foreign:
        assert response.status_code == 404
        return
    assert response.status_code == 202, response.text
    row = await db_session.get(AIJob, response.json()["job"]["id"])
    assert row.payload["options"]["blur"] and row.payload["expected_image_url"] == current
    await db_session.refresh(scene)
    assert scene.processing_error is None and scene.image_url == current


async def test_rerun_without_original_409(user_client, db_session, test_user, store):
    tour = await _tour(db_session, test_user)
    scene = Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url="external")
    db_session.add(scene)
    await db_session.commit()
    path = f"/api/v1/scenes/{scene.id}/preprocess"
    result = await user_client.post(path, json={})
    assert result.status_code == 409 and result.json()["error"]["code"] == "SCENE_HAS_NO_ORIGINAL"
    assert (
        await user_client.post(
            path, json={"nadir": "logo", "nadir_logo_url": "https://invalid.example/logo"}
        )
    ).status_code == 422


@pytest.mark.parametrize("status", ["pending", "processing"])
@pytest.mark.parametrize("options", [{}, OFF])
async def test_gallery_retry_reuses_active_job_and_rejects_changed_options(
    user_client, db_session, test_user, store, status, options
):
    tour = await _tour(db_session, test_user)
    key = await _original(store)
    created = await user_client.post(
        f"/api/v1/tours/{tour.id}/scenes/from-uploads",
        json={"items": [{"original_key": key, "preprocess": options or None}]},
    )
    assert created.status_code == 202, created.text
    job = await db_session.get(AIJob, created.json()["items"][0]["job"]["id"])
    job.status = status
    await db_session.commit()
    path = f"/api/v1/scenes/{job.scene_id}/preprocess"
    repeated = await user_client.post(path, json=options)
    assert repeated.status_code == 202, repeated.text
    assert repeated.json()["job"]["id"] == job.id

    changed = await user_client.post(path, json={"blur": not options.get("blur", True)})
    assert changed.status_code == 409, changed.text
    assert changed.json()["error"]["code"] == "SCENES_PROCESSING"

    job.status = "failed"
    await db_session.commit()
    retry = await user_client.post(path, json={})
    assert retry.status_code == 202, retry.text
    assert retry.json()["job"]["id"] != job.id
