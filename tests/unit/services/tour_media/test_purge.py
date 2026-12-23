"""Tour media purge (DPDP): R2 prefix, Cloudinary folder, live-reference guard and cascade.

The object store is ``InMemoryObjectStore`` and Cloudinary is a mock. The handler
runs on the test session (``get_bg_session_factory`` is patched).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cloudinary.exceptions import GeneralError
from cloudinary.exceptions import NotFound as CloudinaryNotFound
from sqlalchemy import select

from app.api.api_v1.endpoints import websocket as ws_endpoint
from app.core.config import settings
from app.core.exceptions import ConflictException
from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    TourStatus,
    TourUploadKind,
    TourVisibility,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, FloorPlan, Scene, Tour
from app.schemas.tour import AI_RESULT_MODELS, TourMediaPurgeResult, validate_ai_result
from app.schemas.tour_uploads import TourUploadCreate
from app.services.cloudinary.service import CloudinaryService
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour.tours import delete_tour
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError, get_job_spec
from app.services.tour_ai.jobs import cancel_ai_job
from app.services.tour_media import purge
from app.services.tour_media.purge import purge_tour_media
from app.services.tour_media.uploads import create_upload_ticket

pytestmark = pytest.mark.asyncio

CLOUD = "https://res.cloudinary.com/demo/image/upload/v1/360ghar"
MEDIA = "https://media.example.com"
P_SOURCE = "0123456789abcdef01234567"
P_OTHER = "fedcba9876543210fedcba98"


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore(public_base_url=MEDIA)
    set_object_store(fake)
    yield fake
    set_object_store(None)


@pytest.fixture
def cloudinary() -> Iterator[MagicMock]:
    service = MagicMock()
    service.delete_by_prefix.return_value = 2
    with patch.object(purge, "get_cloudinary_service", return_value=service):
        yield service


@pytest.fixture(autouse=True)
def _session(db_session) -> Iterator[None]:
    @asynccontextmanager
    async def _factory():
        yield db_session

    with patch.object(purge, "get_bg_session_factory", lambda: _factory):
        yield


async def _tour(
    db_session,
    owner,
    *,
    prefix: str | None = None,
    deleted: bool = False,
    thumbnail_url: str | None = None,
) -> Tour:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Purge Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
        storage_prefix=prefix,
        thumbnail_url=thumbnail_url,
    )
    if deleted:
        tour.deleted_at = tour.archived_at = _now()
        tour.status = TourStatus.archived
    db_session.add(tour)
    await db_session.commit()
    return tour


def _now() -> datetime:
    return datetime.now(UTC)


async def _scene(db_session, tour: Tour, **urls: Any) -> Scene:
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        title="Room",
        image_url=urls.pop("image_url", f"{CLOUD}/tours/{tour.id}/scenes/s/web/a.jpg"),
        **urls,
    )
    db_session.add(scene)
    await db_session.commit()
    return scene


def _ctx(tour_id: str, prefix: str | None, user_id: int = 1) -> JobContext:
    return JobContext(
        job_id=str(uuid.uuid4()),
        job_type=AIJobType.tour_media_purge,
        user_id=user_id,
        tour_id=tour_id,
        scene_id=None,
        payload={"tour_id": tour_id, "storage_prefix": prefix},
        input_ref=None,
        attempt=1,
        worker_id="worker-test",
    )


async def _fill(store: InMemoryObjectStore, prefix: str) -> None:
    await store.put_bytes(
        store.private_bucket, f"t/{prefix}/originals/a.jpg", b"o", content_type="image/jpeg"
    )
    await store.put_bytes(
        store.private_bucket, f"t/{prefix}/video/b.mp4", b"v", content_type="video/mp4"
    )
    await store.put_bytes(
        store.public_bucket, f"t/{prefix}/scenes/s/r/vr.jpg", b"p", content_type="image/jpeg"
    )


def _cloud_prefixes(cloudinary: MagicMock) -> list[str]:
    return [call.args[0] for call in cloudinary.delete_by_prefix.call_args_list]


async def test_purge_deletes_both_buckets_and_cloudinary(db_session, test_user, store, cloudinary):
    tour = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)
    await _fill(store, P_OTHER)

    result = await purge_tour_media(_ctx(tour.id, P_SOURCE))

    assert result == {
        "tour_id": tour.id,
        "r2_private_deleted": 2,
        "r2_public_deleted": 1,
        "cloudinary_deleted": 2,
        "r2_skipped_reason": None,
        "cloudinary_skipped_reason": None,
        "skipped_reason": None,
    }
    assert validate_ai_result(AIJobType.tour_media_purge.value, result) == result
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{tour.id}/"]
    assert all(P_OTHER in key for key in store.keys(store.private_bucket))
    assert store.keys(store.public_bucket) == [f"t/{P_OTHER}/scenes/s/r/vr.jpg"]


async def test_purge_skips_live_tour(db_session, test_user, store, cloudinary):
    tour = await _tour(db_session, test_user, prefix=P_SOURCE)
    await _fill(store, P_SOURCE)

    result = await purge_tour_media(_ctx(tour.id, P_SOURCE))

    assert result["skipped_reason"] == "tour_not_deleted"
    assert (result["r2_private_deleted"], result["cloudinary_deleted"]) == (0, 0)
    cloudinary.delete_by_prefix.assert_not_called()
    assert len(store.keys(store.private_bucket)) == 2


async def test_purge_skips_when_duplicate_references_prefix(
    db_session, test_user, store, cloudinary
):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    vr_url = f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg"
    await _scene(db_session, source, vr_url=vr_url)
    copy = await _tour(db_session, test_user)
    await _scene(
        db_session,
        copy,
        image_url=f"{CLOUD}/tours/{source.id}/scenes/s/web/a.jpg",
        vr_url=vr_url,
    )
    await _fill(store, P_SOURCE)

    result = await purge_tour_media(_ctx(source.id, P_SOURCE))

    assert result["r2_skipped_reason"] == "referenced_by_live_tour"
    assert result["cloudinary_skipped_reason"] == "referenced_by_live_tour"
    assert result["skipped_reason"] is None
    cloudinary.delete_by_prefix.assert_not_called()
    assert len(store.keys(store.private_bucket)) == 2


async def test_purge_guard_reads_scene_assets_json(db_session, test_user, store, cloudinary):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    copy = await _tour(db_session, test_user)
    await _scene(
        db_session,
        copy,
        image_url=f"{CLOUD}/tours/{copy.id}/scenes/s/web/a.jpg",
        assets={"tiles": {"base_url": f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/tiles", "levels": []}},
    )
    await _fill(store, P_SOURCE)

    result = await purge_tour_media(_ctx(source.id, P_SOURCE))

    assert result["r2_skipped_reason"] == "referenced_by_live_tour"
    assert result["cloudinary_skipped_reason"] is None
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{source.id}/"]


@pytest.mark.parametrize("via", ["tour_thumbnail", "floor_plan", "world"])
async def test_purge_guard_sees_tour_thumbnail_floor_plan_and_world(
    db_session, test_user, store, cloudinary, via
):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)
    thumb = f"{CLOUD}/tours/{source.id}/thumbnail/cover.jpg" if via == "tour_thumbnail" else None
    copy = await _tour(db_session, test_user, thumbnail_url=thumb)
    if via == "floor_plan":
        db_session.add(
            FloorPlan(
                id=str(uuid.uuid4()),
                tour_id=copy.id,
                name="Ground",
                image_url=f"{CLOUD}/tours/{source.id}/floor_plans/g.png",
            )
        )
    if via == "world":
        db_session.add(
            TourWorld(
                tour_id=copy.id,
                kind=WorldKind.splat,
                format=WorldFormat.sog,
                url=f"{MEDIA}/t/{P_SOURCE}/worlds/w1/scene.sog",
                provenance=WorldProvenance.video_capture,
                status=WorldStatus.ready,
            )
        )
    await db_session.commit()

    result = await purge_tour_media(_ctx(source.id, P_SOURCE))

    if via == "world":
        assert result["r2_skipped_reason"] == "referenced_by_live_tour"
        assert result["cloudinary_skipped_reason"] is None
        assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{source.id}/"]
        assert len(store.keys(store.private_bucket)) == 2
    else:
        assert result["cloudinary_skipped_reason"] == "referenced_by_live_tour"
        assert result["r2_skipped_reason"] is None
        cloudinary.delete_by_prefix.assert_not_called()
        assert store.keys(store.private_bucket) == []


async def test_deleted_tours_do_not_block_the_purge(db_session, test_user, store, cloudinary):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    other = await _tour(db_session, test_user, deleted=True)
    await _scene(
        db_session,
        other,
        image_url=f"{CLOUD}/tours/{source.id}/scenes/s/web/a.jpg",
        vr_url=f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg",
    )

    result = await purge_tour_media(_ctx(source.id, P_SOURCE))

    assert result["r2_skipped_reason"] is None
    assert result["cloudinary_skipped_reason"] is None


@pytest.mark.parametrize("via", ["scene", "tour_thumbnail", "floor_plan"])
async def test_another_users_live_tour_does_not_block_the_purge(
    db_session, test_user, test_user_2, store, cloudinary, via
):
    """A user can write the victim's folder or prefix into an own URL. The purge still runs."""
    victim = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)
    folder_url = f"{CLOUD}/tours/{victim.id}/scenes/s/web/a.jpg"
    prefix_url = f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg"
    other = await _tour(
        db_session,
        test_user_2,
        thumbnail_url=f"{folder_url}?{prefix_url}" if via == "tour_thumbnail" else None,
    )
    if via == "scene":
        await _scene(db_session, other, image_url=folder_url, vr_url=prefix_url)
    if via == "floor_plan":
        db_session.add(
            FloorPlan(
                id=str(uuid.uuid4()),
                tour_id=other.id,
                name="Ground",
                image_url=f"{folder_url}?{prefix_url}",
            )
        )
        await db_session.commit()

    result = await purge_tour_media(_ctx(victim.id, P_SOURCE, test_user.id))

    assert result["cloudinary_skipped_reason"] is None
    assert result["r2_skipped_reason"] is None
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{victim.id}/"]
    assert store.keys(store.private_bucket) == []
    assert store.keys(store.public_bucket) == []


