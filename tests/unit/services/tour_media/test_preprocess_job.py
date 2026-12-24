"""One job checks privacy before producing any public variant."""

from dataclasses import replace

import pytest

from app.models.enums import AIJobType
from app.schemas.tour_pipeline import PanoPreprocessResult, ScenePreprocessOptions
from app.services.tour_ai.job_registry import NonRetryableJobError, get_job_spec
from app.services.tour_media import preprocess
from app.services.tour_media.providers.depth import FakeDepthProvider, set_depth_provider
from app.services.tour_media.providers.privacy import (
    CpuPrivacyDetector,
    Detection,
    FakePrivacyDetector,
    set_privacy_detector,
)
from tests.fixtures.intake import panorama, xmp
from tests.unit.services.tour_media.test_pano_derive import _scene, _setup
from tests.unit.services.tour_media.test_pano_derive import _session as _session
from tests.unit.services.tour_media.test_pano_derive import cloudinary as cloudinary
from tests.unit.services.tour_media.test_pano_derive import store as store

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _providers():
    set_privacy_detector(
        FakePrivacyDetector(
            [
                Detection("face", (120, 160, 55, 58), 0.93),
                Detection("plate", (500, 450, 117, 36), 0.85),
            ]
        )
    )
    set_depth_provider(FakeDepthProvider())
    yield
    set_privacy_detector(None)
    set_depth_provider(None)


async def _job(db, owner, store, data=None, **options):
    _, scene, key, ctx = await _setup(db, owner, store, width=1024, height=512)
    if data:
        await store.put_bytes(store.private_bucket, key, data, content_type="image/jpeg")
    ctx.payload.update(
        options=ScenePreprocessOptions(**options).model_dump(mode="json"),
        expected_image_url="",
        intake=None,
    )
    return scene.id, replace(ctx, job_type=AIJobType.pano_preprocess)


async def test_preprocess_then_derive_in_one_job(db_session, test_user, store, cloudinary):
    spec = get_job_spec(AIJobType.pano_preprocess)
    assert spec.timeout_s == 2400 and spec.max_attempts == 3
    sid, ctx = await _job(db_session, test_user, store, nadir="inpaint")
    result = PanoPreprocessResult.model_validate(await preprocess.run_pano_preprocess(ctx))
    assert result.scene_id == sid and result.kind == "full"
    assert result.privacy.faces.status == result.privacy.plates.status == "blurred"
    assert result.privacy.faces.count and result.privacy.plates.count
    assert result.nadir.applied and result.depth.status == "written"
    stored = await _scene(db_session, sid)
    assert stored.image_url == result.derive.web_url and stored.is_processed
    assert stored.assets["depth_url"].endswith("/depth.png")
    assert stored.assets["fill_mask_url"].endswith("/fill_mask.png")
    assert stored.capture_meta["preprocess"]["privacy"]["plates"]["count"] > 0
    assert len({key.rsplit("/", 1)[0] for key in store.keys(store.public_bucket)}) == 1


async def test_privacy_missing_detector_keeps_original_private(
    db_session, test_user, store, cloudinary
):
    set_privacy_detector(CpuPrivacyDetector(""))
    sid, ctx = await _job(db_session, test_user, store)
    with pytest.raises(NonRetryableJobError, match="PRIVACY_UNAVAILABLE"):
        await preprocess.run_pano_preprocess(ctx)
    failed = await _scene(db_session, sid)
    assert not failed.image_url and failed.processing_error.startswith("PRIVACY_UNAVAILABLE:")
    assert not store.keys(store.public_bucket) and not cloudinary.upload_file.called


async def test_privacy_disabled_never_reports_a_detection(db_session, test_user, store, cloudinary):
    _, ctx = await _job(db_session, test_user, store, blur=False)
    result = await preprocess.run_pano_preprocess(ctx)
    assert result["privacy"]["reason"] == "disabled by owner"
    assert (
        result["privacy"]["faces"]
        == result["privacy"]["plates"]
        == {"count": 0, "status": "not_run"}
    )


async def test_partial_skips_level_nadir_depth(db_session, test_user, store, cloudinary):
    sid, ctx = await _job(db_session, test_user, store, panorama((1024, 256)), nadir="inpaint")
    result = await preprocess.run_pano_preprocess(ctx)
    assert (
        result["kind"] == "partial"
        and result["level"] is result["depth"] is result["nadir"] is None
    )
    assert result["privacy"]["faces"]["count"] > 0
    assert (await _scene(db_session, sid)).assets["coverage"]["estimated"]
    assert len(store.keys(store.public_bucket)) == 1


async def test_gpano_pose_used_for_level(db_session, test_user, store, cloudinary):
    meta = xmp(PosePitchDegrees=4, PoseRollDegrees=-3)
    _, ctx = await _job(db_session, test_user, store, panorama(metadata=meta), depth=False)
    result = await preprocess.run_pano_preprocess(ctx)
    assert result["level"] == {
        "source": "gpano",
        "applied": True,
        "confidence": 1,
        "pitch_deg": 4,
        "roll_deg": -3,
    }
    assert result["depth"]["status"] == "not_run"


async def test_failed_preprocess_records_coded_processing_error(
    db_session, test_user, store, cloudinary
):
    sid, ctx = await _job(db_session, test_user, store, panorama(dual=True))
    with pytest.raises(NonRetryableJobError, match="INSTA360_EXPORT_REQUIRED"):
        await preprocess.run_pano_preprocess(ctx)
    assert (await _scene(db_session, sid)).processing_error.startswith("INSTA360_EXPORT_REQUIRED:")
    assert not store.keys(store.public_bucket)


@pytest.mark.parametrize("blur", [True, False])
async def test_rerun_drops_stale_processing_assets_and_privacy_claims(
    db_session, test_user, store, cloudinary, blur
):
    sid, ctx = await _job(db_session, test_user, store, nadir="inpaint")
    await preprocess.run_pano_preprocess(ctx)
    previous = await _scene(db_session, sid)
    assert previous.assets["depth_url"] and previous.assets["fill_mask_url"]
    ctx.payload["expected_image_url"] = previous.image_url
    ctx.payload["options"] = ScenePreprocessOptions(depth=False, level=False, blur=blur).model_dump(
        mode="json"
    )
    if blur:
        await preprocess.run_pano_preprocess(ctx)
    else:
        await preprocess.derive.run_pano_derive(replace(ctx, job_type=AIJobType.pano_derive))
    current = await _scene(db_session, sid)
    assert not current.assets.get("depth_url")
    assert not current.assets.get("fill_mask_url")
    assert current.capture_meta["preprocess"]["privacy"]["faces"]["status"] == (
        "blurred" if blur else "not_run"
    )


async def test_mask_failure_also_removes_uploaded_depth(
    db_session, test_user, store, cloudinary, monkeypatch
):
    _, ctx = await _job(db_session, test_user, store, nadir="inpaint")
    put = store.put_bytes

    async def fail_mask(bucket, key, *args, **kwargs):
        if key.endswith("/fill_mask.png"):
            assert any(k.endswith("/depth.png") for k in store.keys(bucket))
            raise OSError("mask write failed")
        return await put(bucket, key, *args, **kwargs)

    monkeypatch.setattr(store, "put_bytes", fail_mask)
    with pytest.raises(OSError, match="mask write failed"):
        await preprocess.run_pano_preprocess(ctx)
    assert not store.keys(store.public_bucket)
