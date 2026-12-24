"""Queue handlers for the tour AI job types and the tour media jobs.

Each job type runs one ``_run_x`` runner in the worker process. The API stores
the runner keyword arguments, without ``job_id``, as the row ``payload``
(``enqueue_job``). The handler calls ``_run_x(ctx.job_id, **ctx.payload)``.
The runner writes progress and the final status itself with
``update_job_status``, so the handler returns ``None``.

``tour_media_purge`` (DPDP purge after a tour delete) runs
``app.services.tour_media.purge.purge_tour_media`` and returns its result.
``pano_derive`` (web, VR and tiled assets of a panorama original) runs
``app.services.tour_media.derive.run_pano_derive`` and returns its result.

Calibrated pano_stitch_v3 jobs use the CPU worker.
The 7 GPU job types (queue ``gpu``) run ``app.services.compute.gpu.dispatch_gpu_job``:
it submits the job to the GPU backend and returns ``AwaitingExternal``. The GPU
worker ends the job with a signed webhook event. A cancel calls
``cancel_gpu_external`` to stop the external job.

``app/services/tour_ai/__init__.py`` imports this module, so the API process
(which enqueues) and the worker (which runs) see the same specs.
"""

from __future__ import annotations

import inspect
from typing import Any

from app.models.enums import AIJobQueue, AIJobType
from app.models.tours import AIJob
from app.services.compute import gpu as compute_gpu
from app.services.tour_ai import (
    background,
    construction_jobs,
    hotspot_suggestions,
    scene_analysis,
    stitch,
)
from app.services.tour_ai.job_registry import (
    HandlerResult,
    JobContext,
    JobHandler,
    JobSpec,
    NonRetryableJobError,
    register_job,
)
from app.services.tour_media import derive as media_derive
from app.services.tour_media import purge as media_purge
from app.services.tour_media import stitch_v3 as media_stitch_v3

# Seconds before the worker stops a handler and retries the job (JobSpec.timeout_s).
# The runners had no limit before the queue. A tour-wide runner calls the AI
# provider once per scene, and no limit caps the number of scenes, so it gets
# one hour. A heartbeat keeps the lease while a handler runs.
TOUR_WIDE_TIMEOUT_S = 3600.0
SCENE_TIMEOUT_S = 600.0
# The stitch runner waits for the one-at-a-time stitch slot and then has its
# own 300 s limit (stitch.STITCH_TIMEOUT_SECONDS).
STITCH_TIMEOUT_S = 900.0
# A purge lists and deletes every R2 object of a tour (tens of thousands of
# tiles for a large tour) and every asset in its Cloudinary folder.
MEDIA_PURGE_TIMEOUT_S = 1800.0
# A derive of a 16384 px original encodes 680 tiles and uploads them with the
# VR texture and the Cloudinary variants.
PANO_DERIVE_TIMEOUT_S = 1800.0

# A GPU handler only submits the job; the GPU worker runs it. The GPU time
# limit is GPU_JOB_TIMEOUT_S (app/services/compute/gpu.py).
GPU_DISPATCH_TIMEOUT_S = 300.0
# A GPU retry runs the whole GPU job again, so a GPU job gets one retry.
GPU_MAX_ATTEMPTS = 2
GPU_JOB_TYPES = (
    AIJobType.floorplan_build,
    AIJobType.floorplan_render,
    AIJobType.video_to_tour,
    AIJobType.video_to_world,
    AIJobType.depth,
    AIJobType.blur,
    AIJobType.inpaint,
)

# Job type -> (module that holds the runner, runner name, timeout).
RUNNERS: dict[AIJobType, tuple[Any, str, float]] = {
    AIJobType.analyze_scene: (scene_analysis, "_run_scene_analysis", SCENE_TIMEOUT_S),
    AIJobType.analyze_scenes: (scene_analysis, "_run_tour_analysis", TOUR_WIDE_TIMEOUT_S),
    AIJobType.generate_description: (
        scene_analysis,
        "_run_description_generation",
        SCENE_TIMEOUT_S,
    ),
    AIJobType.generate_descriptions: (
        scene_analysis,
        "_run_tour_description_generation",
        TOUR_WIDE_TIMEOUT_S,
    ),
    AIJobType.generate_tour: (background, "_run_tour_generation", TOUR_WIDE_TIMEOUT_S),
    AIJobType.optimize_tour: (background, "_run_tour_optimization", TOUR_WIDE_TIMEOUT_S),
    AIJobType.spatial_connect: (background, "_run_spatial_connect", TOUR_WIDE_TIMEOUT_S),
    AIJobType.analyze_floor_plan: (background, "_run_floor_plan_analysis", SCENE_TIMEOUT_S),
    AIJobType.suggest_hotspots: (hotspot_suggestions, "_run_hotspot_suggestions", SCENE_TIMEOUT_S),
    AIJobType.suggest_tour_hotspots: (
        hotspot_suggestions,
        "_run_tour_hotspot_suggestions",
        TOUR_WIDE_TIMEOUT_S,
    ),
    AIJobType.panorama_stitch: (stitch, "_run_scene_stitch", STITCH_TIMEOUT_S),
}


