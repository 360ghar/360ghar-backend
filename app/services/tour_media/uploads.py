"""Presigned uploads of tour files into the R2 private bucket.

The client asks for a ticket, sends the file straight to R2, and confirms it.
The API never handles the file bytes. A file of at most 100 MiB gets one
presigned ``PUT``; a larger file gets a multipart upload with 64 MiB parts.
The first ticket of a tour gives the tour its storage prefix.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    NotFoundException,
    ValidationException,
)
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.models.capture import CaptureFrame
from app.models.enums import TourUploadKind
from app.models.tours import AIJob, Scene, Tour
from app.schemas.tour_uploads import (
    TourUploadAbort,
    TourUploadComplete,
    TourUploadCreate,
    TourUploadPartUrl,
    TourUploadRefresh,
    TourUploadResult,
    TourUploadTicket,
)
from app.services.r2 import (
    MultipartUploadError,
    ObjectInfo,
    ObjectStore,
    get_object_store,
    keys,
)
from app.services.r2.service import PART_EXPIRES_S
from app.services.tour_media.intake import IntakeError, check_filename

logger = get_logger(__name__)

MIB = 1024 * 1024
GIB = 1024 * MIB
SINGLE_PUT_MAX_BYTES = 100 * MIB
MULTIPART_PART_BYTES = 64 * MIB

_RASTER_IMAGES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}


@dataclass(frozen=True)
class UploadRule:
    """Size limit and allowed content types (content type -> key extension) of one kind."""

    max_bytes: int
    content_types: dict[str, str]


# Floor plans accept raster images and PDF. SVG is not accepted (it can hold script).
UPLOAD_RULES: dict[TourUploadKind, UploadRule] = {
    TourUploadKind.pano_original: UploadRule(
        200 * MIB, {**_RASTER_IMAGES, "image/heic": "heic", "image/heif": "heif"}
    ),
    TourUploadKind.video: UploadRule(4 * GIB, {"video/mp4": "mp4", "video/quicktime": "mov"}),
    TourUploadKind.capture_log: UploadRule(
        500 * MIB, {"application/zip": "zip", "application/x-zip-compressed": "zip"}
    ),
    TourUploadKind.floor_plan: UploadRule(
        50 * MIB,
        {
            **_RASTER_IMAGES,
            "image/gif": "gif",
            "image/heic": "heic",
            "image/heif": "heif",
            "image/avif": "avif",
            "image/tiff": "tif",
            "image/bmp": "bmp",
            "application/pdf": "pdf",
        },
    ),
    TourUploadKind.roomplan: UploadRule(
        200 * MIB, {"application/json": "json", "model/vnd.usdz+zip": "usdz"}
    ),
    # One JPEG frame of a capture session (P1). The stitch decodes JPEG only.
    TourUploadKind.capture_frame: UploadRule(50 * MIB, {"image/jpeg": "jpg"}),
}


class UploadNotFoundError(NotFoundException):
    error_code = "UPLOAD_NOT_FOUND"
    detail = "No upload with this key belongs to this tour"


class UploadNotInStorageError(ConflictException):
    error_code = "UPLOAD_NOT_IN_STORAGE"
    detail = "The file is not in storage. Upload it before you confirm it."


def normalize_content_type(content_type: str) -> str:
    """Lower case, without parameters (``Image/PNG; x=y`` gives ``image/png``)."""
    return content_type.split(";", 1)[0].strip().lower()


def _type_not_allowed(kind: TourUploadKind, content_type: str) -> ValidationException:
    allowed = sorted(UPLOAD_RULES[kind].content_types)
    return ValidationException(
        f"{content_type!r} is not allowed for {kind.value} uploads",
        error_code="UPLOAD_TYPE_NOT_ALLOWED",
        details={"kind": kind.value, "content_type": content_type, "allowed": allowed},
    )


def _limit_exceeded(kind: TourUploadKind, size_bytes: int) -> ValidationException:
    max_bytes = UPLOAD_RULES[kind].max_bytes
    return ValidationException(
        f"{kind.value} uploads are limited to {max_bytes} bytes",
        error_code="UPLOAD_LIMIT_EXCEEDED",
        details={"kind": kind.value, "size_bytes": size_bytes, "max_bytes": max_bytes},
    )


def check_upload(kind: TourUploadKind, content_type: str, size_bytes: int) -> tuple[str, str]:
    """``(content type, key extension)`` for an allowed upload. Raises 422 otherwise."""
    normalized = normalize_content_type(content_type)
    rule = UPLOAD_RULES[kind]
    ext = rule.content_types.get(normalized)
    if ext is None:
        raise _type_not_allowed(kind, normalized)
    if size_bytes > rule.max_bytes:
        raise _limit_exceeded(kind, size_bytes)
    return normalized, ext


async def get_owned_tour(
    db: AsyncSession, tour_id: str, user_id: int, *, lock: bool = False
) -> Tour:
    """The caller's tour, not deleted. Any other tour is 404 (no existence leak).

    ``lock=True`` takes ``FOR UPDATE`` on the tour row until the transaction ends.
    One rule for both packages: this calls ``get_owned_live_tour``.
    """
    # Imported here: app.services.tour imports tour_ai, which imports this module.
    from app.services.tour.helpers import get_owned_live_tour

    return await get_owned_live_tour(db, tour_id, user_id, lock=lock)


async def create_upload_ticket(
    db: AsyncSession, *, tour_id: str, user_id: int, data: TourUploadCreate
) -> TourUploadTicket:
    """Check the file, give the tour its prefix (commit), and sign the upload."""
    store = get_object_store()
    # Serialize the first prefix assignment with deletion. The immediate
    # purge must see the prefix to schedule the post-expiry check.
    tour = await get_owned_tour(db, tour_id, user_id, lock=True)
    try:
        check_filename(data.filename)
    except IntakeError as exc:
        raise ValidationException(exc.message, error_code=exc.code) from exc
    content_type, ext = check_upload(data.kind, data.content_type, data.size_bytes)
    prefix = await keys.ensure_tour_storage_prefix(db, tour)
    await db.commit()

    key = keys.upload_key(prefix, data.kind, uuid4().hex, ext)
    bucket = store.private_bucket
    if data.size_bytes <= SINGLE_PUT_MAX_BYTES:
        signed = store.presign_put(
            bucket, key, content_type=content_type, content_length=data.size_bytes
        )
        return TourUploadTicket(
            key=key,
            kind=data.kind,
            multipart=False,
            url=signed.url,
            headers=signed.headers,
            expires_at=signed.expires_at,
        )

    upload_id = await store.create_multipart(bucket, key, content_type=content_type)
    return _part_ticket(store, key, upload_id, data.kind, content_type, data.size_bytes)


def _part_ticket(
    store: ObjectStore,
    key: str,
    upload_id: str,
    kind: TourUploadKind,
    content_type: str,
    size_bytes: int,
) -> TourUploadTicket:
    bucket = store.private_bucket
    count = math.ceil(size_bytes / MULTIPART_PART_BYTES)
    parts = [
        TourUploadPartUrl(
            part_number=n,
            url=store.presign_part(bucket, key, upload_id, n, expires_s=PART_EXPIRES_S),
        )
        for n in range(1, count + 1)
    ]
    return TourUploadTicket(
        key=key,
        kind=kind,
        multipart=True,
        headers={"Content-Type": content_type},
        multipart_upload_id=upload_id,
        part_size=MULTIPART_PART_BYTES,
        parts=parts,
        expires_at=utc_now() + timedelta(seconds=PART_EXPIRES_S),
    )


async def refresh_upload_ticket(
    db: AsyncSession, *, tour_id: str, user_id: int, data: TourUploadRefresh
) -> TourUploadTicket:
    """S3 binds a part to the upload ID and the exact key. No new upload is started."""
    store = get_object_store()
    kind = await _tour_upload_key(db, tour_id, user_id, data.key)
    content_type, ext = check_upload(kind, data.content_type, data.size_bytes)
    if data.size_bytes <= SINGLE_PUT_MAX_BYTES or not data.key.endswith("." + ext):
        raise ValidationException(
            "Use the original multipart size and type.", error_code="UPLOAD_MISMATCH"
        )
    return _part_ticket(
        store, data.key, data.multipart_upload_id, kind, content_type, data.size_bytes
    )


async def _tour_upload_key(
    db: AsyncSession, tour_id: str, user_id: int, key: str
) -> TourUploadKind:
    """The kind of an upload key under this tour's prefix. Any other key is 404."""
    tour = await get_owned_tour(db, tour_id, user_id)
    parsed = keys.parse_upload_key(key)
    if parsed is None or tour.storage_prefix is None or parsed[0] != tour.storage_prefix:
        raise UploadNotFoundError()
    return parsed[1]


