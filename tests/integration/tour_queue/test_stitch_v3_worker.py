"""Exercise the CPU claim, publication guard, stitch result, chained job and refund."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.enums import AIJobType, TourStatus, TourVisibility
from app.models.tour_credits import AICreditLedger
from app.models.tours import AIJob, Scene, Tour
from app.services.tour_ai import handlers
from app.services.tour_ai.job_registry import get_job_spec, registry_override
from app.services.tour_ai.jobs import cancel_ai_job
from app.services.tour_media import stitch_v3
from tests.integration.tour_queue.test_pano_derive_worker import (
    PREFIX,
    _rows,
    _worker,
    bg_sessions,  # noqa: F401
    cloudinary,  # noqa: F401
)
from tests.integration.tour_queue.test_pano_derive_worker import privacy_checks as privacy_checks
from tests.integration.tour_queue.test_pano_derive_worker import (
    store as store,
)
from tests.unit.services.tour_media._capture import put_frames

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _handler(monkeypatch, committed_session_factory):
    monkeypatch.setattr(settings, "TOUR_STITCH_V3_WIDTH", 1024)
    monkeypatch.setattr(stitch_v3, "get_bg_session_factory", lambda: committed_session_factory)
    spec = get_job_spec(AIJobType.pano_stitch_v3)
    assert spec.handler is handlers.handle_pano_stitch_v3
    with registry_override(
        spec, get_job_spec(AIJobType.pano_derive), get_job_spec(AIJobType.pano_preprocess)
    ):
        yield


async def _queued(factory, owner, frames, *, new=False):
    async with factory() as db:
        tour = Tour(
            id=str(uuid4()),
            user_id=owner.id,
            title="Stitch test",
            storage_prefix=PREFIX,
            status=TourStatus.draft,
            is_public=False,
            visibility=TourVisibility.private,
        )
        scene = Scene(
            id=str(uuid4()),
            tour_id=tour.id,
            title="Living room",
            order_index=0,
            is_processed=not new,
            processing_error="previous" if new else None,
            image_url="" if new else "https://res.cloudinary.com/demo/image/upload/old.jpg",
            capture_meta={"preserved": True},
        )
        db.add_all([tour, scene])
        await db.flush()
        job = await stitch_v3.enqueue_stitch_v3(
            db,
            user_id=owner.id,
            tour=tour,
            scene_id=scene.id,
            frames=frames,
            capture_meta={"capture_mode": "test"},
        )
        return scene, job.id


@pytest.mark.usefixtures("bg_sessions", "cloudinary", "privacy_checks")
async def test_job_writes_original_and_enqueues_preprocess(
    committed_session_factory, committed_user, store, tmp_path
):
    frames = await put_frames(store, tmp_path / "cap", PREFIX)
    scene, job_id = await _queued(committed_session_factory, committed_user, frames)
    worker = _worker(committed_session_factory)
    assert await worker.run_once()
    before, job = await _rows(committed_session_factory, scene.id, job_id)
    assert job.status == "completed", job.error_message
    assert before.image_url == scene.image_url
    assert job.result["passed"] and job.result["width"] == 1024
    assert set(job.result["quality"]["isolated"]) >= {3, 12}
    assert "isolated_frames" in job.result["quality"]["flags"]
    key = job.result["original_key"]
    assert "/originals/" in key and key in store.keys(store.private_bucket)
    async with committed_session_factory() as db:
        next_job = await db.get(AIJob, job.result["next_job_id"])
        assert next_job.job_type == "pano_preprocess"
        options = next_job.payload["options"]
        assert options["blur"] and options["depth"] and not options["level"]
        assert options["nadir"] == "none"
        assert next_job.payload["expected_image_url"] == scene.image_url
        assert next_job.payload["scene_updates"]["provenance"] == "phone_stitch"
    assert await worker.run_once()
    after, child = await _rows(committed_session_factory, scene.id, next_job.id)
    assert child.status == "completed", child.error_message
    assert after.image_url != scene.image_url
    assert after.assets["original"]["key"] == key
    assert after.capture_meta["preserved"] and after.capture_meta["quality"]["passed"]
    assert after.provenance == "phone_stitch"


async def test_quality_gate_failure_keeps_scene_and_refunds(
    committed_session_factory, committed_user, store, tmp_path
):
    frames = await put_frames(store, tmp_path / "flat", PREFIX, flat=True)
    scene, job_id = await _queued(committed_session_factory, committed_user, frames)
    assert await _worker(committed_session_factory).run_once()
    current, job = await _rows(committed_session_factory, scene.id, job_id)
    assert job.status == "failed", job.error_message
    assert job.error_message.startswith("STITCH_QUALITY_FAILED:")
    assert job.result["passed"] is False and job.result["next_job_id"] is None
    assert current.image_url == scene.image_url and current.processing_error is None
    assert current.assets is None and current.provenance is None
    assert not store.keys(store.public_bucket)
    async with committed_session_factory() as db:
        entries = await db.scalars(
            select(AICreditLedger.delta).where(AICreditLedger.job_id == job.id)
        )
        assert sorted(entries) == [-5, 5]


@pytest.mark.parametrize("bad_geometry", [True, False])
@pytest.mark.usefixtures("bg_sessions")
async def test_new_scene_failure_removes_stale_error_and_records_code(
    committed_session_factory, committed_user, store, tmp_path, bad_geometry
):
    frames = await put_frames(store, tmp_path / "bad", PREFIX, flat=True)
    if bad_geometry:
        frames[0] = frames[0].model_copy(update={"resolution": (640, 480)})
    scene, job_id = await _queued(committed_session_factory, committed_user, frames, new=True)
    assert scene.processing_error is None
    assert await _worker(committed_session_factory).run_once()
    current, job = await _rows(committed_session_factory, scene.id, job_id)
    assert job.status == "failed" and job.attempts == 1
    assert current.image_url == "" and not current.is_processed
    assert current.processing_error.startswith(
        "FRAME_GEOMETRY_MISMATCH:" if bad_geometry else "STITCH_QUALITY_FAILED:"
    )
    assert current.processing_error == job.error_message
    assert not store.keys(store.public_bucket)


@pytest.mark.usefixtures("bg_sessions")
async def test_cancellation_during_compute_keeps_scene_and_enqueues_no_child(
    committed_session_factory, committed_user, store, tmp_path, monkeypatch
):

    frames = await put_frames(store, tmp_path / "cancel", PREFIX, flat=True)
    scene, job_id = await _queued(committed_session_factory, committed_user, frames, new=True)
    original = stitch_v3._compute

    async def cancel(frames, width):
        async with committed_session_factory() as db:
            assert await cancel_ai_job(db, job_id, committed_user.id)
        return await original(frames, width)

    monkeypatch.setattr(stitch_v3, "_compute", cancel)
    assert await _worker(committed_session_factory).run_once()
    current, job = await _rows(committed_session_factory, scene.id, job_id)
    assert (
        job.status == "cancelled" and current.processing_error is None and current.image_url == ""
    )
    async with committed_session_factory() as db:
        children = await db.scalars(
            select(AIJob.id).where(AIJob.scene_id == scene.id, AIJob.id != job.id)
        )
        assert not children.all()
