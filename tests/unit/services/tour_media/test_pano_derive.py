"""pano_derive: web, VR and tiled assets from an R2 panorama original.

The object store is ``InMemoryObjectStore`` and Cloudinary is a mock. The handler
runs on the test session (``get_bg_session_factory`` is patched). The job row
exists, because the handler writes its progress to it.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from sqlalchemy import select

from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    SceneProvenance,
    TourStatus,
    TourVisibility,
)
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour import AI_RESULT_MODELS, PanoDeriveResult, validate_ai_result
from app.schemas.tour_assets import SceneAssets
from app.services.r2 import PUBLIC_CACHE_CONTROL, InMemoryObjectStore, set_object_store
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError, get_job_spec
from app.services.tour_media import derive, tiles

pytestmark = pytest.mark.asyncio

MEDIA = "https://media.example.com"
PREFIX = "0123456789abcdef01234567"
OTHER_PREFIX = "fedcba9876543210fedcba98"
CLOUD = "https://res.cloudinary.com/demo/image/upload"


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore(public_base_url=MEDIA)
    set_object_store(fake)
    yield fake
    set_object_store(None)


@pytest.fixture
def cloudinary() -> Iterator[MagicMock]:
    service = MagicMock()

    def upload_file(file_bytes: bytes, *, public_id: str, folder: str, **_: Any) -> dict:
        return {
            "public_id": f"360ghar/{folder}/{public_id}",
            "secure_url": f"{CLOUD}/360ghar/{folder}/{public_id}.webp",
            "bytes": len(file_bytes),
        }

    service.upload_file.side_effect = upload_file
    service.delete_file.return_value = True
    with patch.object(derive, "get_cloudinary_service", return_value=service):
        yield service


@pytest.fixture(autouse=True)
def _session(db_session) -> Iterator[None]:
    @asynccontextmanager
    async def _factory():
        yield db_session

    with patch.object(derive, "get_bg_session_factory", lambda: _factory):
        yield


def _image_bytes(width: int, height: int, fmt: str = "JPEG", mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    color: tuple[int, ...] = (30, 120, 200, 255) if mode == "RGBA" else (30, 120, 200)
    Image.new(mode, (width, height), color).save(buf, format=fmt)
    return buf.getvalue()


async def _setup(
    db_session,
    owner,
    store: InMemoryObjectStore,
    *,
    width: int = 4096,
    height: int = 2048,
    fmt: str = "JPEG",
    mode: str = "RGB",
    deleted: bool = False,
) -> tuple[Tour, Scene, str, JobContext]:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Derive Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
        storage_prefix=PREFIX,
    )
    if deleted:
        tour.deleted_at = tour.archived_at = datetime.now(UTC)
    ext = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}[fmt]
    key = f"t/{PREFIX}/originals/{uuid.uuid4().hex}.{ext}"
    content_type = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}[fmt]
    await store.put_bytes(
        store.private_bucket, key, _image_bytes(width, height, fmt, mode), content_type=content_type
    )
    scene = Scene(
        id=str(uuid.uuid4()),
        tour_id=tour.id,
        title="Living room",
        image_url="",
        order_index=0,
        is_processed=False,
        provenance=SceneProvenance.camera_360,
    )
    job = AIJob(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        tour_id=tour.id,
        scene_id=scene.id,
        job_type=AIJobType.pano_derive.value,
        status=AIJobStatus.processing.value,
        progress=0,
        queue=AIJobQueue.cpu,
        payload={"scene_id": scene.id, "original_key": key},
    )
    db_session.add_all([tour, scene, job])
    await db_session.commit()
    ctx = JobContext(
        job_id=job.id,
        job_type=AIJobType.pano_derive,
        user_id=owner.id,
        tour_id=tour.id,
        scene_id=scene.id,
        payload={"scene_id": scene.id, "original_key": key},
        input_ref=None,
        attempt=1,
        worker_id="test-worker",
    )
    return tour, scene, key, ctx


async def _scene(db_session, scene_id: str) -> Scene:
    return (
        await db_session.execute(
            select(Scene).where(Scene.id == scene_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


def _rev(job_id: str) -> str:
    return job_id.replace("-", "")[:12]


def test_pano_derive_spec_and_result_model():
    spec = get_job_spec(AIJobType.pano_derive)
    assert spec is not None
    assert spec.queue is AIJobQueue.cpu
    assert spec.max_attempts == 3
    assert spec.timeout_s == 1800
    assert AI_RESULT_MODELS[AIJobType.pano_derive.value] is PanoDeriveResult


async def test_pano_derive_writes_scene_assets(db_session, test_user, store, cloudinary):
    tour, scene, key, ctx = await _setup(db_session, test_user, store)
    base = f"t/{PREFIX}/scenes/{scene.id}/{_rev(ctx.job_id)}"

    result = await derive.run_pano_derive(ctx)

    # The worker stores what validate_ai_result gives.
    assert validate_ai_result(AIJobType.pano_derive.value, result) == result
    assert result["scene_id"] == scene.id
    assert (result["width"], result["height"]) == (4096, 2048)
    assert result["vr_url"] == f"{MEDIA}/{base}/vr.jpg"
    assert result["tile_levels"] == [
        {"width": 2048, "cols": 4, "rows": 2},
        {"width": 4096, "cols": 8, "rows": 4},
    ]
    assert result["tile_count"] == 40

    stored = await _scene(db_session, scene.id)
    assert stored.image_url == result["web_url"]
    assert stored.image_url.endswith(f"/web/{_rev(ctx.job_id)}_web.webp")
    assert stored.thumbnail_url == result["thumbnail_url"]
    assert stored.thumbnail_url.endswith(f"/thumbnail/{_rev(ctx.job_id)}_thumb.webp")
    assert stored.vr_url == result["vr_url"]
    assert stored.is_processed is True
    assert stored.processing_error is None
    assert stored.provenance is SceneProvenance.camera_360
    assets = SceneAssets.model_validate(stored.assets)
    assert assets.original is not None
    assert assets.original.model_dump() == {
        "key": key,
        "width": 4096,
        "height": 2048,
        "size_bytes": len(store.objects[(store.private_bucket, key)].data),
        "content_type": "image/jpeg",
    }
    assert assets.web is not None and (assets.web.width, assets.web.height) == (4096, 2048)
    assert assets.vr is not None and assets.vr.url == stored.vr_url
    assert (assets.vr.width, assets.vr.height) == (4096, 2048)
    assert assets.tiles is not None
    assert assets.tiles.base_url == f"{MEDIA}/{base}/tiles"
    assert assets.tiles.tile_size == 512 and assets.tiles.format == "jpg"
    assert [lv.width for lv in assets.tiles.levels] == [2048, 4096]
    assert stored.scene_metadata["dimensions"] == {"width": 4096, "height": 2048}
    assert stored.scene_metadata["is_panorama"] is True

    public = store.keys(store.public_bucket)
    assert f"{base}/vr.jpg" in public
    tile_keys = [k for k in public if k.startswith(f"{base}/tiles/")]
    assert len(tile_keys) == 40
    assert f"{base}/tiles/0/3_1.jpg" in tile_keys
    assert f"{base}/tiles/1/7_3.jpg" in tile_keys
    for obj_key in public:
        obj = store.objects[(store.public_bucket, obj_key)]
        assert obj.content_type == "image/jpeg"
        assert obj.cache_control == PUBLIC_CACHE_CONTROL
    with Image.open(io.BytesIO(store.objects[(store.public_bucket, f"{base}/vr.jpg")].data)) as vr:
        assert vr.size == (4096, 2048)

    job = (
        await db_session.execute(
            select(AIJob).where(AIJob.id == ctx.job_id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert job.status == AIJobStatus.processing.value
    assert job.progress >= 90


async def test_pano_derive_is_idempotent_on_retry(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store)

    first = await derive.run_pano_derive(ctx)
    keys_after_first = store.keys(store.public_bucket)
    second = await derive.run_pano_derive(ctx)

    assert second == first
    assert store.keys(store.public_bucket) == keys_after_first
    public_ids = {c.kwargs["public_id"] for c in cloudinary.upload_file.call_args_list}
    assert public_ids == {f"{_rev(ctx.job_id)}_thumb", f"{_rev(ctx.job_id)}_web"}
    assert (await _scene(db_session, scene.id)).is_processed is True


async def test_pano_derive_rejects_non_equirect(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store, width=3000, height=2000)

    with pytest.raises(NonRetryableJobError, match="2:1"):
        await derive.run_pano_derive(ctx)

    stored = await _scene(db_session, scene.id)
    assert stored.image_url == ""
    assert stored.is_processed is False
    assert "2:1" in (stored.processing_error or "")
    assert store.keys(store.public_bucket) == []
    cloudinary.upload_file.assert_not_called()


async def test_pano_derive_rejects_a_source_wider_than_the_limit(
    db_session, test_user, store, cloudinary, monkeypatch
):
    monkeypatch.setattr(tiles, "MAX_SOURCE_WIDTH", 2048)
    _, _, _, ctx = await _setup(db_session, test_user, store)

    with pytest.raises(NonRetryableJobError, match="wider than 2048"):
        await derive.run_pano_derive(ctx)

    assert store.keys(store.public_bucket) == []


async def test_pano_derive_rejects_bytes_that_are_not_an_image(
    db_session, test_user, store, cloudinary
):
    _, _, key, ctx = await _setup(db_session, test_user, store)
    await store.put_bytes(store.private_bucket, key, b"not an image", content_type="image/jpeg")

    with pytest.raises(NonRetryableJobError, match="not a readable image"):
        await derive.run_pano_derive(ctx)


async def test_small_rgba_png_gets_vr_and_web_but_no_tiles(
    db_session, test_user, store, cloudinary
):
    _, scene, _, ctx = await _setup(
        db_session, test_user, store, width=1024, height=512, fmt="PNG", mode="RGBA"
    )

    result = await derive.run_pano_derive(ctx)

    assert result["tile_levels"] == [] and result["tile_count"] == 0
    assets = SceneAssets.model_validate((await _scene(db_session, scene.id)).assets)
    assert assets.tiles is None
    assert assets.vr is not None and (assets.vr.width, assets.vr.height) == (1024, 512)
    assert assets.original is not None and assets.original.content_type == "image/png"
    base = f"t/{PREFIX}/scenes/{scene.id}/{_rev(ctx.job_id)}"
    assert store.keys(store.public_bucket) == [f"{base}/vr.jpg"]


async def test_missing_original_is_not_retried(db_session, test_user, store, cloudinary):
    _, _, key, ctx = await _setup(db_session, test_user, store)
    await store.delete_object(store.private_bucket, key)

    with pytest.raises(NonRetryableJobError, match="not in storage"):
        await derive.run_pano_derive(ctx)


async def test_key_of_another_tour_is_refused(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store)
    foreign = f"t/{OTHER_PREFIX}/originals/{uuid.uuid4().hex}.jpg"
    await store.put_bytes(
        store.private_bucket, foreign, _image_bytes(4096, 2048), content_type="image/jpeg"
    )
    bad = JobContext(**{**ctx.__dict__, "payload": {"scene_id": scene.id, "original_key": foreign}})

    with pytest.raises(NonRetryableJobError, match="not a panorama original of this tour"):
        await derive.run_pano_derive(bad)

    assert store.keys(store.public_bucket) == []


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"scene_id": "x"},
        {"scene_id": 5, "original_key": "k"},
        {"scene_id": "", "original_key": "k"},
    ],
)
async def test_bad_payload_is_not_retried(payload, db_session, test_user, store, cloudinary):
    _, _, _, ctx = await _setup(db_session, test_user, store)
    bad = JobContext(**{**ctx.__dict__, "payload": payload})

    with pytest.raises(NonRetryableJobError):
        await derive.run_pano_derive(bad)


async def test_deleted_tour_is_not_derived(db_session, test_user, store, cloudinary):
    _, _, _, ctx = await _setup(db_session, test_user, store, deleted=True)

    with pytest.raises(NonRetryableJobError, match="deleted"):
        await derive.run_pano_derive(ctx)

    assert store.keys(store.public_bucket) == []
    cloudinary.upload_file.assert_not_called()


async def test_tour_deleted_during_derive_discards_the_new_files(
    db_session, test_user, store, cloudinary
):
    tour, scene, _, ctx = await _setup(db_session, test_user, store)
    upload_outputs = derive._upload_public_files

    async def upload_then_delete_tour(*args: Any, **kwargs: Any) -> Any:
        uploaded = await upload_outputs(*args, **kwargs)
        row = (await db_session.execute(select(Tour).where(Tour.id == tour.id))).scalar_one()
        row.deleted_at = datetime.now(UTC)
        await db_session.commit()
        return uploaded

    with (
        patch.object(derive, "_upload_public_files", upload_then_delete_tour),
        pytest.raises(NonRetryableJobError, match="deleted"),
    ):
        await derive.run_pano_derive(ctx)

    assert store.keys(store.public_bucket) == []
    deleted_ids = {c.args[0] for c in cloudinary.delete_file.call_args_list}
    folder = f"360ghar/tours/{tour.id}/scenes/{scene.id}"
    assert deleted_ids == {
        f"{folder}/web/{_rev(ctx.job_id)}_web",
        f"{folder}/thumbnail/{_rev(ctx.job_id)}_thumb",
    }
    assert (await _scene(db_session, scene.id)).image_url == ""


async def test_failed_retry_keeps_the_files_of_a_committed_attempt(
    db_session, test_user, store, cloudinary
):
    """Every attempt of one job writes the same revision folder. A retry that
    fails after an earlier attempt wrote the scene must not delete the files
    that the scene uses."""
    _, scene, _, ctx = await _setup(db_session, test_user, store)
    await derive.run_pano_derive(ctx)
    written = await _scene(db_session, scene.id)
    image_url = written.image_url
    public_keys = store.keys(store.public_bucket)
    assert image_url and public_keys

    async def fail_upload(*args: Any, **kwargs: Any) -> Any:
        raise OSError("R2 is down")

    with (
        patch.object(derive, "_upload_public_files", fail_upload),
        pytest.raises(OSError, match="R2 is down"),
    ):
        await derive.run_pano_derive(ctx)

    assert store.keys(store.public_bucket) == public_keys
    cloudinary.delete_file.assert_not_called()
    assert (await _scene(db_session, scene.id)).image_url == image_url


async def test_image_replaced_during_derive_is_kept(db_session, test_user, store, cloudinary):
    """A PATCH of image_url (or a stitch) while the derive runs gives the scene a new
    image. The derive must not write the old original over it."""
    _, scene, _, ctx = await _setup(db_session, test_user, store)
    new_image = "https://res.cloudinary.com/demo/image/upload/new.jpg"
    upload_outputs = derive._upload_public_files

    async def upload_then_replace(*args: Any, **kwargs: Any) -> Any:
        uploaded = await upload_outputs(*args, **kwargs)
        row = await _scene(db_session, scene.id)
        row.image_url = new_image
        await db_session.commit()
        return uploaded

    with (
        patch.object(derive, "_upload_public_files", upload_then_replace),
        pytest.raises(NonRetryableJobError, match="replaced"),
    ):
        await derive.run_pano_derive(ctx)

    stored = await _scene(db_session, scene.id)
    assert not store.keys(store.public_bucket)
    assert cloudinary.delete_file.call_count == 2
    assert stored.image_url == new_image
    assert stored.vr_url is None and stored.assets is None
    assert stored.processing_error is None  # the scene has a good image; no derive error


async def test_scene_deleted_before_derive_is_not_retried(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store)
    await db_session.delete(await _scene(db_session, scene.id))
    await db_session.commit()

    with pytest.raises(NonRetryableJobError, match="scene"):
        await derive.run_pano_derive(ctx)

    assert store.keys(store.public_bucket) == []


async def test_scene_updates_written_with_assets(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store, width=1024, height=512)
    scene.image_url = "https://res.cloudinary.com/demo/old.jpg"
    scene.capture_meta = {"previous": 1}
    await db_session.commit()
    ctx.payload.update(
        expected_image_url=scene.image_url,
        scene_updates={
            "provenance": "phone_stitch",
            "capture_meta": {"new": 2},
            "assets": {"fill_mask_url": "https://media.example.com/fill.png"},
        },
    )
    await derive.run_pano_derive(ctx)
    updated = await _scene(db_session, scene.id)
    assert updated.capture_meta == {"previous": 1, "new": 2}
    assert updated.assets["fill_mask_url"].endswith("fill.png")
    assert updated.provenance == SceneProvenance.phone_stitch


async def test_capture_meta_over_16kb_fails_nonretryable(db_session, test_user, store, cloudinary):
    _, scene, _, ctx = await _setup(db_session, test_user, store, width=1024, height=512)
    scene.capture_meta = {"old": "a" * 9000}
    await db_session.commit()
    ctx.payload["scene_updates"] = {"capture_meta": {"new": "b" * 8000}}
    with pytest.raises(NonRetryableJobError, match="capture_meta"):
        await derive.run_pano_derive(ctx)
    assert not (await _scene(db_session, scene.id)).image_url


async def test_explicit_expectation_rejects_a_new_derived_image(
    db_session, test_user, store, cloudinary
):
    _, scene, _, ctx = await _setup(db_session, test_user, store, width=1024, height=512)
    ctx.payload["expected_image_url"] = ""
    scene.image_url = "https://res.cloudinary.com/demo/another.jpg"
    scene.assets = {"web": {"url": scene.image_url, "width": 2048, "height": 1024}}
    await db_session.commit()
    with pytest.raises(NonRetryableJobError, match="replaced"):
        await derive.run_pano_derive(ctx)
    assert (await _scene(db_session, scene.id)).image_url.endswith("another.jpg")


async def test_heic_original_derives(db_session, test_user, store, cloudinary):
    from tests.fixtures.intake import HEIC

    _, scene, key, ctx = await _setup(db_session, test_user, store, width=64, height=32)
    await store.put_bytes(store.private_bucket, key, HEIC.read_bytes(), content_type="image/heic")
    result = await derive.run_pano_derive(ctx)
    assert (result["width"], result["height"]) == (64, 32)
    assert (await _scene(db_session, scene.id)).assets["original"]["content_type"] == "image/heic"


async def test_partial_pano_has_coverage_padded_vr_and_no_tiles(
    db_session, test_user, store, cloudinary
):
    _, scene, _, ctx = await _setup(db_session, test_user, store, width=800, height=200)
    result = await derive.run_pano_derive(ctx)
    assert result["tile_count"] == 0
    stored = await _scene(db_session, scene.id)
    assert stored.assets["coverage"]["estimated"]
    assert stored.assets["tiles"] is None
    data = await store.get_bytes(
        store.public_bucket, result["vr_url"].removeprefix(MEDIA + "/"), max_bytes=1000000
    )
    with Image.open(io.BytesIO(data)) as vr:
        assert vr.width == 2 * vr.height
        assert max(vr.getpixel((0, 0))) < 5
        assert max(vr.getpixel((vr.width // 2, vr.height // 2))) > 150


async def test_dual_fisheye_job_fails_with_code(db_session, test_user, store, cloudinary):
    from tests.fixtures.intake import panorama

    _, scene, key, ctx = await _setup(db_session, test_user, store, width=400, height=200)
    await store.put_bytes(store.private_bucket, key, panorama(dual=True), content_type="image/jpeg")
    with pytest.raises(NonRetryableJobError, match="^INSTA360_EXPORT_REQUIRED:"):
        await derive.run_pano_derive(ctx)
    assert (await _scene(db_session, scene.id)).processing_error.startswith(
        "INSTA360_EXPORT_REQUIRED:"
    )
    assert not store.keys(store.public_bucket)


async def test_copied_job_cannot_read_another_owners_key(
    db_session, test_user, test_user_2, store, cloudinary
):
    _, scene, key, ctx = await _setup(db_session, test_user, store, width=512, height=256)
    other = Tour(
        id=str(uuid.uuid4()), user_id=test_user_2.id, title="Other", storage_prefix=OTHER_PREFIX
    )
    db_session.add(other)
    foreign = key.replace(PREFIX, OTHER_PREFIX)
    await store.put_bytes(
        store.private_bucket, foreign, _image_bytes(512, 256), content_type="image/jpeg"
    )
    scene.assets = {"original": {"key": foreign}}
    ctx.payload.update(original_key=foreign, copy_source_tour_id=other.id)
    job = await db_session.get(AIJob, ctx.job_id)
    job.input_ref = foreign
    job.payload = dict(ctx.payload)
    await db_session.commit()
    with pytest.raises(NonRetryableJobError, match="SOURCE_UNAVAILABLE"):
        await derive.run_pano_derive(ctx)
    assert not store.keys(store.public_bucket)
    assert not cloudinary.upload_file.called


async def test_full_decode_recovers_gps_missing_in_header(db_session, test_user, store, cloudinary):
    from app.models.tours import TourLocation
    from tests.fixtures.intake import panorama

    tour, scene, key, ctx = await _setup(db_session, test_user, store, width=512, height=256)
    await store.put_bytes(store.private_bucket, key, panorama(gps="SW"), content_type="image/jpeg")
    ctx.payload["intake"] = None
    await derive.run_pano_derive(ctx)
    anchor = await db_session.scalar(select(TourLocation).where(TourLocation.tour_id == tour.id))
    assert anchor.latitude == pytest.approx(-28.6)
    assert (await _scene(db_session, scene.id)).scene_metadata["gps"]["longitude"] == pytest.approx(
        -77.2
    )


async def test_overwritten_original_never_reaches_decoder(db_session, test_user, store, cloudinary):
    _, _, key, ctx = await _setup(db_session, test_user, store)
    ctx.payload["original_etag"] = (await store.head(store.private_bucket, key)).etag
    await store.put_bytes(store.private_bucket, key, b"replacement", content_type="image/jpeg")
    with pytest.raises(NonRetryableJobError, match="approved original changed"):
        await derive.run_pano_derive(ctx)
    assert not store.keys(store.public_bucket)


async def test_tile_batches_stop_after_target_loss(store):
    batch = derive.UPLOAD_CONCURRENCY
    files = [(f"tiles/{i}.jpg", b"tile") for i in range(batch + 1)]

    async def check_target():
        if store.objects:
            assert len(store.objects) == batch
            raise NonRetryableJobError("Tour deleted between tile batches")

    with pytest.raises(NonRetryableJobError, match="deleted between"):
        await derive._put_public(store, files, check_target)
    assert (store.public_bucket, files[-1][0]) not in store.objects


async def test_partial_upload_discards_only_its_own_revision(
    db_session, test_user, store, cloudinary
):
    _, scene, _, ctx = await _setup(db_session, test_user, store)
    revision = _rev(ctx.job_id)
    sibling = revision[:-1] + ("0" if revision[-1] != "0" else "1")
    previous = f"t/{PREFIX}/scenes/{scene.id}/{sibling}/vr.jpg"
    await store.put_bytes(store.public_bucket, previous, b"previous", content_type="image/jpeg")

    async def fail(ctx, store, image, base, coverage, check_target):
        await check_target()
        await store.put_bytes(
            store.public_bucket, f"{base}/vr.jpg", b"vr", content_type="image/jpeg"
        )
        raise OSError("tile upload failed")

    with (
        patch.object(derive, "_upload_public_files", fail),
        pytest.raises(OSError, match="tile upload"),
    ):
        await derive.run_pano_derive(ctx)
    assert store.keys(store.public_bucket) == [previous]
    assert store.objects[(store.public_bucket, previous)].data == b"previous"
    assert cloudinary.delete_file.call_count == 2
