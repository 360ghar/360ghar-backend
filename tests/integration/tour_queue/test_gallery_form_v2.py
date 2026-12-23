"""The v2 compatibility form has the same private intake boundary as direct R2 uploads."""

import base64
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.api_v1.dependencies.auth import get_current_active_user_short_session
from app.api.api_v1.endpoints import ai
from app.core.exceptions import QuotaExceededError
from app.models.tours import AIJob, Scene, Tour
from app.schemas.user import SelfUser
from app.services.storage import storage_service
from app.services.tour_ai import assembly, background, jobs
from app.services.tour_media.providers.base import ProviderUnavailableError
from app.services.tour_media.providers.privacy import Detection
from tests.fixtures.intake import panorama
from tests.integration.tour_queue.test_credits import _summary
from tests.integration.tour_queue.test_pano_derive_worker import (
    _worker,
)
from tests.integration.tour_queue.test_pano_derive_worker import (
    bg_sessions as bg_sessions,
)
from tests.integration.tour_queue.test_pano_derive_worker import (
    cloudinary as cloudinary,
)
from tests.integration.tour_queue.test_pano_derive_worker import (
    privacy_checks as privacy_checks,
)
from tests.integration.tour_queue.test_pano_derive_worker import (
    store as store,
)
from tests.unit.services.tour_ai.test_assembly_v2 import Provider

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bg_sessions")]
GENERATE = "/api/v1/ai/tours/generate"


@pytest.fixture
async def gallery(test_app, committed_session_factory, committed_user, monkeypatch):
    user = SelfUser.model_validate(committed_user, from_attributes=True)
    monkeypatch.setitem(
        test_app.dependency_overrides, get_current_active_user_short_session, lambda: user
    )
    for module in (ai, background):
        monkeypatch.setattr(module, "get_bg_session_factory", lambda: committed_session_factory)
    provider = Provider()
    monkeypatch.setattr(background, "_get_ai_provider_safe", AsyncMock(return_value=provider))
    reader = AsyncMock(return_value=(base64.b64encode(panorama()).decode(), "image/jpeg"))
    monkeypatch.setattr(assembly, "_download_image_as_base64", reader)
    monkeypatch.setattr(storage_service, "upload_batch", AsyncMock(return_value=[]))
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:

        async def post(*images, headers=None, mime="image/jpeg", **options):
            return await client.post(
                GENERATE,
                headers=headers,
                data={"assembly": "v2", **options},
                files=[("images", (f"room{i}.jpg", image, mime)) for i, image in enumerate(images)],
            )

        yield post, reader, provider
    storage_service.upload_batch.assert_not_awaited()


async def test_v2_form_only_sends_tour_scoped_checked_images_to_vision(
    gallery, store, cloudinary, privacy_checks, committed_session_factory
):
    post, reader, provider = gallery
    factory = committed_session_factory
    worker = _worker(factory)
    privacy_checks.boxes = [Detection("face", (48, 42, 144, 138), 0.98)]
    response = await post(panorama((1024, 512), gps=("N", "E")), panorama())
    assert response.status_code == 200, response.text
    data = response.json()
    tid = data["tour_id"]
    job_id = data["job"]["id"]
    scene_ids = data["scene_ids"]
    assert len(scene_ids) == 2
    async with factory() as db:
        tour = await db.get(Tour, tid)
        assert tour.source_mode == "upload" and not tour.is_public
        prefix = f"t/{tour.storage_prefix}/"
        assert len(store.keys(store.private_bucket)) == 2
        assert all(k.startswith(prefix + "originals/") for k in store.keys(store.private_bucket))
        assert not store.keys(store.public_bucket)
        cloudinary.upload_file.assert_not_called()
        job = await db.get(AIJob, job_id)
        assert job.status == "pending" and job.cost_credits == 10
        # The oldest generation job remains unclaimable until the slow image is ready.
        job.run_after = datetime.now(UTC) - timedelta(days=1)
        await db.commit()
    for _ in scene_ids:
        assert await worker.run_once()
        async with factory() as db:
            job = await db.get(AIJob, job_id)
            assert job.status == "pending" and job.attempts == 0
            assert not provider.calls
    assert await worker.run_once()
    assert provider.calls >= 2
    async with factory() as db:
        job = await db.get(AIJob, job_id)
        assert job.status == "completed", job.error_message
        assert job.result["assembly"]["scenes"] == 2
        scenes = [await db.get(Scene, sid) for sid in scene_ids]
        assert {call.args[0] for call in reader.await_args_list} == {
            s.assets["web"]["url"] for s in scenes
        }
        for s in scenes:
            assert s.capture_meta["preprocess"]["privacy"]["faces"]["status"] == "blurred"
            assert s.is_processed and s.image_url == s.assets["web"]["url"]
        assert scenes[0].scene_metadata["gps"]["latitude"] == pytest.approx(28.6)
    assert all(k.startswith(prefix + "scenes/") for k in store.keys(store.public_bucket))
    assert cloudinary.upload_file.call_count == 4
    assert {call.kwargs["folder"] for call in cloudinary.upload_file.call_args_list} == {
        f"tours/{tid}/scenes/{sid}/{variant}"
        for sid in scene_ids
        for variant in ("web", "thumbnail")
    }


