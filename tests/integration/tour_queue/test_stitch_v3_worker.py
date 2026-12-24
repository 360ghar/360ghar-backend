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


@pytest.mark.parametrize("new", [True, False])
@pytest.mark.usefixtures("bg_sessions", "cloudinary")
async def test_retry_after_stitch_reuses_new_original_and_preserves_existing_image(
    new, committed_session_factory, committed_user, store, tmp_path, privacy_checks, monkeypatch
):
    from unittest.mock import Mock

    from app.schemas.tour_pipeline import ScenePreprocessOptions
    from app.services.tour_media.preprocess import request_preprocess
    from app.services.tour_media.providers.base import ProviderUnavailableError

    factory = committed_session_factory
    frames = await put_frames(store, tmp_path / "retry", PREFIX)
    scene, jid = await _queued(factory, committed_user, frames, new=new)
    old_key = f"t/{PREFIX}/originals/{uuid4().hex}.jpg"
    if not new:
        from tests.fixtures.intake import panorama

        await store.put_bytes(store.private_bucket, old_key, panorama(), content_type="image/jpeg")
        async with factory() as db:
            previous = await db.get(Scene, scene.id)
            previous.assets = {"original": {"key": old_key}}
            await db.commit()
    worker = _worker(factory)
    assert await worker.run_once()
    _, parent = await _rows(factory, scene.id, jid)
    assert parent.status == "completed", parent.error_message
    key = parent.result["original_key"]
    with monkeypatch.context() as down:
        down.setattr(
            privacy_checks, "detect", Mock(side_effect=ProviderUnavailableError("missing"))
        )
        assert await worker.run_once()
    before, child = await _rows(factory, scene.id, parent.result["next_job_id"])
    assert child.status == "failed" and "PRIVACY_UNAVAILABLE" in child.error_message
    assert before.image_url == scene.image_url
    async with factory() as db:
        retry = await request_preprocess(
            db, scene_id=scene.id, user_id=committed_user.id, options=ScenePreprocessOptions()
        )
        assert retry.input_ref == key != old_key
        assert retry.cost_credits == 0
        assert retry.payload["scene_updates"] == child.payload["scene_updates"]
        # A lost retry response cannot create two workers for the same revision.
        repeat = await request_preprocess(
            db, scene_id=scene.id, user_id=committed_user.id, options=ScenePreprocessOptions()
        )
        assert repeat.id == retry.id
    assert await worker.run_once()
    saved, job = await _rows(factory, scene.id, retry.id)
    assert job.status == "completed", job.error_message
    assert saved.assets["original"]["key"] == key
    assert saved.assets["fill_mask_url"] == parent.result["fill_mask_url"]
    assert saved.capture_meta["quality"] == parent.result["quality"]
    assert saved.image_url != scene.image_url and saved.processing_error is None
    async with factory() as db:
        debits = list(
            await db.scalars(
                select(AICreditLedger.delta).where(
                    AICreditLedger.user_id == committed_user.id, AICreditLedger.delta < 0
                )
            )
        )
        assert debits == [-5]


@pytest.mark.usefixtures("bg_sessions", "cloudinary", "privacy_checks")
async def test_phone_replacement_removes_old_gpano_and_gps_but_keeps_owner_fields(
    committed_session_factory, committed_user, store, tmp_path
):
    factory = committed_session_factory
    frames = await put_frames(store, tmp_path / "replace", PREFIX)
    scene, jid = await _queued(factory, committed_user, frames)
    async with factory() as db:
        row = await db.get(Scene, scene.id)
        row.capture_meta = {
            "preserved": True,
            "intake": {"kind": "partial", "source": "gpano", "filename": "old.jpg"},
            "covered_yaw_deg": [-90, 90],
            "covered_pitch_deg": [-10, 30],
            "compass_heading_deg": 150,
            "lens": "old",
            "capture_session_id": "old-session",
        }
        row.scene_metadata = {
            "gps": {"latitude": 28.6, "longitude": 77.2},
            "exif": {"camera": "Old camera"},
            "initial_view": {"yaw": 72},
        }
        await db.commit()
    worker = _worker(factory)
    assert await worker.run_once()
    assert await worker.run_once()
    saved, parent = await _rows(factory, scene.id, jid)
    assert parent.status == "completed" and saved.provenance == "phone_stitch"
    assert saved.capture_meta["method"] == "phone_stitch_v3" and saved.capture_meta["preserved"]
    assert not {
        "intake",
        "covered_yaw_deg",
        "covered_pitch_deg",
        "compass_heading_deg",
        "lens",
        "capture_session_id",
    }.intersection(saved.capture_meta)
    assert "gps" not in saved.scene_metadata and "exif" not in saved.scene_metadata
    assert saved.scene_metadata["initial_view"]["yaw"] == 72


