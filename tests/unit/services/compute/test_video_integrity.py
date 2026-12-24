"""Storage-only fakes for submission and dispatch. No database or provider access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.exceptions import ConflictException
from app.models.enums import TourStatus, TourUploadKind
from app.schemas.tour_builds import Video
from app.services.compute import gpu
from app.services.r2 import keys
from app.services.r2.service import ObjectInfo
from app.services.tour_ai import builds
from app.services.tour_ai.job_registry import NonRetryableJobError

pytestmark = pytest.mark.asyncio
PREFIX = "1" * 24
KEY = keys.upload_key(PREFIX, TourUploadKind.video, "2" * 32, "mp4")
ETAG = '"' + "a" * 32 + '-12"'


@pytest.fixture
def setup(monkeypatch):
    tour = SimpleNamespace(
        storage_prefix=PREFIX, id="tour", status=TourStatus.draft, deleted_at=None
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=tour),
        scalar=AsyncMock(return_value=0),
        commit=AsyncMock(),
        add=Mock(),
    )
    store = Mock(private_bucket="private")
    store.head = AsyncMock(return_value=ObjectInfo(KEY, 4, "video/mp4", ETAG))
    store.presign_get.return_value = "https://synthetic.invalid/get?secret"
    store.presign_put.return_value = SimpleNamespace(url="https://synthetic.invalid/put")
    monkeypatch.setattr(builds, "identify_request", AsyncMock(return_value=Mock(resource_id=None)))
    monkeypatch.setattr(builds, "get_owned_live_tour", AsyncMock(return_value=tour))
    monkeypatch.setattr(builds, "get_object_store", lambda: store)
    monkeypatch.setattr(builds, "get_gpu_backend", Mock())
    enqueue = AsyncMock(return_value=SimpleNamespace(id="job"))
    monkeypatch.setattr(builds, "enqueue_job", enqueue)
    monkeypatch.setattr(gpu, "gpu_callback_url", lambda: "https://synthetic.invalid/callback")
    body = Video(kind="splat", input_key=KEY, duration_s=2, video_mode="phone")
    return db, store, enqueue, body


@pytest.mark.parametrize("tag", [None, "", '""', "   ", 'W/"weak"', "*"])
async def test_reject_unknown_version_before_enqueue(setup, tag):
    db, store, enqueue, body = setup
    store.head.return_value = ObjectInfo(KEY, 4, "video/mp4", tag)
    with pytest.raises(ConflictException):
        await builds.start(db, "tour", 1, body, "key")
    enqueue.assert_not_awaited()


async def test_dispatch_rechecks_same_size_replacement_before_signing(setup):
    db, store, enqueue, body = setup
    await builds.start(db, "tour", 1, body, "key")
    payload = enqueue.await_args.kwargs["payload"]
    assert payload["params"]["video_etag"].strip('"') == ETAG.strip('"')
    job = SimpleNamespace(
        id="job", attempts=2, tour_id="tour", job_type="video_to_world", payload=payload
    )
    for tag in ['"new"', None]:
        store.head.return_value = ObjectInfo(KEY, 4, "video/mp4", tag)
        with pytest.raises(NonRetryableJobError):
            await gpu.build_gpu_request(db, job, store=store)
        store.presign_get.assert_not_called()
        store.presign_put.assert_not_called()
    store.head.return_value = ObjectInfo(KEY, 4, "video/mp4", ETAG.strip('"'))
    result = await gpu.build_gpu_request(db, job, store=store)
    assert result.params["video_etag"].strip('"') == ETAG.strip('"')
    assert result.params["dispatch_attempt"] == 2
    assert "secret" not in str(payload)


async def test_legacy_depth_input_still_dispatches_without_video_validator(setup):
    db, store, _, _ = setup
    payload = {"inputs": [{"name": "source", "key": KEY}]}
    job = SimpleNamespace(id="job", attempts=2, tour_id="tour", job_type="depth", payload=payload)
    result = await gpu.build_gpu_request(db, job, store=store)
    assert result.inputs[0].size_bytes == 4
    assert "dispatch_attempt" not in result.params


async def test_versioned_video_without_an_upload_validator_cannot_be_signed(setup):
    db, store, _, _ = setup
    job = SimpleNamespace(
        id="job",
        attempts=1,
        tour_id="tour",
        job_type="video_to_world",
        payload={"params": {"build_version": 1}, "inputs": [{"name": "video", "key": KEY}]},
    )
    with pytest.raises(NonRetryableJobError):
        await gpu.build_gpu_request(db, job, store=store)
    store.presign_get.assert_not_called()
    store.presign_put.assert_not_called()
