"""
Scene CRUD service functions.

Create, read, update, delete, reorder scenes, and schedule
background image processing.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import case, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    BadRequestException,
    ForbiddenException,
    SceneNotFoundException,
    client_input_error,
)
from app.core.logging import get_logger
from app.models.tours import Hotspot, Scene, Tour
from app.schemas.pagination import (
    keyset_filter,
    trim_keyset_lookahead,
)
from app.schemas.tour import SceneCreate, SceneMetadata, SceneUpdate
from app.services.tour.delivery import restore_owner_media
from app.services.tour.helpers import (
    _ensure_scene_ownership,
    _ensure_tour_ownership,
    _register_scene_processing_task,
    _scene_processing_tasks,
    drop_keys,
    get_owned_live_tour,
    merge_json,
)
from app.services.tour.publication import invalidate_media
from app.services.tour.tours import get_tour
from app.utils.validators import ValidationUtils

logger = get_logger(__name__)


async def get_scenes(db: AsyncSession, tour_id: str, user_id: int | None = None) -> list[Scene]:
    """Get all scenes for a tour."""
    # Verify tour access
    await get_tour(db, tour_id, user_id, include_scenes=False)

    query = (
        select(Scene)
        .where(Scene.tour_id == tour_id)
        .options(selectinload(Scene.hotspots))
        .order_by(Scene.order_index)
    )

    result = await db.execute(query)
    return list(result.scalars().all())


async def get_scenes_page(
    db: AsyncSession,
    tour_id: str,
    user_id: int | None,
    cursor_payload: dict[str, Any],
    limit: int,
    include_total: bool = False,
) -> tuple[list[Scene], dict[str, Any] | None, int | None]:
    """One keyset page of a tour's scenes, in order_index order. total is set only with include_total.

    A caller who is not the owner (or no caller) gets only ready scenes
    (image_url not empty), in the page and in total.
    """
    tour = await get_tour(db, tour_id, user_id, include_scenes=False)

    conditions = [Scene.tour_id == tour_id]
    if user_id is None or tour.user_id != user_id:
        conditions.append(Scene.image_url != "")
    total: int | None = None
    if include_total:
        total = int(
            (await db.execute(select(func.count(Scene.id)).where(*conditions))).scalar_one()
        )
    query = select(Scene).where(*conditions)
    predicate = keyset_filter(Scene.order_index, Scene.id, cursor_payload, descending=False)
    if predicate is not None:
        query = query.where(predicate)
    query = (
        query.options(selectinload(Scene.hotspots))
        .order_by(Scene.order_index, Scene.id)
        .limit(limit + 1)
    )

    rows = list((await db.execute(query)).scalars().all())
    items, next_payload = trim_keyset_lookahead(
        rows,
        limit=limit,
        sort_value=lambda scene: scene.order_index,
        item_id=lambda scene: scene.id,
    )
    return items, next_payload, total


async def get_scene(db: AsyncSession, scene_id: str, user_id: int | None = None) -> Scene:
    """Get a single scene by ID."""
    query = (
        select(Scene)
        .where(Scene.id == scene_id)
        .options(selectinload(Scene.hotspots), selectinload(Scene.tour))
    )

    result = await db.execute(query)
    scene = result.scalar_one_or_none()

    if not scene:
        raise SceneNotFoundException()

    if user_id is not None and scene.tour.user_id != user_id:
        raise ForbiddenException(detail="You don't have access to this scene")

    return scene


async def create_scene(db: AsyncSession, tour_id: str, user_id: int, data: SceneCreate) -> Scene:
    """Create a new scene in a tour."""
    tour = await get_tour(db, tour_id, user_id, include_scenes=False)
    _ensure_tour_ownership(tour, user_id, "add scenes to")
    await get_owned_live_tour(db, tour.id, user_id, lock=True)

    # Get max order_index
    max_order_query = select(func.max(Scene.order_index)).where(Scene.tour_id == tour_id)
    result = await db.execute(max_order_query)
    max_order = result.scalar()
    max_order = -1 if max_order is None else max_order  # 0 is a real order, not "empty"

    restore_owner_media(tour_id, {"image_url": data.image_url, "thumbnail_url": data.thumbnail_url})
    image_url = data.image_url
    thumbnail_url = data.thumbnail_url

    if image_url and not ValidationUtils.is_absolute_url(image_url):
        logger.warning("Non-absolute image_url for scene in tour %s: %s", tour_id, image_url)
    if thumbnail_url and not ValidationUtils.is_absolute_url(thumbnail_url):
        logger.warning(
            "Non-absolute thumbnail_url for scene in tour %s: %s", tour_id, thumbnail_url
        )

    scene = Scene(
        id=str(uuid4()),
        tour_id=tour_id,
        title=data.title,
        description=data.description,
        image_url=image_url,
        thumbnail_url=thumbnail_url,
        order_index=max_order + 1,  # server-owned: the new scene goes last
        scene_metadata=data.scene_metadata.model_dump(exclude_none=True)
        if data.scene_metadata
        else None,
        is_processed=False,  # Will be set to True after background processing
        position_m=data.position_m.model_dump() if data.position_m else None,
        heading_deg=data.heading_deg,
        floor_index=data.floor_index,
        room_key=data.room_key,
        provenance=data.provenance,
        capture_meta=data.capture_meta,
    )

    # Empty placeholders are omitted from the viewer. Adding the image later
    # goes through update_scene's media invalidation.
    if image_url:
        await invalidate_media(db, tour.id)
    db.add(scene)
    await db.commit()

    # Schedule background processing for thumbnail generation
    if data.image_url and not data.thumbnail_url:
        schedule_scene_processing(
            scene_id=scene.id,
            tour_id=tour_id,
            image_url=data.image_url,
            user_id=user_id,
        )
    else:
        # Mark as processed if thumbnail already provided
        scene.is_processed = True
        await db.commit()

    logger.info("Scene created: %s in tour %s", scene.id, tour_id)
    return await get_scene(db=db, scene_id=scene.id, user_id=user_id)


async def update_scene(db: AsyncSession, scene_id: str, user_id: int, data: SceneUpdate) -> Scene:
    """Update a scene."""
    scene = await get_scene(db, scene_id, user_id)
    _ensure_scene_ownership(scene, user_id, "update")

    update_data = data.model_dump(exclude_unset=True)
    media_fields = {"image_url", "thumbnail_url"} & update_data.keys()
    if media_fields:
        await get_owned_live_tour(db, scene.tour_id, user_id, lock=True)
        await db.refresh(
            scene, attribute_names=["image_url", "thumbnail_url"], with_for_update=True
        )
        existing = {field: getattr(scene, field) for field in media_fields}
        restore_owner_media(scene.tour_id, update_data, existing)
        for field in media_fields:
            if update_data[field] == existing[field]:
                update_data.pop(field)
        if media_fields.intersection(update_data):
            await invalidate_media(db, scene.tour_id)
    # thumbnail_url, assets and vr_url were made from the old image; a client
    # would show the old panorama. A thumbnail_url in the body is set below.
    if "image_url" in update_data and update_data["image_url"] != scene.image_url:
        scene.thumbnail_url = None
        scene.assets = None
        scene.vr_url = None
    for field, value in update_data.items():
        if (
            field in ("image_url", "thumbnail_url")
            and value is not None
            and not ValidationUtils.is_absolute_url(value)
        ):
            logger.warning("Non-absolute %s for scene %s: %s", field, scene_id, value)
        if field == "scene_metadata":
            # Deep merge: keys the client omits keep their stored value (including
            # keys the image pipeline wrote). A null value removes that key.
            if value is None:
                scene.scene_metadata = None
            else:
                merged = merge_json(
                    drop_keys(scene.scene_metadata, set(SceneMetadata.model_fields)), value
                )
                try:
                    scene.scene_metadata = SceneMetadata.model_validate(merged).model_dump(
                        exclude_none=True
                    )
                except ValidationError as exc:
                    raise client_input_error(exc, "body", "scene_metadata") from exc
        else:
            setattr(scene, field, value)

    await db.commit()

    logger.info("Scene updated: %s", scene_id)
    return await get_scene(db=db, scene_id=scene_id, user_id=user_id)


async def delete_scene(db: AsyncSession, scene_id: str, user_id: int) -> bool:
    """Delete a scene."""
    scene = await get_scene(db, scene_id, user_id)
    _ensure_scene_ownership(scene, user_id, "delete")

    await invalidate_media(db, scene.tour_id)
    # Links from other scenes to this scene are dead once it is gone; remove them.
    await db.execute(delete(Hotspot).where(Hotspot.target_scene_id == scene_id))
    await db.delete(scene)
    await db.commit()

    logger.info("Scene deleted: %s", scene_id)
    return True


async def reorder_scenes(
    db: AsyncSession, tour_id: str, user_id: int, scene_ids: list[str]
) -> list[Scene]:
    """Reorder scenes in a tour."""
    tour = await get_tour(db, tour_id, user_id, include_scenes=False)
    _ensure_tour_ownership(tour, user_id, "reorder scenes in")

    # Validation: Check for duplicates
    if len(scene_ids) != len(set(scene_ids)):
        raise BadRequestException(detail="Duplicate scene_ids found in reorder request")

    # Get all existing scenes for this tour
    existing_scenes_query = select(Scene.id).where(Scene.tour_id == tour_id)
    result = await db.execute(existing_scenes_query)
    existing_scene_ids = set(result.scalars().all())

    # Validation: Check all provided scene_ids exist and belong to this tour
    provided_scene_ids = set(scene_ids)
    invalid_scene_ids = provided_scene_ids - existing_scene_ids
    if invalid_scene_ids:
        raise BadRequestException(
            detail=f"Invalid scene_ids: {list(invalid_scene_ids)}. Scenes must exist and belong to this tour."
        )

    # Validation: Check all scenes in the tour are included
    missing_scene_ids = existing_scene_ids - provided_scene_ids
    if missing_scene_ids:
        raise BadRequestException(
            detail=f"Missing scene_ids: {list(missing_scene_ids)}. All tour scenes must be included in reorder request."
        )

    # Update order_index for each scene
    if scene_ids:
        position = case(
            {scene_id: index for index, scene_id in enumerate(scene_ids)}, value=Scene.id
        )
        # Only the scenes asked for: another request can add one after the check above.
        await db.execute(
            update(Scene)
            .where(Scene.id.in_(scene_ids), Scene.order_index != position)
            .values(order_index=position)
        )

    await db.commit()

    # Return reordered scenes
    return await get_scenes(db, tour_id, user_id)


# ---------------------------------------------------------------------------
# Scene image processing (background tasks)
# ---------------------------------------------------------------------------


async def process_scene_image_background(
    scene_id: str,
    tour_id: str,
    image_url: str,
    user_id: int,
) -> None:
    """
    Background task to process a scene image and generate thumbnails.

    This function runs asynchronously after scene creation to generate
    thumbnails and extract metadata without blocking the API response.

    Args:
        scene_id: The scene ID
        tour_id: The tour ID
        image_url: URL of the scene image
        user_id: User ID for user-scoped storage paths
    """
    from app.core.database import get_bg_session_factory
    from app.services.storage import storage_service

    try:
        logger.info("Starting background processing for scene %s", scene_id)

        # Process the image with user-scoped path
        result = await storage_service.process_existing_scene_image(
            image_url=image_url,
            tour_id=tour_id,
            scene_id=scene_id,
            user_id=user_id,
        )

        # Create a new database session for the background task
        session_factory = get_bg_session_factory()
        async with session_factory() as db:
            # Update the scene with the processed data. FOR SHARE on the tour row:
            # a tour delete and this write come one after the other.
            row = (
                await db.execute(
                    select(Scene, Tour.deleted_at)
                    .join(Tour, Tour.id == Scene.tour_id)
                    .where(Scene.id == scene_id)
                    .with_for_update(of=Tour, read=True)
                )
            ).one_or_none()
            scene = row[0] if row is not None else None

            if row is not None and row[1] is not None:
                # The tour was deleted first, so its purge may have run already.
                logger.info("Tour of scene %s was deleted; new thumbnail dropped", scene_id)
                if result.get("thumbnail_url"):
                    await asyncio.to_thread(storage_service.delete_file, result["thumbnail_url"])
                await db.commit()
            elif scene and scene.image_url != image_url:
                # A later image (a new stitch or an edit) replaced this one.
                # Do not write the thumbnail and metadata of the old image; only
                # end the processing state, as before.
                logger.info("Scene %s has a new image; stale processing result dropped", scene_id)
                scene.is_processed = True
                await db.commit()
            elif scene:
                if result.get("thumbnail_url"):
                    scene.thumbnail_url = result["thumbnail_url"]

                # Update metadata with EXIF info
                # Copy before writing: an in-place edit of the loaded JSON dict is not
                # seen as a change, so the new keys would never reach the database.
                current_metadata = dict(scene.scene_metadata or {})
                if result.get("exif"):
                    current_metadata["exif"] = result["exif"]
                if result.get("width") and result.get("height"):
                    current_metadata["dimensions"] = {
                        "width": result["width"],
                        "height": result["height"],
                    }
                if result.get("is_panorama") is not None:
                    current_metadata["is_panorama"] = result["is_panorama"]

                scene.scene_metadata = current_metadata
                scene.is_processed = True

                await db.commit()
                logger.info("Scene %s processed successfully", scene_id)
            else:
                logger.warning("Scene %s not found during processing", scene_id)

    except Exception as e:
        logger.error("Failed to process scene %s: %s", scene_id, e)
        # Mark scene as failed
        try:
            session_factory = get_bg_session_factory()
            async with session_factory() as db:
                query = select(Scene).where(Scene.id == scene_id)
                db_result = await db.execute(query)
                scene = db_result.scalar_one_or_none()
                if scene:
                    scene.is_processed = True
                    if scene.image_url == image_url:  # not the error of a replaced image
                        scene.processing_error = str(e)[:500]  # column is VARCHAR(500)
                    await db.commit()
        except Exception as inner_e:
            logger.error("Failed to update scene processing error: %s", inner_e)
    finally:
        # Clean up task registry
        _scene_processing_tasks.pop(scene_id, None)


def schedule_scene_processing(
    scene_id: str,
    tour_id: str,
    image_url: str,
    user_id: int,
) -> None:
    """
    Schedule a scene for background processing.

    Args:
        scene_id: The scene ID
        tour_id: The tour ID
        image_url: URL of the scene image
        user_id: User ID for user-scoped storage paths
    """
    if not image_url:
        logger.warning("No image URL provided for scene %s", scene_id)
        return

    # Avoid duplicate processing
    if scene_id in _scene_processing_tasks:
        logger.info("Scene %s already being processed", scene_id)
        return

    # Schedule the background task
    task = asyncio.create_task(
        process_scene_image_background(
            scene_id=scene_id,
            tour_id=tour_id,
            image_url=image_url,
            user_id=user_id,
        )
    )
    _register_scene_processing_task(scene_id, task)
    logger.info("Scheduled processing for scene %s", scene_id)
