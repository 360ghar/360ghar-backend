"""
Tests for cloud panorama stitching.

Covers frame decoding/downscaling, the OpenCV stitch wrapper (mocked
Stitcher for deterministic success/failure), and the background runner.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import cv2
import numpy as np
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tours import Scene
from app.services.tour_ai import stitch


def _jpeg(width: int, height: int, seed: int = 0) -> bytes:
    rng = np.random.default_rng(seed)
    image = rng.integers(0, 255, size=(height, width, 3), dtype=np.uint8)
    ok, encoded = cv2.imencode(".jpg", image)
    assert ok
    return encoded.tobytes()


def _bg_db(scalar, deleted_at=None) -> tuple[MagicMock, MagicMock]:
    """Mock bg session factory returning a session whose execute() yields scalar.

    A row query (scene, tour deleted_at) yields ``(scalar, deleted_at)``.
    """
    db = MagicMock(spec=AsyncSession)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.one_or_none.return_value = None if scalar is None else (scalar, deleted_at)
    db.execute = AsyncMock(return_value=result)
    factory_cm = MagicMock()
    factory_cm.__aenter__ = AsyncMock(return_value=db)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    factory = MagicMock(return_value=factory_cm)
    return db, factory


class TestDecodeAndDownscale:
    def test_downscales_frames_above_long_side_cap(self):
        image = stitch._decode_and_downscale(_jpeg(3200, 400))
        assert max(image.shape[:2]) <= stitch.MAX_FRAME_LONG_SIDE

    def test_keeps_small_frames_unscaled(self):
        image = stitch._decode_and_downscale(_jpeg(640, 480))
        assert image.shape[:2] == (480, 640)

    def test_rejects_undecodable_frame(self):
        with pytest.raises(ValueError, match="decoded"):
            stitch._decode_and_downscale(b"not an image")


class TestStitchFrames:
    def test_stitcher_failure_status_raises_value_error(self):
        fake_stitcher = MagicMock()
        fake_stitcher.stitch.return_value = (cv2.Stitcher_ERR_NEED_MORE_IMGS, None)

        with patch("cv2.Stitcher.create", return_value=fake_stitcher):
            with pytest.raises(ValueError, match="stitching failed"):
                stitch._stitch_frames([_jpeg(64, 48, 1), _jpeg(64, 48, 2)])

    def test_stitcher_cv2_error_raises_value_error(self):
        fake_stitcher = MagicMock()
        fake_stitcher.stitch.side_effect = cv2.error("knn assertion failed")

        with patch("cv2.Stitcher.create", return_value=fake_stitcher):
            with pytest.raises(ValueError, match="stitching failed"):
                stitch._stitch_frames([_jpeg(64, 48, 1), _jpeg(64, 48, 2)])

    def test_success_pads_panorama_to_two_to_one_canvas(self):
        panorama = np.full((100, 300, 3), 128, dtype=np.uint8)
        fake_stitcher = MagicMock()
        fake_stitcher.stitch.return_value = (cv2.Stitcher_OK, panorama)

        with patch("cv2.Stitcher.create", return_value=fake_stitcher):
            jpeg_bytes, width, height = stitch._stitch_frames(
                [_jpeg(64, 48, 1), _jpeg(64, 48, 2)]
            )

        assert width == 2 * height
        assert width >= 300
        decoded = cv2.imdecode(np.frombuffer(jpeg_bytes, np.uint8), cv2.IMREAD_COLOR)
        assert decoded.shape[:2] == (height, width)


class TestRunSceneStitch:
    @pytest.mark.asyncio
    async def test_success_updates_scene_and_completes_job(self):
        scene = Scene(id="scene-1", tour_id="tour-1", image_url="https://old.example.com/p.jpg")
        db, factory = _bg_db(scene)
        fake_cloudinary = MagicMock()
        fake_cloudinary.upload_file.return_value = {
            "secure_url": "https://cdn.example.com/stitched.jpg"
        }

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                return_value=(b"jpeg-bytes", 800, 400),
            ),
            patch(
                "app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock
            ) as mock_update,
            patch(
                "app.services.cloudinary.get_cloudinary_service",
                return_value=fake_cloudinary,
            ),
            patch(
                "app.services.tour.process_scene_image_background", new_callable=AsyncMock
            ) as mock_process,
        ):
            order = MagicMock()
            order.attach_mock(mock_process, "process")
            order.attach_mock(mock_update, "update")
            await stitch._run_scene_stitch(
                "job-1",
                "tour-1",
                "scene-1",
                1,
                ["https://cdn.example.com/f1.jpg", "https://cdn.example.com/f2.jpg"],
            )

        assert scene.image_url == "https://cdn.example.com/stitched.jpg"
        # The worker awaits the thumbnail pipeline before the final status (no detached task).
        mock_process.assert_awaited_once_with(
            scene_id="scene-1",
            tour_id="tour-1",
            image_url="https://cdn.example.com/stitched.jpg",
            user_id=1,
        )
        names = [call[0] for call in order.mock_calls]
        assert names[-2:] == ["process", "update"]
        final_call = mock_update.await_args_list[-1]
        assert final_call.args[2] == "completed"
        assert final_call.args[3] == 100
        assert final_call.kwargs["result"] == {
            "image_url": "https://cdn.example.com/stitched.jpg",
            "width": 800,
            "height": 400,
        }

    @pytest.mark.asyncio
    async def test_stitch_drops_the_derived_files_of_the_old_image(self):
        """assets and vr_url show the old panorama, so the new image clears them."""
        scene = Scene(
            id="scene-1",
            tour_id="tour-1",
            image_url="https://old.example.com/p.jpg",
            thumbnail_url="https://old.example.com/p-thumb.jpg",
            vr_url="https://media.example.com/t/x/scenes/scene-1/r/vr.jpg",
            assets={"vr": {"url": "https://media.example.com/t/x/vr.jpg", "width": 8192, "height": 4096}},
        )
        db, factory = _bg_db(scene)
        fake_cloudinary = MagicMock()
        fake_cloudinary.upload_file.return_value = {"secure_url": "https://cdn.example.com/s.jpg"}

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                return_value=(b"jpeg-bytes", 800, 400),
            ),
            patch("app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock),
            patch("app.services.cloudinary.get_cloudinary_service", return_value=fake_cloudinary),
            patch("app.services.tour.process_scene_image_background", new_callable=AsyncMock),
        ):
            await stitch._run_scene_stitch(
                "job-1", "tour-1", "scene-1", 1, ["https://cdn.example.com/f1.jpg"]
            )

        assert scene.image_url == "https://cdn.example.com/s.jpg"
        assert scene.vr_url is None
        assert scene.assets is None
        # The scene pipeline (mocked here) makes the new thumbnail; the old one goes.
        assert scene.thumbnail_url is None

    @pytest.mark.asyncio
    async def test_slow_scene_refresh_does_not_time_out_the_stitch(self):
        """The scene already has the new panorama, so the refresh runs after the stitch limit."""
        import asyncio

        scene = Scene(id="scene-1", tour_id="tour-1", image_url="https://old.example.com/p.jpg")
        db, factory = _bg_db(scene)
        fake_cloudinary = MagicMock()
        fake_cloudinary.upload_file.return_value = {
            "secure_url": "https://cdn.example.com/stitched.jpg"
        }

        async def slow_refresh(**_kwargs):
            await asyncio.sleep(1.0)

        with (
            patch.object(stitch, "STITCH_TIMEOUT_SECONDS", 0.5),
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                return_value=(b"jpeg-bytes", 800, 400),
            ),
            patch(
                "app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock
            ) as mock_update,
            patch(
                "app.services.cloudinary.get_cloudinary_service",
                return_value=fake_cloudinary,
            ),
            patch(
                "app.services.tour.process_scene_image_background",
                new=AsyncMock(side_effect=slow_refresh),
            ),
        ):
            await stitch._run_scene_stitch(
                "job-1", "tour-1", "scene-1", 1, ["https://cdn.example.com/f1.jpg"]
            )

        statuses = [call.args[2] for call in mock_update.await_args_list]
        assert statuses[-1] == "completed"
        assert "failed" not in statuses

    @pytest.mark.asyncio
    async def test_stitch_failure_marks_job_failed(self):
        db, factory = _bg_db(None)

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                side_effect=ValueError("OpenCV stitching failed (status 1)"),
            ),
            patch(
                "app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock
            ) as mock_update,
        ):
            await stitch._run_scene_stitch(
                "job-1",
                "tour-1",
                "scene-1",
                1,
                ["https://cdn.example.com/f1.jpg", "https://cdn.example.com/f2.jpg"],
            )

        final_call = mock_update.await_args_list[-1]
        assert final_call.args[2] == "failed"
        assert "stitching failed" in final_call.kwargs["error_message"]

    @pytest.mark.asyncio
    async def test_failure_rolls_back_before_marking_job_failed(self):
        """Regression: without rollback-first, update_job_status cannot persist.

        Fake session starts clean. After a failure, update_job_status refuses
        to run unless rollback() was called first — discriminating the ordering
        bug that left jobs stuck in 'processing'.
        """
        state = {"rolled_back": False, "failed_status_updates": 0}

        db = MagicMock(spec=AsyncSession)

        async def fake_rollback() -> None:
            state["rolled_back"] = True

        async def fake_update_job_status(
            _db: AsyncSession,
            _job_id: str,
            status: str,
            *args: object,
            **kwargs: object,
        ) -> None:
            if status == "failed" and not state["rolled_back"]:
                raise RuntimeError(
                    "PendingRollbackError: session requires rollback before execute"
                )
            if status == "failed":
                state["failed_status_updates"] += 1

        db.commit = AsyncMock()
        db.rollback = AsyncMock(side_effect=fake_rollback)
        db.execute = AsyncMock()

        factory_cm = MagicMock()
        factory_cm.__aenter__ = AsyncMock(return_value=db)
        factory_cm.__aexit__ = AsyncMock(return_value=False)
        factory = MagicMock(return_value=factory_cm)

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                side_effect=ValueError("OpenCV stitching failed (status 1)"),
            ),
            patch(
                "app.services.tour_ai.stitch.update_job_status",
                new_callable=AsyncMock,
                side_effect=fake_update_job_status,
            ),
        ):
            await stitch._run_scene_stitch(
                "job-1",
                "tour-1",
                "scene-1",
                1,
                ["https://cdn.example.com/f1.jpg", "https://cdn.example.com/f2.jpg"],
            )

        assert state["rolled_back"] is True
        assert state["failed_status_updates"] == 1
        db.rollback.assert_awaited()


class TestMetadataBlendPath:
    """The metadata-driven equirect path with its quality gate."""

    FRAMES = [
        {"url": "https://res.cloudinary.com/f1.jpg", "yaw": 0.0, "pitch": 0.0, "roll": 0.0},
        {"url": "https://res.cloudinary.com/f2.jpg", "yaw": 36.0, "pitch": 0.0, "roll": 1.5},
    ]
    PROFILE = {"horizontal_fov": 55.0, "vertical_fov": 69.0}

    def _patch_blend(self, quality_ok: bool):
        """Patches blending so the runner exercises the orchestration, but
        the QUALITY GATE stays REAL: validate_equirect (the hard 60% coverage
        threshold + 2:1 + encodability) runs on the mocked panorama, so a
        regression in the gate itself fails this test."""
        pano = np.zeros((512, 1024, 3), dtype=np.uint8)
        stats = stitch.panorama.BlendStats(
            total_pixels=512 * 1024,
            covered_pixels=512 * 1024,
            top_total=100,
            top_covered=100,
            middle_total=100,
            middle_covered=100,
            bottom_total=100,
            bottom_covered=100,
            seam_disagreement=0.0,
            seam_weight=0.0,
        )
        quality = stitch.panorama.metrics_from_stats(
            stats, [1.0, 1.0], 80.0, 1024, 512, 0
        )
        if not quality_ok:
            quality["coverage_percent"] = 20.0
        return (
            patch("app.services.tour_ai.stitch.panorama.blend_equirect", return_value=(pano, stats, [1.0, 1.0])),
            patch("app.services.tour_ai.stitch.panorama.sharpness_score", return_value=80.0),
            patch("app.services.tour_ai.stitch.panorama.metrics_from_stats", return_value=quality),
        )

    def _run(self, db, factory):
        return stitch._run_scene_stitch(
            "job-1", "tour-1", "scene-1", 1, [f["url"] for f in self.FRAMES],
            frames=self.FRAMES, camera_profile=self.PROFILE,
        )

    @pytest.mark.asyncio
    async def test_success_replaces_scene_and_reports_quality(self):
        scene = Scene(id="scene-1", tour_id="tour-1", image_url="https://old.example.com/p.jpg")
        db, factory = _bg_db(scene)
        fake_cloudinary = MagicMock()
        fake_cloudinary.upload_file.return_value = {
            "secure_url": "https://cdn.example.com/refined.jpg"
        }
        blend_patch, sharp_patch, metrics_patch = self._patch_blend(True)

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch("app.services.tour_ai.stitch._download_image_bytes", new_callable=AsyncMock, return_value=b"bytes"),
            patch("app.services.tour_ai.stitch._decode_and_downscale", return_value=np.zeros((400, 400, 3), dtype=np.uint8)),
            blend_patch, sharp_patch, metrics_patch,
            patch("app.services.cloudinary.get_cloudinary_service", return_value=fake_cloudinary),
            patch(
                "app.services.tour.process_scene_image_background", new_callable=AsyncMock
            ) as mock_process,
            patch("app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock) as mock_update,
        ):
            await self._run(db, factory)

        assert scene.image_url == "https://cdn.example.com/refined.jpg"
        mock_process.assert_awaited_once()
        final_call = mock_update.await_args_list[-1]
        assert final_call.args[2] == "completed"
        result = final_call.kwargs["result"]
        assert result["image_url"] == "https://cdn.example.com/refined.jpg"
        assert result["quality"]["coverage_percent"] == 100.0

    @pytest.mark.asyncio
    async def test_quality_failure_does_not_replace_scene(self):
        scene = Scene(id="scene-1", tour_id="tour-1", image_url="https://old.example.com/p.jpg")
        db, factory = _bg_db(scene)
        blend_patch, sharp_patch, metrics_patch = self._patch_blend(False)

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch("app.services.tour_ai.stitch._download_image_bytes", new_callable=AsyncMock, return_value=b"bytes"),
            patch("app.services.tour_ai.stitch._decode_and_downscale", return_value=np.zeros((400, 400, 3), dtype=np.uint8)),
            blend_patch, sharp_patch, metrics_patch,
            patch("app.services.cloudinary.get_cloudinary_service") as fake_cloudinary,
            patch("app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock) as mock_update,
        ):
            await self._run(db, factory)

        # The naive panorama stays live — ‚— €—  the scene was NOT replaced.
        assert scene.image_url == "https://old.example.com/p.jpg"
        fake_cloudinary.assert_not_called()
        final_call = mock_update.await_args_list[-1]
        assert final_call.args[2] == "failed"
        assert "quality validation" in final_call.kwargs["error_message"]
        assert final_call.kwargs["result"]["quality"]["coverage_percent"] == 20.0


class TestSceneProcessingKeepsTheCurrentImage:
    """A slow thumbnail step of an older image must not write over a newer image."""

    @pytest.mark.parametrize(
        "current", ["https://cdn.example.com/a.jpg", "https://cdn.example.com/b.jpg"]
    )
    async def test_result_is_written_only_for_the_current_image(self, current):
        from app.services.tour import scenes as scene_service

        scene = Scene(
            id="scene-1",
            tour_id="tour-1",
            image_url=current,
            thumbnail_url="https://cdn.example.com/old-thumb.jpg",
            is_processed=False,
        )
        db, factory = _bg_db(scene)
        fake_storage = MagicMock()
        fake_storage.process_existing_scene_image = AsyncMock(
            return_value={"thumbnail_url": "https://cdn.example.com/a-thumb.jpg"}
        )

        with (
            patch("app.core.database.get_bg_session_factory", return_value=factory),
            patch("app.services.storage.storage_service", fake_storage),
        ):
            await scene_service.process_scene_image_background(
                "scene-1", "tour-1", "https://cdn.example.com/a.jpg", 1
            )

        if current.endswith("a.jpg"):
            assert scene.thumbnail_url == "https://cdn.example.com/a-thumb.jpg"
            assert scene.is_processed is True
            db.commit.assert_awaited()
        else:  # stale: a newer image b replaced a
            assert scene.thumbnail_url == "https://cdn.example.com/old-thumb.jpg"
            assert scene.scene_metadata is None
            assert scene.is_processed is True  # the processing state ends, as before

    async def test_error_of_an_older_image_does_not_mark_the_scene(self):
        from app.services.tour import scenes as scene_service

        scene = Scene(
            id="scene-1",
            tour_id="tour-1",
            image_url="https://cdn.example.com/b.jpg",
            is_processed=False,
        )
        db, factory = _bg_db(scene)
        fake_storage = MagicMock()
        fake_storage.process_existing_scene_image = AsyncMock(side_effect=RuntimeError("cdn down"))

        with (
            patch("app.core.database.get_bg_session_factory", return_value=factory),
            patch("app.services.storage.storage_service", fake_storage),
        ):
            await scene_service.process_scene_image_background(
                "scene-1", "tour-1", "https://cdn.example.com/a.jpg", 1
            )

        assert scene.processing_error is None
        assert scene.is_processed is True


class TestMediaOfADeletedTour:
    """A tour deleted while its media is made: the purge may have run already, so
    the new files go and nothing is written."""

    DELETED_AT = datetime(2026, 12, 22, tzinfo=UTC)

    async def test_stitch_deletes_its_upload_when_the_tour_was_deleted(self):
        scene = Scene(id="scene-1", tour_id="tour-1", image_url="https://old.example.com/p.jpg")
        db, factory = _bg_db(scene, deleted_at=self.DELETED_AT)
        fake_cloudinary = MagicMock()
        fake_cloudinary.upload_file.return_value = {"secure_url": "https://cdn.example.com/s.jpg"}
        fake_storage = MagicMock()

        with (
            patch("app.services.tour_ai.stitch.get_bg_session_factory", return_value=factory),
            patch(
                "app.services.tour_ai.stitch._download_image_bytes",
                new_callable=AsyncMock,
                return_value=b"frame-bytes",
            ),
            patch(
                "app.services.tour_ai.stitch._stitch_frames",
                return_value=(b"jpeg-bytes", 800, 400),
            ),
            patch(
                "app.services.tour_ai.stitch.update_job_status", new_callable=AsyncMock
            ) as mock_update,
            patch("app.services.cloudinary.get_cloudinary_service", return_value=fake_cloudinary),
            patch("app.services.storage.storage_service", fake_storage),
            patch(
                "app.services.tour.process_scene_image_background", new_callable=AsyncMock
            ) as mock_process,
        ):
            await stitch._run_scene_stitch(
                "job-1", "tour-1", "scene-1", 1, ["https://cdn.example.com/f1.jpg"]
            )

        assert scene.image_url == "https://old.example.com/p.jpg"
        fake_storage.delete_file.assert_called_once_with("https://cdn.example.com/s.jpg")
        mock_process.assert_not_awaited()
        final_call = mock_update.await_args_list[-1]
        assert final_call.args[2] == "failed"
        assert "deleted" in final_call.kwargs["error_message"]

    async def test_thumbnail_is_deleted_when_the_tour_was_deleted(self):
        from app.services.tour import scenes as scene_service

        scene = Scene(
            id="scene-1",
            tour_id="tour-1",
            image_url="https://cdn.example.com/a.jpg",
            thumbnail_url=None,
            is_processed=False,
        )
        db, factory = _bg_db(scene, deleted_at=self.DELETED_AT)
        fake_storage = MagicMock()
        fake_storage.process_existing_scene_image = AsyncMock(
            return_value={"thumbnail_url": "https://cdn.example.com/a-thumb.jpg"}
        )

        with (
            patch("app.core.database.get_bg_session_factory", return_value=factory),
            patch("app.services.storage.storage_service", fake_storage),
        ):
            await scene_service.process_scene_image_background(
                "scene-1", "tour-1", "https://cdn.example.com/a.jpg", 1
            )

        assert scene.thumbnail_url is None
        assert scene.is_processed is False
        fake_storage.delete_file.assert_called_once_with("https://cdn.example.com/a-thumb.jpg")
