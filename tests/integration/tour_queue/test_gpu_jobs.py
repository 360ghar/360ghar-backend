"""GPU jobs through the real worker and queue, with real commits.

The GPU backend is ``LocalFakeGpuBackend`` and the object store is
``InMemoryObjectStore``: no Modal, R2 or network call is made. The GPU worker
events are built here in the ``tours360.gpu-event/1`` shape.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tour_credits import AICreditLedger
from app.models.tours import AIJob, Tour
from app.services.compute import gpu as compute_gpu
from app.services.compute.contract import EVENT_SCHEMA, GpuEvent
from app.services.compute.gpu import (
    GpuBackendError,
    GpuPollStatus,
    LocalFakeGpuBackend,
    apply_gpu_event,
    set_gpu_backend,
    sweep_gpu_jobs,
)
from app.services.r2 import InMemoryObjectStore, set_object_store
from app.services.tour_ai.jobs import cancel_ai_job, enqueue_job
from app.worker.runner import Worker

pytestmark = pytest.mark.asyncio

CALLBACK_BASE = "https://api.example.test"


def _worker(factory, queues=(AIJobQueue.gpu,)) -> Worker:
    return Worker(
        worker_id="gpu-worker",
        queues=list(queues),
        concurrency=1,
        poll_interval_s=0.01,
        lease_s=120,
        heartbeat_s=3600,
        recovery_interval_s=3600,
        session_factory=factory,
    )


@pytest.fixture
def store() -> Iterator[InMemoryObjectStore]:
    fake = InMemoryObjectStore()
    set_object_store(fake)
    yield fake
    set_object_store(None)


@pytest.fixture
def backend() -> Iterator[LocalFakeGpuBackend]:
    fake = LocalFakeGpuBackend()
    set_gpu_backend(fake)
    yield fake
    set_gpu_backend(None)


@pytest.fixture
def gpu_env(committed_session_factory, monkeypatch) -> Iterator[None]:
    """Callback URL set; the dispatch opens its sessions on the committed test engine."""
    monkeypatch.setattr(settings, "GPU_CALLBACK_BASE_URL", CALLBACK_BASE)
    monkeypatch.setattr(settings, "GPU_JOB_TIMEOUT_S", 3600)
    with patch.object(compute_gpu, "get_bg_session_factory", lambda: committed_session_factory):
        yield


async def _tour(factory, user, *, with_prefix: bool = True) -> tuple[str, str | None]:
    """A committed draft tour. ``tours.storage_prefix`` is unique, so each tour gets its own."""
    tour_id = str(uuid.uuid4())
    prefix = uuid.uuid4().hex[:24] if with_prefix else None
    async with factory() as db:
        db.add(
            Tour(
                id=tour_id,
                user_id=user.id,
                title="GPU Tour",
                status=TourStatus.draft,
                is_public=False,
                visibility=TourVisibility.private,
                storage_prefix=prefix,
            )
        )
        await db.commit()
    return tour_id, prefix


async def _input(store: InMemoryObjectStore, prefix: str | None, *, size: int = 16) -> str:
    key = f"t/{prefix}/originals/{uuid.uuid4().hex}.jpg"
    await store.put_bytes(store.private_bucket, key, b"x" * size, content_type="image/jpeg")
    return key


async def _enqueue_depth(factory, user, tour_id: str, inputs: list[str]) -> str:
    payload = {
        "inputs": [{"name": f"input-{i}", "key": key} for i, key in enumerate(inputs)],
        "outputs": [{"name": "depth.exr", "content_type": "image/x-exr"}],
        "params": {"scene_id": "scene-1"},
    }
    async with factory() as db:
        job = await enqueue_job(
            db, user_id=user.id, job_type=AIJobType.depth, tour_id=tour_id, payload=payload
        )
        return job.id


async def _job(factory, job_id: str) -> AIJob:
    async with factory() as db:
        return (await db.execute(select(AIJob).where(AIJob.id == job_id))).scalar_one()


async def _ledger(factory, job_id: str) -> list[tuple[str, int]]:
    async with factory() as db:
        rows = (
            await db.execute(
                select(AICreditLedger.reason, AICreditLedger.delta)
                .where(AICreditLedger.job_id == job_id)
                .order_by(AICreditLedger.id)
            )
        ).all()
    return [(str(getattr(reason, "value", reason)), delta) for reason, delta in rows]


def _event(job_id: str, kind: str, *, external_id: str | None, **fields: Any) -> GpuEvent:
    data: dict[str, Any] = {
        "schema": EVENT_SCHEMA,
        "job_id": job_id,
        "external_id": external_id,
        "event": kind,
        "progress": 100 if kind == "completed" else 0,
        "sent_at": "2026-12-17T10:00:00Z",
    }
    data.update(fields)
    return GpuEvent.model_validate(data)


def _prefix_of(backend: LocalFakeGpuBackend) -> str:
    """Storage prefix of the tour of the last submitted job."""
    return backend.submitted[-1].outputs[0].key.split("/")[1]


async def _dispatched(factory, user, store, backend) -> tuple[str, str]:
    """A depth job that the worker submitted. Returns (job id, external id)."""
    tour_id, prefix = await _tour(factory, user)
    job_id = await _enqueue_depth(factory, user, tour_id, [await _input(store, prefix)])
    assert await _worker(factory).run_once() is True
    return job_id, backend.external_ids[-1]


async def test_dispatch_submits_and_waits(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    tour_id, prefix = await _tour(committed_session_factory, committed_user)
    key = await _input(store, prefix, size=1234)
    job_id = await _enqueue_depth(committed_session_factory, committed_user, tour_id, [key])

    assert await _worker(committed_session_factory).run_once() is True

    job = await _job(committed_session_factory, job_id)
    async with committed_session_factory() as db:
        db_now = (await db.execute(select(func.now()))).scalar_one()
    assert job.status == AIJobStatus.processing.value
    assert job.queue == AIJobQueue.gpu
    assert job.locked_by is None
    assert job.external_id == backend.external_ids[0]
    deadline = timedelta(seconds=3600 + compute_gpu.GPU_DEADLINE_GRACE_S)
    assert db_now + deadline - timedelta(seconds=60) < job.lease_until <= db_now + deadline

    [request] = backend.submitted
    assert request.job_id == job_id
    assert request.job_type == "depth"
    assert request.params == {"scene_id": "scene-1"}
    assert request.limits.timeout_s == 3600
    assert request.callback.url == f"{CALLBACK_BASE}/api/v1/webhooks/gpu/events"
    [source] = request.inputs
    assert source.name == "input-0"
    assert source.size_bytes == 1234
    assert source.content_type == "image/jpeg"
    assert source.url.startswith(f"memory://{store.private_bucket}/{key}?op=get")
    [output] = request.outputs
    assert output.key == f"t/{prefix}/jobs/{job_id}/depth.exr"
    assert output.url.startswith(f"memory://{store.private_bucket}/{output.key}?op=put")
    assert store.presigned_puts == [(store.private_bucket, output.key, "image/x-exr", None)]


async def test_dispatch_sets_the_tour_prefix(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    tour_id, _ = await _tour(committed_session_factory, committed_user, with_prefix=False)
    job_id = await _enqueue_depth(committed_session_factory, committed_user, tour_id, [])

    assert await _worker(committed_session_factory).run_once() is True

    async with committed_session_factory() as db:
        prefix = (
            await db.execute(select(Tour.storage_prefix).where(Tour.id == tour_id))
        ).scalar_one()
    assert prefix is not None and len(prefix) == 24
    assert backend.submitted[0].outputs[0].key == f"t/{prefix}/jobs/{job_id}/depth.exr"


async def test_dispatch_refuses_an_input_of_another_tour(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    tour_id, _ = await _tour(committed_session_factory, committed_user)
    foreign = await _input(store, uuid.uuid4().hex[:24])
    job_id = await _enqueue_depth(committed_session_factory, committed_user, tour_id, [foreign])

    assert await _worker(committed_session_factory).run_once() is True

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.attempts == 1
    assert "not a file of the job's tour" in (job.error_message or "")
    assert backend.submitted == []


async def test_external_job_events_need_no_worker_id(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    output_key = backend.submitted[-1].outputs[0].key
    completed = _event(
        job_id,
        "completed",
        external_id=external_id,
        result={"outputs": {"depth.exr": output_key}, "data": {"max_depth_m": 9.5}},
        metrics={"gpu_seconds": 42.5, "gpu_type": "L4", "cost_usd": 0.01234},
    )

    async with committed_session_factory() as db:
        outcome = await apply_gpu_event(db, completed)

    assert (outcome.job_id, outcome.status, outcome.applied) == (job_id, "completed", True)
    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.completed.value
    assert job.locked_by is None
    assert job.gpu_seconds == 42.5
    assert job.gpu_cost_usd == Decimal("0.0123")
    assert job.result == {
        "outputs": {"depth.exr": output_key},
        "metrics": {"gpu_seconds": 42.5, "gpu_type": "L4", "cost_usd": 0.01234},
        "data": {"max_depth_m": 9.5},
    }

    other_id, other_external = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    failed = _event(
        other_id,
        "failed",
        external_id=None,
        error={"code": "internal", "message": "CUDA out of memory", "retryable": True},
        metrics={"gpu_seconds": 3.0},
    )
    async with committed_session_factory() as db:
        outcome = await apply_gpu_event(db, failed)

    assert (outcome.status, outcome.applied) == ("pending", True)
    retried = await _job(committed_session_factory, other_id)
    assert retried.status == AIJobStatus.pending.value
    assert retried.external_id is None
    assert retried.error_message == "internal: CUDA out of memory"
    assert retried.gpu_seconds == 3.0
    assert backend.cancelled == []
    assert other_external in backend.external_ids


async def test_duplicate_and_late_events_change_nothing(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    done = _event(job_id, "completed", external_id=external_id)
    async with committed_session_factory() as db:
        assert (await apply_gpu_event(db, done)).applied is True
    for late in (
        done,
        _event(
            job_id,
            "failed",
            external_id=external_id,
            error={"code": "internal", "message": "late", "retryable": True},
        ),
        _event(job_id, "progress", external_id=external_id, progress=10),
    ):
        async with committed_session_factory() as db:
            outcome = await apply_gpu_event(db, late)
        assert outcome.applied is False
        assert outcome.status == AIJobStatus.completed.value
    assert (await _job(committed_session_factory, job_id)).progress == 100


async def test_cancel_calls_gpu_backend_cancel(
    committed_session_factory, committed_user, store, backend, gpu_env, monkeypatch
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )

    async with committed_session_factory() as db:
        assert await cancel_ai_job(db, job_id, committed_user.id) is True

    assert (await _job(committed_session_factory, job_id)).status == AIJobStatus.cancelled.value
    assert backend.cancelled == [external_id]
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]

    # A cancelled job ignores a later event of its external job.
    async with committed_session_factory() as db:
        outcome = await apply_gpu_event(db, _event(job_id, "completed", external_id=external_id))
    assert (outcome.applied, outcome.status) == (False, AIJobStatus.cancelled.value)

    # Without a GPU backend the cancel still succeeds; the hook only logs.
    other_id, _ = await _dispatched(committed_session_factory, committed_user, store, backend)
    set_gpu_backend(None)
    monkeypatch.setattr(settings, "GPU_BACKEND", "disabled")
    async with committed_session_factory() as db:
        assert await cancel_ai_job(db, other_id, committed_user.id) is True
    assert (await _job(committed_session_factory, other_id)).status == AIJobStatus.cancelled.value


async def test_cancel_during_submit_cancels_the_external_job(
    committed_session_factory, committed_user, store, gpu_env
):
    """The row is cancelled while the handler submits: the worker cannot record the
    external id, so it cancels the external job itself."""

    class CancelDuringSubmit(LocalFakeGpuBackend):
        async def submit(self, request):
            external_id = await super().submit(request)
            async with committed_session_factory() as db:
                assert await cancel_ai_job(db, request.job_id, committed_user.id) is True
            return external_id

    fake = CancelDuringSubmit()
    set_gpu_backend(fake)
    try:
        tour_id, prefix = await _tour(committed_session_factory, committed_user)
        job_id = await _enqueue_depth(
            committed_session_factory, committed_user, tour_id, [await _input(store, prefix)]
        )
        assert await _worker(committed_session_factory).run_once() is True
    finally:
        set_gpu_backend(None)

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.cancelled.value
    assert job.external_id is None
    assert fake.cancelled == fake.external_ids


async def test_dispatch_without_backend_is_non_retryable(
    committed_session_factory, committed_user, store, gpu_env, monkeypatch
):
    set_gpu_backend(None)
    monkeypatch.setattr(settings, "GPU_BACKEND", "disabled")
    tour_id, prefix = await _tour(committed_session_factory, committed_user)
    job_id = await _enqueue_depth(
        committed_session_factory, committed_user, tour_id, [await _input(store, prefix)]
    )

    assert await _worker(committed_session_factory).run_once() is True

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.attempts == 1
    assert job.error_message == "GPU jobs are not configured"
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]
    assert await _worker(committed_session_factory).run_once() is False


async def test_not_implemented_failure_refunds(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    event = _event(
        job_id,
        "failed",
        external_id=external_id,
        error={
            "code": "not_implemented",
            "message": "The GPU job type 'depth' is not implemented yet.",
            "retryable": False,
        },
        metrics={"gpu_seconds": 0.002},
    )

    async with committed_session_factory() as db:
        assert (await apply_gpu_event(db, event)).applied is True

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.error_message.startswith("not_implemented: ")
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]


async def test_an_output_outside_the_job_fails_without_retry(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    event = _event(
        job_id,
        "completed",
        external_id=external_id,
        result={"outputs": {"depth.exr": f"t/{_prefix_of(backend)}/originals/other.jpg"}},
        metrics={"gpu_seconds": 5.0, "cost_usd": 0.5},
    )

    async with committed_session_factory() as db:
        assert (await apply_gpu_event(db, event)).applied is True

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.attempts == 1
    assert (job.error_message or "").startswith("invalid result: ")
    assert job.gpu_cost_usd == Decimal("0.5000")
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]


async def test_sweep_times_out_and_cancels(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    lease_until = (await _job(committed_session_factory, job_id)).lease_until

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, backend, now=lease_until - timedelta(seconds=1)) == 0
    assert backend.cancelled == []

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, backend, now=lease_until + timedelta(seconds=1)) == 1

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.error_message == "GPU timeout"
    assert backend.cancelled == [external_id]
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]


async def test_sweep_applies_a_missed_final_event(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    backend.set_status(
        external_id,
        GpuPollStatus(
            state="completed", event=_event(job_id, "completed", external_id=external_id)
        ),
    )
    job = await _job(committed_session_factory, job_id)
    # Before the deadline, but without a change for GPU_POLL_STALE_S.
    stale = job.updated_at + timedelta(seconds=compute_gpu.GPU_POLL_STALE_S + 1)
    assert stale < job.lease_until

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, backend, now=stale) == 1

    assert (await _job(committed_session_factory, job_id)).status == AIJobStatus.completed.value
    assert backend.cancelled == []


async def test_sweep_retries_a_lost_job_and_fails_without_backend(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    lost_id, lost_external = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    backend.set_status(lost_external, GpuPollStatus(state="unknown"))
    orphan_id, _ = await _dispatched(committed_session_factory, committed_user, store, backend)
    late = (await _job(committed_session_factory, orphan_id)).lease_until + timedelta(seconds=1)

    async with committed_session_factory() as db:
        changed = await sweep_gpu_jobs(db, backend, now=late)
    assert changed == 2  # the lost job retries; the orphan (queued) times out

    lost = await _job(committed_session_factory, lost_id)
    assert lost.status == AIJobStatus.pending.value
    assert lost.error_message == "GPU job lost (backend state unknown)"

    third_id, _ = await _dispatched(committed_session_factory, committed_user, store, backend)
    late = (await _job(committed_session_factory, third_id)).lease_until + timedelta(seconds=1)
    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, None, now=late) >= 1
    third = await _job(committed_session_factory, third_id)
    assert third.status == AIJobStatus.failed.value
    assert third.error_message == "GPU timeout: no GPU backend is configured"


async def test_sweep_fails_an_expired_job_when_the_poll_fails(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    class Unreachable(LocalFakeGpuBackend):
        async def poll(self, external_id):
            raise GpuBackendError("GET /status: ConnectError")

    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    lease_until = (await _job(committed_session_factory, job_id)).lease_until
    down = Unreachable()

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, down, now=lease_until - timedelta(seconds=1)) == 0
    assert (await _job(committed_session_factory, job_id)).status == AIJobStatus.processing.value

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, down, now=lease_until + timedelta(seconds=1)) == 1
    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.failed.value
    assert job.error_message == "GPU timeout: the GPU backend did not answer"
    assert down.cancelled == [external_id]
    assert await _ledger(committed_session_factory, job_id) == [("reserve", -2), ("refund", 2)]


async def test_sweep_goes_on_after_a_bad_event(
    committed_session_factory, committed_user, store, backend, gpu_env, monkeypatch
):
    """A hook error or an event of another external job does not stop the batch,
    and the row still ends at its deadline."""
    hook_id, hook_external = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    other_id, other_external = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    running_id, running_external = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    backend.set_status(
        hook_external,
        GpuPollStatus(
            state="completed", event=_event(hook_id, "completed", external_id=hook_external)
        ),
    )
    backend.set_status(
        other_external,
        GpuPollStatus(
            state="completed", event=_event(other_id, "completed", external_id="fc-another-run")
        ),
    )
    backend.set_status(running_external, GpuPollStatus(state="running"))

    async def broken_hook(db, job, event):
        raise RuntimeError("hook failed")

    monkeypatch.setitem(compute_gpu.GPU_COMPLETION_HOOKS, AIJobType.depth.value, broken_hook)
    late = (await _job(committed_session_factory, running_id)).lease_until + timedelta(seconds=1)

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, backend, now=late) == 3

    for lost_id in (hook_id, other_id):
        lost = await _job(committed_session_factory, lost_id)
        assert lost.status == AIJobStatus.pending.value
        assert lost.error_message == "GPU job lost (backend state completed)"
    timed_out = await _job(committed_session_factory, running_id)
    assert timed_out.status == AIJobStatus.failed.value
    assert timed_out.error_message == "GPU timeout"
    assert backend.cancelled == [running_external]


async def test_a_hook_value_error_does_not_fail_the_job(
    committed_session_factory, committed_user, store, backend, gpu_env, monkeypatch
):
    """A completion hook error raises (the event is sent again); only a bad result fails the job."""
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )

    async def hook_with_value_error(db, job, event):
        raise ValueError("bad value in the hook")

    monkeypatch.setitem(
        compute_gpu.GPU_COMPLETION_HOOKS, AIJobType.depth.value, hook_with_value_error
    )
    event = _event(job_id, "completed", external_id=external_id)

    async with committed_session_factory() as db:
        with pytest.raises(compute_gpu._CompletionHookError):
            await apply_gpu_event(db, event)

    job = await _job(committed_session_factory, job_id)
    assert job.status == AIJobStatus.processing.value
    assert job.attempts == 1
    assert job.error_message is None


async def test_sweep_goes_on_after_a_row_error(
    committed_session_factory, committed_user, store, backend, gpu_env, monkeypatch
):
    """An error in the fail write of one row does not stop the other rows."""
    first_id, _ = await _dispatched(committed_session_factory, committed_user, store, backend)
    second_id, _ = await _dispatched(committed_session_factory, committed_user, store, backend)
    late = (await _job(committed_session_factory, second_id)).lease_until + timedelta(seconds=1)
    real_fail = compute_gpu._fail_external
    broken: list[str] = []

    async def fail_once(db, job_id, *args, **kwargs):
        if not broken:
            broken.append(job_id)
            raise RuntimeError("database write failed")
        return await real_fail(db, job_id, *args, **kwargs)

    monkeypatch.setattr(compute_gpu, "_fail_external", fail_once)

    async with committed_session_factory() as db:
        assert await sweep_gpu_jobs(db, None, now=late) == 1

    [broken_id] = broken
    [other_id] = {first_id, second_id} - {broken_id}
    assert (await _job(committed_session_factory, broken_id)).status == "processing"
    other = await _job(committed_session_factory, other_id)
    assert other.status == AIJobStatus.failed.value
    assert other.error_message == "GPU timeout: no GPU backend is configured"


async def test_worker_recover_includes_the_sweep(
    committed_session_factory, committed_user, store, backend, gpu_env
):
    job_id, external_id = await _dispatched(
        committed_session_factory, committed_user, store, backend
    )
    calls: list[object] = []

    async def fake_sweep(db, gpu_backend, *, now=None):
        calls.append(gpu_backend)
        return 1

    with patch("app.worker.runner.sweep_gpu_jobs", fake_sweep):
        assert await _worker(committed_session_factory).recover() == 1
        assert await _worker(committed_session_factory, queues=(AIJobQueue.cpu,)).recover() == 0
    assert calls == [backend]
    assert (await _job(committed_session_factory, job_id)).external_id == external_id


async def _move_and_read_links(db, tid, uid, scene_id, x, z):
    from app.models.tours import Hotspot, Scene
    from app.schemas.tour_geo import ScenePositionsPut
    from app.services.tour.positions import put_scene_positions

    await put_scene_positions(
        db,
        tid,
        uid,
        ScenePositionsPut.model_validate(
            {"items": [{"scene_id": scene_id, "x": x, "y": 1.5, "z": z}]}
        ),
    )
    return (
        await db.scalars(
            select(Hotspot)
            .join(Scene, Hotspot.scene_id == Scene.id)
            .where(Scene.tour_id == tid)
            .order_by(Scene.order_index)
            .execution_options(populate_existing=True)
        )
    ).all()


@pytest.mark.parametrize(
    "change",
    [
        "success",
        "cancel_during_probe",
        "stale",
        "stale_pending",
        "missing",
        "removed_world",
        "no_draft",
    ],
)
async def test_render_confirm_and_materialize(
    committed_session_factory, committed_user, store, backend, gpu_env, change, monkeypatch
):
    from app.core.exceptions import ConflictException
    from app.models.enums import PlanSource, SceneProvenance, WorldStatus
    from app.models.tour_v2 import TourWorld
    from app.models.tours import Hotspot, Scene
    from app.schemas.tour import PlanModelPut
    from app.schemas.tour_assets import PlanModelData
    from app.schemas.tour_builds import Dollhouse
    from app.services.tour.plan_models import confirm_plan_model, put_plan_model
    from app.services.tour_ai.builds import start

    factory = committed_session_factory
    tid, _ = await _tour(factory, committed_user)
    uid = committed_user.id
    data = PlanModelPut(
        source=PlanSource.image,
        plan=PlanModelData.model_validate(
            {
                "schema": "tours360.plan-model/1",
                "units": "m",
                "rooms": [
                    {"id": "a", "polygon": [[0, 0], [4, 0], [4, 2], [0, 2]]},
                    {"id": "b", "polygon": [[0, 2], [4, 2], [4, 4], [0, 4]]},
                ],
                "walls": [{"id": "middle", "a": [0, 2], "b": [4, 2], "thickness_m": 0.1}],
                "openings": [
                    {
                        "id": "door",
                        "wall_id": "middle",
                        "offset_m": 1.5,
                        "width_m": 1,
                        "kind": "door",
                    }
                ],
            }
        ),
    )
    async with factory() as db:
        model = await put_plan_model(db, tid, uid, data)
        with pytest.raises(ConflictException):
            await start(
                db,
                tid,
                uid,
                Dollhouse(kind="dollhouse", expected_updated_at=model.updated_at),
                "before",
            )
        await db.rollback()
        confirmed = await confirm_plan_model(db, tid, uid)
        body = Dollhouse(kind="dollhouse", expected_updated_at=confirmed.updated_at)
        receipt = await start(db, tid, uid, body, "build")
        assert await start(db, tid, uid, body, "build") == receipt
        if change == "stale_pending":
            await put_plan_model(db, tid, uid, data)
        if change == "removed_world":
            await db.delete(await db.get(TourWorld, receipt.world_id))
            await db.commit()
        if change == "no_draft":
            (await db.get(Tour, tid)).status = TourStatus.published
            await db.commit()
    assert await _worker(factory).run_once()
    if change in ("stale_pending", "removed_world", "no_draft"):
        assert not backend.submitted
        assert (await _job(factory, receipt.job_id)).status == "failed"
        return
    if change == "stale":
        async with factory() as db:
            await put_plan_model(db, tid, uid, data)
    request = backend.submitted[-1]
    assert request.params["dispatch_attempt"] == 1
    outputs = {}
    for out in request.outputs:
        if change == "missing" and out.name == "depth-0.png":
            continue
        await store.put_bytes(
            store.private_bucket, out.key, b"asset", content_type=out.content_type
        )
        outputs[out.name] = out.key
    event = _event(
        receipt.job_id,
        "completed",
        external_id=backend.external_ids[-1],
        result={"outputs": outputs},
    )
    async with factory() as db:
        probes = []
        head = store.head

        async def checking_head(bucket, key):
            assert not db.in_transaction()
            probes.append(key)
            if change == "cancel_during_probe" and len(probes) == 1:
                async with factory() as other:
                    row = await other.get(AIJob, receipt.job_id, with_for_update=True)
                    row.status = "cancelled"
                    await other.commit()
            return await head(bucket, key)

        monkeypatch.setattr(store, "head", checking_head)
        outcome = await apply_gpu_event(db, event)
        if change == "cancel_during_probe":
            assert probes and not outcome.applied and outcome.status == "cancelled"
            assert not await db.scalar(select(Scene).where(Scene.tour_id == tid))
            return
        if change == "success":
            assert probes
        assert outcome.applied
        assert not (await apply_gpu_event(db, event)).applied
        world = await db.get(TourWorld, receipt.world_id)
        rooms = list(await db.scalars(select(Scene).where(Scene.tour_id == tid)))
        if change == "success":
            assert world.status == WorldStatus.ready and world.url.startswith(
                "https://generated.invalid/"
            )
            assert len(rooms) == 2 and all(
                r.provenance == SceneProvenance.rendered_from_plan for r in rooms
            )
            directions = dict(
                (
                    await db.execute(
                        select(Scene.room_key, Hotspot.position)
                        .join(Hotspot, Hotspot.scene_id == Scene.id)
                        .where(Scene.tour_id == tid)
                    )
                ).all()
            )
            from app.services.tour.delivery import render_room_key

            assert directions[render_room_key("a")]["yaw"] == 0
            assert directions[render_room_key("b")]["yaw"] == -180
            assert {r.title for r in rooms} == {"Room 1", "Room 2"}
            # Plan links aim through the opening, independent of room-centre corrections.
            second = next(r for r in rooms if r.room_key == render_room_key("b"))
            links = await _move_and_read_links(db, tid, uid, second.id, 3, 3)
            assert [h.position["yaw"] for h in links] == [0, -180]
        else:
            assert not rooms and world.status == WorldStatus.failed


@pytest.mark.parametrize("probe", ["valid", "missing", "timeout"])
async def test_manual_build_materializes_without_gpu(
    committed_session_factory, committed_user, store, monkeypatch, probe
):
    from app.models.tour_v2 import TourWorld
    from app.schemas.tour_builds import Massing
    from app.services.tour_ai import builds, construction_jobs

    factory = committed_session_factory
    monkeypatch.setattr(construction_jobs, "get_bg_session_factory", lambda: factory)
    tid, _ = await _tour(factory, committed_user)
    async with factory() as db:
        receipt = await builds.start(
            db,
            tid,
            committed_user.id,
            Massing(
                kind="massing",
                lat=28.4,
                lng=77.1,
                footprint=[(0, 0), (4, 0), (4, 9), (0, 9)],
                floors=3,
                unit_floor=2,
            ),
            "manual",
        )

    async def unavailable_output(bucket, key):
        if probe == "timeout":
            raise TimeoutError("Probe timed out")
        return None

    if probe != "valid":
        monkeypatch.setattr(store, "head", unavailable_output)
    assert await _worker(factory, (AIJobQueue.cpu,)).run_once()
    async with factory() as db:
        job = await db.get(AIJob, receipt.job_id)
        world = await db.get(TourWorld, receipt.world_id)
        assert job.attempts == 1
        if probe == "missing":
            assert job.status == "failed" and world.status == "failed"
            assert "Invalid massing output" in job.error_message
            return
        if probe == "timeout":
            assert job.status == "pending" and job.run_after is not None
            assert world.status == "pending"
            return
        assert job.status == "completed", job.error_message
        assert world.status == "ready" and world.geo_anchor == {"lat": 28.4, "lng": 77.1}
        assert world.url.startswith("https://generated.invalid/")
        key = job.result["outputs"]["world.glb"]
        assert (await store.get_bytes(store.private_bucket, key, max_bytes=100000))[:4] == b"glTF"


async def test_imported_plan_is_estimated_until_owner_review(
    committed_session_factory, committed_user, store
):
    import json

    from app.core.exceptions import ConflictException
    from app.models.enums import TourUploadKind
    from app.schemas.tour_builds import ParsePlan
    from app.services.r2 import keys
    from app.services.tour_ai.parse_plan import parse_now

    factory = committed_session_factory
    tid, prefix = await _tour(factory, committed_user)
    key = keys.upload_key(prefix, TourUploadKind.roomplan, uuid.uuid4().hex, "json")
    data = {
        "schema": "tours360.plan-model/1",
        "units": "m",
        "rooms": [{"id": "hall", "polygon": [[0, 0], [3, 0], [3, 4], [0, 4]]}],
        "walls": [{"id": "side", "a": [0, 0], "b": [3, 0], "thickness_m": 0.1}],
    }
    await store.put_bytes(
        store.private_bucket, key, json.dumps(data).encode(), content_type="application/json"
    )
    body = ParsePlan(input_key=key, source="roomplan", area_m2=12)
    async with factory() as db:
        model = await parse_now(db, tid, committed_user.id, body)
        assert model.plan["rooms"][0]["area_m2"] == 12 and not model.verified
        with pytest.raises(ConflictException):
            await parse_now(db, tid, committed_user.id, body)


async def test_stage_room_retains_original(
    committed_session_factory, committed_user, store, monkeypatch
):
    import io

    from PIL import Image

    from app.models.tours import Scene
    from app.schemas.tour_builds import StageRoom
    from app.services.r2 import keys
    from app.services.tour.delivery import register_generated
    from app.services.tour_ai import staging, staging_faces

    factory = committed_session_factory
    monkeypatch.setattr(staging, "get_bg_session_factory", lambda: factory)
    buf = io.BytesIO()
    Image.new("RGB", (4096, 2048), (30, 95, 145)).save(buf, "JPEG")

    async def edit(image, mode, style, *, before_face):
        await before_face()
        assert image == b"private" and mode == "stage" and style == "minimal"
        return buf.getvalue()

    monkeypatch.setattr(staging_faces, "stage", edit)
    tid, prefix = await _tour(factory, committed_user)
    sid = str(uuid.uuid4())
    async with factory() as db:
        tour = await db.get(Tour, tid)
        key = keys.job_key(prefix, "origin", "web.jpg")
        await store.put_bytes(store.private_bucket, key, b"private", content_type="image/jpeg")
        original = register_generated(tour, key)
        db.add(
            Scene(
                id=sid,
                tour_id=tid,
                title="Test",
                is_processed=True,
                image_url=original,
                assets={"web": {"width": 4096, "height": 2048, "url": original}},
            )
        )
        await db.commit()
    async with factory() as db:
        body = StageRoom(scene_id=sid, consent=True, mode="stage", style="minimal")
        from app.core.exceptions import ConflictException
        from app.services.r2 import ObjectInfo

        with (
            patch.object(
                store, "head", return_value=ObjectInfo(key, 24 * 1024**2 + 1, "image/jpeg", "etag")
            ),
            pytest.raises(ConflictException),
        ):
            await staging.submit(db, tid, committed_user.id, body, "too-large")
        await db.rollback()
        assert not await db.scalar(select(AIJob.id).where(AIJob.scene_id == sid))
        jid = await staging.submit(db, tid, committed_user.id, body, "same")
        assert await staging.submit(db, tid, committed_user.id, body, "same") == jid
    assert await _worker(factory, (AIJobQueue.cpu,)).run_once()
    async with factory() as db:
        job = await db.get(AIJob, jid)
        assert job.status == "completed", job.error_message
        scene = await db.get(Scene, sid)
        assert (
            scene.image_url == original and scene.assets["variants"][0]["provenance"] == "ai_edited"
        )


async def test_video_labels_preserve_edited_titles(
    committed_session_factory, committed_user, store, monkeypatch
):
    import io
    from unittest.mock import AsyncMock

    from PIL import Image

    from app.models.tours import Scene
    from app.services.r2 import keys
    from app.services.tour.delivery import register_generated
    from app.services.tour_ai import video_labels

    factory = committed_session_factory
    monkeypatch.setattr(video_labels, "get_bg_session_factory", lambda: factory)
    monkeypatch.setattr(video_labels, "_get_ai_provider_safe", AsyncMock(return_value=object()))
    provider = AsyncMock(return_value={"room_type": "living_room", "suggested_title": "untrusted"})
    monkeypatch.setattr(video_labels, "analyze_room", provider)
    tid, prefix = await _tour(factory, committed_user)
    parent = str(uuid.uuid4())
    buf = io.BytesIO()
    Image.new("RGB", (64, 32)).save(buf, "JPEG")
    async with factory() as db:
        tour = await db.get(Tour, tid)
        scenes = []
        for i in range(2):
            key = keys.job_key(prefix, parent, f"web-{i}.jpg")
            await store.put_bytes(
                store.private_bucket, key, buf.getvalue(), content_type="image/jpeg"
            )
            scene = Scene(
                id=str(uuid.uuid4()),
                tour_id=tid,
                title=f"View {i + 1}",
                room_key=f"frame-{i}",
                is_processed=True,
                image_url=register_generated(tour, key),
                order_index=i,
            )
            db.add(scene)
            scenes.append(scene)
        await video_labels.queue_labels(db, tour, parent, scenes)
        scenes[1].title = "My office"
        await db.commit()
    assert await _worker(factory, (AIJobQueue.cpu,)).run_once()
    async with factory() as db:
        rows = list(
            await db.scalars(select(Scene).where(Scene.tour_id == tid).order_by(Scene.order_index))
        )
        assert [s.title for s in rows] == ["Living Room", "My office"]
        assert rows[0].scene_metadata["room_type"] == "living_room"
        provider.assert_awaited_once()


@pytest.mark.parametrize("tracked", [False, True])
async def test_video_forward_motion_and_yaw_match_the_plan(
    committed_session_factory, committed_user, store, backend, gpu_env, monkeypatch, tracked
):
    from app.models.enums import TourUploadKind
    from app.models.tours import Hotspot, Scene
    from app.schemas.tour_builds import Video
    from app.services.r2 import keys
    from app.services.tour_ai import builds

    monkeypatch.setattr(settings, "TOUR_CREDITS_GRANT_FREE", 250)
    factory = committed_session_factory
    tid, prefix = await _tour(factory, committed_user)
    assert prefix
    key = keys.upload_key(prefix, TourUploadKind.video, uuid.uuid4().hex, "mp4")
    await store.put_bytes(store.private_bucket, key, b"video", content_type="video/mp4")
    async with factory() as db:
        receipt = await builds.start(
            db,
            tid,
            committed_user.id,
            Video(
                kind="splat",
                input_key=key,
                duration_s=10,
                video_mode="phone" if tracked else "360",
                poses=[
                    {
                        "time_s": i * 0.5,
                        "x": 0,
                        "y": 1.5,
                        "z": -i / 4,
                        "qx": 0,
                        "qy": 0,
                        "qz": 0,
                        "qw": 1,
                    }
                    for i in range(9)
                ]
                if tracked
                else [],
            ),
            "walk",
        )
    assert (await _job(factory, receipt.job_id)).input_ref == key
    assert await _worker(factory).run_once()
    outputs = {}
    for out in backend.submitted[-1].outputs:
        if out.name.startswith("web-") and out.name not in {"web-0.jpg", "web-1.jpg"}:
            continue
        await store.put_bytes(
            store.private_bucket, out.key, b"asset", content_type=out.content_type
        )
        outputs[out.name] = out.key
    event = _event(
        receipt.job_id,
        "completed",
        external_id=backend.external_ids[-1],
        result={
            "outputs": outputs,
            "data": {
                "positions": [{"x": 0, "y": 1.5, "z": z, "estimated": True} for z in [0, -2]],
                **(
                    {
                        "metric_scale": True,
                        "ranges_mm": [[0] * 72] * 2,
                        "layout": {
                            "schema": "tours360.plan-model/1",
                            "units": "m",
                            "rooms": [
                                {
                                    "id": "area-0",
                                    "polygon": [[-2, -1], [2, -1], [2, 1], [-2, 1], [-2, -1]],
                                },
                                {
                                    "id": "area-1",
                                    "polygon": [[-2, 1], [2, 1], [2, 3], [-2, 3], [-2, 1]],
                                },
                            ],
                            "walls": [
                                {"id": "edge-0", "a": [-2, 1], "b": [2, 1], "thickness_m": 0.12}
                            ],
                            "openings": [
                                {
                                    "id": "passage-0",
                                    "kind": "door",
                                    "wall_id": "edge-0",
                                    "offset_m": 1.5,
                                    "width_m": 1,
                                }
                            ],
                        },
                    }
                    if tracked
                    else {}
                ),
                # Phone panoramas face world forward. Native 360 frames retain their yaw.
                "headings": [0 if tracked else 30, 0],
                "splat_count": 32000,
            },
        },
    )
    async with factory() as db:
        assert (await apply_gpu_event(db, event)).applied
        rows = (
            await db.execute(
                select(Scene, Hotspot.position)
                .join(Hotspot, Hotspot.scene_id == Scene.id)
                .where(Scene.tour_id == tid)
                .order_by(Scene.order_index)
            )
        ).all()
        assert len(rows) == 2
        assert rows[1][0].position_m["z"] == 2
        second = rows[1][0].id
        heading = 0 if tracked else 30
        assert [marker["yaw"] for _, marker in rows] == [-heading, -180]
        from app.models.tour_v2 import PlanModel

        plan = await db.scalar(select(PlanModel).where(PlanModel.tour_id == tid))
        if tracked:
            assert plan and not plan.verified and plan.source.value == "video"
            assert len(plan.plan["rooms"]) == 2 and plan.plan["openings"][0]["kind"] == "door"
            assert not (await apply_gpu_event(db, event)).applied
        else:
            assert not plan

        from app.schemas.tour import HotspotPositionUpdate
        from app.services.tour.hotspots import update_hotspot_position

        # Both directions initially follow the camera centres. An owner edit
        # detaches just that marker from subsequent position corrections.
        links = await _move_and_read_links(db, tid, committed_user.id, second, 1.5, 1.5)
        assert [h.position["yaw"] for h in links] == pytest.approx([45 - heading, -135])
        await update_hotspot_position(
            db, links[0].id, committed_user.id, HotspotPositionUpdate(yaw=12, pitch=-8)
        )
        links = await _move_and_read_links(db, tid, committed_user.id, second, -1.5, 1.5)
        assert [h.position["yaw"] for h in links] == pytest.approx([12, 135])
        assert links[0].position["pitch"] == -8
