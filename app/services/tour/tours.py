"""
Tour CRUD service functions.

Create, read, update, delete, publish, unpublish, and duplicate tours.
Status changes go through publish, unpublish and delete only.
"""

from __future__ import annotations

import secrets
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    BadRequestException,
    TourNotFoundException,
    TourUnderModerationError,
    client_input_error,
)
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.enums import AIJobType, TourStatus, TourVisibility, WorldStatus
from app.models.tour_v2 import TourWorld
from app.models.tours import FloorPlan, Hotspot, Scene, Tour
from app.schemas.pagination import keyset_filter, keyset_payload, keyset_sort_value
from app.schemas.tour import (
    PublicScene,
    PublicTourWithScenes,
    PublicTourWorld,
    TourCreate,
    TourSettings,
    TourUpdate,
    TourWithScenes,
)
from app.schemas.tour import Scene as SceneSchema
from app.schemas.tour import TourWorld as TourWorldSchema
from app.schemas.tour_geo import PublicTourLocation
from app.services.tour import delivery
from app.services.tour.helpers import (
    _ensure_tour_ownership,
    drop_keys,
    ensure_property_link_allowed,
    get_owned_live_tour,
    merge_json,
)
from app.services.tour.locations import copy_owner_location, get_tour_location, public_location
from app.services.tour.moderation import is_publicly_visible
from app.services.tour.publication import sync_gallery
from app.services.tour.request_keys import identify_request
from app.services.tour.worlds import list_tour_worlds, ready_world_exists
from app.services.tour_ai.jobs import enqueue_job
from app.services.tour_media.copies import queue_copy
from app.utils.geo import contains_text

logger = get_logger(__name__)

# Unambiguous lowercase alphabet for short share codes (no 0/o/1/l/i).
_SHORT_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
_SHORT_CODE_LENGTH = 6
_SHORT_CODE_MAX_ATTEMPTS = 5


async def generate_short_code(db: AsyncSession) -> str:
    """Generate a unique 6-char short share code for a tour.

    Retries up to 5 times on collision (checked via SELECT; the partial
    unique index on tours.short_code is the hard guarantee).
    """
    for _ in range(_SHORT_CODE_MAX_ATTEMPTS):
        code = "".join(secrets.choice(_SHORT_ALPHABET) for _ in range(_SHORT_CODE_LENGTH))
        exists = (
            await db.execute(select(Tour.id).where(Tour.short_code == code))
        ).scalar_one_or_none()
        if exists is None:
            return code
    raise RuntimeError("Could not generate a unique tour short code after 5 attempts")


def _tour_row(tour: Tour, scene_count: int) -> dict[str, Any]:
    """Row dict for a list item. Keeps list and detail responses on the same fields."""
    return {
        "id": tour.id,
        "user_id": tour.user_id,
        "property_id": tour.property_id,
        "title": tour.title,
        "description": tour.description,
        "status": tour.status,
        "is_public": tour.is_public,
        "visibility": tour.visibility,
        "short_code": tour.short_code,
        "is_featured": tour.is_featured,
        "view_count": tour.view_count,
        "like_count": tour.like_count,
        "share_count": tour.share_count,
        "settings": tour.settings,
        "thumbnail_url": delivery.owner_cover(tour),
        "published_at": tour.published_at,
        "media_release_ready": tour.media_release_ready,
        "archived_at": tour.archived_at,
        "created_at": tour.created_at,
        "updated_at": tour.updated_at,
        "deleted_at": tour.deleted_at,
        "scene_count": scene_count,
        "source_mode": tour.source_mode,
        "moderation_status": tour.moderation_status,
        "moderation_note": tour.moderation_note,
    }


