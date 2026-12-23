"""
Floor plan CRUD service functions.

Create, read, update, delete floor plans, and update markers.
"""

import asyncio
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    NotFoundException,
    ValidationException,
)
from app.core.logging import get_logger
from app.models.enums import HotspotType, TourUploadKind
from app.models.tours import FloorPlan, Tour
from app.schemas.pagination import keyset_filter, trim_keyset_lookahead
from app.schemas.tour import FloorPlanCreate, FloorPlanMarkerIn, FloorPlanUpdate
from app.services.r2 import get_object_store, keys
from app.services.r2.service import ObjectChangedError, ObjectNotFoundError
from app.services.tour.delivery import register_generated, restore_owner_media
from app.services.tour.floorplan_layout import RoomInput, build_floor_plan_image
from app.services.tour.helpers import _ensure_tour_ownership, get_owned_live_tour
from app.services.tour.tours import get_tour
from app.utils.validators import ValidationUtils

logger = get_logger(__name__)


async def get_floor_plans_page(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    cursor_payload: dict[str, Any],
    limit: int,
    include_total: bool = False,
) -> tuple[list[FloorPlan], dict[str, Any] | None, int | None]:
    """One keyset page of a tour's floor plans, in floor_number order. total is set only with include_total."""
    await get_tour(db, tour_id, user_id, include_scenes=False)

    total: int | None = None
    if include_total:
        total = int(
            (
                await db.execute(
                    select(func.count(FloorPlan.id)).where(FloorPlan.tour_id == tour_id)
                )
            ).scalar_one()
        )
    query = select(FloorPlan).where(FloorPlan.tour_id == tour_id)
    predicate = keyset_filter(
        FloorPlan.floor_number, FloorPlan.id, cursor_payload, descending=False
    )
    if predicate is not None:
        query = query.where(predicate)
    query = query.order_by(FloorPlan.floor_number, FloorPlan.id).limit(limit + 1)

    rows = list((await db.execute(query)).scalars().all())
    items, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda plan: plan.floor_number,
        item_id=lambda plan: plan.id,
    )
    return items, next_payload, total


async def get_floor_plan(
    db: AsyncSession,
    floor_plan_id: str,
    user_id: int,
    tour_id: str | None = None,
) -> FloorPlan:
    """Get a floor plan by ID, optionally scoped to a specific tour."""
    query = select(FloorPlan).where(FloorPlan.id == floor_plan_id)
    if tour_id is not None:
        query = query.where(FloorPlan.tour_id == tour_id)
    result = await db.execute(query)
    floor_plan = result.scalar_one_or_none()

    if not floor_plan:
        raise NotFoundException(detail="Floor plan not found")

    # Verify tour ownership
    tour = await get_tour(db, floor_plan.tour_id, user_id, include_scenes=False)
    _ensure_tour_ownership(tour, user_id, "access floor plans in")

    return floor_plan


async def _read_plan(db: AsyncSession, tid: str, uid: int, value: str) -> tuple[str, bytes] | None:
    """Validate the private upload before taking any write locks."""
    if not value.startswith("r2://"):
        return None
    from app.services.tour_ai.parse_plan import clean_image
    from app.services.tour_media.uploads import require_stored_upload

    source = await get_owned_live_tour(db, tid, uid)
    store = get_object_store()
    key = value[5:]
    info = await require_stored_upload(store, source, key, TourUploadKind.floor_plan)
    if not info.etag or info.etag.startswith("W/") or not source.storage_prefix:
        raise ConflictException("Upload the floor plan again to confirm its version.")
    if info.size_bytes > 16 * 1024**2:
        raise ValidationException("Use a floor plan image up to 16 MiB.")
    try:
        raw = await store.get_bytes(
            store.private_bucket, key, max_bytes=16 * 1024**2, if_match=info.etag
        )
        clean = await asyncio.to_thread(clean_image, raw, info.content_type or "")
    except (ObjectChangedError, ObjectNotFoundError) as exc:
        raise ConflictException("The floor plan changed. Upload it again.") from exc
    except ValueError as exc:
        raise ValidationException("Use a valid JPEG, PNG or WebP floor plan.") from exc
    return source.storage_prefix, clean