@pytest.fixture
def with_fill_mask(monkeypatch):
    from app.schemas.tour_pipeline import StitchV3Quality

    async def compute(*args):
        return (
            StitchV3Quality(
                width=1024,
                height=512,
                frames=12,
                frames_used=12,
                main_component_fraction=1,
                coverage=1,
                passed=True,
            ),
            b"jpeg",
            b"mask",
        )

    monkeypatch.setattr(stitch_v3, "_compute", compute)


@pytest.mark.usefixtures("with_fill_mask")
@pytest.mark.parametrize("target", ["live", "deleted", "replaced", "unlocked"])
async def test_stitch_checks_target_before_mask(
    target, committed_session_factory, committed_user, store, tmp_path, monkeypatch
):
    from app.services.tour.scenes import delete_scene

    factory = committed_session_factory
    frames = await put_frames(store, tmp_path / "mask", PREFIX)
    scene, job_id = await _queued(factory, committed_user, frames)
    original_keys = store.keys(store.private_bucket)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", target != "unlocked")
    writes = []
    put = store.put_bytes

    async def during_write(bucket, key, data, **kwargs):
        writes.append(key)
        async with factory() as db:
            # A heartbeat or cancellation must not block behind storage I/O.
            await db.execute(
                select(AIJob.id).where(AIJob.id == job_id).with_for_update(nowait=True)
            )
            if bucket == store.private_bucket:
                if target == "deleted":
                    await delete_scene(db, scene.id, committed_user.id)
                elif target == "replaced":
                    current = await db.get(Scene, scene.id)
                    current.image_url = "https://example.com/replacement.jpg"
                    await db.commit()
        await put(bucket, key, data, **kwargs)

    monkeypatch.setattr(store, "put_bytes", during_write)
    assert await _worker(factory).run_once()
    async with factory() as db:
        job = await db.get(AIJob, job_id)
        if target == "live":
            assert job.status == "completed", job.error_message
            assert len(writes) == 2 and writes[1].endswith("/fill_mask.png")
            assert job.result["fill_mask_url"] == store.public_url(writes[1])
            child = await db.get(AIJob, job.result["next_job_id"])
            assert (
                child.payload["scene_updates"]["assets"]["fill_mask_url"]
                == job.result["fill_mask_url"]
            )
            return
        assert job.status == "failed", job.error_message
        assert len(writes) == (0 if target == "unlocked" else 1)
        assert not store.keys(store.public_bucket)
        assert store.keys(store.private_bucket) == original_keys
        assert not await db.scalar(
            select(AIJob.id).where(AIJob.tour_id == job.tour_id, AIJob.id != job_id)
        )


@pytest.mark.usefixtures("with_fill_mask")
async def test_failed_stitch_commit_removes_both_outputs(
    committed_session_factory, committed_user, store, tmp_path, monkeypatch
):
    from app.services.tour_ai.job_registry import NonRetryableJobError

    frames = await put_frames(store, tmp_path / "failed-commit", PREFIX)
    scene, job_id = await _queued(committed_session_factory, committed_user, frames)
    original_keys = store.keys(store.private_bucket)

    async def fail(*args):
        assert store.keys(store.public_bucket)
        raise NonRetryableJobError("scene changed")

    monkeypatch.setattr(stitch_v3, "_finish", fail)
    assert await _worker(committed_session_factory).run_once()
    _, job = await _rows(committed_session_factory, scene.id, job_id)
    assert job.status == "failed" and "scene changed" in job.error_message
    assert not store.keys(store.public_bucket)
    assert store.keys(store.private_bucket) == original_keys