async def get_tours(
    db: AsyncSession,
    user_id: int,
    cursor_payload: dict,
    limit: int = 20,
    with_total: bool = False,
    status_filter: TourStatus | None = None,
    search: str | None = None,
) -> tuple[list[dict[str, Any]], dict | None, int | None]:
    """Get cursor-paginated list of tours for a user."""
    stmt = select(Tour).where(and_(Tour.user_id == user_id, Tour.deleted_at.is_(None)))

    if status_filter is not None:
        stmt = stmt.where(Tour.status == status_filter)

    if search:
        stmt = stmt.where(
            or_(contains_text(Tour.title, search), contains_text(Tour.description, search))
        )

    count_total = None
    if with_total:
        count_total = (
            await db.execute(select(func.count()).select_from(stmt.subquery()))
        ).scalar_one()

    predicate = keyset_filter(Tour.created_at, Tour.id, cursor_payload, descending=True)
    if predicate is not None:
        stmt = stmt.where(predicate)

    scene_counts = (
        select(
            Scene.tour_id.label("tour_id"),
            func.count(Scene.id).label("scene_count"),
        )
        .group_by(Scene.tour_id)
        .subquery()
    )

    stmt = (
        stmt.outerjoin(scene_counts, scene_counts.c.tour_id == Tour.id)
        .add_columns(func.coalesce(scene_counts.c.scene_count, 0).label("scene_count"))
        .order_by(Tour.created_at.desc(), Tour.id.desc())
        .limit(limit + 1)
    )

    rows = (await db.execute(stmt)).all()

    next_payload = None
    if len(rows) > limit:
        rows = rows[:limit]
        last_tour, _ = rows[-1]
        next_payload = keyset_payload(keyset_sort_value(last_tour.created_at), last_tour.id)

    tours = [_tour_row(tour, int(scene_count or 0)) for tour, scene_count in rows]
    return tours, next_payload, count_total


async def get_tour(
    db: AsyncSession,
    tour_id: str,
    user_id: int | None = None,
    include_scenes: bool = True,
    *,
    lock: bool = False,
    refresh: bool = False,
) -> Tour:
    """Get a single tour by ID. With include_scenes, loads scenes, hotspots and floor plans.

    The owner always gets the tour. Any other caller (or no caller) gets it only
    when it is published, not private, and not flagged or rejected by moderation
    (``is_publicly_visible``). Otherwise 404.
    """
    query = select(Tour).where(and_(Tour.id == tour_id, Tour.deleted_at.is_(None)))

    if lock:
        query = query.with_for_update()
    if lock or refresh:
        query = query.execution_options(populate_existing=True)
    if include_scenes:
        query = query.options(
            selectinload(Tour.scenes).selectinload(Scene.hotspots),
            selectinload(Tour.floor_plans),
        )

    result = await db.execute(query)
    tour = result.scalar_one_or_none()

    if not tour:
        raise TourNotFoundException()

    is_owner = user_id is not None and tour.user_id == user_id
    is_publicly_accessible = (
        tour.status == TourStatus.published
        and tour.visibility != TourVisibility.private
        and is_publicly_visible(tour)
    )

    # A tour the caller cannot see is 404, whether or not it exists (no existence leak).
    if not is_owner and not is_publicly_accessible:
        raise TourNotFoundException()

    return tour


def active_hotspots_only(scene: PublicScene) -> PublicScene:
    """A public scene with only its active hotspots. Viewers do not get inactive hotspots."""
    return scene.model_copy(update={"hotspots": [h for h in scene.hotspots if h.is_active]})


def scene_for_non_owner(scene: SceneSchema) -> SceneSchema:
    """Use the public allowlist, then restore the nullable fields of the signed-in route."""
    public = PublicScene.model_validate(scene.model_dump())
    return SceneSchema.model_validate(active_hotspots_only(public).model_dump())


