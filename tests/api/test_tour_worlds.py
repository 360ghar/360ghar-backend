"""API tests for tour worlds and the publish rule (tours v2, Task 8).

Covers the owner routes GET/POST /tours/{id}/worlds and DELETE
/tours/{id}/worlds/{world_id}, the worlds in the tour detail (owner: all;
viewer: ready only, no job_id), the publish rule (a ready scene or a ready
world), and the world status that follows the status of its build job.
"""

from __future__ import annotations

import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    TourStatus,
    TourVisibility,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Scene, Tour
from app.schemas.user import User as UserSchema
from app.services.r2 import keys
from app.services.tour_ai.jobs import fail_job

pytestmark = pytest.mark.asyncio

_IMG = "https://res.cloudinary.com/demo/image/upload/pano.jpg"
_WORLD_URL = "https://media.example.com/worlds/one.glb"


@pytest_asyncio.fixture
async def act_as(test_app):
    """A client and a function that switches the signed-in user (None = guest)."""
    from app.api.api_v1.dependencies.auth import (
        get_current_active_user,
        get_current_cached_active_user,
        get_current_user,
        get_current_user_optional,
    )

    def _switch(user) -> None:
        for dep in (
            get_current_user,
            get_current_active_user,
            get_current_cached_active_user,
            get_current_user_optional,
        ):
            test_app.dependency_overrides.pop(dep, None)
        if user is None:
            return
        schema = UserSchema.model_validate(user, from_attributes=True)

        async def _user():
            return schema

        for dep in (
            get_current_user,
            get_current_active_user,
            get_current_cached_active_user,
            get_current_user_optional,
        ):
            test_app.dependency_overrides[dep] = _user

    transport = ASGITransport(app=test_app)
    async with AsyncClient(transport=transport, base_url="http://test", timeout=60.0) as ac:
        yield ac, _switch


async def _tour(
    db_session,
    owner,
    *,
    status: TourStatus = TourStatus.draft,
    visibility: TourVisibility = TourVisibility.private,
    scene_urls: tuple[str, ...] = (),
    storage_prefix: str | None = None,
) -> str:
    tour_id = str(uuid.uuid4())
    db_session.add(
        Tour(
            id=tour_id,
            user_id=owner.id,
            title="World tour",
            status=status,
            is_public=visibility == TourVisibility.public,
            visibility=visibility,
            storage_prefix=storage_prefix,
        )
    )
    await db_session.flush()
    for index, url in enumerate(scene_urls):
        db_session.add(
            Scene(id=str(uuid.uuid4()), tour_id=tour_id, image_url=url, order_index=index)
        )
    # Commit: a refused create rolls the session back (it releases the tour lock).
    await db_session.commit()
    return tour_id


async def _world(
    db_session, tour_id: str, status: WorldStatus, *, job_id: str | None = None
) -> str:
    world = TourWorld(
        id=str(uuid.uuid4()),
        tour_id=tour_id,
        kind=WorldKind.splat,
        format=WorldFormat.sog,
        url=_WORLD_URL if status == WorldStatus.ready else None,
        provenance=WorldProvenance.video_capture,
        status=status,
        job_id=job_id,
    )
    db_session.add(world)
    await db_session.flush()
    return world.id


def _body(**overrides) -> dict:
    body = {
        "kind": "mesh",
        "format": "glb",
        "url": _WORLD_URL,
        "transform_4x4": [1.0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1],
        "geo_anchor": {"lat": 28.6, "lng": 77.2, "alt_m": 210.0, "heading_deg": 90.0},
        "splat_count": 0,
        "provenance": "uploaded",
    }
    body.update(overrides)
    return body


async def test_worlds_crud_owner_only(act_as, db_session, test_user, test_user_2):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)

    switch(test_user)
    created = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body())
    assert created.status_code == 201, created.text
    world = created.json()
    assert world["tour_id"] == tour_id
    assert world["kind"] == "mesh"
    assert world["format"] == "glb"
    assert world["url"] == _WORLD_URL
    assert world["status"] == "ready"
    assert world["provenance"] == "uploaded"
    assert world["transform_4x4"][0] == 1.0 and len(world["transform_4x4"]) == 16
    assert world["geo_anchor"] == {"lat": 28.6, "lng": 77.2, "alt_m": 210.0, "heading_deg": 90.0}
    assert world["job_id"] is None
    assert world["created_at"] and world["updated_at"]

    listed = await client.get(f"/api/v1/tours/{tour_id}/worlds", params={"include_total": True})
    assert listed.status_code == 200, listed.text
    assert [item["id"] for item in listed.json()["items"]] == [world["id"]]
    assert listed.json()["total"] == 1

    switch(test_user_2)
    assert (await client.get(f"/api/v1/tours/{tour_id}/worlds")).status_code == 404
    assert (await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body())).status_code == 404
    assert (await client.delete(f"/api/v1/tours/{tour_id}/worlds/{world['id']}")).status_code == 404

    switch(test_user)
    deleted = await client.delete(f"/api/v1/tours/{tour_id}/worlds/{world['id']}")
    assert deleted.status_code == 204, deleted.text
    again = await client.delete(f"/api/v1/tours/{tour_id}/worlds/{world['id']}")
    assert again.status_code == 404
    assert again.json()["error"]["code"] == "WORLD_NOT_FOUND"
    assert (await client.get(f"/api/v1/tours/{tour_id}/worlds")).json()["items"] == []


