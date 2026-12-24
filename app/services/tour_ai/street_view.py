"""Street View Publish adapter. No bearer credentials persist or enter job payloads.

Only the operator review tool can attach evidence to the private release manifest. Scene metadata,
client GPS, source enums and plan verification alone cannot grant this action.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
from datetime import UTC
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from PIL import Image
from pydantic import AwareDatetime, BaseModel, Field, SecretStr, StrictBool, ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import (
    ConflictException,
    ForbiddenException,
    ServiceUnavailableException,
    TourNotFoundException,
)
from app.core.http import get_general_client
from app.core.utils import utc_now
from app.models.enums import SceneProvenance, TourModerationStatus, TourVisibility
from app.models.tour_v2 import TourRequestKey
from app.models.tours import Scene, Tour
from app.schemas.base import WriteModel
from app.services.r2 import get_object_store, keys
from app.services.r2.service import ObjectStoreError
from app.services.tour.delivery import fingerprint, token_for
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.publication import live
from app.services.tour.request_keys import identify_request

BASE = "https://streetviewpublish.googleapis.com"
MAX_BYTES = 32 * 1024 * 1024
PENDING = "pending-google-result"


class StreetViewPublish(WriteModel):
    scene_id: str = Field(min_length=1, max_length=36)
    release_generation: UUID
    consent: StrictBool
    external_publication_acknowledged: StrictBool


class StreetViewReceipt(BaseModel):
    photo_id: str


class CaptureProof(BaseModel):
    owner_id: int
    tour_id: str
    scene_id: str
    generation: UUID
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    captured_at: AwareDatetime
    latitude: Annotated[float, Field(ge=-90, le=90)]
    longitude: Annotated[float, Field(ge=-180, le=180)]
    heading: Annotated[float, Field(ge=0, lt=360)]
    verified_capture: StrictBool
    redaction_reviewed: StrictBool
    ai_edited: StrictBool


def denied() -> ConflictException:
    return ConflictException(
        detail="An approved public release with verified capture and reviewed redaction is required.",
        error_code="STREET_VIEW_NOT_ELIGIBLE",
    )


async def eligible(
    db: AsyncSession, tour: Tour, body: StreetViewPublish, *, reviewed: CaptureProof | None = None
) -> tuple[str, CaptureProof]:
    if not (
        settings.TOUR_MEDIA_ORIGIN_LOCKED
        and live(tour)
        and tour.is_public
        and tour.visibility == TourVisibility.public
        and tour.moderation_status == TourModerationStatus.approved
        and tour.release_generation == str(body.release_generation)
        and tour.release_manifest
        and tour.storage_prefix
    ):
        raise denied()
    scene = await db.scalar(
        select(Scene)
        .where(Scene.id == body.scene_id, Scene.tour_id == tour.id)
        .execution_options(populate_existing=True)
    )
    if (
        not scene
        or not scene.is_processed
        or scene.provenance not in (SceneProvenance.camera_360, SceneProvenance.phone_stitch)
    ):
        raise denied()
    url = scene.image_url
    key = keys.public_key_from_url(url, settings.R2_PUBLIC_BASE_URL)
    source = tour.release_manifest.get(token_for(url), {})
    # Accept only the current managed web rendition. A copied or generated asset fails closed.
    parsed = keys.parse_tour_key(key) if key else None
    if (
        not key
        or parsed != (tour.storage_prefix, "scenes")
        or len(key.split("/")) != 6
        or key.split("/")[3] != scene.id
        or not key.endswith("/web.jpg")
        or source.get("key") != key
        or source.get("private") is not False
    ):
        raise denied()
    try:
        proof = reviewed or CaptureProof.model_validate(source.get("street_view_proof"))
    except ValidationError:
        raise denied() from None
    reviewed_media = {
        token: {k: v for k, v in entry.items() if k != "street_view_proof"}
        for token, entry in tour.release_manifest.items()
    }
    if (
        not proof.verified_capture
        or proof.ai_edited
        or not proof.redaction_reviewed
        or proof.captured_at > utc_now()
        or proof.scene_id != scene.id
        or proof.owner_id != tour.user_id
        or proof.tour_id != tour.id
        or proof.generation != body.release_generation
        or fingerprint(reviewed_media) != tour.reviewed_digest
    ):
        raise denied()
    return key, proof


def sanitized(data: bytes, proof: CaptureProof) -> bytes:
    """Decode only the attested derivative. Replace EXIF and XMP with sphere geometry."""
    if hashlib.sha256(data).hexdigest() != proof.sha256:
        raise denied()
    with Image.open(io.BytesIO(data), formats=["JPEG", "WEBP", "PNG"]) as image:
        w, h = image.size
        if w != 2 * h or not 3840 <= w <= 4096:
            raise denied()
        rgb = image.convert("RGB")
    rgb.info.clear()
    xmp = f"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:GPano="http://ns.google.com/photos/1.0/panorama/"
 GPano:ProjectionType="equirectangular" GPano:UsePanoramaViewer="True"
 GPano:PoseHeadingDegrees="{proof.heading}" GPano:FullPanoWidthPixels="{w}"
 GPano:FullPanoHeightPixels="{h}" GPano:CroppedAreaImageWidthPixels="{w}"
 GPano:CroppedAreaImageHeightPixels="{h}" GPano:CroppedAreaLeftPixels="0"
 GPano:CroppedAreaTopPixels="0"/></rdf:RDF></x:xmpmeta>"""
    buf = io.BytesIO()
    rgb.save(buf, "JPEG", quality=94, xmp=xmp.encode())
    return buf.getvalue()