def public_tour_view(
    tour: Tour, worlds: Sequence[TourWorld] = (), *, location: PublicTourLocation | None = None
) -> PublicTourWithScenes:
    """The viewer shape of a tour: no user_id, and ready scenes with active hotspots only.

    A scene is ready when its image_url is not empty. A scene from an uploaded
    original has no image until its pano_derive job ends, so viewers do not get
    it. scene_count counts the ready scenes, and an initial_scene_id that names
    a scene that is not ready becomes null (viewers then start at main_scene_id).
    Of ``worlds``, only the ready ones are kept, without job_id.
    """
    view = PublicTourWithScenes.model_validate(tour)
    scenes = [active_hotspots_only(s) for s in view.scenes if s.image_url]
    update: dict[str, Any] = {
        "scenes": scenes,
        "scene_count": len(scenes),
        "location": location,
        "worlds": [
            PublicTourWorld.model_validate(w) for w in worlds if w.status == WorldStatus.ready
        ],
    }
    initial = view.settings.initial_scene_id if view.settings else None
    if view.settings is not None and initial and initial not in {s.id for s in scenes}:
        update["settings"] = view.settings.model_copy(update={"initial_scene_id": None})
    return view.model_copy(update=update)


async def tour_detail_view(
    db: AsyncSession, tour: Tour, viewer_id: int | None
) -> TourWithScenes | PublicTourWithScenes:
    """The detail shape of a loaded tour (scenes loaded) for one caller.

    The owner gets ``TourWithScenes`` with every world. Any other caller gets
    ``public_tour_view`` with the ready worlds. Tour has no ORM relationship to
    tour_worlds, so the worlds come from one explicit query.
    """
    if viewer_id is not None and tour.user_id == viewer_id:
        worlds = await list_tour_worlds(db, tour.id)
        view = TourWithScenes.model_validate(tour)
        owner_view = view.model_copy(
            update={
                "worlds": [TourWorldSchema.model_validate(w) for w in worlds],
                "location": await get_tour_location(db, tour.id, viewer_id),
            }
        )
        if tour.generated_media or delivery.settings.TOUR_MEDIA_ORIGIN_LOCKED:
            return delivery.projection(
                owner_view,
                delivery.preview_base(tour, "owner"),
                await delivery.snapshot(db, tour, partial=True),
                owner=True,
            )
        return owner_view
    public_view = public_tour_view(
        tour,
        await list_tour_worlds(db, tour.id, ready_only=True),
        location=await public_location(db, tour.id),
    )
    public_view.plan_models = await delivery.public_plans(db, tour, public_view)
    return delivery.for_public(tour, public_view)


def _apply_publish_state(tour: Tour) -> None:
    """Set the publish fields. An unlisted tour stays unlisted. Any other tour becomes public."""
    tour.status = TourStatus.published
    tour.release_generation = str(uuid4())
    tour.published_at = utc_now()
    keeps_unlisted = tour.visibility == TourVisibility.unlisted
    _set_visibility(tour, TourVisibility.unlisted if keeps_unlisted else TourVisibility.public)


def _visibility_columns(visibility: TourVisibility) -> dict[str, Any]:
    """The visibility column and the legacy is_public flag. They must always agree."""
    return {"visibility": visibility, "is_public": visibility == TourVisibility.public}


def _set_visibility(tour: Tour, visibility: TourVisibility) -> None:
    for field, value in _visibility_columns(visibility).items():
        setattr(tour, field, value)


def _stored_settings(settings: TourSettings | None) -> dict[str, Any] | None:
    """Settings as stored in tours.settings: typed, with None fields left out."""
    return settings.model_dump(exclude_none=True) if settings is not None else None


async def create_tour(
    db: AsyncSession,
    user_id: int,
    data: TourCreate,
    *,
    is_admin: bool = False,
    idempotency_key: str | None = None,
) -> Tour:
    """Create a new tour as a draft. A property_id must name a property the caller owns.

    The tour gets no storage prefix here. The first upload ticket sets it
    (``ensure_tour_storage_prefix``), so a tour that never uses R2 has none.
    """
    identity = await identify_request(db, user_id, "tours.create", idempotency_key, data)
    if identity.resource_id is not None:
        await get_owned_live_tour(db, identity.resource_id, user_id, lock=True)
        return await get_tour(db, identity.resource_id, user_id, include_scenes=True)
    if data.property_id is not None:
        await ensure_property_link_allowed(db, data.property_id, user_id, is_admin)
    delivery.restore_owner_media("", _stored_settings(data.settings))
    visibility = data.visibility or TourVisibility.private

    tour = Tour(
        id=str(uuid4()),
        user_id=user_id,
        title=data.title,
        description=data.description,
        status=TourStatus.draft,
        **_visibility_columns(visibility),
        settings=_stored_settings(data.settings),
        property_id=data.property_id,
        source_mode=data.source_mode,
    )

    identity.bind(db, tour.id)
    db.add(tour)
    await db.commit()

    logger.info("Tour created: %s by user %s", tour.id, user_id)
    return await get_tour(db=db, tour_id=tour.id, user_id=user_id, include_scenes=True)


