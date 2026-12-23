"""A deletion that finishes between validation and storage must remove late writes too."""

import asyncio

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.tours import AIJob
from app.services.tour.tours import delete_tour
from app.services.tour_media import stitch_v3
from tests.integration.tour_queue import test_media_purge_worker as removal
from tests.integration.tour_queue import test_pano_derive_worker as media
from tests.integration.tour_queue.test_stitch_v3_worker import _queued
from tests.unit.services.tour_media._capture import put_frames

purge_sessions = removal.bg_sessions
purge_cloudinary = removal.cloudinary
bg_sessions = media.bg_sessions
cloudinary = media.cloudinary
privacy_checks = media.privacy_checks
store = media.store

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("purge_sessions", "purge_cloudinary", "bg_sessions", "privacy_checks"),
]


@pytest.mark.parametrize("stage", ["stitch", "depth", "managed_depth", "storage_error"])
async def test_delete_and_purge_before_late_write(
    stage,
    committed_session_factory,
    committed_user,
    store,
    cloudinary,
    monkeypatch,
    tmp_path,
    purge_cloudinary,
):
    factory = committed_session_factory
    monkeypatch.setattr(settings, "TOUR_STITCH_V3_WIDTH", 1024)
    monkeypatch.setattr(settings, "TOUR_DEPTH_PROVIDER", "fake")
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", stage == "managed_depth")
    monkeypatch.setattr(stitch_v3, "get_bg_session_factory", lambda: factory)
    if stage == "stitch":
        frames = await put_frames(store, tmp_path / "cap", media.PREFIX)
        scene, job_id = await _queued(factory, committed_user, frames, new=True)
    else:
        _, job_id = await media._queued_scene(
            factory, committed_user, store, 1024, 512, default_steps=True
        )
    async with factory() as db:
        job = await db.get(AIJob, job_id)
        tid = job.tour_id
    paused, resume = asyncio.Event(), asyncio.Event()
    put = store.put_bytes
    writes: list[str] = []

    async def paused_put(bucket, key, data, **kwargs):
        writes.append(key)
        if not paused.is_set():
            if stage == "stitch":
                assert "/originals/" in key
            else:
                assert key.endswith("depth.png")
            paused.set()
            await resume.wait()
        await put(bucket, key, data, **kwargs)
        if stage == "storage_error":
            raise TimeoutError("lost the acknowledgement")

    monkeypatch.setattr(store, "put_bytes", paused_put)
    worker = media._worker(factory)
    delete_worker = removal._worker(factory)
    writer = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(paused.wait(), timeout=45)
        async with factory() as db:
            await delete_tour(db, tid, committed_user.id)
        assert await delete_worker.run_once()
        assert purge_cloudinary.delete_by_prefix.call_count == 1
        assert not store.objects
    finally:
        resume.set()
        assert await writer
    # Drain any durable follow-up work just as a second process would.
    for _ in range(3):
        if not await delete_worker.run_once():
            break
    assert not store.objects, store.keys(store.private_bucket) + store.keys(store.public_bucket)
    cloudinary.upload_file.assert_not_called()
    # Only the in-flight write may finish. No more attachments, web variants
    # or tiles may be sent after the worker observes the deletion.
    assert len(writes) == 1
    async with factory() as db:
        remaining = list(await db.scalars(select(AIJob).where(AIJob.tour_id == tid)))
        assert not [
            row.id for row in remaining if row.id != job_id and row.job_type != "tour_media_purge"
        ]
        assert all(
            row.status == "completed" for row in remaining if row.job_type == "tour_media_purge"
        )