def upload_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "streetviewpublish.googleapis.com"
        or not re.fullmatch(r"/media/user/[a-zA-Z0-9_-]+/photo/[a-zA-Z0-9_-]+", parts.path)
        or parts.fragment
    ):
        raise ValueError("Invalid Google upload endpoint")
    return url


async def send(token: SecretStr, proof: CaptureProof, data: bytes) -> StreetViewReceipt:
    # https://developers.google.com/streetview/publish/resumable-uploads
    client = get_general_client()

    async def post(
        url: str, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        response = await client.post(
            url,
            follow_redirects=False,
            timeout=12,
            headers={"Authorization": "Bearer " + token.get_secret_value(), **(headers or {})},
            **kwargs,
        )
        if response.status_code in (401, 403):
            raise ForbiddenException(
                detail="Authorize Google Street View publishing.", error_code="GOOGLE_AUTH_REQUIRED"
            )
        return response.raise_for_status()

    start = await post(BASE + "/v1/photo:startUpload")
    target = upload_url(start.json()["uploadUrl"])
    session = await post(
        target,
        {
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Header-Content-Length": str(len(data)),
            "X-Goog-Upload-Header-Content-Type": "image/jpeg",
            "X-Goog-Upload-Command": "start",
        },
    )
    await post(
        upload_url(session.headers["X-Goog-Upload-URL"]),
        {
            "X-Goog-Upload-Command": "upload, finalize",
            "X-Goog-Upload-Offset": "0",
            "Content-Type": "image/jpeg",
        },
        content=data,
    )
    result = await post(
        BASE + "/v1/photo",
        json={
            "uploadReference": {"uploadUrl": target},
            "pose": {"latLngPair": {"latitude": proof.latitude, "longitude": proof.longitude}},
            "captureTime": proof.captured_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        },
    )
    photo_id = result.json()["photoId"]["id"]
    if (
        not isinstance(photo_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", photo_id)
        or photo_id == PENDING
    ):
        raise ValueError("Invalid photo receipt")
    return StreetViewReceipt(photo_id=photo_id)


async def publish(
    db: AsyncSession,
    tour_id: str,
    user_id: int,
    body: StreetViewPublish,
    request_id: str,
    token: SecretStr,
) -> StreetViewReceipt:
    if not body.consent or not body.external_publication_acknowledged:
        raise ForbiddenException(
            detail="Explicit consent for public sharing on Google is required.",
            error_code="STREET_VIEW_CONSENT_REQUIRED",
        )
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,4096}", token.get_secret_value()):
        raise ForbiddenException(
            detail="Authorize Google Street View publishing.", error_code="GOOGLE_AUTH_REQUIRED"
        )
    scope = f"street-view/{tour_id}"
    identity = await identify_request(db, user_id, scope, request_id, body)
    tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)
    key, proof = await eligible(db, tour, body)
    if identity.resource_id == PENDING:
        raise ConflictException(
            detail="Check Google for an existing publication before trying again.",
            error_code="STREET_VIEW_RESULT_UNKNOWN",
        )
    if identity.resource_id:
        return StreetViewReceipt(photo_id=identity.resource_id)
    assert identity.row is not None
    receipt_key = (user_id, scope, identity.row.key_hash)
    await db.commit()
    try:
        async with asyncio.timeout(20):
            store = get_object_store()
            data = await store.get_bytes(store.public_bucket, key, max_bytes=MAX_BYTES)
            jpeg = await asyncio.to_thread(sanitized, data, proof)
    except (TimeoutError, OSError, ValueError, ObjectStoreError, Image.DecompressionBombError):
        raise denied() from None
    # Reserve before the irreversible call. Never retry an ambiguous Google outcome.
    reserved = await identify_request(db, user_id, scope, request_id, body)
    if reserved.resource_id:
        raise ConflictException(
            detail="Another publication has been submitted.",
            error_code="STREET_VIEW_RESULT_UNKNOWN",
        )
    reserved.bind(db, PENDING)
    await db.commit()
    db.expire(tour)
    try:
        tour = await get_owned_live_tour(db, tour_id, user_id, lock=True)
        if await eligible(db, tour, body) != (key, proof):
            raise denied()
    except (TourNotFoundException, ConflictException):
        # The locked recheck failed before any provider request. Release only our
        # reservation. Once send() starts its outcome may be unknowable.
        await db.execute(
            delete(TourRequestKey).where(
                TourRequestKey.user_id == user_id,
                TourRequestKey.scope == scope,
                TourRequestKey.key_hash == receipt_key[2],
                TourRequestKey.resource_id == PENDING,
            )
        )
        await db.commit()
        raise
    try:
        async with asyncio.timeout(30):
            result = await send(token, proof, jpeg)
    except (TimeoutError, httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
        raise ServiceUnavailableException(
            detail="Check Google before trying again.", error_code="STREET_VIEW_RESULT_UNKNOWN"
        ) from None
    receipt = await db.get(TourRequestKey, receipt_key)
    if receipt is None:
        raise ConflictException(
            detail="Publication receipt unavailable.", error_code="STREET_VIEW_RESULT_UNKNOWN"
        )
    receipt.resource_id = result.photo_id
    await db.commit()
    return result


async def record_review(db: AsyncSession, evidence: CaptureProof) -> None:
    """Privileged operator action. Never accept this proof on an owner endpoint."""
    tour = await db.scalar(
        select(Tour)
        .where(Tour.id == evidence.tour_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not tour or not tour.release_manifest:
        raise denied()
    body = StreetViewPublish(
        scene_id=evidence.scene_id,
        release_generation=evidence.generation,
        consent=False,
        external_publication_acknowledged=False,
    )
    key, _ = await eligible(db, tour, body, reviewed=evidence)
    store = get_object_store()
    data = await store.get_bytes(store.public_bucket, key, max_bytes=MAX_BYTES)
    await asyncio.to_thread(sanitized, data, evidence)
    tour.release_manifest = {
        token: {**entry, "street_view_proof": evidence.model_dump(mode="json")}
        if entry["key"] == key
        else entry
        for token, entry in tour.release_manifest.items()
    }
    await db.flush()


def verified_scenes(tour: Tour, scenes: list[Any]) -> None:
    """Project the decision only. Never project the proof, time or coordinates."""
    manifest = tour.release_manifest or {}
    for scene in scenes:
        scene.verified_capture = False
    if tour.moderation_status != TourModerationStatus.approved or not live(tour):
        return
    if not any("street_view_proof" in item for item in manifest.values()):
        return
    media = {
        token: {k: v for k, v in item.items() if k != "street_view_proof"}
        for token, item in manifest.items()
    }
    if fingerprint(media) != tour.reviewed_digest:
        return
    for scene in scenes:
        entry = manifest.get(token_for(scene.image_url), {})
        try:
            proof = CaptureProof.model_validate(entry.get("street_view_proof"))
        except ValidationError:
            continue
        scene.verified_capture = bool(
            proof.verified_capture
            and proof.redaction_reviewed
            and not proof.ai_edited
            and scene.provenance in (SceneProvenance.camera_360, SceneProvenance.phone_stitch)
            and scene.is_processed
            and proof.captured_at <= utc_now()
            and proof.scene_id == scene.id
            and proof.tour_id == tour.id
            and proof.owner_id == tour.user_id
            and str(proof.generation) == tour.release_generation
        )
