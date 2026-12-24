"""Tour AI jobs run on the durable queue (WS0 plan, Task 3).

Each of the 11 tour AI job types has a queue handler. The API only enqueues a
row: its payload is the keyword arguments of the runner, without ``job_id``.
No module in ``app/services/tour_ai`` starts an in-process background task.
"""

from __future__ import annotations

import ast
import inspect
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, create_autospec, patch

import pytest
from sqlalchemy import select

from app.core.websocket import manager as ws_manager
from app.models.enums import AIJobQueue, AIJobStatus, AIJobType, TourStatus, TourVisibility
from app.models.tours import AIJob, FloorPlan, Scene, Tour
from app.schemas.tour import TourGenerationRequest
from app.services.tour_ai import background, handlers, hotspot_suggestions, scene_analysis, stitch
from app.services.tour_ai.job_registry import (
    JobContext,
    NonRetryableJobError,
    get_job_spec,
    registered_job_types,
)
from app.services.tour_ai.jobs import update_job_status

TOUR_AI_DIR = Path(background.__file__).parent
_IMG = "https://res.cloudinary.com/demo/image/upload/room.jpg"
_IMG_2 = "https://res.cloudinary.com/demo/image/upload/kitchen.jpg"
_PLAN_IMG = "https://res.cloudinary.com/demo/image/upload/plan.png"
FRAME_URLS = ["https://res.cloudinary.com/demo/f1.jpg", "https://res.cloudinary.com/demo/f2.jpg"]

# The contract of this task: each legacy job type runs this runner.
EXPECTED_RUNNERS: dict[AIJobType, tuple[ModuleType, str]] = {
    AIJobType.analyze_scene: (scene_analysis, "_run_scene_analysis"),
    AIJobType.analyze_scenes: (scene_analysis, "_run_tour_analysis"),
    AIJobType.generate_description: (scene_analysis, "_run_description_generation"),
    AIJobType.generate_descriptions: (scene_analysis, "_run_tour_description_generation"),
    AIJobType.generate_tour: (background, "_run_tour_generation"),
    AIJobType.optimize_tour: (background, "_run_tour_optimization"),
    AIJobType.spatial_connect: (background, "_run_spatial_connect"),
    AIJobType.analyze_floor_plan: (background, "_run_floor_plan_analysis"),
    AIJobType.suggest_hotspots: (hotspot_suggestions, "_run_hotspot_suggestions"),
    AIJobType.suggest_tour_hotspots: (hotspot_suggestions, "_run_tour_hotspot_suggestions"),
    AIJobType.panorama_stitch: (stitch, "_run_scene_stitch"),
}

# Names that start work outside the queue: an untracked task dies with its process.
FORBIDDEN_TASK_NAMES = frozenset({"_track_background_task", "create_task", "ensure_future"})


def _ctx(job_type: AIJobType, payload: dict[str, Any]) -> JobContext:
    return JobContext(
        job_id="job-1",
        job_type=job_type,
        user_id=7,
        tour_id=None,
        scene_id=None,
        payload=payload,
        input_ref=None,
        attempt=1,
        worker_id="worker-test",
    )


def test_every_job_type_has_a_handler():
    assert set(EXPECTED_RUNNERS) <= registered_job_types()
    for job_type in EXPECTED_RUNNERS:
        spec = get_job_spec(job_type)
        assert spec is not None
        assert spec.queue is AIJobQueue.cpu
        assert spec.max_attempts >= 1


def test_handlers_module_is_loaded_with_the_package():
    """The API process enqueues, so it must see the specs without ``load_default_handlers``."""
    import app.services.tour_ai as package

    assert package.handlers is handlers


def _payload_for(runner: Callable[..., Awaitable[None]]) -> dict[str, Any]:
    """A payload with every parameter of the runner after ``job_id``."""
    params = list(inspect.signature(runner).parameters.values())[1:]
    return {param.name: f"{param.name}-value" for param in params}


@pytest.mark.parametrize("job_type", list(EXPECTED_RUNNERS), ids=lambda t: t.value)
async def test_handler_calls_its_runner_with_the_payload(job_type: AIJobType):
    module, runner_name = EXPECTED_RUNNERS[job_type]
    real_runner = getattr(module, runner_name)
    payload = _payload_for(real_runner)
    # Autospec keeps the runner signature, so the handler's bind check runs for real.
    runner = create_autospec(real_runner, return_value=None)
    spec = get_job_spec(job_type)
    assert spec is not None

    with patch.object(module, runner_name, runner):
        result = await spec.handler(_ctx(job_type, payload))

    assert result is None  # the runner writes the final status itself
    runner.assert_awaited_once_with("job-1", **payload)


async def test_handler_rejects_a_payload_that_the_runner_does_not_take():
    spec = get_job_spec(AIJobType.spatial_connect)
    assert spec is not None
    with pytest.raises(NonRetryableJobError, match="payload"):
        await spec.handler(_ctx(AIJobType.spatial_connect, {"tour_id": "t", "colour": "red"}))


