"""``SelfHostedProvider``: build tour worlds with the GPU worker (``workers/gpu``).

| Source | Kind | Job type | Format | Provenance | Inputs |
|---|---|---|---|---|---|
| ``video`` | ``splat`` | ``video_to_world`` | ``sog`` | ``video_capture`` | ``video`` uploads |
| ``video`` | ``mesh`` | ``video_to_world`` | ``glb`` | ``video_capture`` | ``video`` uploads |
| ``floor_plan`` | ``dollhouse`` | ``floorplan_build`` | ``glb`` | ``rendered_from_plan`` | ``floor_plan`` or ``roomplan`` uploads |
| ``floor_plan`` | ``massing`` | ``floorplan_build`` | ``glb`` | ``rendered_from_plan`` | ``floor_plan`` or ``roomplan`` uploads |

``start_build`` checks the tour and the input keys, checks the GPU limits of
the params, and commits a ``pending`` ``TourWorld`` with its GPU job in one
transaction (the job reserves credits; a 402 leaves neither row). The world
row has ``job_id`` from the start, so a worker that ends the job at once still
finds the world. The job payload names the world (``params.world_id``).

When the job ends ``failed`` or ``cancelled``, ``tour_ai.jobs._on_job_terminal``
sets the world ``failed`` in the same transaction as the job status.
``cancel`` also sets the world ``failed``. Setting a world ``ready`` comes with
the first GPU job type that builds a world.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import TourNotFoundException
from app.models.enums import (
    AIJobType,
    TourUploadKind,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Tour
from app.services.compute.gpu import check_gpu_limits
from app.services.r2 import keys
from app.services.tour_ai.jobs import cancel_ai_job, enqueue_job
from app.services.tour_ai.world_providers.base import WorldBuildNotSupported, WorldBuildRequest

MAX_INPUT_KEYS = 8


@dataclass(frozen=True)
class WorldBuildPlan:
    job_type: AIJobType
    format: WorldFormat
    provenance: WorldProvenance
    input_kinds: frozenset[TourUploadKind]
    output_name: str
    output_content_type: str


_VIDEO = frozenset({TourUploadKind.video})
_PLANS = frozenset({TourUploadKind.floor_plan, TourUploadKind.roomplan})
_SPLAT = "application/octet-stream"
_GLB = "model/gltf-binary"

BUILD_PLANS: dict[tuple[str, WorldKind], WorldBuildPlan] = {
    ("video", WorldKind.splat): WorldBuildPlan(
        AIJobType.video_to_world,
        WorldFormat.sog,
        WorldProvenance.video_capture,
        _VIDEO,
        "world.sog",
        _SPLAT,
    ),
    ("video", WorldKind.mesh): WorldBuildPlan(
        AIJobType.video_to_world,
        WorldFormat.glb,
        WorldProvenance.video_capture,
        _VIDEO,
        "world.glb",
        _GLB,
    ),
    ("floor_plan", WorldKind.dollhouse): WorldBuildPlan(
        AIJobType.floorplan_build,
        WorldFormat.glb,
        WorldProvenance.rendered_from_plan,
        _PLANS,
        "world.glb",
        _GLB,
    ),
    ("floor_plan", WorldKind.massing): WorldBuildPlan(
        AIJobType.floorplan_build,
        WorldFormat.glb,
        WorldProvenance.rendered_from_plan,
        _PLANS,
        "world.glb",
        _GLB,
    ),
}


class SelfHostedProvider:
    name = "self_hosted"

    def supports(self, request: WorldBuildRequest) -> bool:
        return (request.source, request.kind) in BUILD_PLANS

    async def start_build(
        self, db: AsyncSession, request: WorldBuildRequest
    ) -> tuple[TourWorld, AIJob]:
        plan = BUILD_PLANS.get((request.source, request.kind))
        if plan is None:
            raise WorldBuildNotSupported(
                detail=f"No self-hosted build makes a {request.kind.value} world "
                f"from {request.source}.",
                details={"source": request.source, "kind": request.kind.value},
            )
        if not 1 <= len(request.input_keys) <= MAX_INPUT_KEYS:
            raise WorldBuildNotSupported(
                detail=f"A world build needs 1 to {MAX_INPUT_KEYS} input files.",
                details={"input_count": len(request.input_keys)},
            )
        tour = (
            await db.execute(
                select(Tour).where(
                    Tour.id == request.tour_id,
                    Tour.user_id == request.user_id,
                    Tour.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if tour is None:
            raise TourNotFoundException()
        tour_id, prefix = tour.id, tour.storage_prefix
        for key in request.input_keys:
            parsed = keys.parse_upload_key(key)
            if parsed is None or parsed[0] != prefix or parsed[1] not in plan.input_kinds:
                raise WorldBuildNotSupported(
                    detail="An input is not an upload of this tour of the right kind.",
                    details={
                        "key": key,
                        "allowed": sorted(kind.value for kind in plan.input_kinds),
                    },
                )
        # Limits of the params (video length, plan rooms) before any credit is reserved.
        # The dispatch checks the input sizes again with HEAD calls.
        check_gpu_limits(plan.job_type, request.params, [])

        world_id = str(uuid4())
        payload = {
            "inputs": [
                {"name": f"input-{index}", "key": key}
                for index, key in enumerate(request.input_keys)
            ],
            "outputs": [{"name": plan.output_name, "content_type": plan.output_content_type}],
            "params": {
                **request.params,
                "world_id": world_id,
                "kind": request.kind.value,
                "format": plan.format.value,
            },
        }
        # The job row is flushed first (tour_worlds.job_id is a foreign key to it).
        # A 402 rolls back and raises before the world exists.
        job = await enqueue_job(
            db,
            user_id=request.user_id,
            job_type=plan.job_type,
            tour_id=tour_id,
            payload=payload,
            commit=False,
        )
        world = TourWorld(
            id=world_id,
            tour_id=tour_id,
            kind=request.kind,
            format=plan.format,
            provenance=plan.provenance,
            status=WorldStatus.pending,
            job_id=job.id,
        )
        db.add(world)
        try:
            # One commit: no worker can see the job before its world has job_id.
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        return world, job

    async def cancel(self, db: AsyncSession, job_id: str, user_id: int) -> bool:
        """Cancel the job (and its external GPU job) and set its world ``failed``."""
        cancelled = await cancel_ai_job(db, job_id, user_id)
        if cancelled:
            await db.execute(
                update(TourWorld)
                .where(
                    TourWorld.job_id == job_id,
                    TourWorld.status.in_([WorldStatus.pending, WorldStatus.processing]),
                )
                .values(status=WorldStatus.failed)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        return cancelled