async def test_purge_of_a_missing_row_counts_the_job_users_tours(
    db_session, test_user, test_user_2, store, cloudinary
):
    """Without a tour row, the guard counts the live tours of the job's user only."""
    gone = str(uuid.uuid4())
    await _fill(store, P_SOURCE)
    url = f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg"
    await _scene(db_session, await _tour(db_session, test_user_2), vr_url=url)

    first = await purge_tour_media(_ctx(gone, P_SOURCE, test_user.id))
    assert first["r2_skipped_reason"] is None
    assert store.keys(store.private_bucket) == []

    await _fill(store, P_SOURCE)
    await _scene(db_session, await _tour(db_session, test_user), vr_url=url)
    second = await purge_tour_media(_ctx(gone, P_SOURCE, test_user.id))
    assert second["r2_skipped_reason"] == "referenced_by_live_tour"
    assert len(store.keys(store.private_bucket)) == 2


async def test_cascade_skips_tours_of_another_owner(
    db_session, test_user, test_user_2, store, cloudinary
):
    """The cascade queues no purge for a deleted tour of another owner."""
    victim = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    other = await _tour(db_session, test_user_2, deleted=True)
    await _scene(
        db_session,
        other,
        image_url=f"{CLOUD}/tours/{victim.id}/scenes/s/web/a.jpg",
        vr_url=f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg",
    )

    await purge_tour_media(_ctx(other.id, None, test_user_2.id))

    assert await _purge_jobs(db_session, victim.id) == []