def _task_starts(path: Path) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Name) and node.id in FORBIDDEN_TASK_NAMES:
            found.append(f"{path.name}:{node.lineno} {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_TASK_NAMES:
            found.append(f"{path.name}:{node.lineno} .{node.attr}")
        elif isinstance(node, ast.alias) and node.name in FORBIDDEN_TASK_NAMES:
            found.append(f"{path.name} import {node.name}")
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in FORBIDDEN_TASK_NAMES
        ):
            found.append(f"{path.name}:{node.lineno} def {node.name}")
    return found


def test_no_in_process_background_tasks():
    files = sorted(TOUR_AI_DIR.glob("*.py"))
    assert {"background.py", "stitch.py", "scene_analysis.py", "hotspot_suggestions.py"} <= {
        path.name for path in files
    }
    hits = [hit for path in files for hit in _task_starts(path)]
    assert hits == []


# ---------------------------------------------------------------------------
# The services enqueue a row with the runner kwargs as payload
# ---------------------------------------------------------------------------


async def _tour_with_scenes(db_session, user) -> tuple[Tour, list[Scene], FloorPlan]:
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=user.id,
        title="Queue Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    db_session.add(tour)
    scenes = [
        Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url=url, order_index=index)
        for index, url in enumerate((_IMG, _IMG_2))
    ]
    db_session.add_all(scenes)
    plan = FloorPlan(id=str(uuid.uuid4()), tour_id=tour.id, name="Ground", image_url=_PLAN_IMG)
    db_session.add(plan)
    await db_session.flush()
    return tour, scenes, plan


async def _stored_job(db_session, job_id: str) -> AIJob:
    return (
        await db_session.execute(
            select(AIJob).where(AIJob.id == job_id).execution_options(populate_existing=True)
        )
    ).scalar_one()


def _assert_payload_fits_runner(job: AIJob) -> None:
    module, runner_name = EXPECTED_RUNNERS[AIJobType(job.job_type)]
    inspect.signature(getattr(module, runner_name)).bind(job.id, **job.payload)


async def test_generate_tour_enqueues_payload(db_session, test_user):
    data = TourGenerationRequest(
        title="Generated",
        scenes=[{"image_url": _IMG}, {"image_url": _IMG_2}],
        spatial=True,
        language="Hindi",
        generate_titles=False,
    )

    job, tour, _scene_ids = await background.generate_tour(db_session, test_user.id, data)

    stored = await _stored_job(db_session, job.id)
    assert stored.job_type == AIJobType.generate_tour.value
    assert stored.status == AIJobStatus.pending.value
    assert stored.tour_id == tour.id
    assert stored.queue == AIJobQueue.cpu
    spec = get_job_spec(AIJobType.generate_tour)
    assert spec is not None
    assert stored.max_attempts == spec.max_attempts
    assert stored.payload == {
        "tour_id": tour.id,
        "user_id": test_user.id,
        "options": {
            "generate_titles": False,
            "generate_descriptions": True,
            "suggest_hotspots": False,
            "apply_to_scenes": True,
            "language": "Hindi",
            "spatial": True,
            "assembly": "v1",
        },
    }
    _assert_payload_fits_runner(stored)


EnqueueCall = Callable[[Any, Any, Tour, list[Scene], FloorPlan], Awaitable[AIJob]]
PayloadOf = Callable[[Any, Tour, list[Scene], FloorPlan], dict[str, Any]]

_DESCRIPTION_OPTIONS = {"tone": "luxury", "length": "short"}
_OPTIMIZE_OPTIONS = {"update_titles": True, "spatial": False}

