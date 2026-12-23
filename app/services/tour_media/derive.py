"""Full-resolution panorama derive (``pano_derive``) and scenes from R2 originals.

The intake service creates pending scenes. Only a scene with a web image is
ready for public views and tour analysis.

The worker runs ``run_pano_derive``:

1. read the original from the private bucket (at most 200 MiB);
2. check and decode JPEG, PNG, WebP or HEIF with Pillow. Pad partial
   panoramas for VR and omit their tiles.
3. upload the 4096 px web variant and the 512 px thumbnail to Cloudinary;
4. put the VR texture (at most 8192 px) and the tiles (``tiles.py``) in the
   public bucket under ``t/{prefix}/scenes/{scene_id}/{rev}/``. ``rev`` is the
   first 12 hex characters of the job id, so a retry writes the same keys and
   the same Cloudinary public ids;
5. write the scene: ``image_url`` (the web variant), ``thumbnail_url``,
   ``vr_url``, ``assets`` and ``is_processed``.

Pillow work and Cloudinary calls are blocking, so they run in threads; the
worker heartbeat keeps the lease meanwhile. No database session is held while
they run. A failure writes its message to ``scenes.processing_error``.
"""

from __future__ import annotations

import asyncio
import io
import re
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

from PIL import Image, UnidentifiedImageError
from sqlalchemy import select, update

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.logging import get_logger
from app.models.enums import AIJobType, TourLocationSource, TourUploadKind
from app.models.tours import Scene, Tour
from app.schemas.tour import PanoDeriveResult
from app.schemas.tour_assets import (
    AssetImage,
    AssetOriginal,
    PanoCoverage,
    SceneAssets,
    SceneTiles,
    TileLevel,
)
from app.services.cloudinary.service import (
    CLOUDINARY_ROOT,
    CloudinaryService,
    get_cloudinary_service,
)
from app.services.image_processing import read_image_gps
from app.services.r2 import (
    PUBLIC_CACHE_CONTROL,
    ObjectNotFoundError,
    ObjectStore,
    ObjectTooLargeError,
    R2NotConfiguredError,
    get_object_store,
    keys,
)
from app.services.r2.service import ObjectChangedError
from app.services.storage.processing import (
    SCENE_WEB_MAX_DIMENSION,
    derive_cloudinary_variants,
    fit_within,
)
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import AIJobCancelledError, update_job_status
from app.services.tour_media import intake, tiles
from app.services.tour_media.copies import resolve_copy
from app.services.tour_media.media_target import (
    SceneImageReplacedError,
    apply_scene_updates,
    can_discard_revision,
    check_image,
    lock_media_job,
)
from app.services.tour_media.uploads import UPLOAD_RULES
from app.services.tour_media.write_guard import writing_media

logger = get_logger(__name__)

MAX_ORIGINAL_BYTES = UPLOAD_RULES[TourUploadKind.pano_original].max_bytes
ASPECT_TOLERANCE = 0.02
# Public bucket uploads at the same time (tiles of one level).
UPLOAD_CONCURRENCY = 8
# Pillow format -> content type of the formats that a panorama original may have.
ORIGINAL_FORMATS = intake.FORMATS
PROCESSING_ERROR_MAX = 500

_SCENE_ID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z-]{0,35}")
# One derive at a time in a process: a 16384 px source takes about 400 MB as RGB.
_DERIVE_SLOT = asyncio.Semaphore(1)
_T = TypeVar("_T")