async def update_tour(
    db: AsyncSession, tour_id: str, user_id: int, data: TourUpdate, *, is_admin: bool = False
) -> Tour:
    """Update a tour. Only the fields the client sent change. Settings are deep-merged.

    A property_id must name a property the caller owns. An explicit null unlinks the tour.
    """
    tour = await get_tour(db, tour_id, user_id, include_scenes=False, lock=True)
    _ensure_tour_ownership(tour, user_id, "update")
    if data.property_id is not None and data.property_id != tour.property_id:
        await ensure_property_link_allowed(db, data.property_id, user_id, is_admin)

    old_id = tour.property_id
    update_data = data.model_dump(exclude_unset=True)
    existing = {"settings": tour.settings, "thumbnail_url": tour.thumbnail_url}
    delivery.restore_owner_media(tour.id, update_data, existing)
    if delivery.media_values(existing) != delivery.media_values(merge_json(existing, update_data)):
        from app.services.tour.publication import invalidate_media

        await invalidate_media(db, tour.id)
    settings_patch = update_data.pop("settings", None)

    # Handle visibility/is_public sync for backward compatibility
    if "visibility" in update_data:
        update_data.update(_visibility_columns(update_data["visibility"]))
    elif "is_public" in update_data:
        update_data["visibility"] = (
            TourVisibility.public if update_data["is_public"] else TourVisibility.private
        )

    for field, value in update_data.items():
        setattr(tour, field, value)

    if "settings" in data.model_fields_set:
        if data.settings is None:
            tour.settings = None
        else:
            patch = settings_patch or {}
            merged = merge_json(drop_keys(tour.settings, set(TourSettings.model_fields)), patch)
            try:
                tour.settings = TourSettings.model_validate(merged).model_dump(exclude_none=True)
            except ValidationError as exc:
                raise client_input_error(exc, "body", "settings") from exc

    if {"property_id", "visibility", "is_public"} & data.model_fields_set:
        await sync_gallery(
            db, tour, old_id, relink="property_id" in data.model_fields_set, allow_admin=is_admin
        )
    await db.commit()

    logger.info("Tour updated: %s", tour_id)
    return await get_tour(db=db, tour_id=tour_id, user_id=user_id, include_scenes=True)


async def delete_tour(db: AsyncSession, tour_id: str, user_id: int) -> bool:
    """Soft delete a tour and queue the purge of its media (DPDP).

    The ``tour_media_purge`` job (no credits) deletes the tour's R2 objects and
    its Cloudinary folder in the worker. ``enqueue_job`` commits the delete and
    the job together, so a deleted tour always has its purge job.
    """
    tour = await get_tour(db, tour_id, user_id, include_scenes=False, lock=True)
    _ensure_tour_ownership(tour, user_id, "delete")

    archived_at = utc_now()
    tour.archived_at = archived_at
    tour.deleted_at = archived_at
    tour.status = TourStatus.archived
    if hasattr(tour, "release_generation"):
        from app.services.tour.sharing import erase_links

        await erase_links(db, tour.id)
    tour.release_generation = None
    tour.release_manifest = None
    await sync_gallery(db, tour)
    await enqueue_job(
        db,
        user_id=tour.user_id,
        job_type=AIJobType.tour_media_purge,
        tour_id=tour.id,
        payload={"tour_id": tour.id, "storage_prefix": tour.storage_prefix},
        charge=False,
    )

    logger.info("Tour deleted: %s", tour_id)
    return True