async def complete_upload(
    db: AsyncSession, *, tour_id: str, user_id: int, data: TourUploadComplete
) -> TourUploadResult:
    """Confirm that the file is in storage and within the limits of its kind.

    A multipart upload is completed first. A repeat call after success finds
    the object and succeeds again. An object over the size limit or of a type
    that the kind does not allow is deleted (422).
    """
    store = get_object_store()
    kind = await _tour_upload_key(db, tour_id, user_id, data.key)
    bucket = store.private_bucket
    if data.multipart_upload_id is not None and data.parts:
        parts = [(part.part_number, part.etag) for part in data.parts]
        try:
            await store.complete_multipart(bucket, data.key, data.multipart_upload_id, parts)
        except MultipartUploadError as exc:
            if exc.code != "NoSuchUpload" or await store.head(bucket, data.key) is None:
                raise UploadNotInStorageError(
                    detail="The multipart upload could not be completed",
                    details={"reason": exc.code},
                ) from exc

    info = await store.head(bucket, data.key)
    if info is None:
        raise UploadNotInStorageError()
    content_type = normalize_content_type(info.content_type or "")
    rule = UPLOAD_RULES[kind]
    if content_type not in rule.content_types:
        await store.delete_object(bucket, data.key)
        raise _type_not_allowed(kind, content_type)
    if info.size_bytes > rule.max_bytes:
        await store.delete_object(bucket, data.key)
        raise _limit_exceeded(kind, info.size_bytes)
    return TourUploadResult(
        key=data.key, kind=kind, size_bytes=info.size_bytes, content_type=content_type
    )


