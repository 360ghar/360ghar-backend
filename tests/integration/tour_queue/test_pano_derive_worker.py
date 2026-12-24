"""pano_derive through the real worker: claim, handler, progress, stored result.

The tests in ``tests/unit/services/tour_media/test_pano_derive.py`` call the
handler directly. Here ``create_scene_from_upload`` queues the job and
``Worker.run_once`` runs it with real commits, so the result goes through
``validate_ai_result`` and the progress writes go through the worker's lease
check. Cloudinary is a mock and R2 is ``InMemoryObjectStore``.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from sqlalchemy import select

from app.models.enums import AIJobQueue, AIJobStatus, TourStatus, TourVisibility
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour import SceneFromUpload
from app.schemas.tour_pipeline import ScenePreprocessOptions
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour_media import derive, intake_service
from app.services.tour_media.providers.privacy import FakePrivacyDetector, set_privacy_detector
from app.worker.runner import Worker


@pytest.fixture
def privacy_checks():
    fake = FakePrivacyDetector()
    set_privacy_detector(fake)
    yield fake
    set_privacy_detector(None)


pytestmark = pytest.mark.asyncio

PREFIX = "b1c2d3e4f5a6b7c8d9e0f1a2"
CLOUD = "https://res.cloudinary.com/demo/image/upload"


def _worker(factory) -> Worker:
    return Worker(
        worker_id="derive-worker",
        queues=[AIJobQueue.cpu],
        concurrency=1,
        poll_interval_s=0.01,
        lease_s=120,
        heartbeat_s=3600,
        recovery_interval_s=3600,
        session_factory=factory,
    )


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


@pytest.fixture
def cloudinary() -> Iterator[MagicMock]:
    service = MagicMock()

    def upload_file(file_bytes: bytes, *, public_id: str, folder: str, **_: Any) -> dict:
        return {"secure_url": f"{CLOUD}/360ghar/{folder}/{public_id}.webp"}

    service.upload_file.side_effect = upload_file
    with patch.object(derive, "get_cloudinary_service", return_value=service):
        yield service


@pytest.fixture
def bg_sessions(committed_session_factory) -> Iterator[None]:
    with patch.object(derive, "get_bg_session_factory", lambda: committed_session_factory):
        yield


def _jpeg(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (90, 60, 30)).save(buf, format="JPEG")
    return buf.getvalue()


async def _queued_scene(
    factory,
    user,
    store: InMemoryObjectStore,
    width: int,
    height: int,
    *,
    default_steps: bool = False,
    content: bytes | None = None,
) -> tuple[str, str]:
    """A committed tour and a scene from an uploaded original. Returns (scene id, job id)."""
    tour_id = str(uuid.uuid4())
    async with factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=user.id,
                title="Worker Derive Tour",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
                storage_prefix=PREFIX,
            )
        )
        await db.commit()
    key = f"t/{PREFIX}/originals/{uuid.uuid4().hex}.jpg"
    await store.put_bytes(
        store.private_bucket, key, content or _jpeg(width, height), content_type="image/jpeg"
    )
    async with factory() as db:
        scene, job = await intake_service.create_scene_from_upload(
            db,
            tour_id=tour_id,
            user_id=user.id,
            data=SceneFromUpload(
                original_key=key,
                preprocess=None
                if default_steps
                else ScenePreprocessOptions(level=False, blur=False, depth=False),
            ),
        )
        return scene.id, job.id


async def _rows(factory, scene_id: str, job_id: str) -> tuple[Scene, AIJob]:
    async with factory() as db:
        scene = (await db.execute(select(Scene).where(Scene.id == scene_id))).scalar_one()
        job = (await db.execute(select(AIJob).where(AIJob.id == job_id))).scalar_one()
        return scene, job


async def test_worker_derives_the_scene_and_stores_the_result(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions
):
    scene_id, job_id = await _queued_scene(
        committed_session_factory, committed_user, store, 2048, 1024
    )

    assert await _worker(committed_session_factory).run_once() is True

    scene, job = await _rows(committed_session_factory, scene_id, job_id)
    assert job.status == AIJobStatus.completed.value, job.error_message
    assert job.progress == 100
    assert job.attempts == 1
    assert job.cost_credits == 0
    assert job.result is not None
    assert job.result["scene_id"] == scene_id
    assert job.result["tile_count"] == 8
    assert job.result["tile_levels"] == [{"width": 2048, "cols": 4, "rows": 2}]
    assert scene.image_url == job.result["web_url"]
    assert scene.vr_url == job.result["vr_url"]
    assert scene.is_processed is True
    assert len(store.keys(store.public_bucket)) == 9


async def test_worker_rejects_an_overwritten_original_before_decode(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions
):
    scene_id, job_id = await _queued_scene(
        committed_session_factory, committed_user, store, 2000, 1000
    )
    # A replacement after a valid header probe still fails the worker check.
    [key] = store.keys(store.private_bucket)
    await store.put_bytes(store.private_bucket, key, _jpeg(1500, 1000), content_type="image/jpeg")

    assert await _worker(committed_session_factory).run_once() is True
    # No retry is queued for a file that a retry cannot fix.
    assert await _worker(committed_session_factory).run_once() is False

    scene, job = await _rows(committed_session_factory, scene_id, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.attempts == 1
    assert "SCENE_IMAGE_REPLACED" in (job.error_message or "")
    assert scene.image_url == ""
    assert scene.is_processed is False
    assert "SCENE_IMAGE_REPLACED" in (scene.processing_error or "")
    assert store.keys(store.public_bucket) == []


async def test_parallel_uploads_to_one_tour_get_distinct_order_indexes(
    committed_session_factory, committed_user, store
):
    """Both requests read the last order index after the other one passed its checks."""
    tour_id = str(uuid.uuid4())
    async with committed_session_factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=committed_user.id,
                title="Parallel Upload Tour",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
                storage_prefix=PREFIX,
            )
        )
        await db.commit()
    keys = []
    for _ in range(2):
        key = f"t/{PREFIX}/originals/{uuid.uuid4().hex}.jpg"
        await store.put_bytes(store.private_bucket, key, _jpeg(64, 32), content_type="image/jpeg")
        keys.append(key)

    real_check = intake_service.require_stored_upload
    arrived: list[str] = []
    both_checked = asyncio.Event()

    async def check_then_wait(*args, **kwargs):
        info = await real_check(*args, **kwargs)
        arrived.append(args[2])
        if len(arrived) == 2:
            both_checked.set()
        await asyncio.wait_for(both_checked.wait(), timeout=10)
        return info

    async def upload(key: str) -> int:
        async with committed_session_factory() as db:
            scene, _ = await intake_service.create_scene_from_upload(
                db,
                tour_id=tour_id,
                user_id=committed_user.id,
                data=SceneFromUpload(original_key=key),
            )
            return scene.order_index

    with patch.object(intake_service, "require_stored_upload", check_then_wait):
        orders = await asyncio.gather(*(upload(key) for key in keys))

    assert sorted(orders) == [0, 1]


async def test_copy_pending_upload_gets_own_derive_and_prefix(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions, privacy_checks
):
    from app.services.tour.tours import duplicate_tour

    factory = committed_session_factory
    scene_id, main_id = await _queued_scene(
        factory, committed_user, store, 1024, 512, default_steps=True
    )
    async with factory() as db:
        main = await db.get(AIJob, main_id)
        copy = await duplicate_tour(db, main.tour_id, committed_user.id)
        [copied] = copy.scenes
        duplicate = await db.scalar(select(AIJob).where(AIJob.scene_id == copied.id))
        assert duplicate and duplicate.job_type == "pano_derive"
        assert duplicate.input_ref == main.input_ref and duplicate.cost_credits == 0
        assert duplicate.payload["original_etag"] == main.payload["original_etag"]
        assert copy.storage_prefix and copy.storage_prefix != PREFIX
        copy2 = await duplicate_tour(db, copy.id, committed_user.id)
        [copied2] = copy2.scenes
    worker = _worker(factory)
    for _ in range(3):
        assert await worker.run_once()
    stored, job = await _rows(factory, copied.id, duplicate.id)
    assert job.status == "completed", job.error_message
    assert stored.image_url and copy.storage_prefix in stored.vr_url
    assert privacy_checks.calls == 42
    assert stored.capture_meta["preprocess"]["privacy"]["faces"]["status"] == "none_found"
    async with factory() as db:
        assert (await db.get(Scene, copied2.id)).image_url
        assert (await db.get(Scene, scene_id)).image_url != stored.image_url


async def test_pending_copy_fails_when_stitch_is_cancelled(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions
):
    from app.models.enums import AIJobType
    from app.services.tour.tours import duplicate_tour
    from app.services.tour_ai.jobs import cancel_ai_job, enqueue_job

    factory = committed_session_factory
    uid = committed_user.id
    async with factory() as db:
        tour = Tour(
            id=str(uuid.uuid4()),
            user_id=uid,
            title="Before stitch",
            status=TourStatus.draft,
            storage_prefix=PREFIX,
        )
        scene = Scene(
            id=str(uuid.uuid4()), tour_id=tour.id, image_url="", order_index=0, is_processed=False
        )
        db.add_all([tour, scene])
        await db.flush()
        parent = await enqueue_job(
            db,
            user_id=uid,
            tour_id=tour.id,
            scene_id=scene.id,
            job_type=AIJobType.pano_stitch_v3,
            charge=False,
        )
        copy = await duplicate_tour(db, tour.id, uid)
        [child] = copy.scenes
        job = await db.scalar(select(AIJob).where(AIJob.scene_id == child.id))
        assert job and job.payload["awaiting_stitch_job_id"] == parent.id
        await cancel_ai_job(db, parent.id, uid)
    assert await _worker(factory).run_once()
    stored, completed = await _rows(factory, child.id, job.id)
    assert completed.status == "failed" and completed.attempts == 1
    assert stored.processing_error.startswith("SOURCE_STITCH_FAILED:")
    assert not stored.image_url and not store.keys(store.public_bucket)


async def test_parallel_retry_returns_same_scene_and_job(
    committed_session_factory, committed_user, store
):
    factory = committed_session_factory
    tid = str(uuid.uuid4())
    async with factory() as db:
        db.add(
            Tour(id=tid, user_id=committed_user.id, title="Lost response", storage_prefix=PREFIX)
        )
        await db.commit()
    key = f"t/{PREFIX}/originals/{uuid.uuid4().hex}.jpg"
    await store.put_bytes(store.private_bucket, key, _jpeg(320, 160), content_type="image/jpeg")

    async def submit():
        async with factory() as db:
            scene, job = await intake_service.create_scene_from_upload(
                db, tour_id=tid, user_id=committed_user.id, data=SceneFromUpload(original_key=key)
            )
            return scene.id, job.id

    left, right = await asyncio.gather(submit(), submit())
    assert left == right


async def test_worker_preprocesses_then_derives_by_default(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions, privacy_checks
):
    scene_id, job_id = await _queued_scene(
        committed_session_factory, committed_user, store, 2048, 1024, default_steps=True
    )
    assert await asyncio.wait_for(_worker(committed_session_factory).run_once(), timeout=120)
    stored, job = await _rows(committed_session_factory, scene_id, job_id)
    assert job.status == "completed", job.error_message
    assert job.job_type == "pano_preprocess" and job.cost_credits == 0
    assert job.result["derive"]["tile_count"] == 8
    assert stored.image_url == job.result["derive"]["web_url"]
    assert len(store.keys(store.public_bucket)) == 9
    assert privacy_checks.calls == 14


@pytest.mark.parametrize("cleared", [True, False])
@pytest.mark.usefixtures("reviewed_tour")
async def test_unfinished_copy_honors_owner_location_before_deriving_exif(
    committed_session_factory,
    committed_user,
    store,
    cloudinary,
    bg_sessions,
    privacy_checks,
    cleared,
):
    from app.schemas.tour_geo import TourLocationPatch
    from app.services.tour.locations import get_tour_location, patch_tour_location, public_location
    from app.services.tour.tours import duplicate_tour, publish_tour
    from tests.fixtures.intake import panorama

    factory = committed_session_factory
    uid = committed_user.id
    _, first_id = await _queued_scene(
        factory,
        committed_user,
        store,
        1024,
        512,
        default_steps=True,
        content=panorama((1024, 512), gps=("N", "E")),
    )
    async with factory() as db:
        tid = (await db.get(AIJob, first_id)).tour_id
        source = await public_location(db, tid)
        assert source.latitude == pytest.approx(28.6)
        patch = TourLocationPatch(
            latitude=None if cleared else 27.5, longitude=None if cleared else 75.0, heading_deg=35
        )
        await patch_tour_location(db, tid, uid, patch)
        copy = await duplicate_tour(db, tid, uid)
        copy_id = copy.id
    worker = _worker(factory)
    assert await worker.run_once()
    assert await worker.run_once()
    async with factory() as db:
        published = await publish_tour(db, copy_id, uid)
        assert published.status == "published"
        visible = await public_location(db, copy_id)
        if cleared:
            assert visible is None
        else:
            assert (visible.latitude, visible.longitude, visible.heading_deg) == (27.5, 75.0, 35)
        owner = await get_tour_location(db, copy_id, uid)
        assert owner.source == "owner" and owner.heading_deg == 35
        await patch_tour_location(db, copy_id, uid, TourLocationPatch(heading_deg=201))
        assert (await get_tour_location(db, tid, uid)).heading_deg == 35


@pytest.mark.parametrize("status", ["failed", "completed"])
async def test_concurrent_gallery_retries_start_one_new_job(
    committed_session_factory, committed_user, store, status
):
    from app.services.tour_media.preprocess import request_preprocess

    factory = committed_session_factory
    scene_id, first_id = await _queued_scene(factory, committed_user, store, 512, 256)
    async with factory() as db:
        first = await db.get(AIJob, first_id)
        first.status = status
        if status == "completed":
            scene = await db.get(Scene, scene_id)
            scene.image_url = f"{CLOUD}/previous.webp"
            scene.is_processed = True
        await db.commit()

    async def retry():
        async with factory() as db:
            return await request_preprocess(
                db, scene_id=scene_id, user_id=committed_user.id, options=ScenePreprocessOptions()
            )

    left, right = await asyncio.gather(retry(), retry())
    assert left.id == right.id != first_id
    assert left.payload["options"]["blur"] is True


async def test_nested_copy_does_not_restore_a_stale_reference_after_purge(
    committed_session_factory, committed_user, store
):
    from datetime import UTC, datetime

    from app.services.tour.tours import duplicate_tour

    factory = committed_session_factory
    _, main_id = await _queued_scene(factory, committed_user, store, 1024, 512, default_steps=True)
    async with factory() as db:
        main = await db.get(AIJob, main_id)
        copy = await duplicate_tour(db, main.tour_id, committed_user.id)
        owner = await db.get(Tour, main.tour_id)
        owner.deleted_at = datetime.now(UTC)
        [source] = copy.scenes
        source.assets = None
        await db.commit()
        nested = await duplicate_tour(db, copy.id, committed_user.id)
        [target] = nested.scenes
        child = await db.scalar(select(AIJob).where(AIJob.scene_id == target.id))
        assert child and child.input_ref is None
        assert "original_key" not in child.payload and target.assets is None


async def test_reprocess_ready_duplicate_writes_under_its_own_prefix(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions, privacy_checks
):
    from app.services.tour.tours import duplicate_tour
    from app.services.tour_media.preprocess import request_preprocess

    factory = committed_session_factory
    uid = committed_user.id
    scene_id, job_id = await _queued_scene(
        factory, committed_user, store, 1024, 512, default_steps=True
    )
    worker = _worker(factory)
    assert await worker.run_once()
    ready, parent = await _rows(factory, scene_id, job_id)
    assert parent.status == "completed", parent.error_message
    async with factory() as db:
        copy = await duplicate_tour(db, parent.tour_id, uid)
        [target] = copy.scenes
        assert target.image_url == ready.image_url and copy.storage_prefix is None
        job = await request_preprocess(
            db, scene_id=target.id, user_id=uid, options=ScenePreprocessOptions()
        )
        assert job.payload["copy_source_tour_id"] == parent.tour_id
        assert job.input_ref == parent.input_ref
    async with factory() as db:
        prefix = (await db.get(Tour, copy.id)).storage_prefix
        assert prefix and prefix != PREFIX
    assert await worker.run_once()
    updated, finished = await _rows(factory, target.id, job.id)
    assert finished.status == "completed", finished.error_message
    assert prefix in updated.vr_url
    original, _ = await _rows(factory, scene_id, job_id)
    assert original.vr_url == ready.vr_url