async def test_world_list_pages_in_creation_order(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)
    ids = []
    for _ in range(3):
        response = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body())
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])

    first = await client.get(f"/api/v1/tours/{tour_id}/worlds", params={"limit": 2})
    assert first.status_code == 200, first.text
    assert first.json()["has_more"] is True
    second = await client.get(
        f"/api/v1/tours/{tour_id}/worlds",
        params={"limit": 2, "cursor": first.json()["next_cursor"]},
    )
    assert second.status_code == 200, second.text
    seen = [item["id"] for item in first.json()["items"] + second.json()["items"]]
    assert sorted(seen) == sorted(ids)
    assert len(set(seen)) == 3
    assert second.json()["has_more"] is False


async def test_world_list_cursor_is_bound_to_its_tour(act_as, db_session, test_user):
    client, switch = act_as
    first_tour = await _tour(db_session, test_user)
    other_tour = await _tour(db_session, test_user)
    switch(test_user)
    for _ in range(3):
        response = await client.post(f"/api/v1/tours/{first_tour}/worlds", json=_body())
        assert response.status_code == 201, response.text
    cursor = (await client.get(f"/api/v1/tours/{first_tour}/worlds", params={"limit": 1})).json()[
        "next_cursor"
    ]

    other = await client.get(f"/api/v1/tours/{other_tour}/worlds", params={"cursor": cursor})

    assert other.status_code == 422, other.text
    assert other.json()["error"]["code"] == "INVALID_CURSOR"


@pytest.mark.parametrize(
    "overrides",
    [
        {"url": "http://media.example.com/worlds/one.glb"},
        {"url": "ftp://media.example.com/one.glb"},
        {"url": "https:///no-host.glb"},
        {"url": "https://" + "a" * 500 + ".com/x.glb"},
        {"transform_4x4": [1.0] * 15},
        {"transform_4x4": [1.0] * 17},
        {"splat_count": -1},
        {"geo_anchor": {"lat": 91, "lng": 0}},
        {"kind": "castle"},
        {"provenance": None},
        {"job_id": str(uuid.uuid4())},
    ],
)
async def test_world_create_rejects_bad_bodies(act_as, db_session, test_user, overrides):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    switch(test_user)
    body = _body(**overrides)
    if overrides.get("provenance", "x") is None:
        body.pop("provenance")

    response = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=body)

    assert response.status_code == 422, response.text


async def test_world_url_must_not_name_the_storage_of_another_tour(act_as, db_session, test_user):
    """The purge guard keeps the media of a deleted tour when a live tour's world URL
    holds its R2 prefix or its Cloudinary folder. A world URL may name only its own tour."""
    client, switch = act_as
    own_prefix = keys.new_storage_prefix()
    tour_id = await _tour(db_session, test_user, storage_prefix=own_prefix)
    other_prefix = keys.new_storage_prefix()
    other_tour = str(uuid.uuid4())
    switch(test_user)

    for url in (
        f"https://media.360ghar.com/t/{other_prefix}/worlds/x/world.sog",
        f"https://res.cloudinary.com/demo/raw/upload/360ghar/tours/{other_tour}/w.glb",
    ):
        refused = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body(url=url))
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "WORLD_URL_NOT_ALLOWED"

    for url in (
        f"https://media.360ghar.com/t/{own_prefix}/worlds/x/world.sog",
        f"https://res.cloudinary.com/demo/raw/upload/360ghar/tours/{tour_id}/w.glb",
    ):
        accepted = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body(url=url))
        assert accepted.status_code == 201, accepted.text


