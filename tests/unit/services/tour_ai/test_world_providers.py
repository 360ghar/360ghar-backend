"""World providers: ``SelfHostedProvider`` queues a GPU job with a pending world;
``AtlasProvider`` is not configured."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.exceptions import QuotaExceededError, TourNotFoundException
from app.models.enums import (
    AIJobQueue,
    AIJobStatus,
    AIJobType,
    TourStatus,
    TourTier,
    TourUploadKind,
    TourVisibility,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_credits import TourEntitlement
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Tour
from app.services.compute.gpu import GpuLimitExceededError, LocalFakeGpuBackend, set_gpu_backend
from app.services.r2 import keys
from app.services.tour_ai.jobs import claim_next_job, fail_job
from app.services.tour_ai.world_providers import (
    AtlasProvider,
    SelfHostedProvider,
    WorldBuildNotSupported,
    WorldBuildRequest,
    WorldProviderNotConfigured,
    get_world_provider,
)

pytestmark = pytest.mark.asyncio


async def _tour(db_session, user, *, grant: int = 1000) -> tuple[str, str]:
    """A committed tour with a storage prefix; the owner gets ``grant`` credits a month."""
    prefix = keys.new_storage_prefix()
    tour_id = str(uuid.uuid4())
    db_session.add(
        Tour(
            id=tour_id,
            user_id=user.id,
            title="World Tour",
            status=TourStatus.draft,
            is_public=False,
            visibility=TourVisibility.private,
            storage_prefix=prefix,
        )
    )
    db_session.add(TourEntitlement(user_id=user.id, tier=TourTier.free, monthly_grant=grant))
    # Commit: enqueue_job commits, and a 402 rolls the session back.
    await db_session.commit()
    return tour_id, prefix


def _upload(prefix: str, kind: TourUploadKind, ext: str = "mp4") -> str:
    return keys.upload_key(prefix, kind, uuid.uuid4().hex, ext)


async def test_atlas_not_configured(db_session, test_user):
    provider = AtlasProvider()
    request = WorldBuildRequest(
        tour_id=str(uuid.uuid4()),
        user_id=test_user.id,
        kind=WorldKind.splat,
        source="video",
        input_keys=["t/x/uploads/video/y.mp4"],
    )

    with pytest.raises(WorldProviderNotConfigured) as raised:
        provider.supports(request)
    assert raised.value.status_code == 503
    assert raised.value.error_code == "WORLD_PROVIDER_NOT_CONFIGURED"
    with pytest.raises(WorldProviderNotConfigured):
        await provider.start_build(db_session, request)
    with pytest.raises(WorldProviderNotConfigured):
        await provider.cancel(db_session, "job-1", test_user.id)


def test_get_world_provider_follows_the_setting(monkeypatch):
    assert isinstance(get_world_provider(), SelfHostedProvider)
    monkeypatch.setattr(settings, "WORLD_PROVIDER", "atlas")
    assert isinstance(get_world_provider(), AtlasProvider)
    assert isinstance(get_world_provider("self_hosted"), SelfHostedProvider)
    with pytest.raises(WorldProviderNotConfigured):
        get_world_provider("unknown")


async def test_self_hosted_creates_world_and_gpu_job(db_session, test_user):
    tour_id, prefix = await _tour(db_session, test_user)
    video = _upload(prefix, TourUploadKind.video)
    request = WorldBuildRequest(
        tour_id=tour_id,
        user_id=test_user.id,
        kind=WorldKind.splat,
        source="video",
        input_keys=[video],
        params={"video_duration_s": 184.5},
    )
    provider = SelfHostedProvider()
    assert provider.supports(request)

    world, job = await provider.start_build(db_session, request)

    stored_world = (
        await db_session.execute(select(TourWorld).where(TourWorld.id == world.id))
    ).scalar_one()
    stored_job = (await db_session.execute(select(AIJob).where(AIJob.id == job.id))).scalar_one()
    assert stored_world.tour_id == tour_id
    assert stored_world.status == WorldStatus.pending
    assert stored_world.kind == WorldKind.splat
    assert stored_world.format == WorldFormat.sog
    assert stored_world.provenance == WorldProvenance.video_capture
    assert stored_world.job_id == job.id
    assert stored_job.job_type == AIJobType.video_to_world.value
    assert stored_job.queue == AIJobQueue.gpu
    assert stored_job.status == AIJobStatus.pending.value
    assert stored_job.tour_id == tour_id
    assert stored_job.cost_credits == 100
    assert stored_job.payload == {
        "inputs": [{"name": "input-0", "key": video}],
        "outputs": [{"name": "world.sog", "content_type": "application/octet-stream"}],
        "params": {
            "video_duration_s": 184.5,
            "world_id": world.id,
            "kind": "splat",
            "format": "sog",
        },
    }


async def test_a_job_that_ends_at_once_still_fails_its_world(db_session, test_user, monkeypatch):
    """A worker can claim and end the job right after the commit that makes the job visible.

    The world must hold ``job_id`` in that same commit. Otherwise ``_on_job_terminal``
    finds no world, and the world stays ``pending`` for ever.
    """
    tour_id, prefix = await _tour(db_session, test_user)
    real_commit = db_session.commit
    ended: list[str] = []

    async def commit_then_worker_ends_the_job() -> None:
        await real_commit()
        if ended:
            return
        job_id = (
            await db_session.execute(select(AIJob.id).where(AIJob.tour_id == tour_id))
        ).scalar_one_or_none()
        if job_id is None:
            return
        ended.append(job_id)
        # With GPU_BACKEND=disabled the dispatch fails without retry right after the claim.
        claimed = await claim_next_job(
            db_session, queues=[AIJobQueue.gpu], worker_id="worker-1", lease_s=60
        )
        assert claimed is not None and claimed.id == job_id
        await fail_job(db_session, job_id, "worker-1", "GPU backend disabled", retryable=False)

    monkeypatch.setattr(db_session, "commit", commit_then_worker_ends_the_job)
    world, job = await SelfHostedProvider().start_build(
        db_session,
        WorldBuildRequest(
            tour_id=tour_id,
            user_id=test_user.id,
            kind=WorldKind.splat,
            source="video",
            input_keys=[_upload(prefix, TourUploadKind.video)],
        ),
    )
    monkeypatch.setattr(db_session, "commit", real_commit)

    assert ended == [job.id]
    stored_world = (
        await db_session.execute(
            select(TourWorld)
            .where(TourWorld.id == world.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    stored_job = (
        await db_session.execute(
            select(AIJob).where(AIJob.id == job.id).execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored_job.status == AIJobStatus.failed.value
    assert stored_world.job_id == job.id
    assert stored_world.status == WorldStatus.failed


async def test_self_hosted_402_leaves_no_world_and_no_job(db_session, test_user):
    tour_id, prefix = await _tour(db_session, test_user, grant=10)

    with pytest.raises(QuotaExceededError):
        await SelfHostedProvider().start_build(
            db_session,
            WorldBuildRequest(
                tour_id=tour_id,
                user_id=test_user.id,
                kind=WorldKind.splat,
                source="video",
                input_keys=[_upload(prefix, TourUploadKind.video)],
            ),
        )

    worlds = (
        await db_session.execute(select(TourWorld.id).where(TourWorld.tour_id == tour_id))
    ).all()
    jobs = (await db_session.execute(select(AIJob.id).where(AIJob.tour_id == tour_id))).all()
    assert (worlds, jobs) == ([], [])


async def test_self_hosted_plan_world_is_a_glb(db_session, test_user):
    tour_id, prefix = await _tour(db_session, test_user)
    plan = _upload(prefix, TourUploadKind.floor_plan, "png")

    world, job = await SelfHostedProvider().start_build(
        db_session,
        WorldBuildRequest(
            tour_id=tour_id,
            user_id=test_user.id,
            kind=WorldKind.dollhouse,
            source="floor_plan",
            input_keys=[plan],
        ),
    )

    assert (world.format, world.provenance) == (WorldFormat.glb, WorldProvenance.rendered_from_plan)
    assert job.job_type == AIJobType.floorplan_build.value
    assert job.payload["outputs"] == [{"name": "world.glb", "content_type": "model/gltf-binary"}]


async def test_self_hosted_refuses_bad_requests(db_session, test_user, test_user_2):
    tour_id, prefix = await _tour(db_session, test_user)
    video = _upload(prefix, TourUploadKind.video)
    provider = SelfHostedProvider()

    def build(**changes) -> WorldBuildRequest:
        fields = {
            "tour_id": tour_id,
            "user_id": test_user.id,
            "kind": WorldKind.splat,
            "source": "video",
            "input_keys": [video],
        }
        fields.update(changes)
        return WorldBuildRequest(**fields)

    exterior = build(kind=WorldKind.exterior)
    assert not provider.supports(exterior)
    with pytest.raises(WorldBuildNotSupported):
        await provider.start_build(db_session, exterior)
    with pytest.raises(WorldBuildNotSupported):
        await provider.start_build(db_session, build(input_keys=[]))
    with pytest.raises(WorldBuildNotSupported):  # a plan is not a video
        await provider.start_build(
            db_session, build(input_keys=[_upload(prefix, TourUploadKind.floor_plan, "png")])
        )
    other_prefix = keys.new_storage_prefix()
    with pytest.raises(WorldBuildNotSupported):  # an upload of another tour
        await provider.start_build(
            db_session, build(input_keys=[_upload(other_prefix, TourUploadKind.video)])
        )
    with pytest.raises(GpuLimitExceededError):
        await provider.start_build(db_session, build(params={"video_duration_s": 601}))
    with pytest.raises(TourNotFoundException):
        await provider.start_build(db_session, build(user_id=test_user_2.id))

    worlds = (await db_session.execute(select(TourWorld).where(TourWorld.tour_id == tour_id))).all()
    assert worlds == []


async def test_self_hosted_cancel_fails_the_world(db_session, test_user):
    tour_id, prefix = await _tour(db_session, test_user)
    provider = SelfHostedProvider()
    world, job = await provider.start_build(
        db_session,
        WorldBuildRequest(
            tour_id=tour_id,
            user_id=test_user.id,
            kind=WorldKind.mesh,
            source="video",
            input_keys=[_upload(prefix, TourUploadKind.video)],
        ),
    )
    fake = LocalFakeGpuBackend()
    set_gpu_backend(fake)
    try:
        assert await provider.cancel(db_session, job.id, test_user.id) is True
    finally:
        set_gpu_backend(None)

    stored = (
        await db_session.execute(
            select(TourWorld)
            .where(TourWorld.id == world.id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored.status == WorldStatus.failed
    assert fake.cancelled == []  # the job was still pending: no external job to stop