async def _attach_plan(
    db: AsyncSession, tour: Tour, source: tuple[str, bytes], *, schematic: bool = False
) -> str:
    """Save a fresh private delivery raster outside the presigned upload path.

    The owner-scoped tour lock serializes this final put with owner deletion.
    A retry or a later PUT to the ticket cannot replace the approved pixels.
    """
    # The earlier unlocked source lookup can leave a stale identity-map
    # entry. Merge only after reading the manifest under the tour lock.
    await db.refresh(tour, attribute_names=["storage_prefix", "generated_media"])
    prefix, clean = source
    if prefix != tour.storage_prefix:
        raise ConflictException("The tour changed. Refresh it and upload the plan again.")
    store = get_object_store()
    name, mime = ("floor-plan.png", "image/png") if schematic else ("floor-plan.jpg", "image/jpeg")
    key = keys.job_key(prefix, uuid4().hex, name)
    await store.put_bytes(store.private_bucket, key, clean, content_type=mime)
    url = register_generated(tour, key)
    # invalidate_media reloads the row with populate_existing, even in a no-autoflush session.
    await db.flush([tour])
    return url


async def _locked_plan(db: AsyncSession, plan: FloorPlan, user_id: int) -> Tour:
    tour = await get_owned_live_tour(db, plan.tour_id, user_id, lock=True)
    current = await db.scalar(
        select(FloorPlan)
        .where(FloorPlan.tour_id == tour.id, FloorPlan.id == plan.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if current is None:
        raise NotFoundException(detail="Floor plan not found")
    return tour


async def create_floor_plan(
    db: AsyncSession, tour_id: str, user_id: int, data: FloorPlanCreate
) -> FloorPlan:
    """Create a new floor plan for a tour."""
    source = await _read_plan(db, tour_id, user_id, data.image_url)
    tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)

    # Convert markers to list of dicts
    markers_data = [m.model_dump() for m in data.markers] if data.markers else []

    restore_owner_media(tour_id, {"image_url": data.image_url})
    image_url = await _attach_plan(db, tour, source) if source else data.image_url
    if not ValidationUtils.is_absolute_url(image_url):
        logger.warning("Non-absolute floor plan image URL provided: %s", image_url)

    floor_plan = FloorPlan(
        id=str(uuid4()),
        tour_id=tour_id,
        name=data.name,
        image_url=image_url,
        floor_number=data.floor_number,
        markers=markers_data,
    )

    from app.services.tour.publication import invalidate_media

    await invalidate_media(db, tour_id)
    db.add(floor_plan)
    await db.commit()
    await db.refresh(floor_plan)

    logger.info("Floor plan created: %s in tour %s", floor_plan.id, tour_id)
    return floor_plan


async def update_floor_plan(
    db: AsyncSession,
    floor_plan_id: str,
    user_id: int,
    data: FloorPlanUpdate,
    tour_id: str | None = None,
) -> FloorPlan:
    """Update a floor plan."""
    floor_plan = await get_floor_plan(db, floor_plan_id, user_id, tour_id=tour_id)

    update_data = data.model_dump(exclude_unset=True)
    source = await _read_plan(db, floor_plan.tour_id, user_id, update_data.get("image_url", ""))
    tour = await _locked_plan(db, floor_plan, user_id)
    if "image_url" in update_data:
        from app.services.tour.publication import invalidate_media

        if source:
            update_data["image_url"] = await _attach_plan(db, tour, source)
        restore_owner_media(floor_plan.tour_id, update_data, {"image_url": floor_plan.image_url})
        if update_data["image_url"] != floor_plan.image_url:
            await invalidate_media(db, floor_plan.tour_id)
    for field, value in update_data.items():
        if (
            field == "image_url"
            and value is not None
            and not ValidationUtils.is_absolute_url(value)
        ):
            logger.warning("Non-absolute floor plan image URL provided: %s", value)
        if field == "markers" and value is not None:
            # Convert markers to list of dicts
            value = [m if isinstance(m, dict) else m.model_dump() for m in value]
        setattr(floor_plan, field, value)

    await db.commit()
    await db.refresh(floor_plan)

    logger.info("Floor plan updated: %s", floor_plan_id)
    return floor_plan


async def update_floor_plan_markers(
    db: AsyncSession,
    floor_plan_id: str,
    user_id: int,
    markers: list[dict],
    tour_id: str | None = None,
) -> FloorPlan:
    """Update only the markers of a floor plan."""
    floor_plan = await get_floor_plan(db, floor_plan_id, user_id, tour_id=tour_id)

    await _locked_plan(db, floor_plan, user_id)
    floor_plan.markers = markers
    await db.commit()
    await db.refresh(floor_plan)

    logger.info("Floor plan markers updated: %s", floor_plan_id)
    return floor_plan


async def delete_floor_plan(
    db: AsyncSession,
    floor_plan_id: str,
    user_id: int,
    tour_id: str | None = None,
) -> bool:
    """Delete a floor plan."""
    floor_plan = await get_floor_plan(db, floor_plan_id, user_id, tour_id=tour_id)

    from app.services.tour.publication import invalidate_media

    await _locked_plan(db, floor_plan, user_id)
    await invalidate_media(db, floor_plan.tour_id)
    await db.delete(floor_plan)
    await db.commit()

    logger.info("Floor plan deleted: %s", floor_plan_id)
    return True


GENERATED_FLOOR_PLAN_NAME = "Estimated layout (AI)"


def _schematic_input(tour: Tour) -> tuple[list[RoomInput], list[tuple[str, str]], str | None, str]:
    scenes = sorted(tour.scenes or [], key=lambda s: s.order_index)
    if len(scenes) < 2:
        raise BadRequestException(
            detail="A floor plan needs at least two scenes. Add panoramas or rooms first."
        )

    scene_ids = {s.id for s in scenes}
    rooms = [
        RoomInput(
            scene_id=s.id,
            title=s.title or f"Scene {index + 1}",
            room_type=(s.scene_metadata or {}).get("room_type"),
            order_index=s.order_index if s.order_index is not None else index,
        )
        for index, s in enumerate(scenes)
    ]
    edges: list[tuple[str, str]] = []
    for s in scenes:
        for hotspot in s.hotspots or []:
            target = hotspot.target_scene_id
            if (
                hotspot.type == HotspotType.navigation
                and hotspot.is_active
                and target is not None
                and target in scene_ids
                and target != s.id
            ):
                edges.append((s.id, target))

    start_scene_id = (tour.settings or {}).get("initial_scene_id")

    return rooms, sorted(edges), start_scene_id, tour.title


async def generate_floor_plan(db: AsyncSession, tour_id: str, user_id: int) -> FloorPlan:
    """Build a schematic floor plan from the tour's analyzed scenes and doorway links.

    Deterministic and instant: room types and navigation hotspots already exist,
    so no AI call happens here. Re-running replaces the previous generated
    plan's image and markers instead of creating a duplicate row.
    """
    tour = await get_tour(db, tour_id, user_id, include_scenes=True)
    _ensure_tour_ownership(tour, user_id, "generate floor plans for")

    source = _schematic_input(tour)
    png_bytes, markers = await asyncio.to_thread(build_floor_plan_image, *source)

    # Check the exact scene graph after rendering. Hold the live owner lock
    # through the lookup and save, so concurrent retries replace one plan.
    current = await get_tour(db, tour_id, user_id, include_scenes=True, lock=True)
    _ensure_tour_ownership(current, user_id, "generate floor plans for")
    if _schematic_input(current) != source:
        raise ConflictException("The layout changed. Generate the floor plan again.")
    prefix = await keys.ensure_tour_storage_prefix(db, current)
    image_url = await _attach_plan(db, current, (prefix, png_bytes), schematic=True)
    marker_models = [FloorPlanMarkerIn(**marker) for marker in markers]

    existing = (
        (
            await db.execute(
                select(FloorPlan).where(
                    FloorPlan.tour_id == tour_id,
                    FloorPlan.name == GENERATED_FLOOR_PLAN_NAME,
                )
            )
        )
        .scalars()
        .first()
    )

    if existing is not None:
        return await update_floor_plan(
            db,
            floor_plan_id=existing.id,
            user_id=user_id,
            data=FloorPlanUpdate(image_url=image_url, markers=marker_models),
            tour_id=tour_id,
        )

    highest_floor = (
        await db.execute(
            select(func.max(FloorPlan.floor_number)).where(FloorPlan.tour_id == tour_id)
        )
    ).scalar() or 0

    return await create_floor_plan(
        db,
        tour_id=tour_id,
        user_id=user_id,
        data=FloorPlanCreate(
            name=GENERATED_FLOOR_PLAN_NAME,
            image_url=image_url,
            floor_number=max(1, highest_floor + 1),
            markers=marker_models,
        ),
    )
