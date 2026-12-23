"""Tour job worker: claims ``ai_jobs`` rows and runs their handlers.

Start it with ``python -m app.worker``. It never builds the FastAPI app or its
lifespan, so the API schedulers do not run in this process.

Pools:

- Queue bookkeeping (claim, heartbeat, complete, fail, release, recovery and
  the GPU sweep) uses ``session_factory`` (default ``AsyncSessionLocal``, the
  main pool). Each call opens a short session and closes it.
- Handlers use ``get_bg_session_factory()`` (the background pool). A running
  handler holds one background connection, so the worker refuses to start
  when that pool is smaller than ``concurrency``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import secrets
import signal
import socket
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any, TypeAlias

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import AsyncSessionLocal, bg_engine, engine, mark_engines_disposing
from app.core.http import close_all_clients
from app.core.logging import get_logger, setup_logging
from app.models.enums import AIJobQueue, AIJobStatus
from app.models.tours import AIJob
from app.services.compute.gpu import GpuNotConfiguredError, get_gpu_backend, sweep_gpu_jobs
from app.services.tour_ai.job_registry import (
    AwaitingExternal,
    JobContext,
    JobSpec,
    NonRetryableJobError,
    get_job_spec,
    load_default_handlers,
)
from app.services.tour_ai.jobs import (
    AIJobCancelledError,
    AIJobLeaseLostError,
    claim_next_job,
    complete_job,
    fail_job,
    heartbeat_job,
    mark_awaiting_external,
    recover_expired_leases,
    release_job,
    run_as_worker,
)

logger = get_logger(__name__)

SessionFactory: TypeAlias = Callable[[], AbstractAsyncContextManager[AsyncSession]]

# Railway starts this service independently of the web pre-deploy migrations.
# Recovery loads Tour before the first job, including its publication fields.
WORKER_COLUMNS = (
    "ai_jobs.queue",
    "ai_jobs.payload",
    "ai_jobs.lease_until",
    "tours.generated_media",
    "tours.release_generation",
    "tours.release_manifest",
    "tours.reviewed_digest",
    "tours.purge_recheck_at",
)
SCHEMA_WAIT_INITIAL_S = 5.0
NO_HANDLER_MESSAGE = "no handler for job type"
NO_FINAL_STATUS_MESSAGE = "handler ended without a final status"
MAX_ERROR_MESSAGE_CHARS = 2000


def make_worker_id() -> str:
    """Return ``host:pid:hex6``, at most 64 characters (``ai_jobs.locked_by``)."""
    suffix = f":{os.getpid()}:{secrets.token_hex(3)}"
    host = socket.gethostname() or "worker"
    return host[: 64 - len(suffix)] + suffix


def parse_queues(value: str) -> list[AIJobQueue]:
    """Parse ``WORKER_QUEUES`` (for example ``"cpu,gpu"``). Unknown names raise ``ValueError``."""
    queues = [AIJobQueue(part.strip()) for part in value.split(",") if part.strip()]
    if not queues:
        raise ValueError("WORKER_QUEUES names no queue")
    return list(dict.fromkeys(queues))


def check_lease_settings(lease_s: float, heartbeat_s: float) -> None:
    """Refuse a heartbeat interval above half the lease (``ValueError``).

    Recovery reclaims a row whose lease ran out. If the first heartbeat came
    after the lease end, recovery could give a running job to a second worker.
    Half the lease leaves room for one late heartbeat and database latency.
    """
    if heartbeat_s * 2 > lease_s:
        raise ValueError(
            f"WORKER_HEARTBEAT_S ({heartbeat_s:g}) must be at most half of "
            f"WORKER_LEASE_S ({lease_s:g}), so a running job keeps its lease"
        )


class HandlerTimeoutError(Exception):
    """The handler ran longer than ``JobSpec.timeout_s``."""


def _error_text(exc: BaseException, *, with_type: bool) -> str:
    message = str(exc)
    if with_type or not message:
        message = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    return message[:MAX_ERROR_MESSAGE_CHARS]


class Worker:
    """Claims queue rows and runs up to ``concurrency`` handlers at the same time."""

    def __init__(
        self,
        *,
        worker_id: str,
        queues: Sequence[AIJobQueue],
        concurrency: int,
        poll_interval_s: float,
        lease_s: float,
        heartbeat_s: float,
        recovery_interval_s: float,
        session_factory: SessionFactory | None = None,
        shutdown_grace_s: float | None = None,
        schema_wait_max_s: float | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        bg_capacity = settings.DB_BG_POOL_SIZE + settings.DB_BG_MAX_OVERFLOW
        if bg_capacity < concurrency:
            raise RuntimeError(
                f"The background DB pool ({bg_capacity} connections) is smaller than the "
                f"worker concurrency ({concurrency}). Each running handler holds one "
                "background connection. Start the worker with `python -m app.worker`, "
                "which sets DB_BG_POOL_SIZE from WORKER_CONCURRENCY."
            )
        self.worker_id = worker_id
        self.queues = list(queues)
        self.concurrency = concurrency
        self.poll_interval_s = poll_interval_s
        self.lease_s = lease_s
        self.heartbeat_s = heartbeat_s
        self.recovery_interval_s = recovery_interval_s
        self.shutdown_grace_s = (
            settings.WORKER_SHUTDOWN_GRACE_S if shutdown_grace_s is None else shutdown_grace_s
        )
        self.schema_wait_max_s = (
            settings.WORKER_SCHEMA_WAIT_MAX_S if schema_wait_max_s is None else schema_wait_max_s
        )
        self._session_factory: SessionFactory = (
            session_factory if session_factory is not None else AsyncSessionLocal
        )
        self._running: dict[str, asyncio.Task[None]] = {}

    # -- public API -----------------------------------------------------------

    async def run_once(self) -> bool:
        """Claim and run at most one job. Returns False when no job was due. For tests."""
        job = await self._claim()
        if job is None:
            return False
        await self._execute(job)
        return True

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Run until ``stop`` is set, then drain the running jobs."""
        logger.info(
            "Tour job worker %s starting (queues: %s, concurrency: %d)",
            self.worker_id,
            ",".join(queue.value for queue in self.queues),
            self.concurrency,
        )
        await self.wait_for_queue_schema(stop)
        next_recovery = 0.0
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_recovery:
                await self._recover_quietly()
                next_recovery = now + self.recovery_interval_s
            await self._fill_slots(stop)
            await self._wait_for_work(stop)
        await self._drain()
        logger.info("Tour job worker %s stopped", self.worker_id)

    async def recover(self) -> int:
        """Run one recovery pass (expired leases, stale legacy rows), then the GPU sweep.

        The GPU sweep runs when this worker claims the ``gpu`` queue. It ends
        the external GPU jobs that the webhook did not end (``sweep_gpu_jobs``).
        """
        async with self._session_factory() as db:
            count = await recover_expired_leases(db)
        if AIJobQueue.cpu in self.queues:
            from app.services.tour_media.purge import reconcile_deferred_purges

            try:
                async with self._session_factory() as db:
                    count += await reconcile_deferred_purges(db)
            except Exception:
                logger.warning("Deferred media purge sweep failed", exc_info=True)
        if AIJobQueue.gpu in self.queues:
            count += await self._sweep_gpu()
        if count:
            logger.info("Recovery changed %d AI job row(s)", count)
        return count

    async def _sweep_gpu(self) -> int:
        try:
            backend = get_gpu_backend()
        except GpuNotConfiguredError:
            # Without a backend the sweep still fails rows past their deadline.
            backend = None
        try:
            async with self._session_factory() as db:
                return await sweep_gpu_jobs(db, backend)
        except Exception:
            logger.warning("GPU sweep failed", exc_info=True)
            return 0

    async def wait_for_queue_schema(self, stop: asyncio.Event) -> None:
        """Wait for the queue and publication columns before recovery or job claims.

        The worker has no pre-deploy command. When it starts before the API
        pre-deploy migration, it waits with backoff instead of a restart loop.
        """
        delay = SCHEMA_WAIT_INITIAL_S
        while not stop.is_set():
            try:
                missing = await self._missing_queue_columns()
            except Exception as exc:
                logger.warning("Cannot read the worker schema: %s", exc)
                missing = list(WORKER_COLUMNS)
            if not missing:
                return
            logger.warning(
                "Missing worker columns: %s (migration not applied). Checking again in %.0f s",
                ", ".join(missing),
                delay,
            )
            await self._sleep(stop, delay)
            delay = min(delay * 2, self.schema_wait_max_s)

    # -- one job ----------------------------------------------------------------

    async def _claim(self) -> AIJob | None:
        async with self._session_factory() as db:
            return await claim_next_job(
                db, queues=self.queues, worker_id=self.worker_id, lease_s=self.lease_s
            )

    async def _execute(self, job: AIJob) -> None:
        job_id = job.id
        spec = get_job_spec(job.job_type)
        if spec is None:
            logger.error("AI job %s has type %r with no handler", job_id, job.job_type)
            await self._fail(job_id, NO_HANDLER_MESSAGE, retryable=False)
            return
        ctx = JobContext(
            job_id=job_id,
            job_type=spec.job_type,
            user_id=job.user_id,
            tour_id=job.tour_id,
            scene_id=job.scene_id,
            payload=dict(job.payload or {}),
            input_ref=job.input_ref,
            attempt=job.attempts,
            worker_id=self.worker_id,
        )
        handler_task = asyncio.create_task(
            self._run_handler(spec, ctx), name=f"tour-job-handler:{job_id}"
        )
        lost_lease = asyncio.Event()
        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(job_id, handler_task, lost_lease),
            name=f"tour-job-heartbeat:{job_id}",
        )
        try:
            try:
                result = await handler_task
            finally:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
                if not handler_task.done():
                    handler_task.cancel()
        except asyncio.CancelledError:
            if lost_lease.is_set():
                # The heartbeat stopped the handler: the job was cancelled, or
                # recovery gave it to another attempt. Write nothing.
                logger.info("AI job %s: handler stopped; this worker no longer holds it", job_id)
                return
            raise
        except AIJobLeaseLostError:
            logger.info("AI job %s: this worker no longer holds it; its handler stopped", job_id)
            return
        except AIJobCancelledError:
            logger.info("AI job %s was cancelled; its handler stopped", job_id)
            return
        except NonRetryableJobError as exc:
            await self._fail(job_id, _error_text(exc, with_type=False), retryable=False)
            return
        except HandlerTimeoutError:
            await self._fail(job_id, f"timed out after {spec.timeout_s:g} s", retryable=True)
            return
        except Exception as exc:
            logger.exception("AI job %s: handler raised", job_id)
            sentry_sdk.capture_exception(exc)
            await self._fail(job_id, _error_text(exc, with_type=True), retryable=True)
            return
        await self._finish(spec, job_id, result)

    @staticmethod
    async def _run_handler(spec: JobSpec, ctx: JobContext) -> Any:
        scope = asyncio.timeout(spec.timeout_s)
        try:
            # run_as_worker: a status write from the handler checks that this
            # worker still holds the row (see update_job_status).
            with run_as_worker(ctx.job_id, ctx.worker_id):
                async with scope:
                    return await spec.handler(ctx)
        except TimeoutError as exc:
            # Only the deadline of this scope is a handler timeout. A TimeoutError
            # that the handler raises itself is an ordinary error.
            if scope.expired():
                raise HandlerTimeoutError(spec.timeout_s) from exc
            raise

    async def _heartbeat_loop(
        self, job_id: str, handler_task: asyncio.Task[Any], lost_lease: asyncio.Event
    ) -> None:
        while not handler_task.done():
            await asyncio.sleep(self.heartbeat_s)
            if handler_task.done():
                return
            try:
                async with self._session_factory() as db:
                    held = await heartbeat_job(db, job_id, self.worker_id, lease_s=self.lease_s)
            except Exception:
                # The lease still runs. Try again at the next beat.
                logger.warning("AI job %s: heartbeat failed", job_id, exc_info=True)
                continue
            if not held:
                logger.warning("AI job %s: cancelled or lease lost; stopping its handler", job_id)
                lost_lease.set()
                handler_task.cancel()
                return

    async def _finish(self, spec: JobSpec, job_id: str, result: Any) -> None:
        if isinstance(result, AwaitingExternal):
            async with self._session_factory() as db:
                marked = await mark_awaiting_external(
                    db,
                    job_id,
                    self.worker_id,
                    external_id=result.external_id,
                    deadline=result.deadline,
                )
            if not marked:
                await self._stop_unrecorded_external(spec, job_id, result.external_id)
            return
        if result is None:
            async with self._session_factory() as db:
                status = (
                    await db.execute(select(AIJob.status).where(AIJob.id == job_id))
                ).scalar_one_or_none()
            if status == AIJobStatus.processing.value:
                await self._fail(job_id, NO_FINAL_STATUS_MESSAGE, retryable=False)
            return
        if not isinstance(result, dict):
            await self._fail(
                job_id, f"handler returned {type(result).__name__}, not a dict", retryable=False
            )
            return
        try:
            async with self._session_factory() as db:
                await complete_job(db, job_id, self.worker_id, result)
        except ValueError as exc:
            # A result that does not match its schema will not match on a retry.
            await self._fail(
                job_id, f"invalid result: {_error_text(exc, with_type=False)}", retryable=False
            )

    @staticmethod
    async def _stop_unrecorded_external(spec: JobSpec, job_id: str, external_id: str) -> None:
        """The handler started an external job, but the row no longer belongs to
        this worker (for example a cancel came during the submit). Nothing will
        end that external job, so stop it now. Best effort."""
        if spec.on_cancel is None:
            return
        logger.warning(
            "AI job %s: external job %s was not recorded; cancelling it", job_id, external_id
        )
        orphan = AIJob(id=job_id, job_type=spec.job_type.value, external_id=external_id)
        try:
            await spec.on_cancel(orphan)
        except Exception:
            logger.exception("AI job %s: cancel of external job %s failed", job_id, external_id)

    async def _fail(self, job_id: str, message: str, *, retryable: bool) -> None:
        async with self._session_factory() as db:
            await fail_job(db, job_id, self.worker_id, message, retryable=retryable)

    # -- loop -------------------------------------------------------------------

    async def _fill_slots(self, stop: asyncio.Event) -> None:
        while not stop.is_set() and self._active_count() < self.concurrency:
            try:
                job = await self._claim()
            except Exception:
                logger.warning("Claim failed; trying again after the poll interval", exc_info=True)
                return
            if job is None:
                return
            task = asyncio.create_task(self._execute(job), name=f"tour-job:{job.id}")
            self._running[job.id] = task
            task.add_done_callback(functools.partial(self._on_task_done, job.id))

    def _active_count(self) -> int:
        return sum(1 for task in self._running.values() if not task.done())

    def _on_task_done(self, job_id: str, task: asyncio.Task[None]) -> None:
        self._running.pop(job_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            # Bookkeeping failed (for example the database was down). The lease
            # expires and recovery retries the job.
            logger.error("AI job %s: worker error", job_id, exc_info=exc)

    async def _wait_for_work(self, stop: asyncio.Event) -> None:
        """Wait for the poll interval, a stop, or the end of a running job."""
        stop_wait = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait(
                {stop_wait, *self._running.values()},
                timeout=self.poll_interval_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stop_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stop_wait

    async def _recover_quietly(self) -> None:
        try:
            await self.recover()
        except Exception:
            logger.warning("Recovery pass failed", exc_info=True)

    async def _drain(self) -> None:
        """Give running jobs the grace time, then stop them and release their rows."""
        running = dict(self._running)
        if not running:
            return
        logger.info(
            "Stopping: waiting up to %.0f s for %d running job(s)",
            self.shutdown_grace_s,
            len(running),
        )
        _, pending = await asyncio.wait(running.values(), timeout=self.shutdown_grace_s)
        if not pending:
            return
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for job_id, task in running.items():
            if task not in pending:
                continue
            try:
                async with self._session_factory() as db:
                    await release_job(db, job_id, self.worker_id)
            except Exception:
                logger.warning("Could not release AI job %s", job_id, exc_info=True)

    async def _missing_queue_columns(self) -> list[str]:
        async with self._session_factory() as db:
            rows = await db.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name IN ('ai_jobs', 'tours')"
                )
            )
            present = {f"{table}.{column}" for table, column in rows}
        return [column for column in WORKER_COLUMNS if column not in present]

    @staticmethod
    async def _sleep(stop: asyncio.Event, seconds: float) -> None:
        """Sleep, but wake at once when ``stop`` is set."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)


def _init_sentry() -> None:
    if not settings.SENTRY_DSN:
        logger.warning("Sentry DSN not configured - worker error tracking disabled")
        return
    sentry_sdk.init(
        dsn=settings.SENTRY_DSN,
        environment=settings.ENVIRONMENT,
        send_default_pii=False,
        release=f"360ghar-backend@{settings.APP_VERSION}",
        integrations=[LoggingIntegration(level=logging.WARNING, event_level=None)],
    )
    sentry_sdk.set_tag("service", "worker")


def build_worker() -> Worker:
    """Build a worker from the settings."""
    check_lease_settings(settings.WORKER_LEASE_S, settings.WORKER_HEARTBEAT_S)
    return Worker(
        worker_id=make_worker_id(),
        queues=parse_queues(settings.WORKER_QUEUES),
        concurrency=settings.WORKER_CONCURRENCY,
        poll_interval_s=settings.WORKER_POLL_INTERVAL_S,
        lease_s=settings.WORKER_LEASE_S,
        heartbeat_s=settings.WORKER_HEARTBEAT_S,
        recovery_interval_s=settings.WORKER_RECOVERY_INTERVAL_S,
    )


async def _serve(worker: Worker) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    try:
        await worker.run_forever(stop)
    finally:
        try:
            await close_all_clients()
        finally:
            mark_engines_disposing()
            await engine.dispose()
            await bg_engine.dispose()


def run_worker_process() -> None:
    """Set up logging and Sentry, load the handlers, and run until SIGTERM or SIGINT."""
    setup_logging()
    _init_sentry()
    load_default_handlers()
    asyncio.run(_serve(build_worker()))
