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
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour_media import derive
from app.worker.runner import Worker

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
    factory, user, store: InMemoryObjectStore, width: int, height: int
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
        store.private_bucket, key, _jpeg(width, height), content_type="image/jpeg"
    )
    async with factory() as db:
        scene, job = await derive.create_scene_from_upload(
            db, tour_id=tour_id, user_id=user.id, data=SceneFromUpload(original_key=key)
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


async def test_worker_fails_a_non_equirect_original_without_retry(
    committed_session_factory, committed_user, store, cloudinary, bg_sessions
):
    scene_id, job_id = await _queued_scene(
        committed_session_factory, committed_user, store, 1500, 1000
    )

    assert await _worker(committed_session_factory).run_once() is True
    # No retry is queued for a file that a retry cannot fix.
    assert await _worker(committed_session_factory).run_once() is False

    scene, job = await _rows(committed_session_factory, scene_id, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.attempts == 1
    assert "2:1" in (job.error_message or "")
    assert scene.image_url == ""
    assert scene.is_processed is False
    assert "2:1" in (scene.processing_error or "")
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

    real_check = derive.require_stored_upload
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
            scene, _ = await derive.create_scene_from_upload(
                db,
                tour_id=tour_id,
                user_id=committed_user.id,
                data=SceneFromUpload(original_key=key),
            )
            return scene.order_index

    with patch.object(derive, "require_stored_upload", check_then_wait):
        orders = await asyncio.gather(*(upload(key) for key in keys))

    assert sorted(orders) == [0, 1]