def runner_handler(owner: object, runner_name: str) -> JobHandler:
    """Return a handler that calls ``owner.<runner_name>(ctx.job_id, **ctx.payload)``.

    The runner is read from ``owner`` on each call, so a test can patch it.
    A payload that does not fit the runner signature fails the job at once
    (``NonRetryableJobError``): a retry gets the same payload.
    """

    async def handle(ctx: JobContext) -> HandlerResult:
        if ctx.job_type == AIJobType.analyze_scenes and "video_parent" in ctx.payload:
            from app.services.tour_ai.video_labels import process

            await process(ctx)
            return None
        runner = getattr(owner, runner_name)
        try:
            inspect.signature(runner).bind(ctx.job_id, **ctx.payload)
        except TypeError as exc:
            raise NonRetryableJobError(
                f"payload does not fit {runner_name} for {ctx.job_type.value}: {exc}"
            ) from exc
        await runner(ctx.job_id, **ctx.payload)
        return None

    handle.__name__ = f"handle{runner_name}"
    handle.__qualname__ = handle.__name__
    return handle


async def handle_tour_media_purge(ctx: JobContext) -> HandlerResult:
    """Run ``purge_tour_media``. Read at call time, so the import order of the
    ``tour_ai`` and ``tour_media`` packages does not matter."""
    return await media_purge.purge_tour_media(ctx)


async def handle_pano_derive(ctx: JobContext) -> HandlerResult:
    """Run ``run_pano_derive``. Read at call time, like the purge handler."""
    return await media_derive.run_pano_derive(ctx)


async def handle_pano_preprocess(ctx: JobContext) -> HandlerResult:
    from app.services.tour_media import preprocess

    return await preprocess.run_pano_preprocess(ctx)


async def handle_pano_stitch_v3(ctx: JobContext) -> HandlerResult:
    """Run the calibrated stitch and commit its result with its child job."""
    await media_stitch_v3.run_pano_stitch_v3(ctx)
    return None


async def handle_gpu_dispatch(ctx: JobContext) -> HandlerResult:
    """Run ``dispatch_gpu_job``. Read at call time: ``compute.gpu`` imports the
    queue, which imports this package, so it may still be loading here."""
    return await compute_gpu.dispatch_gpu_job(ctx)


async def cancel_gpu_job(job: AIJob) -> None:
    """Cancel hook of the GPU job types: ``cancel_gpu_external``, read at call time."""
    await compute_gpu.cancel_gpu_external(job)


def _register_runner_specs() -> None:
    for job_type, (owner, runner_name, timeout_s) in RUNNERS.items():
        register_job(
            JobSpec(
                job_type=job_type,
                queue=AIJobQueue.cpu,
                handler=runner_handler(owner, runner_name),
                timeout_s=timeout_s,
            )
        )


def _register_media_specs() -> None:
    register_job(
        JobSpec(
            job_type=AIJobType.pano_preprocess,
            queue=AIJobQueue.cpu,
            handler=handle_pano_preprocess,
            max_attempts=3,
            timeout_s=2400,
        )
    )
    register_job(
        JobSpec(
            job_type=AIJobType.pano_stitch_v3,
            queue=AIJobQueue.cpu,
            handler=handle_pano_stitch_v3,
            max_attempts=2,
            timeout_s=1800,
        )
    )
    register_job(
        JobSpec(
            job_type=AIJobType.tour_media_purge,
            queue=AIJobQueue.cpu,
            handler=handle_tour_media_purge,
            max_attempts=3,
            timeout_s=MEDIA_PURGE_TIMEOUT_S,
        )
    )
    register_job(
        JobSpec(
            job_type=AIJobType.pano_derive,
            queue=AIJobQueue.cpu,
            handler=handle_pano_derive,
            max_attempts=3,
            timeout_s=PANO_DERIVE_TIMEOUT_S,
        )
    )


def _register_gpu_specs() -> None:
    for job_type in GPU_JOB_TYPES:
        register_job(
            JobSpec(
                job_type=job_type,
                queue=AIJobQueue.gpu,
                handler=handle_gpu_dispatch,
                max_attempts=GPU_MAX_ATTEMPTS,
                timeout_s=GPU_DISPATCH_TIMEOUT_S,
                on_cancel=cancel_gpu_job,
            )
        )


_register_runner_specs()
_register_media_specs()
_register_gpu_specs()

register_job(
    JobSpec(
        job_type=AIJobType.floorplan_parse,
        queue=AIJobQueue.cpu,
        handler=construction_jobs.floorplan_parse,
        timeout_s=240,
        max_attempts=1,
    )
)
register_job(
    JobSpec(
        job_type=AIJobType.building_massing,
        queue=AIJobQueue.cpu,
        handler=construction_jobs.building_massing,
        timeout_s=90,
    )
)


async def handle_atlas(ctx: JobContext) -> None:
    from app.services.tour_ai.world_providers.atlas import run_atlas

    await run_atlas(ctx)


register_job(
    JobSpec(
        job_type=AIJobType.atlas_draft,
        queue=AIJobQueue.cpu,
        handler=handle_atlas,
        max_attempts=1,
        timeout_s=1200,
    )
)


async def handle_stage_room(ctx: JobContext) -> None:
    from app.services.tour_ai.staging import process

    await process(ctx)


register_job(
    JobSpec(
        job_type=AIJobType.stage_room,
        queue=AIJobQueue.cpu,
        handler=handle_stage_room,
        max_attempts=1,
        timeout_s=1800,
    )
)
