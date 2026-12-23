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
from app.services.tour import delivery, get_tour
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

        async def post(*images, headers=None, mime="image/jpeg", assembly="v2", **options):
            return await client.post(
                GENERATE,
                headers=headers,
                data=options if assembly is None else {"assembly": assembly, **options},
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


@pytest.mark.parametrize("cause", ["detector", "changed", "deleted", "extra"])
@pytest.mark.parametrize("algorithm", [None, "v2"])
async def test_failed_or_changed_inputs_refund_and_skip_vision(
    algorithm,
    cause,
    gallery,
    store,
    cloudinary,
    privacy_checks,
    committed_session_factory,
    committed_user,
):
    post, reader, provider = gallery
    factory = committed_session_factory
    if cause == "detector":
        privacy_checks.detect = Mock(side_effect=ProviderUnavailableError("offline"))
    response = await post(panorama(), assembly=algorithm)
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
            elif cause == "extra":
                db.add(
                    Scene(
                        tour_id=scene.tour_id,
                        image_url="https://res.cloudinary.com/test/extra.jpg",
                        order_index=1,
                    )
                )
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


@pytest.mark.parametrize("algorithm", [None, "v1", "v2"])
async def test_form_requires_r2_without_a_fallback_to_generic_uploads(
    algorithm, gallery, store, cloudinary, committed_session_factory, committed_user, monkeypatch
):
    from app.services.r2 import R2NotConfiguredError
    from app.services.tour_media import form_intake

    post, _, provider = gallery
    monkeypatch.setattr(form_intake, "get_object_store", Mock(side_effect=R2NotConfiguredError()))
    response = await post(panorama(), assembly=algorithm)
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


@pytest.mark.parametrize("algorithm", [None, "v1", "v2"])
async def test_locked_gallery_assembles_managed_images_without_external_downloads(
    algorithm, gallery, store, cloudinary, privacy_checks, committed_session_factory, monkeypatch
):
    from app.config import settings

    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", store.public_base_url)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", False)
    post, reader, provider = gallery
    monkeypatch.setattr(background, "_download_image_as_base64", reader)
    response = await post(panorama(), panorama((1024, 512)), assembly=algorithm)
    assert response.status_code == 200, response.text
    data = response.json()
    worker = _worker(committed_session_factory)
    for _ in range(3):
        assert await worker.run_once()
    async with committed_session_factory() as db:
        job = await db.get(AIJob, data["job"]["id"])
        assert job.status == "completed", job.error_message
        assert job.payload["options"]["assembly"] == (algorithm or "v1")
        assert len(job.payload["options"]["preprocess_ids"]) == 2
        if algorithm == "v2":
            assert job.result["assembly"]["scenes"] == 2
        else:
            assert job.result.get("assembly") is None
        tour = await get_tour(db, data["tour_id"], job.user_id)
        media = await delivery.snapshot(db, tour)
        assert media
        summaries = {s["id"]: s for s in job.result["scenes"]}
        assert set(summaries) == set(data["scene_ids"])
        base = delivery.preview_base(tour, "owner")
        assert job.result["tour"]["thumbnail_url"] == delivery.owner_cover(tour)
        for sid in data["scene_ids"]:
            scene = await db.get(Scene, sid)
            assert scene.image_url == scene.assets["web"]["url"]
            assert scene.image_url.startswith(store.public_url("t/"))
            assert scene.image_url.endswith("/web.jpg")
            for field in ("image_url", "thumbnail_url"):
                raw = getattr(scene, field)
                assert raw
                token = delivery.token_for(raw)
                assert summaries[sid][field] == f"{base}/{token}"
                assert media[token]["key"] in store.keys(store.public_bucket)
    assert provider.calls >= 2
    reader.assert_not_awaited()
    cloudinary.upload_file.assert_not_called()


async def test_default_form_replays_for_explicit_v1_and_rejects_changed_algorithm(gallery, store):
    post, _, _ = gallery
    key = {"Idempotency-Key": "form-default"}
    image = panorama()
    first = await post(image, headers=key, assembly=None)
    assert first.status_code == 200, first.text
    replay = await post(image, headers=key, assembly="v1")
    assert replay.json() == first.json()
    conflict = await post(image, headers=key, assembly="v2")
    assert conflict.status_code == 409
    assert len(store.keys(store.private_bucket)) == 1