async def test_purge_runs_cloudinary_without_r2(db_session, test_user, cloudinary, monkeypatch):
    set_object_store(None)
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    tour = await _tour(db_session, test_user, deleted=True)

    result = await purge_tour_media(_ctx(tour.id, None))

    assert result["r2_skipped_reason"] == "no_storage_prefix"
    assert result["cloudinary_deleted"] == 2
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{tour.id}/"]


async def test_purge_with_prefix_and_no_r2_retries_after_cloudinary(
    db_session, test_user, cloudinary, monkeypatch
):
    set_object_store(None)
    monkeypatch.setattr(settings, "R2_ACCESS_KEY_ID", "")
    tour = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)

    with pytest.raises(Exception) as exc:
        await purge_tour_media(_ctx(tour.id, P_SOURCE))

    # Retryable: the worker retries every error except NonRetryableJobError.
    assert not isinstance(exc.value, NonRetryableJobError)
    assert str(exc.value) == f"R2 not configured; objects under t/{P_SOURCE}/ remain"
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{tour.id}/"]


async def test_cloudinary_failure_is_retryable(db_session, test_user, store, cloudinary):
    tour = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)
    cloudinary.delete_by_prefix.side_effect = GeneralError("rate limited")

    with pytest.raises(GeneralError):
        await purge_tour_media(_ctx(tour.id, P_SOURCE))


