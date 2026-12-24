"""Tour AI jobs skip scenes that are not ready (image_url "").

A scene from POST /tours/{id}/scenes/from-uploads has no image until its
pano_derive job ends. Tour-wide runners send only ready scenes to the provider,
and a single-scene job on a scene that is not ready gives 409 SCENE_NOT_READY
before the enqueue, so no job row and no credit reserve exist. The provider and
the image download are mocks; the runners use the test session.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import ExitStack, asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.core.exceptions import BadRequestException, SceneNotReadyError
from app.models.enums import HotspotType, TourStatus, TourVisibility
from app.models.tours import AIJob, FloorPlan, Hotspot, Scene, Tour
from app.services.tour_ai import (
    background,
    floor_plan_ai,
    helpers,
    hotspot_suggestions,
    scene_analysis,
)
from app.services.tour_ai.helpers import ready_scenes, scene_is_ready

pytestmark = pytest.mark.asyncio

READY_A = "https://res.cloudinary.com/demo/image/upload/a.jpg"
READY_C = "https://res.cloudinary.com/demo/image/upload/c.jpg"
PLAN = "https://res.cloudinary.com/demo/image/upload/plan.png"


class Recorder:
    """Records the downloaded image URLs and the prompts sent to the provider."""

    def __init__(self) -> None:
        self.urls: list[str] = []
        self.prompts: list[str] = []

    async def download(self, url: str) -> tuple[str, str]:
        self.urls.append(url)
        return "aW1n", "image/jpeg"

    async def complete(self, _provider: Any, messages: list[Any], *_: Any) -> dict[str, Any]:
        self.prompts.append("\n".join(str(m.content) for m in messages))
        return {
            "title": "Room",
            "description": "A room.",
            "room_type": "bedroom",
            "hotspots": [],
            "recommendations": [],
        }


@pytest.fixture
def recorder(db_session, test_user) -> Iterator[Recorder]:
    rec = Recorder()

    @asynccontextmanager
    async def _factory():
        yield db_session

    with ExitStack() as stack:
        for module in (scene_analysis, hotspot_suggestions, background):
            stack.enter_context(patch.object(module, "get_bg_session_factory", lambda: _factory))
            stack.enter_context(
                patch.object(
                    module, "update_job_status", AsyncMock(return_value=AIJob(user_id=test_user.id))
                )
            )
            stack.enter_context(
                patch.object(module, "_get_ai_provider_safe", AsyncMock(return_value=MagicMock()))
            )
            stack.enter_context(patch.object(module, "_download_image_as_base64", rec.download))
            stack.enter_context(patch.object(module, "_complete_json_with_retry", rec.complete))
        yield rec


async def _tour(db_session, owner) -> tuple[Tour, Scene, Scene, Scene]:
    """A tour with scenes A (ready), B (not ready) and C (ready), in that order."""
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=owner.id,
        title="Readiness Tour",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    a = Scene(id=str(uuid.uuid4()), tour_id=tour.id, title="A", image_url=READY_A, order_index=0)
    b = Scene(id=str(uuid.uuid4()), tour_id=tour.id, title="B", image_url="", order_index=1)
    c = Scene(id=str(uuid.uuid4()), tour_id=tour.id, title="C", image_url=READY_C, order_index=2)
    db_session.add_all([tour, a, b, c])
    await db_session.commit()
    return tour, a, b, c


async def _job_count(db_session) -> int:
    return int((await db_session.execute(select(func.count(AIJob.id)))).scalar_one())


def test_ready_helpers():
    ready = Scene(id="r", tour_id="t", image_url=READY_A)
    pending = Scene(id="p", tour_id="t", image_url="")
    assert scene_is_ready(ready) is True
    assert scene_is_ready(pending) is False
    assert ready_scenes([pending, ready, pending]) == [ready]
    assert ready_scenes(None) == []


async def test_tour_runners_skip_unready_scenes(db_session, test_user, recorder):
    tour, a, b, c = await _tour(db_session, test_user)

    await scene_analysis._run_tour_analysis("job-1", tour.id)
    assert recorder.urls == [READY_A, READY_C]

    recorder.urls.clear()
    await scene_analysis._run_tour_description_generation("job-2", tour.id, {})
    assert recorder.urls == [READY_A, READY_C]

    recorder.urls.clear()
    recorder.prompts.clear()
    await hotspot_suggestions._run_tour_hotspot_suggestions("job-3", tour.id)
    assert recorder.urls == [READY_A, READY_C]
    assert recorder.prompts and all(b.id not in prompt for prompt in recorder.prompts)

    recorder.urls.clear()
    recorder.prompts.clear()
    await hotspot_suggestions._run_hotspot_suggestions("job-4", a.id, tour.id)
    assert recorder.urls == [READY_A]
    assert c.id in recorder.prompts[0] and b.id not in recorder.prompts[0]


async def test_spatial_runner_skips_unready_scenes(db_session, test_user, recorder):
    tour, a, _, c = await _tour(db_session, test_user)
    graph = AsyncMock(return_value=[])

    with patch.object(background, "analyze_and_build_scenes", graph):
        await background._run_spatial_connect("job-5", tour.id, test_user.id)

    assert recorder.urls == [READY_A, READY_C]
    panoramas = graph.await_args.args[0]
    assert [p["key"] for p in panoramas] == [a.id, c.id]


async def test_sandbox_spatial_plan_skips_unready_scenes(
    db_session, test_user, recorder, monkeypatch
):
    tour, *_ = await _tour(db_session, test_user)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", True)
    monkeypatch.setattr(settings, "DAYTONA_API_KEY", "")

    # Without a Daytona key the plan step fails after the downloads.
    await background._run_spatial_connect("job-6", tour.id, test_user.id)

    assert recorder.urls == [READY_A, READY_C]


async def test_generate_and_optimize_runners_skip_unready_scenes(db_session, test_user, recorder):
    tour, *_ = await _tour(db_session, test_user)
    # The runner expires the session objects: read the ids first.
    tour_id, user_id = tour.id, test_user.id

    # A provider cannot relabel a result as belonging to a different scene.
    with patch.object(
        background, "_complete_json_with_retry", AsyncMock(return_value={"scene_id": "wrong"})
    ):
        await background._run_tour_generation(
            "job-7", tour_id, user_id, {"generate_titles": True, "suggest_hotspots": True}
        )
    assert recorder.urls == [READY_A, READY_C]
    result = background.update_job_status.await_args.kwargs["result"]  # type: ignore[attr-defined]
    assert [g["scene_id"] for g in result["generated"]] == [
        s["id"] for s in result["scenes"] if s["image_url"]
    ]

    recorder.urls.clear()
    # An unready scene used to fail the whole job: its "" URL was downloaded outside any try.
    await background._run_tour_optimization("job-8", tour_id, user_id, {})
    assert recorder.urls == [READY_A, READY_C]
    final = background.update_job_status.await_args  # type: ignore[attr-defined]
    assert final.args[2] == "completed"
    assert final.kwargs["result"]["overview"]["scene_count"] == 2


async def test_navigation_fallback_links_only_ready_scenes(db_session, test_user):
    tour, a, b, c = await _tour(db_session, test_user)
    from app.services.tour import get_tour

    loaded = await get_tour(db_session, tour.id, test_user.id, include_scenes=True)
    created = await helpers._ensure_navigation_hotspots(db_session, loaded)

    assert [(h.scene_id, h.target_scene_id) for h in created] == [(a.id, c.id)]
    rows = await db_session.execute(select(Hotspot).where(Hotspot.type == HotspotType.navigation))
    assert all(b.id not in (h.scene_id, h.target_scene_id) for h in rows.scalars())


async def test_floor_plan_markers_use_ready_scenes(db_session, test_user, recorder):
    tour, a, _, c = await _tour(db_session, test_user)
    plan = FloorPlan(id=str(uuid.uuid4()), tour_id=tour.id, name="Ground", image_url=PLAN)
    db_session.add(plan)
    await db_session.commit()
    matcher = MagicMock(return_value=[])

    with (
        patch.object(floor_plan_ai, "analyze_floor_plan", AsyncMock(return_value=[])),
        patch.object(floor_plan_ai, "match_rooms_to_scenes", matcher),
    ):
        await background._run_floor_plan_analysis("job-9", tour.id, plan.id, PLAN, test_user.id)

    assert [s.id for s in matcher.call_args.args[1]] == [a.id, c.id]


async def test_single_scene_job_on_unready_scene_409(db_session, test_user):
    _, _, b, _ = await _tour(db_session, test_user)
    scene_id = b.id
    before = await _job_count(db_session)

    for call in (
        lambda: scene_analysis.analyze_scene(db_session, scene_id, test_user.id),
        lambda: scene_analysis.generate_scene_description(db_session, scene_id, test_user.id),
        lambda: hotspot_suggestions.suggest_scene_hotspots(db_session, scene_id, test_user.id),
    ):
        with pytest.raises(SceneNotReadyError) as exc:
            await call()
        assert exc.value.status_code == 409
        assert exc.value.error_code == "SCENE_NOT_READY"

    assert await _job_count(db_session) == before


async def test_tour_jobs_need_ready_scenes(db_session, test_user):
    tour = Tour(
        id=str(uuid.uuid4()),
        user_id=test_user.id,
        title="Only pending scenes",
        status=TourStatus.draft,
        is_public=False,
        visibility=TourVisibility.private,
    )
    ready = Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url=READY_A, order_index=0)
    pending = Scene(id=str(uuid.uuid4()), tour_id=tour.id, image_url="", order_index=1)
    db_session.add_all([tour, ready, pending])
    await db_session.commit()
    tour_id = tour.id
    before = await _job_count(db_session)

    # Two scenes, but one is not ready: hotspot suggestions need two ready scenes.
    with pytest.raises(BadRequestException):
        await hotspot_suggestions.suggest_tour_hotspots(db_session, tour_id, test_user.id)

    row = (await db_session.execute(select(Scene).where(Scene.id == ready.id))).scalar_one()
    row.image_url = ""
    await db_session.commit()
    for call in (
        lambda: scene_analysis.analyze_tour_scenes(db_session, tour_id, test_user.id),
        lambda: scene_analysis.generate_tour_descriptions(db_session, tour_id, test_user.id),
        lambda: background.optimize_tour(db_session, tour_id, test_user.id),
    ):
        with pytest.raises(BadRequestException):
            await call()

    assert await _job_count(db_session) == before


async def test_locked_origin_analysis_uses_owned_renditions(
    db_session, test_user, recorder, monkeypatch
):
    from app.services.r2 import InMemoryObjectStore, keys
    from app.services.tour.delivery import register_generated
    from app.services.tour_ai import assembly_media
    from tests.fixtures.intake import panorama

    store = InMemoryObjectStore()
    monkeypatch.setattr(assembly_media, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "TOUR_MEDIA_ORIGIN_LOCKED", True)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", False)
    tour, first, _, last = await _tour(db_session, test_user)
    tour.storage_prefix = keys.new_storage_prefix()
    first_key = keys.scene_public_base(tour.storage_prefix, first.id, "rev") + "/web.jpg"
    last_key = keys.job_key(tour.storage_prefix, "render", "web-0.jpg")
    raw = panorama((1024, 512))
    await store.put_bytes(store.public_bucket, first_key, raw, content_type="image/jpeg")
    await store.put_bytes(store.private_bucket, last_key, raw, content_type="image/jpeg")
    first.assets = {"web": {"url": store.public_url(first_key)}}
    last.image_url = register_generated(tour, last_key)
    await db_session.commit()
    status = scene_analysis.update_job_status
    with patch.object(store, "get_bytes", wraps=store.get_bytes) as read:
        await scene_analysis._run_tour_analysis("analysis", tour.id)
        assert status.await_args.args[2] == "completed"
        assert [call.args[:2] for call in read.await_args_list] == [
            (store.public_bucket, first_key),
            (store.private_bucket, last_key),
        ]
    await scene_analysis._run_tour_description_generation("descriptions", tour.id, {})
    assert status.await_args.args[2] == "completed"
    status.return_value.scene_id = last.id
    await scene_analysis._run_scene_analysis("one", last.id, last.image_url)
    assert status.await_args.args[2] == "completed"
    await scene_analysis._run_description_generation("describe", last.id, last.image_url, {})
    assert status.await_args.args[2] == "completed"
    await hotspot_suggestions._run_hotspot_suggestions("hotspots", first.id, tour.id)
    assert hotspot_suggestions.update_job_status.await_args.args[2] == "completed"
    # A successful review can legitimately return no hotspot suggestions.
    await hotspot_suggestions._run_tour_hotspot_suggestions("all-hotspots", tour.id)
    assert hotspot_suggestions.update_job_status.await_args.args[2] == "completed"
    graph = AsyncMock(return_value=[])
    with patch.object(background, "analyze_and_build_scenes", graph):
        await background._run_spatial_connect("spatial", tour.id, test_user.id)
    assert [room["key"] for room in graph.await_args.args[0]] == [first.id, last.id]
    assert not recorder.urls


@pytest.mark.parametrize("sandbox", [False, True])
async def test_unreadable_media_cannot_complete_a_paid_job(
    db_session, test_user, recorder, monkeypatch, sandbox
):
    from app.services.r2 import InMemoryObjectStore, keys
    from app.services.tour_ai import assembly_media

    store = InMemoryObjectStore()
    monkeypatch.setattr(assembly_media, "get_object_store", lambda: store)
    monkeypatch.setattr(settings, "USE_DAYTONA_SANDBOX", sandbox)
    tour, first, _, last = await _tour(db_session, test_user)
    # An owner-pasted URL from another prefix is not an authorized media grant.
    first.image_url = last.image_url = store.public_url(
        keys.scene_public_base(keys.new_storage_prefix(), first.id, "rev") + "/web.jpg"
    )
    await db_session.commit()
    tid, uid = tour.id, test_user.id
    with patch.object(store, "get_bytes", new_callable=AsyncMock) as read:
        await scene_analysis._run_tour_analysis("analysis", tid)
        assert scene_analysis.update_job_status.await_args.args[2] == "failed"
        await scene_analysis._run_tour_description_generation("descriptions", tid, {})
        assert scene_analysis.update_job_status.await_args.args[2] == "failed"
        await hotspot_suggestions._run_tour_hotspot_suggestions("hotspots", tid)
        assert hotspot_suggestions.update_job_status.await_args.args[2] == "failed"
        await background._run_spatial_connect("connect", tid, uid)
        assert background.update_job_status.await_args.args[2] == "failed"
        read.assert_not_awaited()
    assert not recorder.urls and not recorder.prompts


async def test_scene_job_rejects_replaced_rendition_and_new_owner(db_session, test_user, recorder):
    tour, first, _, _ = await _tour(db_session, test_user)
    status = scene_analysis.update_job_status
    status.return_value.scene_id = first.id
    await scene_analysis._run_scene_analysis("changed", first.id, READY_C)
    assert status.await_args.args[2] == "failed"
    status.return_value.user_id = tour.user_id + 1
    await scene_analysis._run_description_generation("wrong-owner", first.id, READY_A, {})
    assert status.await_args.args[2] == "failed"
    assert not recorder.urls and not recorder.prompts