async def test_form_reloads_cached_gallery_after_an_intervening_insert(
    gallery,
    store,
    cloudinary,
    privacy_checks,
    committed_session_factory,
    committed_user,
    monkeypatch,
):
    from app.services.tour_media import form_intake

    post, _, provider = gallery
    factory = committed_session_factory
    data = (await post(panorama(), assembly=None)).json()
    worker = _worker(factory)
    assert await worker.run_once()
    lock_tour = form_intake.get_owned_live_tour
    cached = []

    async def insert_before_lock(db, tid, uid, *, lock):
        assert lock
        cached.append(await get_tour(db, tid, uid))
        assert len(cached[0].scenes) == 1
        async with factory() as editor:
            editor.add(Scene(tour_id=tid, image_url="", order_index=1))
            await editor.commit()
        return await lock_tour(db, tid, uid, lock=lock)

    monkeypatch.setattr(form_intake, "get_owned_live_tour", insert_before_lock)
    assert await worker.run_once()
    assert cached and not provider.calls
    background._get_ai_provider_safe.assert_not_awaited()
    async with factory() as db:
        assert (await db.get(AIJob, data["job"]["id"])).status == "failed"
    assert (await _summary(factory, committed_user.id)).refunded == 10


@pytest.mark.parametrize(
    "algorithm,change",
    [(None, "replace"), (None, "insert"), ("v2", "insert"), (None, "reorder"), ("v2", "reorder")],
)
async def test_form_rechecks_concurrent_edits_after_unlocked_vision(
    algorithm,
    change,
    gallery,
    store,
    cloudinary,
    privacy_checks,
    committed_session_factory,
    committed_user,
    monkeypatch,
):
    from app.config import settings

    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", False)
    post, _, provider = gallery
    factory = committed_session_factory
    spatial = change != "replace"
    images = [panorama(), panorama()] if spatial else [panorama()]
    data = (await post(*images, assembly=algorithm, spatial=str(spatial).lower())).json()
    worker = _worker(factory)
    for _ in images:
        assert await worker.run_once()
    started = edited = False
    complete = provider.complete_json

    async def edit_during_vision(*args, **kwargs):
        nonlocal started, edited
        # The spatial runner analyzes multiple scenes concurrently. Only
        # the first provider call edits the gallery, even while awaiting SQL.
        if not started:
            started = True
            async with factory() as editor:
                # No worker lock may span the provider call.
                tid = data["tour_id"]
                await editor.scalar(select(Tour).where(Tour.id == tid).with_for_update(nowait=True))
                scene = await editor.scalar(
                    select(Scene)
                    .where(Scene.id == data["scene_ids"][0])
                    .with_for_update(nowait=True)
                )
                if change == "reorder":
                    other = await editor.get(Scene, data["scene_ids"][1])
                    scene.order_index, other.order_index = other.order_index, scene.order_index
                elif change == "insert":
                    editor.add(Scene(tour_id=tid, image_url="", order_index=2))
                else:
                    scene.image_url = "https://res.cloudinary.com/test/replaced.jpg"
                    scene.assets = None
                await editor.commit()
                edited = True
        return {**await complete(*args, **kwargs), "title": "Stale AI title"}

    monkeypatch.setattr(provider, "complete_json", edit_during_vision)
    assert await worker.run_once()
    assert edited
    async with factory() as db:
        job = await db.get(AIJob, data["job"]["id"])
        assert job.status == "failed"
        assert "changed" in job.error_message
        scene = await db.get(Scene, data["scene_ids"][0])
        assert scene.title != "Stale AI title"
        assert not scene.scene_metadata or not scene.scene_metadata.get("room_type")
    assert (await _summary(factory, committed_user.id)).refunded == 10


async def test_form_assembly_accepts_equal_scene_positions_in_id_order(
    gallery, store, cloudinary, privacy_checks, committed_session_factory, monkeypatch
):
    from app.config import settings
    from app.services.tour_media.form_intake import locked_form_tour

    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "R2_PUBLIC_BASE_URL", store.public_base_url)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", False)
    post, reader, _ = gallery
    monkeypatch.setattr(background, "_download_image_as_base64", reader)
    response = await post(panorama(), panorama((1024, 512)), assembly="v2")
    assert response.status_code == 200, response.text
    data = response.json()
    worker = _worker(committed_session_factory)
    assert await worker.run_once()
    assert await worker.run_once()
    ids = sorted(data["scene_ids"])
    async with committed_session_factory() as db:
        for sid in reversed(ids):
            scene = await db.get(Scene, sid)
            scene.order_index = 7
            await db.flush()
        await db.commit()
        job = await db.get(AIJob, data["job"]["id"])
        tour, checked = await locked_form_tour(
            db, data["tour_id"], job.user_id, job.payload["options"]["preprocess_ids"]
        )
        assert list(checked) == [s.id for s in tour.scenes] == ids
        await db.commit()

    assert await worker.run_once()
    async with committed_session_factory() as db:
        job = await db.get(AIJob, data["job"]["id"])
        assert job.status == "completed", job.error_message
        assert [s["id"] for s in job.result["scenes"]] == ids
    reader.assert_not_awaited()