async def test_purge_reads_the_prefix_from_the_tour_row(db_session, test_user, store, cloudinary):
    """A ticket that raced the delete set the prefix after the payload was written."""
    tour = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)

    result = await purge_tour_media(_ctx(tour.id, None))

    assert result["r2_private_deleted"] == 2
    assert store.keys(store.private_bucket) == []


async def test_purge_of_a_missing_tour_row_uses_the_payload(store, cloudinary):
    await _fill(store, P_SOURCE)
    gone = str(uuid.uuid4())

    result = await purge_tour_media(_ctx(gone, P_SOURCE))

    assert result["skipped_reason"] is None
    assert result["r2_private_deleted"] == 2
    assert _cloud_prefixes(cloudinary) == [f"360ghar/tours/{gone}/"]


@pytest.mark.parametrize(
    "payload", [{}, {"tour_id": "a/b"}, {"tour_id": "x", "storage_prefix": "t/"}]
)
async def test_bad_payload_is_not_retried(store, cloudinary, payload):
    ctx = _ctx("x", None)
    ctx = JobContext(**{**ctx.__dict__, "payload": payload, "tour_id": None})

    with pytest.raises(NonRetryableJobError):
        await purge_tour_media(ctx)
    cloudinary.delete_by_prefix.assert_not_called()


async def _run_queued_purge(db_session, tour_id: str) -> dict[str, Any]:
    """Run the pending purge job of a tour as the worker would, and store its result."""
    job = (
        await db_session.execute(
            select(AIJob).where(
                AIJob.tour_id == tour_id,
                AIJob.job_type == AIJobType.tour_media_purge.value,
                AIJob.status == AIJobStatus.pending.value,
            )
        )
    ).scalar_one()
    result = await purge_tour_media(_ctx(tour_id, job.payload["storage_prefix"], job.user_id))
    job.status = AIJobStatus.completed.value
    job.result = validate_ai_result(job.job_type, result)
    await db_session.commit()
    return result


async def _purge_jobs(db_session, tour_id: str) -> list[AIJob]:
    return list(
        (
            await db_session.execute(
                select(AIJob)
                .where(AIJob.tour_id == tour_id, AIJob.job_type == AIJobType.tour_media_purge.value)
                .order_by(AIJob.created_at)
            )
        ).scalars()
    )