@pytest.mark.parametrize("cause", ["detector", "changed", "deleted"])
async def test_failed_or_changed_inputs_refund_and_skip_vision(
    cause, gallery, store, cloudinary, privacy_checks, committed_session_factory, committed_user
):
    post, reader, provider = gallery
    factory = committed_session_factory
    if cause == "detector":
        privacy_checks.detect = Mock(side_effect=ProviderUnavailableError("offline"))
    response = await post(panorama())
    assert response.status_code == 200, response.text
    data = response.json()
    worker = _worker(factory)
    assert await worker.run_once()
    if cause == "detector":
        assert not store.keys(store.public_bucket)
        cloudinary.upload_file.assert_not_called()
    else:
        async with factory() as db:
            scene = await db.get(Scene, data["scene_ids"][0])
            assert scene.is_processed
            if cause == "deleted":
                await db.delete(scene)
            else:
                scene.image_url = "https://res.cloudinary.com/test/owner-patch.jpg"
                scene.assets = None
            await db.commit()
    assert await worker.run_once()
    async with factory() as db:
        job = await db.get(AIJob, data["job"]["id"])
        assert job.status == "failed", job.error_message
    assert not provider.calls
    reader.assert_not_awaited()
    background._get_ai_provider_safe.assert_not_awaited()
    assert (await _summary(factory, committed_user.id)).refunded == 10


@pytest.mark.parametrize("failure", ["invalid", "reserve"])
async def test_form_rolls_back_all_images_without_an_empty_draft(
    failure, gallery, store, cloudinary, committed_session_factory, committed_user, monkeypatch
):
    post, reader, provider = gallery
    if failure == "reserve":
        monkeypatch.setattr(jobs, "reserve_credits", AsyncMock(side_effect=QuotaExceededError()))
    response = await post(panorama(), b"invalid" if failure == "invalid" else panorama())
    assert response.status_code == (422 if failure == "invalid" else 402), response.text
    assert not store.objects
    assert not provider.calls
    cloudinary.upload_file.assert_not_called()
    async with committed_session_factory() as db:
        for model in (AIJob, Tour):
            assert not await db.scalar(select(model.id).where(model.user_id == committed_user.id))


async def test_cleanup_fault_keeps_durable_private_purge(
    gallery, store, committed_session_factory, committed_user, monkeypatch
):
    post, reader, provider = gallery
    monkeypatch.setattr(store, "delete_prefix", AsyncMock(side_effect=TimeoutError()))
    response = await post(panorama(), b"unreadable")
    assert response.status_code == 422
    assert not provider.calls
    async with committed_session_factory() as db:
        cleanup = (await db.scalars(select(AIJob).where(AIJob.user_id == committed_user.id))).one()
        assert cleanup.job_type == "tour_media_purge" and cleanup.status == "pending"
        assert store.keys(store.private_bucket)[0].startswith(
            f"t/{cleanup.payload['storage_prefix']}/"
        )
        assert not await db.get(Tour, cleanup.tour_id)


async def test_form_requires_r2_without_a_fallback_to_generic_uploads(
    gallery, store, cloudinary, committed_session_factory, committed_user, monkeypatch
):
    from app.services.r2 import R2NotConfiguredError
    from app.services.tour_media import form_intake

    post, _, provider = gallery
    monkeypatch.setattr(form_intake, "get_object_store", Mock(side_effect=R2NotConfiguredError()))
    response = await post(panorama())
    assert response.status_code == 503
    cloudinary.upload_file.assert_not_called()
    assert not provider.calls
    async with committed_session_factory() as db:
        for model in (AIJob, Tour):
            assert not await db.scalar(select(model.id).where(model.user_id == committed_user.id))


async def test_v2_form_retry_binds_the_ordered_file_bytes_and_replays_once(gallery, store):
    post, _, _ = gallery
    key = {"Idempotency-Key": "form-attempt-1"}
    first, second = panorama(), panorama((1024, 512))
    response = await post(first, second, headers=key)
    assert response.status_code == 200, response.text
    replay = await post(first, second, headers=key)
    assert replay.status_code == 200, replay.text
    assert replay.json() == response.json()
    assert len(store.keys(store.private_bucket)) == 2
    changed = await post(second, first, headers=key)
    assert changed.status_code == 409, changed.text


async def test_form_enforces_ingress_and_aggregate_caps(gallery, store, monkeypatch):
    from app.services.tour_media import form_intake

    post, _, _ = gallery
    response = await post(panorama(), headers={"Content-Length": str(202 * 1024**2)})
    assert response.status_code == 413, response.text
    monkeypatch.setattr(form_intake, "MAX_BATCH_UPLOAD_TOTAL_BYTES", len(panorama()) + 10)
    response = await post(panorama(), panorama())
    assert response.status_code == 422, response.text
    assert not store.objects


@pytest.mark.parametrize("mime", ["image/heic", "image/heif"])
async def test_heif_reaches_the_private_header_probe(gallery, store, mime):
    post, _, _ = gallery
    response = await post(b"invalid", mime=mime)
    assert response.status_code == 422, response.text
    assert not store.objects


async def test_locked_gallery_assembles_managed_images_without_external_downloads(
    gallery, store, cloudinary, privacy_checks, committed_session_factory, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    post, reader, provider = gallery
    response = await post(panorama(), panorama((1024, 512)))
    assert response.status_code == 200, response.text
    data = response.json()
    worker = _worker(committed_session_factory)
    for _ in range(3):
        assert await worker.run_once()
    async with committed_session_factory() as db:
        job = await db.get(AIJob, data["job"]["id"])
        assert job.status == "completed", job.error_message
        assert job.result["assembly"]["scenes"] == 2
        for sid in data["scene_ids"]:
            scene = await db.get(Scene, sid)
            assert scene.image_url == scene.assets["web"]["url"]
            assert scene.image_url.startswith(store.public_url("t/"))
            assert scene.image_url.endswith("/web.jpg")
    assert provider.calls >= 2
    reader.assert_not_awaited()
    cloudinary.upload_file.assert_not_called()
