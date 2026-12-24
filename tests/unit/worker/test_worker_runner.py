"""Worker run rules: results, retries, timeouts, cancel, external jobs and start-up.

The bookkeeping session factory yields the test ``db_session``. Handlers here
do not touch the database at the same time, and ``heartbeat_s`` is large, so
only one operation uses the session at a time.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.utils import utc_now
from app.models.enums import AIJobQueue, AIJobType
from app.models.tours import AIJob
from app.services.tour_ai.job_registry import (
    AwaitingExternal,
    JobContext,
    JobSpec,
    NonRetryableJobError,
    registry_override,
)
from app.services.tour_ai.jobs import (
    AIJobCancelledError,
    cancel_ai_job,
    enqueue_job,
    retry_delay_s,
    update_job_status,
)
from app.worker import runner
from app.worker.runner import (
    NO_FINAL_STATUS_MESSAGE,
    NO_HANDLER_MESSAGE,
    Worker,
    build_worker,
    make_worker_id,
    parse_queues,
)

RESULT = {"descriptions": [{"scene_id": "scene-1", "description": "A bright hall."}]}


def _factory(db_session):
    @asynccontextmanager
    async def factory() -> AsyncIterator:
        yield db_session

    return factory


def _worker(db_session, **kwargs) -> Worker:
    options = {
        "worker_id": "worker-test",
        "queues": [AIJobQueue.cpu, AIJobQueue.gpu],
        "concurrency": 1,
        "poll_interval_s": 0.01,
        "lease_s": 60,
        "heartbeat_s": 3600,
        "recovery_interval_s": 3600,
        "session_factory": _factory(db_session),
    }
    options.update(kwargs)
    return Worker(**options)


def _spec(handler, **kwargs) -> JobSpec:
    return JobSpec(
        job_type=AIJobType.generate_description, queue=AIJobQueue.cpu, handler=handler, **kwargs
    )


async def _enqueue(db_session, user, **kwargs) -> AIJob:
    return await enqueue_job(
        db_session, user_id=user.id, job_type=AIJobType.generate_description, **kwargs
    )


async def _stored(db_session, job_id: str) -> AIJob:
    return (
        await db_session.execute(
            select(AIJob).where(AIJob.id == job_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


async def test_worker_completes_dict_result(db_session, test_user):
    contexts: list[JobContext] = []

    async def handler(ctx: JobContext):
        contexts.append(ctx)
        return RESULT

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user, tour_id="tour-1", payload={"scene_id": "s1"})
        assert await _worker(db_session).run_once() is True

    stored = await _stored(db_session, job.id)
    assert stored.status == "completed"
    assert stored.progress == 100
    assert stored.result == RESULT
    assert stored.locked_by is None and stored.lease_until is None
    (ctx,) = contexts
    assert ctx.job_id == job.id
    assert ctx.job_type is AIJobType.generate_description
    assert ctx.user_id == test_user.id
    assert ctx.tour_id == "tour-1"
    assert ctx.payload == {"scene_id": "s1"}
    assert ctx.attempt == 1
    assert ctx.worker_id == "worker-test"


async def test_worker_returns_false_when_nothing_is_due(db_session):
    with registry_override():
        assert await _worker(db_session).run_once() is False


async def test_worker_retries_on_exception(db_session, test_user):
    async def handler(ctx):
        raise RuntimeError("provider down")

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        assert await _worker(db_session).run_once() is True

    stored = await _stored(db_session, job.id)
    assert stored.status == "pending"
    assert stored.attempts == 1
    assert stored.error_message == "RuntimeError: provider down"
    # db_session keeps one transaction, so now() is the same for the claim and the retry.
    assert stored.run_after - stored.started_at == timedelta(seconds=retry_delay_s(1))
    assert stored.locked_by is None


async def test_worker_non_retryable(db_session, test_user):
    async def handler(ctx):
        raise NonRetryableJobError("the scene has no image")

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "failed"
    assert stored.error_message == "the scene has no image"
    assert stored.attempts == 1


async def test_worker_timeout_fails_retryable(db_session, test_user):
    async def handler(ctx):
        await asyncio.sleep(10)

    with registry_override(_spec(handler, timeout_s=0.05)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "pending"
    assert stored.error_message == "timed out after 0.05 s"


async def test_worker_treats_a_handler_timeout_error_as_an_ordinary_error(db_session, test_user):
    async def handler(ctx):
        raise TimeoutError("upstream read timed out")

    with registry_override(_spec(handler, timeout_s=60)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "pending"
    assert stored.error_message == "TimeoutError: upstream read timed out"


async def test_worker_stops_quietly_on_cancel(db_session, test_user):
    async def handler(ctx):
        assert await cancel_ai_job(db_session, ctx.job_id, ctx.user_id)
        raise AIJobCancelledError(ctx.job_id)

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        assert await _worker(db_session).run_once() is True

    stored = await _stored(db_session, job.id)
    assert stored.status == "cancelled"
    assert stored.error_message is None


async def test_worker_cancels_the_handler_when_the_heartbeat_fails(db_session, test_user):
    stopped = asyncio.Event()

    async def handler(ctx):
        try:
            await asyncio.sleep(10)
        finally:
            stopped.set()

    with (
        registry_override(_spec(handler)),
        patch.object(runner, "heartbeat_job", AsyncMock(return_value=False)),
    ):
        job = await _enqueue(db_session, test_user)
        await asyncio.wait_for(_worker(db_session, heartbeat_s=0.01).run_once(), timeout=5)

    assert stopped.is_set()
    stored = await _stored(db_session, job.id)
    # The worker wrote nothing after it lost the job.
    assert stored.status == "processing"
    assert stored.error_message is None


async def test_worker_awaiting_external(db_session, test_user):
    deadline = utc_now() + timedelta(minutes=30)

    async def handler(ctx):
        return AwaitingExternal(external_id="gpu-run-7", deadline=deadline)

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "processing"
    assert stored.locked_by is None
    assert stored.external_id == "gpu-run-7"
    assert stored.lease_until == deadline


async def test_worker_fails_a_handler_that_ends_without_a_final_status(db_session, test_user):
    async def handler(ctx):
        return None

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "failed"
    assert stored.error_message == NO_FINAL_STATUS_MESSAGE


async def test_worker_keeps_a_final_status_that_the_handler_wrote(db_session, test_user):
    async def handler(ctx):
        await update_job_status(db_session, ctx.job_id, "completed", 100, result=RESULT)
        return None

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "completed"
    assert stored.result == RESULT
    assert stored.lease_until is None and stored.locked_by is None


async def test_worker_fails_an_invalid_result_without_retry(db_session, test_user):
    async def handler(ctx):
        return {"descriptions": "not a list"}

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "failed"
    assert stored.error_message.startswith("invalid result:")
    assert stored.result is None


async def test_worker_fails_a_job_type_without_handler(db_session, test_user):
    with registry_override():
        job = await _enqueue(db_session, test_user)
        await _worker(db_session).run_once()

    stored = await _stored(db_session, job.id)
    assert stored.status == "failed"
    assert stored.error_message == NO_HANDLER_MESSAGE


async def test_worker_bookkeeping_uses_given_factory(db_session, test_user):
    calls: list[str] = []

    @asynccontextmanager
    async def counting_factory():
        calls.append("session")
        yield db_session

    async def handler(ctx):
        return RESULT

    bg_factory = MagicMock(side_effect=AssertionError("bookkeeping used the background pool"))
    main_factory = MagicMock(side_effect=AssertionError("bookkeeping ignored session_factory"))
    with (
        registry_override(_spec(handler)),
        patch("app.core.database.get_bg_session_factory", bg_factory),
        patch.object(runner, "AsyncSessionLocal", main_factory),
    ):
        job = await _enqueue(db_session, test_user)
        assert await _worker(db_session, session_factory=counting_factory).run_once() is True

    assert len(calls) >= 2  # claim and complete
    bg_factory.assert_not_called()
    main_factory.assert_not_called()
    assert (await _stored(db_session, job.id)).status == "completed"


def test_worker_defaults_bookkeeping_to_the_main_pool():
    worker = Worker(
        worker_id="w",
        queues=[AIJobQueue.cpu],
        concurrency=1,
        poll_interval_s=1,
        lease_s=60,
        heartbeat_s=30,
        recovery_interval_s=60,
    )
    assert worker._session_factory is runner.AsyncSessionLocal


async def test_worker_waits_for_queue_schema(db_session, test_user):
    stop = asyncio.Event()
    handled: list[str] = []

    async def handler(ctx):
        handled.append(ctx.job_id)
        stop.set()
        return RESULT

    sleeps: list[float] = []

    async def fake_sleep(stop_event, seconds):
        sleeps.append(seconds)

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        worker = _worker(db_session, schema_wait_max_s=8)
        with (
            patch.object(
                worker,
                "_missing_queue_columns",
                AsyncMock(side_effect=[["queue"], ["queue", "lease_until"], []]),
            ),
            patch.object(Worker, "_sleep", staticmethod(fake_sleep)),
        ):
            await asyncio.wait_for(worker.run_forever(stop), timeout=5)

    assert sleeps[:2] == [5.0, 8.0]
    assert handled == [job.id]
    assert (await _stored(db_session, job.id)).status == "completed"


async def test_queue_columns_exist_in_the_test_schema(db_session):
    assert await _worker(db_session)._missing_queue_columns() == []


async def test_worker_waits_for_publication_before_recovery_or_claims():
    # The queue migration already ran. The separate web deployment has not
    # committed the publication migration yet.
    db = AsyncMock()
    db.execute.return_value = [
        ("ai_jobs", "queue"),
        ("ai_jobs", "payload"),
        ("ai_jobs", "lease_until"),
        ("ai_jobs", "generated_media"),  # A matching name on the wrong table.
    ]
    worker = _worker(db)
    assert await worker._missing_queue_columns() == [
        "tours.generated_media",
        "tours.release_generation",
        "tours.release_manifest",
        "tours.reviewed_digest",
        "tours.purge_recheck_at",
    ]
    stop = asyncio.Event()

    async def stop_while_waiting(stop_event, seconds):
        assert seconds == 5.0
        stop_event.set()

    with (
        patch.object(Worker, "_sleep", staticmethod(stop_while_waiting)),
        patch.object(worker, "_recover_quietly") as recover,
        patch.object(worker, "_claim") as claim,
    ):
        await asyncio.wait_for(worker.run_forever(stop), timeout=2)
    recover.assert_not_awaited()
    claim.assert_not_awaited()


async def test_run_forever_releases_running_jobs_on_stop(db_session, test_user):
    stop = asyncio.Event()
    started = asyncio.Event()

    async def handler(ctx):
        started.set()
        await asyncio.sleep(10)

    with registry_override(_spec(handler)):
        job = await _enqueue(db_session, test_user)
        worker = _worker(db_session, shutdown_grace_s=0.05)
        run = asyncio.create_task(worker.run_forever(stop))
        await asyncio.wait_for(started.wait(), timeout=5)
        stop.set()
        await asyncio.wait_for(run, timeout=5)

    stored = await _stored(db_session, job.id)
    assert stored.status == "pending"
    assert stored.attempts == 0
    assert stored.locked_by is None


def test_make_worker_id_fits_the_column():
    worker_id = make_worker_id()
    assert len(worker_id) <= 64
    host, pid, suffix = worker_id.rsplit(":", 2)
    assert host and pid.isdigit() and len(suffix) == 6

    with patch.object(runner.socket, "gethostname", return_value="h" * 200):
        assert len(make_worker_id()) == 64


def test_parse_queues():
    assert parse_queues("cpu,gpu") == [AIJobQueue.cpu, AIJobQueue.gpu]
    assert parse_queues(" gpu , gpu ") == [AIJobQueue.gpu]
    with pytest.raises(ValueError):
        parse_queues("cpu,tpu")
    with pytest.raises(ValueError):
        parse_queues(" , ")


@pytest.mark.parametrize(("lease_s", "heartbeat_s"), [(120, 120), (120, 61), (60, 3600)])
def test_build_worker_refuses_a_heartbeat_above_half_the_lease(monkeypatch, lease_s, heartbeat_s):
    """A heartbeat at or after the lease end lets recovery reclaim a running job."""
    monkeypatch.setattr(runner.settings, "WORKER_LEASE_S", lease_s)
    monkeypatch.setattr(runner.settings, "WORKER_HEARTBEAT_S", heartbeat_s)

    with pytest.raises(ValueError, match="WORKER_HEARTBEAT_S"):
        build_worker()


def test_build_worker_accepts_the_default_lease_settings(monkeypatch):
    monkeypatch.setattr(runner.settings, "WORKER_LEASE_S", 120)
    monkeypatch.setattr(runner.settings, "WORKER_HEARTBEAT_S", 60)

    worker = build_worker()

    assert (worker.lease_s, worker.heartbeat_s) == (120, 60)


@pytest.mark.asyncio
async def test_worker_closes_shared_http_clients_on_exit(monkeypatch):
    worker = AsyncMock()
    worker.run_forever.side_effect = RuntimeError("worker stopped")
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())
    monkeypatch.setattr(runner, "close_all_clients", AsyncMock())
    monkeypatch.setattr(runner, "mark_engines_disposing", MagicMock())
    monkeypatch.setattr(runner, "engine", AsyncMock())
    monkeypatch.setattr(runner, "bg_engine", AsyncMock())

    with pytest.raises(RuntimeError, match="worker stopped"):
        await runner._serve(worker)

    runner.close_all_clients.assert_awaited_once()
    runner.engine.dispose.assert_awaited_once()
    runner.bg_engine.dispose.assert_awaited_once()