async def test_purge_cascades_to_deleted_source_tour(db_session, test_user, store, cloudinary):
    source = await _tour(db_session, test_user, prefix=P_SOURCE)
    source_id = source.id
    shared = {
        "image_url": f"{CLOUD}/tours/{source_id}/scenes/s/web/a.jpg",
        "vr_url": f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg",
    }
    await _scene(db_session, source, **shared)
    copy = await _tour(db_session, test_user)
    copy_id = copy.id
    await _scene(db_session, copy, **shared)
    await _fill(store, P_SOURCE)

    # 1. The original goes first. A live copy uses its media, so nothing is deleted.
    await delete_tour(db_session, source_id, test_user.id)
    first = await _run_queued_purge(db_session, source_id)
    assert first["r2_skipped_reason"] == "referenced_by_live_tour"
    assert first["cloudinary_skipped_reason"] == "referenced_by_live_tour"
    assert len(store.keys(store.private_bucket)) == 2

    # 2. The copy goes. Its purge queues a new purge of the original.
    await delete_tour(db_session, copy_id, test_user.id)
    second = await _run_queued_purge(db_session, copy_id)
    assert second["r2_skipped_reason"] == "no_storage_prefix"
    jobs = await _purge_jobs(db_session, source_id)
    # Both jobs have the same created_at (one test transaction), so the row
    # order is not fixed. Find the new job by its status.
    assert sorted(j.status for j in jobs) == [
        AIJobStatus.completed.value,
        AIJobStatus.pending.value,
    ]
    queued = next(j for j in jobs if j.status == AIJobStatus.pending.value)
    assert queued.cost_credits == 0
    assert queued.queue == AIJobQueue.cpu

    # 3. The second purge of the original deletes everything.
    third = await _run_queued_purge(db_session, source_id)
    assert third["r2_skipped_reason"] is None and third["cloudinary_skipped_reason"] is None
    assert store.keys(store.private_bucket) == []
    assert store.keys(store.public_bucket) == []
    assert _cloud_prefixes(cloudinary) == [
        f"360ghar/tours/{copy_id}/",
        f"360ghar/tours/{source_id}/",
    ]


async def test_cascade_finds_a_source_through_its_r2_prefix(
    db_session, test_user, store, cloudinary
):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    copy = await _tour(db_session, test_user, deleted=True)
    await _scene(
        db_session,
        copy,
        image_url=f"{CLOUD}/tours/{copy.id}/scenes/s/web/a.jpg",
        assets={"original": {"key": f"t/{P_SOURCE}/originals/{'a' * 32}.jpg"}},
    )

    await purge_tour_media(_ctx(copy.id, None))

    # The source has no purge job yet (deleted before purges existed), so it gets one.
    assert [j.status for j in await _purge_jobs(db_session, source.id)] == ["pending"]


async def test_cascade_does_not_loop(db_session, test_user, store, cloudinary):
    first = await _tour(db_session, test_user, deleted=True)
    second = await _tour(db_session, test_user, deleted=True)
    await _scene(db_session, first, image_url=f"{CLOUD}/tours/{second.id}/a.jpg")
    await _scene(db_session, second, image_url=f"{CLOUD}/tours/{first.id}/a.jpg")
    db_session.add(
        AIJob(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            tour_id=second.id,
            job_type=AIJobType.tour_media_purge.value,
            status=AIJobStatus.completed.value,
            payload={"tour_id": second.id, "storage_prefix": None},
            result=TourMediaPurgeResult(tour_id=second.id).model_dump(mode="json"),
        )
    )
    await db_session.commit()

    await purge_tour_media(_ctx(first.id, None))

    # The last purge of the other tour skipped nothing, so it does not run again.
    assert len(await _purge_jobs(db_session, second.id)) == 1


async def test_cascade_skips_a_tour_with_a_pending_purge(db_session, test_user, store, cloudinary):
    source = await _tour(db_session, test_user, deleted=True)
    copy = await _tour(db_session, test_user, deleted=True)
    await _scene(db_session, copy, image_url=f"{CLOUD}/tours/{source.id}/a.jpg")
    db_session.add(
        AIJob(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            tour_id=source.id,
            job_type=AIJobType.tour_media_purge.value,
            status=AIJobStatus.pending.value,
            payload={"tour_id": source.id, "storage_prefix": None},
        )
    )
    await db_session.commit()

    await purge_tour_media(_ctx(copy.id, None))

    assert len(await _purge_jobs(db_session, source.id)) == 1


@pytest.mark.parametrize("last_status", [AIJobStatus.failed, AIJobStatus.cancelled])
async def test_cascade_retries_a_purge_that_did_not_complete(
    db_session, test_user, store, cloudinary, last_status
):
    """A purge that failed after its retries (or was cancelled) can leave media.
    The delete of a tour that used the media queues a new purge."""
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    copy = await _tour(db_session, test_user, deleted=True)
    await _scene(db_session, copy, image_url=f"{CLOUD}/tours/{source.id}/a.jpg")
    db_session.add(
        AIJob(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            tour_id=source.id,
            job_type=AIJobType.tour_media_purge.value,
            status=last_status.value,
            payload={"tour_id": source.id, "storage_prefix": P_SOURCE},
            error_message="cloudinary down",
        )
    )
    await db_session.commit()

    await purge_tour_media(_ctx(copy.id, None))

    jobs = await _purge_jobs(db_session, source.id)
    assert sorted(j.status for j in jobs) == sorted([last_status.value, "pending"])
    pending = next(j for j in jobs if j.status == "pending")
    assert pending.payload == {"tour_id": source.id, "storage_prefix": P_SOURCE}