async def publish_tour(db: AsyncSession, tour_id: str, user_id: int) -> Tour:
    """Publish a tour. An unlisted tour stays unlisted. Any other tour becomes public.

    The tour needs at least one ready scene (image_url not empty) or one ready
    world. Otherwise 400. A scene from an uploaded original is not ready until
    its pano_derive job ends.
    """
    tour = await get_tour(db, tour_id, user_id, include_scenes=True, lock=True)
    _ensure_tour_ownership(tour, user_id, "publish")

    # Ready scenes first: the world query runs only for a tour without one.
    has_ready_scene = any(scene.image_url for scene in tour.scenes or [])
    if not has_ready_scene and not await ready_world_exists(db, tour.id):
        raise BadRequestException(
            detail="Cannot publish a tour without a scene or a ready 3D world"
        )

    if (
        tour.release_generation
        and tour.status == TourStatus.published
        and is_publicly_visible(tour)
    ):
        return tour
    tour, manifest = await delivery.review(db, tour)
    tour.release_manifest = manifest
    _apply_publish_state(tour)

    # Assign a short share code on first publish; never cleared on unpublish
    # so existing /v/{code} links keep working after a republish.
    if not tour.short_code:
        tour.short_code = await generate_short_code(db)
    try:
        await sync_gallery(db, tour, promote=True)
        await db.commit()
    except IntegrityError:
        # Race on short_code unique index: regenerate once and retry.
        await db.rollback()
        tour = await get_tour(db, tour_id, user_id, include_scenes=True, lock=True)
        tour, manifest = await delivery.review(db, tour)
        tour.release_manifest = manifest
        _apply_publish_state(tour)
        tour.short_code = await generate_short_code(db)
        await sync_gallery(db, tour, promote=True)
        await db.commit()

    logger.info("Tour published: %s", tour_id)
    return await get_tour(db=db, tour_id=tour_id, user_id=user_id, include_scenes=True)


async def unpublish_tour(db: AsyncSession, tour_id: str, user_id: int) -> Tour:
    """Unpublish a tour (set to draft). An unlisted tour stays unlisted; any other becomes private."""
    tour = await get_tour(db, tour_id, user_id, include_scenes=False, lock=True)
    _ensure_tour_ownership(tour, user_id, "unpublish")

    tour.status = TourStatus.draft
    tour.release_generation = None
    tour.release_manifest = None
    keeps_unlisted = tour.visibility == TourVisibility.unlisted
    _set_visibility(tour, TourVisibility.unlisted if keeps_unlisted else TourVisibility.private)

    await sync_gallery(db, tour)
    await db.commit()

    logger.info("Tour unpublished: %s", tour_id)
    return await get_tour(db=db, tour_id=tour_id, user_id=user_id, include_scenes=True)


