"""
AI Services for 360 Virtual Tour Operations.

This package provides AI-powered features for scene analysis,
hotspot suggestions, and description generation using the Agnes AI provider.

All public functions are re-exported here for backward compatibility.
Existing imports like ``from app.services.tour_ai import process_ai_job``
continue to work unchanged.
"""

# ---- handlers (queue specs) ----
# Registers a JobSpec for each tour AI job type when it is imported. The API
# process enqueues, so it needs the specs too: enqueue_job reads the queue and
# max_attempts of a job type from them. ``handlers`` imports the runner modules
# below; a submodule import works while this package is still loading.
from . import handlers

# ---- background (tour generation, optimization, apply suggestions) ----
from .background import (
    _run_tour_generation,
    _run_tour_optimization,
    analyze_floor_plan_ai,
    apply_hotspot_suggestions,
    apply_scene_analysis,
    generate_tour,
    optimize_tour,
    spatial_connect_existing_tour,
)

# ---- helpers (constants & utility functions) ----
from .helpers import (
    MAX_RETRIES,
    MAX_WAIT_SECONDS,
    MIN_WAIT_SECONDS,
    ROOM_TYPES,
    SCENE_ANALYSIS_PROMPT,
    _build_hotspot_suggestion_prompt,
    _call_ai_with_retry,
    _complete_json_with_retry,
    _create_retry_decorator,
    _download_image_as_base64,
    _ensure_navigation_hotspots,
    _get_ai_provider_safe,
)

# ---- hotspot_suggestions (AI hotspot placement) ----
from .hotspot_suggestions import (
    _run_hotspot_suggestions,
    _run_tour_hotspot_suggestions,
    suggest_scene_hotspots,
    suggest_tour_hotspots,
)

# ---- jobs (AI job CRUD and the durable queue) ----
from .jobs import (
    cancel_ai_job,
    create_ai_job,
    enqueue_job,
    get_ai_job,
    get_user_ai_jobs,
    update_job_status,
)

# ---- scene_analysis (scene analysis & description generation) ----
from .scene_analysis import (
    _run_description_generation,
    _run_scene_analysis,
    _run_tour_analysis,
    _run_tour_description_generation,
    analyze_scene,
    analyze_tour_scenes,
    generate_scene_description,
    generate_tour_descriptions,
)

# ---- stitch (cloud panorama stitching) ----
from .stitch import (
    _run_scene_stitch,
    request_scene_stitch,
)

__all__ = [
    # helpers
    "MAX_RETRIES",
    "MIN_WAIT_SECONDS",
    "MAX_WAIT_SECONDS",
    "ROOM_TYPES",
    "SCENE_ANALYSIS_PROMPT",
    "_build_hotspot_suggestion_prompt",
    "_call_ai_with_retry",
    "_complete_json_with_retry",
    "_create_retry_decorator",
    "_download_image_as_base64",
    "_ensure_navigation_hotspots",
    "_get_ai_provider_safe",
    # jobs
    "cancel_ai_job",
    "create_ai_job",
    "enqueue_job",
    "get_ai_job",
    "get_user_ai_jobs",
    "update_job_status",
    # scene_analysis
    "analyze_scene",
    "analyze_tour_scenes",
    "generate_scene_description",
    "generate_tour_descriptions",
    "_run_scene_analysis",
    "_run_tour_analysis",
    "_run_description_generation",
    "_run_tour_description_generation",
    # hotspot_suggestions
    "suggest_scene_hotspots",
    "suggest_tour_hotspots",
    "_run_hotspot_suggestions",
    "_run_tour_hotspot_suggestions",
    # background
    "apply_scene_analysis",
    "apply_hotspot_suggestions",
    "generate_tour",
    "optimize_tour",
    "_run_tour_generation",
    "_run_tour_optimization",
    # spatial plan (Daytona sandbox / graph linking)
    "spatial_connect_existing_tour",
    "analyze_floor_plan_ai",
    # stitch
    "request_scene_stitch",
    "_run_scene_stitch",
    # handlers
    "handlers",
]