async def test_cascade_skips_live_tours(db_session, test_user, store, cloudinary):
    live = await _tour(db_session, test_user)
    copy = await _tour(db_session, test_user, deleted=True)
    await _scene(db_session, copy, image_url=f"{CLOUD}/tours/{live.id}/a.jpg")

    await purge_tour_media(_ctx(copy.id, None))

    assert await _purge_jobs(db_session, live.id) == []


async def test_purge_job_is_registered():
    spec = get_job_spec(AIJobType.tour_media_purge)
    ctx = _ctx("tour-1", None)

    assert spec is not None
    assert spec.queue is AIJobQueue.cpu
    assert spec.max_attempts == 3
    with patch.object(purge, "purge_tour_media", AsyncMock(return_value={"tour_id": "t"})) as run:
        assert await spec.handler(ctx) == {"tour_id": "t"}
    run.assert_awaited_once_with(ctx)
    assert AI_RESULT_MODELS[AIJobType.tour_media_purge.value] is TourMediaPurgeResult


async def test_user_cannot_cancel_a_purge(db_session, test_user):
    tour = await _tour(db_session, test_user, prefix=P_SOURCE)
    # Read the ids now: the refused cancel rolls back, which expires the ORM objects.
    tour_id, user_id = tour.id, test_user.id
    await delete_tour(db_session, tour_id, user_id)
    job_id = (await _purge_jobs(db_session, tour_id))[0].id

    with pytest.raises(ConflictException) as exc:
        await cancel_ai_job(db_session, job_id, user_id)

    assert exc.value.error_code == "JOB_NOT_CANCELLABLE"
    status = (await db_session.execute(select(AIJob.status).where(AIJob.id == job_id))).scalar_one()
    assert status == AIJobStatus.pending.value


async def test_user_socket_sends_no_notice_for_a_purge(db_session, test_user, monkeypatch):
    @asynccontextmanager
    async def _factory():
        yield db_session

    monkeypatch.setattr(ws_endpoint, "_poll_session_factory", _factory)
    for job_type in (AIJobType.tour_media_purge, AIJobType.analyze_scenes):
        db_session.add(
            AIJob(
                id=str(uuid.uuid4()),
                user_id=test_user.id,
                job_type=job_type.value,
                status=AIJobStatus.completed.value,
                payload={},
                completed_at=_now(),
            )
        )
    await db_session.commit()

    rows = await ws_endpoint._read_finished_jobs(
        test_user.id, after=datetime(2000, 1, 1, tzinfo=UTC), exclude_ids=(), limit=20
    )

    assert len(rows) == 1


# ---------------------------------------------------------------------------
# CloudinaryService.delete_by_prefix (SDK mocked)
# ---------------------------------------------------------------------------


def _cloud() -> CloudinaryService:
    svc = CloudinaryService.__new__(CloudinaryService)
    svc.root = "360ghar"
    svc._api = MagicMock()
    return svc


def test_delete_by_prefix_covers_every_type_and_pages():
    svc = _cloud()
    pages: dict[tuple[str, str], list[dict[str, Any]]] = {
        ("image", "upload"): [
            {"deleted": {"a": "deleted", "b": "deleted"}, "partial": True, "next_cursor": "c1"},
            {"deleted": {"c": "deleted", "d": "not_found"}, "partial": False},
        ],
        ("raw", "authenticated"): [{"deleted": {"e": "deleted"}, "partial": False}],
    }
    calls: list[dict[str, Any]] = []

    def _delete(prefix: str, **options: Any) -> dict[str, Any]:
        calls.append({"prefix": prefix, **options})
        queue = pages.get((options["resource_type"], options["type"]))
        return queue.pop(0) if queue else {"deleted": {}, "partial": False}

    svc._api.delete_resources_by_prefix.side_effect = _delete

    assert svc.delete_by_prefix("360ghar/tours/t-1/") == 4

    assert {(c["resource_type"], c["type"]) for c in calls} == {
        (rt, dt) for rt in ("image", "video", "raw") for dt in ("upload", "authenticated")
    }
    assert all(c["prefix"] == "360ghar/tours/t-1/" and c["invalidate"] is True for c in calls)
    assert [
        c.get("next_cursor")
        for c in calls
        if c["type"] == "upload" and c["resource_type"] == "image"
    ] == [None, "c1"]
    svc._api.delete_folder.assert_called_once_with("360ghar/tours/t-1")