async def require_stored_upload(
    store: ObjectStore, tour: Tour, key: str, kind: TourUploadKind
) -> ObjectInfo:
    """The stored object of an upload of ``kind`` under this tour's prefix.

    Complete writes nothing to the database, so a client can skip it. A caller
    that uses an upload key therefore checks the key and the object again here:

    - 404 ``UPLOAD_NOT_FOUND`` when the key is not an upload of ``kind`` of this tour;
    - 409 ``UPLOAD_NOT_IN_STORAGE`` when the object is not in the private bucket;
    - 422 ``UPLOAD_TYPE_NOT_ALLOWED`` or ``UPLOAD_LIMIT_EXCEEDED`` when the object
      breaks the limits of ``kind``.
    """
    parsed = keys.parse_upload_key(key)
    if parsed is None or tour.storage_prefix is None or parsed != (tour.storage_prefix, kind):
        raise UploadNotFoundError()
    info = await store.head(store.private_bucket, key)
    if info is None:
        raise UploadNotInStorageError()
    content_type = normalize_content_type(info.content_type or "")
    rule = UPLOAD_RULES[kind]
    if content_type not in rule.content_types:
        raise _type_not_allowed(kind, content_type)
    if info.size_bytes > rule.max_bytes:
        raise _limit_exceeded(kind, info.size_bytes)
    return ObjectInfo(info.key, info.size_bytes, content_type, info.etag)


async def abort_upload(
    db: AsyncSession, *, tour_id: str, user_id: int, data: TourUploadAbort
) -> None:
    """Abort the multipart upload (when given) and delete the object if it exists."""
    store: ObjectStore = get_object_store()
    await get_owned_tour(db, tour_id, user_id, lock=True)
    await _tour_upload_key(db, tour_id, user_id, data.key)
    # Inspect all references, including those from a copy that still uses this original.
    attached = await db.scalar(
        select(
            select(Scene.id)
            .join(Tour, Tour.id == Scene.tour_id)
            .where(
                Tour.deleted_at.is_(None), Scene.assets["original"]["key"].as_string() == data.key
            )
            .exists()
            | select(CaptureFrame.id).where(CaptureFrame.r2_key == data.key).exists()
            | select(AIJob.id)
            .where(
                AIJob.status.in_(["pending", "processing"])
                | (
                    (AIJob.status == "failed")
                    & AIJob.job_type.in_(["pano_derive", "pano_preprocess"])
                ),
                (AIJob.input_ref == data.key)
                | (
                    (AIJob.tour_id == tour_id)
                    & (AIJob.job_type == "pano_stitch_v3")
                    & AIJob.payload.contains({"frames": [{"key": data.key}]})
                )
                | (
                    (AIJob.tour_id == tour_id)
                    & (AIJob.job_type == "atlas_draft")
                    & AIJob.payload.contains({"body": {"input_keys": [data.key]}})
                ),
            )
            .exists()
        )
    )
    if attached:
        raise ConflictException("This upload is already in use.", error_code="UPLOAD_IN_USE")
    bucket = store.private_bucket
    if data.multipart_upload_id is not None:
        await store.abort_multipart(bucket, data.key, data.multipart_upload_id)
    await store.delete_object(bucket, data.key)


__all__ = [
    "MULTIPART_PART_BYTES",
    "SINGLE_PUT_MAX_BYTES",
    "UPLOAD_RULES",
    "UploadNotFoundError",
    "UploadNotInStorageError",
    "abort_upload",
    "refresh_upload_ticket",
    "check_upload",
    "complete_upload",
    "create_upload_ticket",
    "get_owned_tour",
    "normalize_content_type",
    "require_stored_upload",
]
