"""Queue handlers for the tour AI job types that existed before the queue.

Each job type runs one ``_run_x`` runner in the worker process. The API stores
the runner keyword arguments, without ``job_id``, as the row ``payload``
(``enqueue_job``). The handler calls ``_run_x(ctx.job_id, **ctx.payload)``.
The runner writes progress and the final status itself with
``update_job_status``, so the handler returns ``None``.

``app/services/tour_ai/__init__.py`` imports this module, so the API process
(which enqueues) and the worker (which runs) see the same specs.
"""

from __future__ import annotations

import inspect
from typing import Any

from app.models.enums import AIJobQueue, AIJobType
from app.services.tour_ai import background, hotspot_suggestions, scene_analysis, stitch
from app.services.tour_ai.job_registry import (
    HandlerResult,
    JobContext,
    JobHandler,
    JobSpec,
    NonRetryableJobError,
    register_job,
)

# Seconds before the worker stops a handler and retries the job (JobSpec.timeout_s).
# The runners had no limit before the queue. A tour-wide runner calls the AI
# provider once per scene, and no limit caps the number of scenes, so it gets
# one hour. A heartbeat keeps the lease while a handler runs.
TOUR_WIDE_TIMEOUT_S = 3600.0
SCENE_TIMEOUT_S = 600.0
# The stitch runner waits for the one-at-a-time stitch slot and then has its
# own 300 s limit (stitch.STITCH_TIMEOUT_SECONDS).
STITCH_TIMEOUT_S = 900.0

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


_register_runner_specs()