def test_delete_by_prefix_missing_folder_is_not_an_error():
    svc = _cloud()
    svc._api.delete_resources_by_prefix.return_value = {"deleted": {}, "partial": False}
    svc._api.delete_folder.side_effect = CloudinaryNotFound("Can't find folder")

    assert svc.delete_by_prefix("360ghar/tours/t-1") == 0


def test_delete_by_prefix_api_error_raises():
    svc = _cloud()
    svc._api.delete_resources_by_prefix.side_effect = GeneralError("timeout")

    with pytest.raises(GeneralError):
        svc.delete_by_prefix("360ghar/tours/t-1/")


@pytest.mark.parametrize(
    "prefix", ["", "/", "360ghar", "360ghar/", "other/tours/t-1/", "tours/t-1/"]
)
def test_delete_by_prefix_stays_under_the_root(prefix):
    svc = _cloud()

    with pytest.raises(ValueError):
        svc.delete_by_prefix(prefix)
    svc._api.delete_resources_by_prefix.assert_not_called()


def test_tour_media_package_exports():
    import app.services.tour_media as package

    assert package.purge_tour_media is purge_tour_media


async def test_last_scene_removed_requeues_source_once(
    db_session, test_user, test_user_2, store, cloudinary
):
    source = await _tour(db_session, test_user, prefix=P_SOURCE, deleted=True)
    await _fill(store, P_SOURCE)
    shared = f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg"
    copies = [await _tour(db_session, test_user) for _ in range(2)]
    copies_scenes = [await _scene(db_session, t, vr_url=shared) for t in copies]
    foreign = await _tour(db_session, test_user_2)
    await _scene(db_session, foreign, vr_url=shared)
    initial = await purge_tour_media(_ctx(source.id, P_SOURCE))
    assert initial["r2_skipped_reason"] == "referenced_by_live_tour"
    await db_session.refresh(source)
    assert source.purge_recheck_at is not None
    await db_session.delete(copies_scenes[0])
    await db_session.commit()
    assert await purge.reconcile_deferred_purges(db_session) == 0
    # The copy itself remains live. Replacing the last asset releases the source.
    copies_scenes[1].vr_url = None
    source.purge_recheck_at = _now()
    await db_session.commit()
    assert await purge.reconcile_deferred_purges(db_session) == 1
    source.purge_recheck_at = _now()
    await db_session.commit()
    assert await purge.reconcile_deferred_purges(db_session) == 0
    result = await purge_tour_media(_ctx(source.id, P_SOURCE))
    assert result["r2_private_deleted"] == 2 and result["r2_public_deleted"] == 1
    await db_session.refresh(source)
    # A released copy can unblock the initial purge while tickets are valid.
    assert source.purge_recheck_at == source.deleted_at + timedelta(days=1)