async def in_media_thread(operation: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Do not release a buffer or its memory slot while a cancelled thread still uses it."""
    future = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        await asyncio.gather(future, return_exceptions=True)
        raise


@dataclass(frozen=True)
class _Source:
    """A decoded original. ``image`` is RGB; the caller closes it."""

    image: Image.Image
    width: int
    height: int
    content_type: str
    info: intake.IntakeInfo


@dataclass(frozen=True)
class _PublicFiles:
    vr: AssetImage
    levels: list[TileLevel]
    tile_count: int


def derive_revision(job_id: str) -> str:
    """The revision folder of a derive job: the first 12 hex characters of its id."""
    return job_id.replace("-", "")[:12]


def check_equirect(width: int, height: int) -> None:
    """Raise ``NonRetryableJobError`` unless the size is a 2:1 panorama within the limits."""
    if height <= 0 or abs(100 * width - 200 * height) > 2 * height:
        raise NonRetryableJobError(
            f"The panorama must be 2:1 equirectangular (width = 2 x height, within "
            f"{ASPECT_TOLERANCE}). This image is {width}x{height}."
        )
    max_width = tiles.MAX_SOURCE_WIDTH
    if width > max_width:
        raise NonRetryableJobError(f"The panorama is wider than {max_width} px ({width} px).")
    if width * height > max_width * (max_width // 2):
        raise NonRetryableJobError(
            f"The panorama has more than {max_width}x{max_width // 2} pixels ({width}x{height})."
        )


def _decode(data: bytes) -> _Source:
    """Decode and check an original. Runs in a thread. Header checks run before the pixels load."""
    try:
        with warnings.catch_warnings():
            # The size checks below replace Pillow's warning for large images.
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data), formats=tuple(ORIGINAL_FORMATS))
    except Image.DecompressionBombError as exc:
        raise NonRetryableJobError(f"The panorama has too many pixels: {exc}") from exc
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise NonRetryableJobError("The original is not a readable image.") from exc
    rgb: Image.Image | None = None
    try:
        content_type = ORIGINAL_FORMATS[img.format or ""]
        width, height = img.size
        info = intake.classify_image(img, data[: intake.PROBE_BYTES])
        if info.kind == "full":
            check_equirect(width, height)
        img.load()
        intake.check_pixels(img)
        if gps := read_image_gps(img):
            info = replace(info, gps=gps)
        if max(img.size) > tiles.MAX_SOURCE_WIDTH:
            img.thumbnail(
                (tiles.MAX_SOURCE_WIDTH, tiles.MAX_SOURCE_WIDTH), Image.Resampling.LANCZOS
            )
        rgb = tiles.to_rgb(img)
        return _Source(rgb, width, height, content_type, info)
    except intake.IntakeError as exc:
        raise NonRetryableJobError(str(exc)) from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise NonRetryableJobError("NOT_A_PANORAMA: The original is not a readable image.") from exc
    finally:
        if rgb is not img:
            img.close()


def _cloudinary_variants(
    cloudinary: CloudinaryService, image: Image.Image, tour_id: str, scene_id: str, rev: str
) -> dict[str, Any]:
    """Web variant and thumbnail. Runs in a thread.

    The image is first scaled to the web size, so the helpers copy at most a
    4096 px image, not the full source.
    """
    size = fit_within(image.width, image.height, SCENE_WEB_MAX_DIMENSION)
    work = image if image.size == size else image.resize(size, Image.Resampling.LANCZOS)
    try:
        return derive_cloudinary_variants(
            cloudinary, image=work, tour_id=tour_id, scene_id=scene_id, file_id=rev
        )
    finally:
        if work is not image:
            work.close()


def _preview_bytes(image: Image.Image, size: tuple[int, int]) -> bytes:
    buffer = io.BytesIO()
    with image.resize(size, Image.Resampling.LANCZOS) as variant:
        variant.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


_CheckTarget = Callable[[], Awaitable[None]]


async def _managed_variants(
    store: ObjectStore, image: Image.Image, base: str, check_target: _CheckTarget
) -> dict[str, Any]:
    """In gated deployments keep both variants behind the inaccessible origin."""
    size = fit_within(image.width, image.height, SCENE_WEB_MAX_DIMENSION)
    small = fit_within(image.width, image.height, 512)
    web_key, thumb_key = f"{base}/web.jpg", f"{base}/thumb.jpg"
    await _put_public(
        store,
        [
            (web_key, await in_media_thread(_preview_bytes, image, size)),
            (thumb_key, await in_media_thread(_preview_bytes, image, small)),
        ],
        check_target,
    )
    return {
        "web_url": store.public_url(web_key),
        "thumbnail_url": store.public_url(thumb_key),
        "web_width": size[0],
        "web_height": size[1],
    }


async def _put_public(
    store: ObjectStore, items: list[tuple[str, bytes]], check_target: _CheckTarget
) -> None:
    """Drain each batch before checking whether the next one may start."""
    for start in range(0, len(items), UPLOAD_CONCURRENCY):
        await check_target()
        batch = items[start : start + UPLOAD_CONCURRENCY]
        results = await asyncio.gather(
            *(
                store.put_bytes(
                    store.public_bucket,
                    key,
                    data,
                    content_type="image/jpeg",
                    cache_control=PUBLIC_CACHE_CONTROL,
                )
                for key, data in batch
            ),
            return_exceptions=True,
        )
        for outcome in results:
            if isinstance(outcome, BaseException):
                raise outcome


async def _report_progress(ctx: JobContext, progress: int) -> None:
    """Write the job progress. A cancelled job raises ``AIJobCancelledError``, so the derive stops."""
    async with get_bg_session_factory()() as db:
        await update_job_status(db, ctx.job_id, "processing", progress)


async def _upload_public_files(
    ctx: JobContext,
    store: ObjectStore,
    image: Image.Image,
    base: str,
    coverage: PanoCoverage | None,
    check_target: _CheckTarget,
) -> _PublicFiles:
    """Put the VR texture and every tile level in the public bucket. Progress goes from 50 to 95."""
    if coverage is not None:
        vr_bytes, vr_width, vr_height = await in_media_thread(
            tiles.make_partial_vr_texture, image, coverage
        )
    else:
        vr_bytes, vr_width, vr_height = await in_media_thread(tiles.make_vr_texture, image)
    vr_key = f"{base}/vr.jpg"
    await _put_public(store, [(vr_key, vr_bytes)], check_target)
    del vr_bytes
    await _report_progress(ctx, 50)

    levels = tiles.plan_tile_levels(image.width) if coverage is None else []
    total = tiles.tile_count(levels)
    done = 0
    for index, level in enumerate(levels):
        level_tiles = await in_media_thread(tiles.encode_level_tiles, image, index, level)
        await _put_public(
            store,
            [(f"{base}/tiles/{lv}/{col}_{row}.jpg", data) for lv, col, row, data in level_tiles],
            check_target,
        )
        done += len(level_tiles)
        del level_tiles
        await _report_progress(ctx, 50 + 45 * done // total)
    return _PublicFiles(
        vr=AssetImage(url=store.public_url(vr_key), width=vr_width, height=vr_height),
        levels=levels,
        tile_count=total,
    )


def _object_store() -> ObjectStore:
    try:
        return get_object_store()
    except R2NotConfiguredError as exc:
        raise NonRetryableJobError("R2 is not configured, so the original cannot be read.") from exc


def _payload_target(ctx: JobContext) -> tuple[str, str]:
    scene_id = ctx.payload.get("scene_id")
    original_key = ctx.payload.get("original_key")
    if not isinstance(scene_id, str) or _SCENE_ID_RE.fullmatch(scene_id) is None:
        raise NonRetryableJobError(f"pano_derive payload has no valid scene_id: {scene_id!r}")
    if not isinstance(original_key, str) or not original_key:
        raise NonRetryableJobError(f"pano_derive payload has no original_key: {original_key!r}")
    return scene_id, original_key


async def _load_target(
    ctx: JobContext, scene_id: str, original_key: str, *, for_write: bool = False
) -> tuple[str, str]:
    """``(tour id, storage prefix)`` of the scene. Refuses a deleted scene or tour and a foreign key."""
    async with get_bg_session_factory()() as db:
        if for_write:
            await lock_media_job(db, ctx)
        row = (
            await db.execute(
                select(Scene.tour_id, Tour.storage_prefix, Tour.deleted_at)
                .join(Tour, Tour.id == Scene.tour_id)
                .where(Scene.id == scene_id, Tour.user_id == ctx.user_id)
            )
        ).one_or_none()
        # End the read transaction: the next steps take minutes.
        await db.commit()
    if row is None:
        raise NonRetryableJobError("The scene was deleted before its panorama was processed.")
    tour_id, prefix, deleted_at = row
    if deleted_at is not None:
        raise NonRetryableJobError("The tour was deleted before the panorama was processed.")
    if ctx.scene_id != scene_id:
        raise NonRetryableJobError("SCENE_NOT_FOUND: The scene does not belong to the job.")
    if ctx.tour_id is not None and ctx.tour_id != tour_id:
        raise NonRetryableJobError("The scene does not belong to the tour of the job.")
    if prefix is None or (
        not ctx.payload.get("copy_source_tour_id")
        and keys.parse_upload_key(original_key)
        != (
            prefix,
            TourUploadKind.pano_original,
        )
    ):
        raise NonRetryableJobError(f"{original_key!r} is not a panorama original of this tour.")
    return str(tour_id), str(prefix)


async def _read_original(store: ObjectStore, key: str, etag: str | None = None) -> bytes:
    try:
        return await store.get_bytes(
            store.private_bucket, key, max_bytes=MAX_ORIGINAL_BYTES, if_match=etag
        )
    except ObjectChangedError as exc:
        raise NonRetryableJobError("SCENE_IMAGE_REPLACED: The approved original changed.") from exc
    except ObjectNotFoundError as exc:
        raise NonRetryableJobError(f"The original {key} is not in storage.") from exc
    except ObjectTooLargeError as exc:
        raise NonRetryableJobError(
            f"The original is larger than {MAX_ORIGINAL_BYTES} bytes."
        ) from exc


async def _discard_outputs(
    store: ObjectStore,
    cloudinary: CloudinaryService | None,
    *,
    tour_id: str,
    scene_id: str,
    base: str,
    rev: str,
) -> None:
    """Delete the files of this derive revision. Best effort: errors are only logged.

    Only this revision's files go: no database row refers to them, so no other
    tour (for example a duplicate) can use them.
    """
    try:
        await store.delete_prefix(store.public_bucket, f"{base}/")
    except Exception:  # noqa: BLE001 - best effort; the tour purge covers the prefix
        logger.warning(
            "pano_derive: could not delete %s/ in the public bucket", base, exc_info=True
        )
    if cloudinary is None:
        return
    folder = f"{CLOUDINARY_ROOT}/tours/{tour_id}/scenes/{scene_id}"
    for public_id in (f"{folder}/web/{rev}_web", f"{folder}/thumbnail/{rev}_thumb"):
        try:
            if not await in_media_thread(cloudinary.delete_file, public_id):
                logger.warning("pano_derive: could not delete Cloudinary asset %s", public_id)
        except Exception:
            logger.warning(
                "pano_derive: Cloudinary cleanup failed for %s", public_id, exc_info=True
            )


def _merged_assets(stored: Any, new: dict[str, Any]) -> dict[str, Any]:
    """The stored assets with ``new`` keys replaced. Stored assets that do not validate are dropped."""
    merged = {**stored, **new} if isinstance(stored, dict) else dict(new)
    try:
        return SceneAssets.model_validate(merged).model_dump(mode="json")
    except ValueError:
        logger.warning("pano_derive: stored scene assets did not validate; replacing them")
        return SceneAssets.model_validate(new).model_dump(mode="json")


def _shows_a_derived_image(scene: Scene) -> bool:
    """True when the scene has no image yet, or shows the web image of a derive.

    A PATCH of ``image_url`` or a panorama stitch gives the scene another image
    (and drops ``assets``). A derive must not write the old original over it.
    A retry of this job finds the web image of its earlier attempt and goes on.
    """
    if not scene.image_url:
        return True
    web = scene.assets.get("web") if isinstance(scene.assets, dict) else None
    return isinstance(web, dict) and web.get("url") == scene.image_url


async def _write_scene(
    *,
    ctx: JobContext,
    scene_id: str,
    original: AssetOriginal,
    web: dict[str, Any],
    public: _PublicFiles,
    base_url: str,
    info: intake.IntakeInfo,
) -> bool:
    """Write the derived assets to the scene. False when the scene or its tour is gone."""
    async with get_bg_session_factory()() as db:
        await lock_media_job(db, ctx)
        row = (
            await db.execute(
                select(Scene, Tour.deleted_at)
                .join(Tour, Tour.id == Scene.tour_id)
                .where(Scene.id == scene_id, Tour.user_id == ctx.user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None or row[1] is not None:
            await db.commit()
            return False
        scene: Scene = row[0]
        if scene.tour_id != ctx.tour_id:
            raise NonRetryableJobError("SCENE_NOT_FOUND: The scene belongs to a different tour.")
        expected = ctx.payload.get("expected_image_url")
        check_image(scene, expected, retry_url=web["web_url"])
        if expected is None and not _shows_a_derived_image(scene):
            await db.commit()
            raise SceneImageReplacedError(
                "The scene image was replaced while the panorama was processed."
            )
        tiles_json = (
            SceneTiles(
                base_url=f"{base_url}/tiles",
                tile_size=tiles.TILE_SIZE,
                levels=public.levels,
            ).model_dump(mode="json")
            if public.levels
            else None
        )
        old_steps = (scene.capture_meta or {}).get("preprocess")
        additions = apply_scene_updates(scene, ctx.payload.get("scene_updates"))
        # A rerun reads the original, so older depth and patches no longer describe it.
        # Preserve a stitcher's own mask if the old post-process did not patch it.
        if "options" in ctx.payload or ctx.job_type == AIJobType.pano_preprocess:
            additions.setdefault("depth_url", None)
            old_patch = old_steps.get("nadir") if isinstance(old_steps, dict) else None
            if isinstance(old_patch, dict) and old_patch.get("applied"):
                additions.setdefault("fill_mask_url", None)
        if "intake" in ctx.payload or info.coverage:
            authoritative = info.metadata()
            prior = (scene.capture_meta or {}).get("intake")
            if isinstance(prior, dict):
                for field in ("filename", "camera"):
                    if field in prior:
                        authoritative["intake"][field] = prior[field]
            if scene.capture_meta:
                scene.capture_meta = {
                    k: v
                    for k, v in scene.capture_meta.items()
                    if k not in ("covered_yaw_deg", "covered_pitch_deg")
                }
            apply_scene_updates(scene, {"capture_meta": authoritative})
        from app.services.tour.publication import invalidate_media

        await invalidate_media(db, scene.tour_id)
        previous = scene.assets or {}
        old_key = (
            (previous.get("original") or {}).get("key") if isinstance(previous, dict) else None
        )
        scene.assets = _merged_assets(
            previous if old_key == original.key else None,
            {
                "original": original.model_dump(mode="json"),
                "web": AssetImage(
                    url=web["web_url"], width=web["web_width"], height=web["web_height"]
                ).model_dump(mode="json"),
                "vr": public.vr.model_dump(mode="json"),
                "tiles": tiles_json,
                "coverage": info.coverage.model_dump() if info.coverage else None,
                **additions,
            },
        )
        # A new dict: an in-place change of the loaded JSON is not saved.
        metadata = dict(scene.scene_metadata or {})
        metadata["dimensions"] = {"width": original.width, "height": original.height}
        metadata["is_panorama"] = True
        if info.gps and "intake" in ctx.payload:
            # Imported here: app.services.tour imports tour_ai, which imports tour_media.
            from app.services.tour.locations import record_location

            metadata["gps"] = {k: info.gps[k] for k in ("latitude", "longitude")}
            await record_location(
                db,
                scene.tour_id,
                source=TourLocationSource.exif,
                latitude=info.gps["latitude"],
                longitude=info.gps["longitude"],
                altitude_m=info.gps.get("altitude"),
            )
        scene.scene_metadata = metadata
        scene.image_url = web["web_url"]
        scene.thumbnail_url = web["thumbnail_url"]
        scene.vr_url = public.vr.url
        scene.is_processed = True
        scene.processing_error = None
        await db.commit()
        return True


async def record_scene_failure(
    scene_id: str, message: str, *, ctx: JobContext | None = None
) -> None:
    """Write the failure to ``scenes.processing_error`` of a scene that is not processed. Best effort."""
    try:
        async with get_bg_session_factory()() as db:
            stmt = update(Scene).where(Scene.id == scene_id, Scene.is_processed.is_not(True))
            if ctx is not None:
                await lock_media_job(db, ctx)
                if ctx.scene_id != scene_id:
                    return
                stmt = stmt.where(
                    Scene.tour_id == ctx.tour_id,
                    Scene.tour_id.in_(
                        select(Tour.id).where(
                            Tour.user_id == ctx.user_id, Tour.deleted_at.is_(None)
                        )
                    ),
                )
                if ctx.payload.get("expected_image_url") is not None:
                    stmt = stmt.where(Scene.image_url == ctx.payload["expected_image_url"])
            await db.execute(
                stmt.values(processing_error=message[:PROCESSING_ERROR_MAX]).execution_options(
                    synchronize_session=False
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001 - the job error is the record that matters
        logger.warning(
            "pano_derive: could not record the failure on scene %s", scene_id, exc_info=True
        )


async def _derive(ctx: JobContext, scene_id: str, original_key: str) -> dict[str, Any]:
    store = _object_store()
    tour_id, prefix = await _load_target(ctx, scene_id, original_key)
    rev = derive_revision(ctx.job_id)
    base = keys.scene_public_base(prefix, scene_id, rev)
    await _report_progress(ctx, 5)

    data = await _read_original(store, original_key, ctx.payload.get("original_etag"))
    size_bytes = len(data)
    source = await in_media_thread(_decode, data)
    del data
    original = AssetOriginal(
        key=original_key,
        width=source.width,
        height=source.height,
        size_bytes=size_bytes,
        content_type=source.content_type,
    )
    try:
        async with writing_media(get_bg_session_factory(), ctx.user_id, tour_id, prefix):
            if (
                ctx.job_type == AIJobType.pano_preprocess
                or ctx.payload.get("copy_source_tour_id")
                or "options" in ctx.payload
            ):
                # Imported here: preprocess imports the derive core. A copy must retain the privacy step.
                from app.services.tour_media.preprocess import process_source

                result = await process_source(
                    ctx, source=source, original=original, store=store, base=base
                )
                if ctx.job_type == AIJobType.pano_preprocess:
                    return result.model_dump(mode="json")
                return result.derive.model_dump(mode="json")
            derived = await derive_scene_from_image(
                ctx,
                scene_id=scene_id,
                original=original,
                image=source.image,
                intake=source.info,
                scene_updates=ctx.payload.get("scene_updates"),
            )
            return derived.model_dump(mode="json")
    finally:
        source.image.close()


async def derive_scene_from_image(
    ctx: JobContext,
    *,
    scene_id: str,
    original: AssetOriginal,
    image: Image.Image,
    intake: intake.IntakeInfo,
    scene_updates: dict[str, Any] | None,
    attachments: dict[str, bytes] | None = None,
) -> PanoDeriveResult:
    """Write one revision. The caller owns the decoded image and the memory slot."""
    ctx = replace(ctx, payload={**ctx.payload, "scene_updates": scene_updates})
    store = _object_store()
    tour_id, prefix = await _load_target(ctx, scene_id, original.key)
    rev = derive_revision(ctx.job_id)
    base = keys.scene_public_base(prefix, scene_id, rev)
    await _report_progress(ctx, 30)
    if settings.ENVIRONMENT == "production" and not settings.TOUR_MEDIA_ORIGIN_LOCKED:
        raise NonRetryableJobError("Private delivery origin is not configured.")

    async def check_target() -> None:
        # A deletion or lease change may finish during CPU work
        # or a prior upload. The read transaction ends before storage I/O.
        target = await _load_target(ctx, scene_id, original.key, for_write=True)
        if target != (tour_id, prefix):
            raise NonRetryableJobError("The panorama target changed during processing.")

    cloudinary = None
    try:
        for name, data in (attachments or {}).items():
            await check_target()
            await store.put_bytes(
                store.public_bucket,
                f"{base}/{name}",
                data,
                content_type="image/png",
                cache_control=PUBLIC_CACHE_CONTROL,
            )
        # Partial panoramas may have neither a depth map nor a fill mask.
        await check_target()
        if settings.TOUR_MEDIA_ORIGIN_LOCKED:
            web = await _managed_variants(store, image, base, check_target)
        else:
            cloudinary = get_cloudinary_service()
            web = await in_media_thread(
                _cloudinary_variants, cloudinary, image, tour_id, scene_id, rev
            )
        await _report_progress(ctx, 40)
        public = await _upload_public_files(ctx, store, image, base, intake.coverage, check_target)
        written = await _write_scene(
            ctx=ctx,
            scene_id=scene_id,
            original=original,
            web=web,
            public=public,
            base_url=store.public_url(base),
            info=intake,
        )
        if not written:
            raise NonRetryableJobError(
                "The scene or its tour was deleted while the panorama was processed."
            )
    except (Exception, asyncio.CancelledError):
        # A replay of this job can still reference a previously committed
        # revision. Never delete that revision or one a live copy is using.
        try:
            async with get_bg_session_factory()() as db:
                # Hold the job lock through deletion to exclude a retry.
                allowed = await can_discard_revision(db, ctx)
                used = await db.scalar(
                    select(Scene.id)
                    .where(Scene.vr_url == store.public_url(f"{base}/vr.jpg"))
                    .limit(1)
                )
                if allowed and not used:
                    await _discard_outputs(
                        store, cloudinary, tour_id=tour_id, scene_id=scene_id, base=base, rev=rev
                    )
        except Exception:
            logger.warning("Could not check or clean unused revision %s", rev, exc_info=True)
        raise
    logger.info(
        "pano_derive: scene %s derived (%dx%d, %d tiles)",
        scene_id,
        original.width,
        original.height,
        public.tile_count,
    )
    if original.width is None or original.height is None:
        raise NonRetryableJobError("The original has no dimensions.")
    return PanoDeriveResult(
        scene_id=scene_id,
        width=original.width,
        height=original.height,
        web_url=web["web_url"],
        thumbnail_url=web["thumbnail_url"],
        vr_url=public.vr.url,
        tile_levels=public.levels,
        tile_count=public.tile_count,
    )


async def run_pano_derive(ctx: JobContext) -> dict[str, Any]:
    """Queue handler of ``pano_derive``. Payload ``{scene_id, original_key}``.

    Returns a ``PanoDeriveResult``. A file that a retry cannot fix raises
    ``NonRetryableJobError``. A storage or Cloudinary error raises as it is, so
    the worker retries the job. Every failure is also written to
    ``scenes.processing_error``.
    """
    return await run_media_job(ctx)


async def run_media_job(ctx: JobContext) -> dict[str, Any]:
    """Keep a single decode and one slot across preprocess, upload and the final write."""
    scene_id = ctx.scene_id or ""
    try:
        if ctx.payload.get("copy_source_tour_id"):
            async with get_bg_session_factory()() as db:
                ctx = await resolve_copy(db, ctx)
        scene_id, original_key = _payload_target(ctx)
        async with _DERIVE_SLOT:
            return await _derive(ctx, scene_id, original_key)
    except AIJobCancelledError:
        raise
    except SceneImageReplacedError:
        raise  # the scene has a newer image, so it gets no derive error
    except NonRetryableJobError as exc:
        if scene_id == ctx.scene_id:
            await record_scene_failure(scene_id, str(exc), ctx=ctx)
        raise
    except Exception as exc:
        # The worker retries until max_attempts; the last message stays on the scene.
        await record_scene_failure(
            scene_id, f"Panorama processing failed on attempt {ctx.attempt}: {exc}", ctx=ctx
        )
        raise


__all__ = [
    "ASPECT_TOLERANCE",
    "MAX_ORIGINAL_BYTES",
    "check_equirect",
    "derive_revision",
    "derive_scene_from_image",
    "run_media_job",
    "run_pano_derive",
    "record_scene_failure",
]