async def duplicate_tour(db: AsyncSession, tour_id: str, user_id: int) -> Tour:
    """Duplicate a tour with its scenes, hotspots and floor plans.

    The copy keeps the tours v2 scene and hotspot fields (provenance, assets, position,
    auto_source). It does not copy storage_prefix (the copy gets its own prefix on first
    upload) or the moderation state (the copy starts at none).

    A tour that moderation flagged or rejected gives 409 ``TOUR_UNDER_MODERATION``.
    Otherwise a copy with moderation none would publish the hidden content again.
    """
    original = await get_tour(db, tour_id, user_id, include_scenes=True)
    _ensure_tour_ownership(original, user_id, "duplicate")
    # Lock the source row until the copy commits. A delete of the source then
    # waits, so its media purge sees the copy's references; a delete that
    # committed first gives 404 here.
    await get_owned_live_tour(db, tour_id, user_id, lock=True)
    # The lock query does not refresh the loaded object; read the moderation
    # state of the locked row, so a flag that came first is seen.
    original = (
        await db.execute(
            select(Tour)
            .where(Tour.id == tour_id)
            .options(
                selectinload(Tour.scenes).selectinload(Scene.hotspots),
                selectinload(Tour.floor_plans),
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if not is_publicly_visible(original):
        status = getattr(original.moderation_status, "value", original.moderation_status)
        raise TourUnderModerationError(details={"moderation_status": status})

    # Resolve every navigation target against the same locked set of scenes.
    # A stale starting scene falls back to the copy's first scene.
    scene_id_map = {scene.id: str(uuid4()) for scene in original.scenes or []}
    settings = dict(original.settings) if isinstance(original.settings, dict) else None
    if settings and "initial_scene_id" in settings:
        initial = settings["initial_scene_id"]
        settings["initial_scene_id"] = (
            scene_id_map.get(initial) if isinstance(initial, str) else None
        )

    new_tour = Tour(
        id=str(uuid4()),
        user_id=user_id,
        title=f"{original.title} (Copy)",
        description=original.description,
        status=TourStatus.draft,
        **_visibility_columns(original.visibility),
        settings=settings,
        thumbnail_url=original.thumbnail_url,
        source_mode=original.source_mode,
        generated_media=original.generated_media,
    )
    db.add(new_tour)

    unfinished: list[tuple[Scene, Scene]] = []

    for scene in original.scenes or []:
        target = Scene(
            id=scene_id_map[scene.id],
            tour_id=new_tour.id,
            title=scene.title,
            description=scene.description,
            image_url=scene.image_url,
            thumbnail_url=scene.thumbnail_url,
            vr_url=scene.vr_url,
            order_index=scene.order_index,
            scene_metadata=scene.scene_metadata,
            is_processed=scene.is_processed,
            position_m=scene.position_m,
            heading_deg=scene.heading_deg,
            floor_index=scene.floor_index,
            room_key=scene.room_key,
            assets=scene.assets,
            provenance=scene.provenance,
            capture_meta=scene.capture_meta,
        )
        db.add(target)
        if not scene.image_url:
            unfinished.append((scene, target))

    await db.flush()
    await copy_owner_location(db, original.id, new_tour.id)
    for source, target in unfinished:
        await queue_copy(db, source, target, original, new_tour)

    for scene in original.scenes or []:
        for hotspot in scene.hotspots or []:
            db.add(
                Hotspot(
                    id=str(uuid4()),
                    scene_id=scene_id_map[scene.id],
                    type=hotspot.type,
                    position=hotspot.position,
                    target_scene_id=scene_id_map.get(hotspot.target_scene_id or ""),
                    title=hotspot.title,
                    description=hotspot.description,
                    icon=hotspot.icon,
                    icon_name=hotspot.icon_name,
                    icon_color=hotspot.icon_color,
                    icon_size=hotspot.icon_size,
                    content=hotspot.content,
                    custom_data=hotspot.custom_data,
                    order_index=hotspot.order_index,
                    is_active=hotspot.is_active,
                    auto_source=hotspot.auto_source,
                )
            )

    for plan in original.floor_plans or []:
        db.add(
            FloorPlan(
                id=str(uuid4()),
                tour_id=new_tour.id,
                name=plan.name,
                image_url=plan.image_url,
                floor_number=plan.floor_number,
                markers=[
                    {**marker, "scene_id": scene_id_map[marker["scene_id"]]}
                    for marker in plan.markers or []
                    if isinstance(marker, dict)
                    and isinstance(marker.get("scene_id"), str)
                    and marker["scene_id"] in scene_id_map
                ],
            )
        )

    await db.commit()

    return await get_tour(db, new_tour.id, user_id, include_scenes=True)


__all__: list[str] = [
    "public_tour_view",
    "scene_for_non_owner",
    "tour_detail_view",
    "create_tour",
    "delete_tour",
    "duplicate_tour",
    "generate_short_code",
    "get_tour",
    "get_tours",
    "publish_tour",
    "unpublish_tour",
    "update_tour",
]