async def test_owner_purge_rechecks_expired_tickets_once(
    db_session, test_user, store, cloudinary, monkeypatch
):
    from app.services.compute.contract import MAX_TIMEOUT_S
    from app.services.compute.gpu import URL_GRACE_S
    from app.services.r2.service import PART_EXPIRES_S

    tour = await _tour(db_session, test_user)
    ticket = await create_upload_ticket(
        db_session,
        tour_id=tour.id,
        user_id=test_user.id,
        data=TourUploadCreate(
            kind=TourUploadKind.pano_original,
            filename="home.jpg",
            content_type="image/jpeg",
            size_bytes=3,
        ),
    )
    assert not ticket.multipart
    await delete_tour(db_session, tour.id, test_user.id)
    assert (await _run_queued_purge(db_session, tour.id))["r2_private_deleted"] == 0

    # Storage accepted a previously issued PUT after the immediate sweep.
    await store.put_bytes(store.private_bucket, ticket.key, b"jpg", content_type="image/jpeg")
    await db_session.refresh(tour)
    deadline = tour.deleted_at + timedelta(days=1)
    assert tour.purge_recheck_at == deadline
    assert ticket.expires_at < deadline
    assert (deadline - tour.deleted_at).total_seconds() > max(
        PART_EXPIRES_S, MAX_TIMEOUT_S + URL_GRACE_S
    )
    now = deadline - timedelta(seconds=1)
    monkeypatch.setattr(purge, "utc_now", lambda: now)
    assert await purge.reconcile_deferred_purges(db_session) == 0

    # A late GPU output and a multipart session started before expiry.
    prefix = f"t/{tour.storage_prefix}/"
    await store.put_bytes(
        store.private_bucket,
        prefix + "jobs/test/world.glb",
        b"glb",
        content_type="model/gltf-binary",
    )
    upload = await store.create_multipart(
        store.private_bucket, prefix + "video/late.mp4", content_type="video/mp4"
    )
    now = deadline
    assert await purge.reconcile_deferred_purges(db_session) == 1
    assert await purge.reconcile_deferred_purges(db_session) == 0
    assert (await _run_queued_purge(db_session, tour.id))["r2_private_deleted"] == 2
    await db_session.refresh(tour)
    assert tour.purge_recheck_at is None
    assert not store.keys(store.private_bucket) and upload not in store.uploads
    now += timedelta(days=2)
    assert await purge.reconcile_deferred_purges(db_session) == 0
    assert len(await _purge_jobs(db_session, tour.id)) == 2


async def test_first_purge_spanning_expiry_still_needs_a_final_pass(
    db_session, test_user, store, cloudinary, monkeypatch
):
    tour = await _tour(db_session, test_user, prefix=P_SOURCE)
    await delete_tour(db_session, tour.id, test_user.id)
    deadline = tour.deleted_at + timedelta(days=1)
    now = deadline - timedelta(seconds=1)
    monkeypatch.setattr(purge, "utc_now", lambda: now)
    remove = store.delete_prefix

    async def crossing(bucket, root):
        nonlocal now
        result = await remove(bucket, root)
        if bucket == store.private_bucket and now < deadline:
            await store.put_bytes(bucket, root + "late.jpg", b"late", content_type="image/jpeg")
            now = deadline
        return result

    monkeypatch.setattr(store, "delete_prefix", crossing)
    await _run_queued_purge(db_session, tour.id)
    assert await purge.reconcile_deferred_purges(db_session) == 1
    assert (await _run_queued_purge(db_session, tour.id))["r2_private_deleted"] == 1
    assert await purge.reconcile_deferred_purges(db_session) == 0


async def test_final_pass_still_waits_for_last_live_reference(
    db_session, test_user, store, cloudinary, monkeypatch
):
    source = await _tour(db_session, test_user, prefix=P_SOURCE)
    await delete_tour(db_session, source.id, test_user.id)
    await _run_queued_purge(db_session, source.id)
    await _fill(store, P_SOURCE)
    copy = await _tour(db_session, test_user)
    copied = await _scene(db_session, copy, vr_url=f"{MEDIA}/t/{P_SOURCE}/scenes/s/r/vr.jpg")
    now = source.deleted_at + timedelta(days=1)
    monkeypatch.setattr(purge, "utc_now", lambda: now)
    assert await purge.reconcile_deferred_purges(db_session) == 0
    assert len(store.keys(store.private_bucket)) == 2
    copied.vr_url = None
    await db_session.commit()
    now += timedelta(minutes=5)
    assert await purge.reconcile_deferred_purges(db_session) == 1
    assert (await _run_queued_purge(db_session, source.id))["r2_public_deleted"] == 1
    await db_session.refresh(source)
    assert source.purge_recheck_at is None
    now += timedelta(days=1)
    assert await purge.reconcile_deferred_purges(db_session) == 0