# (job type, service call, expected payload, expected tour_id column, expected scene_id column)
ENQUEUE_CASES: list[tuple[AIJobType, EnqueueCall, PayloadOf, bool, bool]] = [
    (
        AIJobType.analyze_scene,
        lambda db, user, tour, scenes, plan: scene_analysis.analyze_scene(
            db, scenes[0].id, user.id
        ),
        lambda user, tour, scenes, plan: {"scene_id": scenes[0].id, "image_url": _IMG},
        False,
        True,
    ),
    (
        AIJobType.analyze_scenes,
        lambda db, user, tour, scenes, plan: scene_analysis.analyze_tour_scenes(
            db, tour.id, user.id
        ),
        lambda user, tour, scenes, plan: {"tour_id": tour.id},
        True,
        False,
    ),
    (
        AIJobType.generate_description,
        lambda db, user, tour, scenes, plan: scene_analysis.generate_scene_description(
            db, scenes[0].id, user.id, dict(_DESCRIPTION_OPTIONS)
        ),
        lambda user, tour, scenes, plan: {
            "scene_id": scenes[0].id,
            "image_url": _IMG,
            "options": _DESCRIPTION_OPTIONS,
        },
        False,
        True,
    ),
    (
        AIJobType.generate_descriptions,
        lambda db, user, tour, scenes, plan: scene_analysis.generate_tour_descriptions(
            db, tour.id, user.id, None
        ),
        lambda user, tour, scenes, plan: {"tour_id": tour.id, "options": {}},
        True,
        False,
    ),
    (
        AIJobType.suggest_hotspots,
        lambda db, user, tour, scenes, plan: hotspot_suggestions.suggest_scene_hotspots(
            db, scenes[1].id, user.id
        ),
        lambda user, tour, scenes, plan: {"scene_id": scenes[1].id, "tour_id": tour.id},
        False,
        True,
    ),
    (
        AIJobType.suggest_tour_hotspots,
        lambda db, user, tour, scenes, plan: hotspot_suggestions.suggest_tour_hotspots(
            db, tour.id, user.id
        ),
        lambda user, tour, scenes, plan: {"tour_id": tour.id},
        True,
        False,
    ),
    (
        AIJobType.optimize_tour,
        lambda db, user, tour, scenes, plan: background.optimize_tour(
            db, tour.id, user.id, dict(_OPTIMIZE_OPTIONS)
        ),
        lambda user, tour, scenes, plan: {
            "tour_id": tour.id,
            "user_id": user.id,
            "options": _OPTIMIZE_OPTIONS,
        },
        True,
        False,
    ),
    (
        AIJobType.spatial_connect,
        lambda db, user, tour, scenes, plan: background.spatial_connect_existing_tour(
            db, tour.id, user.id
        ),
        lambda user, tour, scenes, plan: {"tour_id": tour.id, "user_id": user.id},
        True,
        False,
    ),
    (
        AIJobType.analyze_floor_plan,
        lambda db, user, tour, scenes, plan: background.analyze_floor_plan_ai(
            db, tour.id, plan.id, user.id
        ),
        lambda user, tour, scenes, plan: {
            "tour_id": tour.id,
            "floor_plan_id": plan.id,
            "image_url": _PLAN_IMG,
            "user_id": user.id,
        },
        True,
        False,
    ),
    (
        AIJobType.panorama_stitch,
        lambda db, user, tour, scenes, plan: stitch.request_scene_stitch(
            db,
            user.id,
            tour.id,
            scenes[0].id,
            FRAME_URLS,
            frames=[{"url": FRAME_URLS[0], "yaw": 10.5}, {"url": FRAME_URLS[1], "yaw": 46.5}],
            camera_profile={"horizontal_fov": 55.0, "vertical_fov": 69.0},
        ),
        lambda user, tour, scenes, plan: {
            "tour_id": tour.id,
            "scene_id": scenes[0].id,
            "user_id": user.id,
            "frame_urls": FRAME_URLS,
            "frames": [{"url": FRAME_URLS[0], "yaw": 10.5}, {"url": FRAME_URLS[1], "yaw": 46.5}],
            "camera_profile": {"horizontal_fov": 55.0, "vertical_fov": 69.0},
        },
        True,
        True,
    ),
]


@pytest.mark.parametrize(
    ("job_type", "call", "payload_of", "has_tour", "has_scene"),
    ENQUEUE_CASES,
    ids=[case[0].value for case in ENQUEUE_CASES],
)
async def test_service_enqueues_the_runner_payload(
    db_session, test_user, job_type, call, payload_of, has_tour, has_scene
):
    tour, scenes, plan = await _tour_with_scenes(db_session, test_user)

    job = await call(db_session, test_user, tour, scenes, plan)

    stored = await _stored_job(db_session, job.id)
    assert stored.job_type == job_type.value
    assert stored.status == AIJobStatus.pending.value
    assert stored.user_id == test_user.id
    assert stored.payload == payload_of(test_user, tour, scenes, plan)
    assert (stored.tour_id == tour.id) is has_tour
    assert (stored.scene_id is not None) is has_scene
    _assert_payload_fits_runner(stored)


def test_enqueue_cases_cover_every_legacy_type():
    assert {case[0] for case in ENQUEUE_CASES} | {AIJobType.generate_tour} == set(EXPECTED_RUNNERS)


# ---------------------------------------------------------------------------
# update_job_status writes rows only; the WebSocket routes poll them
# ---------------------------------------------------------------------------

DESCRIPTION_RESULT = {"descriptions": [{"scene_id": "scene-1", "description": "A bright hall."}]}


async def test_update_job_status_sends_no_socket_frames(db_session, test_user):
    jobs = [
        AIJob(
            id=str(uuid.uuid4()),
            user_id=test_user.id,
            job_type=AIJobType.generate_descriptions.value,
            status="processing",
            progress=10,
            payload={},
        )
        for _ in range(2)
    ]
    db_session.add_all(jobs)
    await db_session.flush()

    with (
        patch.object(ws_manager, "send_job_update", AsyncMock()) as send_update,
        patch.object(ws_manager, "broadcast_job_completion", AsyncMock()) as completion,
        patch.object(ws_manager, "broadcast_job_error", AsyncMock()) as error,
        patch.object(ws_manager, "send_user_notification", AsyncMock()) as notification,
    ):
        await update_job_status(db_session, jobs[0].id, "processing", 50)
        await update_job_status(db_session, jobs[0].id, "completed", 100, result=DESCRIPTION_RESULT)
        await update_job_status(db_session, jobs[1].id, "failed", error_message="boom")

    for mock in (send_update, completion, error, notification):
        mock.assert_not_called()
    assert (await _stored_job(db_session, jobs[0].id)).status == "completed"
    assert (await _stored_job(db_session, jobs[1].id)).status == "failed"
