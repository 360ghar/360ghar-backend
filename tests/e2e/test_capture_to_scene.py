"""Replay calibrated frames from registration to the final scene and a copy through real worker claims."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.capture import CaptureSession
from app.models.enums import AIJobType, TourUploadKind
from app.models.tours import AIJob, Scene, Tour
from app.schemas.capture import CaptureFrameCreate, CaptureSessionCreate
from app.services.capture import completion, sessions
from app.services.r2 import keys
from app.services.tour_ai import handlers
from app.services.tour_ai.job_registry import get_job_spec, registry_override
from app.services.tour_media import stitch_v3
from tests.integration.tour_queue.conftest import (
    committed_session_factory as committed_session_factory,
)
from tests.integration.tour_queue.conftest import (
    committed_user as committed_user,
)
from tests.integration.tour_queue.test_pano_derive_worker import _worker
from tests.integration.tour_queue.test_pano_derive_worker import bg_sessions as bg_sessions
from tests.integration.tour_queue.test_pano_derive_worker import cloudinary as cloudinary
from tests.integration.tour_queue.test_pano_derive_worker import privacy_checks as privacy_checks
from tests.integration.tour_queue.test_pano_derive_worker import store as store
from tests.unit.services.tour_media._capture import put_frames


@pytest.mark.asyncio
@pytest.mark.usefixtures("bg_sessions", "cloudinary", "privacy_checks")
async def test_capture_to_scene_end_to_end(
    committed_session_factory, committed_user, store, tmp_path, monkeypatch
):
    factory = committed_session_factory
    uid = committed_user.id
    monkeypatch.setattr(stitch_v3, "get_bg_session_factory", lambda: factory)
    monkeypatch.setattr(settings, "TOUR_STITCH_V3_WIDTH", 1024)
    async with factory() as db:
        created = await sessions.create_session(
            db,
            uid,
            CaptureSessionCreate.model_validate(
                {
                    "title": "Private capture",
                    "capture_meta": {"capture_mode": "arkit_main", "pose_source": "arkit"},
                    "location": {"latitude": 28.46, "longitude": 77.03, "heading_deg": 260},
                }
            ),
        )
        tour = await db.get(Tour, created["tour_id"])
        prefix = await keys.ensure_tour_storage_prefix(db, tour)
        await db.commit()
    frames = await put_frames(store, tmp_path / "phone", prefix)
    sid = created["id"]
    async with factory() as db:
        for index, frame in enumerate(frames):
            assert keys.parse_upload_key(frame.key) == (prefix, TourUploadKind.capture_frame)
            await sessions.add_frame(
                db,
                sid,
                uid,
                CaptureFrameCreate.model_validate(
                    {
                        "room_id": "lobby",
                        "room_label": "Entrance",
                        "waypoint_id": "entrance",
                        "frame_index": index,
                        "r2_key": frame.key,
                        "metadata": {
                            "pose": {
                                "orientation_quat": frame.orientation_quat.model_dump(),
                                "tracking_backend": "arkit",
                            },
                            "camera": {
                                "intrinsics": frame.intrinsics.model_dump(),
                                "resolution": frame.resolution,
                            },
                        },
                    }
                ),
            )
        result = await completion.complete_session(db, sid, uid)
        [item] = result["processing"]["items"]
        assert result["status"] == "processing" and item["frame_count"] == 25
        from app.services.tour.tours import duplicate_tour

        duplicate = await duplicate_tour(db, created["tour_id"], uid)
        [copy_scene] = duplicate.scenes
        copy_job = await db.scalar(select(AIJob).where(AIJob.scene_id == copy_scene.id))
        assert copy_job and copy_job.job_type == "pano_derive"
        assert copy_job.payload["awaiting_stitch_job_id"] == item["job_id"]
    spec = get_job_spec(AIJobType.pano_stitch_v3)
    assert spec.handler is handlers.handle_pano_stitch_v3
    with registry_override(
        spec, get_job_spec(AIJobType.pano_derive), get_job_spec(AIJobType.pano_preprocess)
    ):
        worker = _worker(factory)
        assert await worker.run_once()
        async with factory() as db:
            parent = await db.get(AIJob, item["job_id"])
            assert parent.status == "completed", parent.error_message
            assert (await db.get(CaptureSession, sid)).status == "ready"
            refreshed = await sessions.get_session_response(db, sid, uid)
            assert (
                refreshed["processing"]["items"][0]["next_job_id"] == parent.result["next_job_id"]
            )
        assert await worker.run_once()
        assert await worker.run_once()
    async with factory() as db:
        finished = await db.get(AIJob, copy_job.id)
        assert finished.status == "completed", finished.error_message
        completed_copy = await db.get(Scene, copy_scene.id)
        assert completed_copy.image_url and completed_copy.capture_meta["quality"]["passed"]
        assert (
            completed_copy.capture_meta["preprocess"]["privacy"]["faces"]["status"] == "none_found"
        )
        assert completed_copy.assets["original"]["key"] == parent.result["original_key"]
        child = await db.get(AIJob, parent.result["next_job_id"])
        assert child.status == "completed", child.error_message
        scene = await db.scalar(select(Scene).where(Scene.id == item["scene_id"]))
        assert scene.is_processed and scene.image_url and scene.vr_url
        assert scene.capture_meta["method"] == "phone_stitch_v3"
        assert scene.capture_meta["pose_source"] == "arkit"
        assert scene.capture_meta["quality"]["passed"]
        assert scene.provenance == "phone_stitch" and scene.processing_error is None
        assert (await sessions.get_session_response(db, sid, uid))["status"] == "ready"