async def test_world_limit_per_tour(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    for _ in range(50):
        await _world(db_session, tour_id, WorldStatus.ready)
    switch(test_user)

    response = await client.post(f"/api/v1/tours/{tour_id}/worlds", json=_body())

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "WORLD_LIMIT_REACHED"


async def test_public_tour_lists_ready_worlds_only(act_as, db_session, test_user, test_user_2):
    client, switch = act_as
    tour_id = await _tour(
        db_session,
        test_user,
        status=TourStatus.published,
        visibility=TourVisibility.public,
        scene_urls=(_IMG,),
    )
    ready = await _world(db_session, tour_id, WorldStatus.ready)
    await _world(db_session, tour_id, WorldStatus.pending)
    await _world(db_session, tour_id, WorldStatus.failed)

    switch(None)
    public = await client.get(f"/api/v1/public/tours/{tour_id}", params={"track": "false"})
    assert public.status_code == 200, public.text
    assert [w["id"] for w in public.json()["worlds"]] == [ready]
    assert "job_id" not in public.json()["worlds"][0]
    assert public.json()["worlds"][0]["url"] == _WORLD_URL

    switch(test_user_2)
    viewer = await client.get(f"/api/v1/tours/{tour_id}")
    assert viewer.status_code == 200, viewer.text
    assert [w["id"] for w in viewer.json()["worlds"]] == [ready]
    assert "job_id" not in viewer.json()["worlds"][0]

    switch(test_user)
    owner = await client.get(f"/api/v1/tours/{tour_id}")
    assert owner.status_code == 200, owner.text
    assert {w["status"] for w in owner.json()["worlds"]} == {"ready", "pending", "failed"}
    assert all("job_id" in w for w in owner.json()["worlds"])


@pytest.mark.usefixtures("reviewed_tour")
async def test_publish_with_only_ready_world(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    await _world(db_session, tour_id, WorldStatus.ready)
    switch(test_user)

    response = await client.post(f"/api/v1/tours/{tour_id}/publish")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "published"


async def test_publish_empty_tour_400(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    await _world(db_session, tour_id, WorldStatus.pending)
    await _world(db_session, tour_id, WorldStatus.failed)
    switch(test_user)

    response = await client.post(f"/api/v1/tours/{tour_id}/publish")

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "BAD_REQUEST"
    assert (
        response.json()["error"]["message"]
        == "Cannot publish a tour without a scene or a ready 3D world"
    )


async def test_publish_with_only_unready_scenes_400(act_as, db_session, test_user):
    """A scene from an uploaded original has image_url "" until pano_derive ends."""
    client, switch = act_as
    tour_id = await _tour(db_session, test_user, scene_urls=("", ""))
    switch(test_user)

    response = await client.post(f"/api/v1/tours/{tour_id}/publish")

    assert response.status_code == 400, response.text


async def _world_job(db_session, owner, tour_id: str, *, max_attempts: int) -> str:
    job = AIJob(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        tour_id=tour_id,
        job_type=AIJobType.video_to_world.value,
        status=AIJobStatus.processing.value,
        queue=AIJobQueue.gpu,
        payload={},
        attempts=1,
        max_attempts=max_attempts,
        locked_by="worker-1",
        progress=0,
    )
    db_session.add(job)
    await db_session.commit()
    return job.id


async def test_world_fails_when_its_job_fails_finally(db_session, test_user):
    tour_id = await _tour(db_session, test_user)
    job_id = await _world_job(db_session, test_user, tour_id, max_attempts=1)
    world_id = await _world(db_session, tour_id, WorldStatus.pending, job_id=job_id)
    await db_session.commit()

    await fail_job(db_session, job_id, "worker-1", "boom", retryable=False)

    status = (
        await db_session.execute(select(TourWorld.status).where(TourWorld.id == world_id))
    ).scalar_one()
    assert status == WorldStatus.failed


async def test_world_stays_pending_while_its_job_retries(db_session, test_user):
    tour_id = await _tour(db_session, test_user)
    job_id = await _world_job(db_session, test_user, tour_id, max_attempts=3)
    world_id = await _world(db_session, tour_id, WorldStatus.pending, job_id=job_id)
    await db_session.commit()

    await fail_job(db_session, job_id, "worker-1", "try again", retryable=True)

    status = (
        await db_session.execute(select(TourWorld.status).where(TourWorld.id == world_id))
    ).scalar_one()
    assert status == WorldStatus.pending


async def test_delete_world_cancels_its_running_job(act_as, db_session, test_user):
    client, switch = act_as
    tour_id = await _tour(db_session, test_user)
    job_id = await _world_job(db_session, test_user, tour_id, max_attempts=2)
    world_id = await _world(db_session, tour_id, WorldStatus.pending, job_id=job_id)
    await db_session.commit()
    switch(test_user)

    response = await client.delete(f"/api/v1/tours/{tour_id}/worlds/{world_id}")

    assert response.status_code == 204, response.text
    status = (await db_session.execute(select(AIJob.status).where(AIJob.id == job_id))).scalar_one()
    assert status == AIJobStatus.cancelled.value
    gone = (
        await db_session.execute(select(TourWorld.id).where(TourWorld.id == world_id))
    ).scalar_one_or_none()
    assert gone is None
