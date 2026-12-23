"""Paid World Labs Atlas v2. Only redacted perspective photos can leave the service."""

from __future__ import annotations

import asyncio
import base64
import io
import math
import re
import struct
import zlib
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

import cv2
import httpx
import numpy as np
import zstandard as zstd
from PIL import Image, ImageOps
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.database import get_bg_session_factory
from app.core.exceptions import ConflictException
from app.models.enums import (
    AIJobType,
    TourStatus,
    TourUploadKind,
    WorldFormat,
    WorldKind,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import TourWorld
from app.models.tours import AIJob, Tour
from app.schemas.tour_builds import AtlasDraft
from app.services.r2 import get_object_store, keys
from app.services.tour.delivery import register_generated
from app.services.tour.helpers import get_owned_live_tour
from app.services.tour.request_keys import identify_request
from app.services.tour.worlds import MAX_WORLDS_PER_TOUR
from app.services.tour_ai.job_registry import JobContext, NonRetryableJobError
from app.services.tour_ai.jobs import cancel_ai_job, complete_job, enqueue_job, lock_runner_output
from app.services.tour_ai.world_providers.base import (
    WorldBuildNotSupported,
    WorldBuildRequest,
    WorldProviderNotConfigured,
)
from app.services.tour_media.providers.privacy import get_privacy_detector
from app.services.tour_media.uploads import require_stored_upload

BASE = "https://api.atlas.worldlabs.ai/api/v2"


def _download_hosts() -> set[str]:
    hosts = {host.strip().lower() for host in settings.ATLAS_DOWNLOAD_HOSTS.split(",")}
    # Only exact DNS names. A bad entry must stop the job before the first paid call.
    pattern = r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
    if any(len(host) > 253 or not re.fullmatch(pattern, host) for host in hosts):
        return set()
    return hosts


def enabled() -> None:
    if (
        settings.WORLD_PROVIDER != "atlas"
        or not settings.ATLAS_API_KEY.strip()
        or not _download_hosts()
        or not settings.ATLAS_PAID_NO_TRAINING
    ):
        raise WorldProviderNotConfigured(
            detail="Atlas requires approved download hosts and a paid account with confirmed training opt-out."
        )


class AtlasProvider:
    name = "atlas"

    def supports(self, request: WorldBuildRequest) -> bool:
        enabled()
        return (
            request.source == "photos"
            and request.kind == WorldKind.splat
            and request.params.get("consent") is True
            and request.params.get("mode") in ("draft", "restyle")
            and 2 <= len(request.input_keys) <= 12
        )

    async def start_build(
        self, db: AsyncSession, request: WorldBuildRequest
    ) -> tuple[TourWorld, AIJob]:
        if not self.supports(request):
            raise WorldBuildNotSupported(
                detail="Atlas requires consent and translated perspective stills."
            )
        body = AtlasDraft.model_validate(
            {
                "input_keys": request.input_keys,
                **{k: v for k, v in request.params.items() if k != "key"},
            }
        )
        uid, tid = request.user_id, request.tour_id
        identity = await identify_request(db, uid, f"atlas/{tid}", request.params.get("key"), body)
        tour = await get_owned_live_tour(db, tid, uid, lock=True)
        if identity.resource_id:
            old = await db.get(TourWorld, identity.resource_id)
            saved = await db.get(AIJob, old.job_id) if old and old.job_id else None
            if not old or old.tour_id != tid or not saved or saved.user_id != uid:
                raise ConflictException(
                    detail="Draft has been removed.", error_code="BUILD_REMOVED"
                )
            return old, saved
        count = await db.scalar(select(func.count(TourWorld.id)).where(TourWorld.tour_id == tid))
        if tour.status != TourStatus.draft or (count or 0) >= MAX_WORLDS_PER_TOUR:
            raise ConflictException(
                detail="Use a draft with a free world slot.", error_code="BUILD_NEEDS_DRAFT"
            )
        store = get_object_store()
        versions = {}
        for key in body.input_keys:
            info = await require_stored_upload(store, tour, key, TourUploadKind.capture_frame)
            if not info.etag or info.etag.startswith("W/"):
                raise WorldBuildNotSupported(
                    detail="Upload the photos again to confirm the version."
                )
            versions[key] = info.etag
            if info.size_bytes > 12 * 1024**2:
                raise WorldBuildNotSupported(detail="Photo exceeds 12 MiB.")
        world_id = str(uuid4())
        job = await enqueue_job(
            db,
            user_id=uid,
            tour_id=tid,
            job_type=AIJobType.atlas_draft,
            payload={
                "world_id": world_id,
                "body": body.model_dump(mode="json"),
                "versions": versions,
            },
            commit=False,
        )
        world = TourWorld(
            id=world_id,
            tour_id=tid,
            job_id=job.id,
            kind=WorldKind.splat,
            format=WorldFormat.spz,
            status=WorldStatus.pending,
            provenance=WorldProvenance.ai_generated,
        )
        db.add(world)
        identity.bind(db, world.id)
        await db.commit()
        return world, job

    async def cancel(self, db: AsyncSession, job_id: str, user_id: int) -> bool:
        enabled()
        job = await db.get(AIJob, job_id)
        if not job or job.job_type != AIJobType.atlas_draft or job.user_id != user_id:
            return False
        return await cancel_ai_job(db, job_id, user_id)


def private_still(data: bytes) -> str:
    """Drop EXIF/GPS, reject spherical sources and redact before upload."""
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as im:
        if (
            im.width * im.height > 32_000_000
            or not 0.5 < im.width / im.height < 1.92
            or b"GPano:" in data
        ):
            raise ValueError("Perspective photographs only")
        img = ImageOps.exif_transpose(im).convert("RGB")
        img.thumbnail((1280, 1280))
        frame = np.asarray(img)[:, :, ::-1].copy()
    detector = get_privacy_detector()
    if detector.name == "fake":
        raise ValueError("A real privacy detector is required")
    for detection in detector.detect(frame):
        x, y, w, h = detection.box
        frame[max(0, y - h // 5) : y + h + h // 5, max(0, x - w // 5) : x + w + w // 5] = 96
    ok, encoded = cv2.imencode(".jpg", frame)
    if not ok:
        raise ValueError("Image encoding failed")
    return "data:image/jpeg;base64," + base64.b64encode(encoded.tobytes()).decode()


async def task(
    client: httpx.AsyncClient, job: str, name: str, body: dict[str, Any]
) -> dict[str, Any]:
    enabled()
    headers = {"WLT-Api-Key": settings.ATLAS_API_KEY, "Idempotency-Key": f"{job}-{name}"}
    response = await client.post(
        f"{BASE}/tasks:{name}",
        headers=headers,
        json={**body, "purgeContentOnOperationCompletion": True},
    )
    for _ in range(180):
        response.raise_for_status()
        op = response.json()
        if op.get("done"):
            if op.get("error") or not isinstance(op.get("response"), dict):
                raise ValueError("Task unsuccessful")
            return dict(op["response"])
        await asyncio.sleep(2)
        response = await client.get(
            f"{BASE}/operations/{quote(op['id'], safe='')}", headers=headers
        )
    raise ValueError("Task timeout")


_MAX_SPLATS = 500_000
_MAX_BYTES = 64 * 1024**2
_SH_CHANNELS = (0, 3, 8, 15, 24)


def _attributes(header: bytes, *, legacy: bool) -> tuple[int, int, list[int]]:
    """Check the core SPZ profile and derive byte counts independently of the TOC."""
    if len(header) != 16:
        raise ValueError("Incomplete SPZ header")
    magic, version, count, degree, bits, flags, streams = struct.unpack("<4sIIBBBB", header)
    if (
        magic != b"NGSP"
        or (version not in (1, 2, 3) if legacy else version != 4)
        or not 1 <= count <= _MAX_SPLATS
        or degree >= len(_SH_CHANNELS)
        or bits > 23
        or flags not in (0, 1)  # Antialiasing only. Never forward opaque vendor extensions.
    ):
        raise ValueError("Unsupported SPZ profile")
    widths = [6 if version == 1 else 9, 1, 3, 3, 3 if version <= 2 else 4]
    if degree:
        widths.append(3 * _SH_CHANNELS[degree])
    if streams != (0 if legacy else len(widths)):
        raise ValueError("Unexpected SPZ stream count")
    return version, count, [count * width for width in widths]


def _legacy_splats(data: bytes) -> int:
    # Exactly one gzip member, including its CRC. The extra byte exposes excess
    # decoded data without allocating according to the untrusted gzip trailer.
    decoder = zlib.decompressobj(31)
    header = decoder.decompress(data, 16)
    version, count, sizes = _attributes(header, legacy=True)
    expected = sum(sizes)
    payload = decoder.decompress(decoder.unconsumed_tail, expected + 1)
    if len(payload) != expected or not decoder.eof or decoder.unused_data:
        raise ValueError("Incomplete or oversized SPZ payload")
    if version == 1 and not np.isfinite(np.frombuffer(payload, dtype="<f2", count=count * 3)).all():
        raise ValueError("Invalid half-precision SPZ coordinates")
    return count


def _v4_splats(data: bytes) -> int:
    _, count, sizes = _attributes(data[:16], legacy=False)
    start = 32 + 16 * len(sizes)
    if len(data) < start or data[16:32] != struct.pack("<I12x", 32):
        raise ValueError("Unexpected SPZ table or extension")
    decoder = zstd.ZstdDecompressor()
    for index, expected in enumerate(sizes):
        compressed, decoded = struct.unpack_from("<QQ", data, 32 + index * 16)
        end = start + compressed
        if decoded != expected or not compressed or end > len(data):
            raise ValueError("Invalid SPZ stream sizes")
        frame = data[start:end]
        # zstandard's one-shot API can ignore max_output_size for frames
        # declaring a content size. Check both that and the window first.
        info = zstd.get_frame_parameters(frame)
        if info.content_size != expected or info.window_size > _MAX_BYTES or info.dict_id:
            raise ValueError("Invalid SPZ compression parameters")
        if (
            len(decoder.decompress(frame, max_output_size=expected, allow_extra_data=False))
            != expected
        ):
            raise ValueError("Truncated SPZ stream")
        start = end
    if start != len(data):
        raise ValueError("Trailing SPZ data")
    return count


def splat_count(data: bytes) -> int:
    """Decode every stream before storing a ready draft. At most 46 MB decoded."""
    if len(data) > _MAX_BYTES:
        raise ValueError("SPZ too large")
    try:
        return _legacy_splats(data) if data.startswith(b"\x1f\x8b") else _v4_splats(data)
    except (zlib.error, zstd.ZstdError) as exc:
        raise ValueError("Invalid compressed SPZ") from exc


async def generate(
    client: httpx.AsyncClient,
    job: str,
    body: AtlasDraft,
    images: list[str],
    *,
    guard: Callable[[], Awaitable[None]],
) -> bytes:
    if len(set(images)) < 2:
        raise ValueError("Camera translation required")
    await guard()
    result = await task(
        client,
        job,
        "images2PosedRGBD",
        {
            "frames": [{"imageAsset": {"base64": s}} for s in images],
            "refinePoses": True,
            **({"targetResolution": [1280, 720]} if body.mode == "restyle" else {}),
        },
    )
    frames = [{k: f[k] for k in ("imageAsset", "camera", "depth")} for f in result["frames"]]
    if len(frames) < 2:
        raise ValueError("Insufficient cameras")
    positions = [frame["camera"]["extrinsics"]["position"] for frame in frames]
    if (
        any(len(p) != 3 or not all(math.isfinite(v) for v in p) for p in positions)
        or max(math.dist(p, positions[0]) for p in positions) < 0.01
    ):
        raise ValueError("Move the camera between photographs")
    if body.mode == "restyle":
        await guard()
        # Chisel requires a 1280x720 camera and rejects depth confidence maps.
        targets = [
            {**frame, "depth": {"depthAsset": frame["depth"]["depthAsset"]}} for frame in frames
        ]
        edit = await task(
            client,
            job,
            "atlasChisel",
            {"targetFrames": targets, "prompt": body.prompt, "returnDepth": True},
        )
        frames = edit["frames"]
        if not frames or any(not f.get("depth") for f in frames):
            raise ValueError("Missing restyle depth")
    await guard()
    splats = await task(
        client,
        job,
        "posedImages2Splats",
        {"posedFrames": frames, "refine": False, "targetSplatCounts": [_MAX_SPLATS]},
    )
    asset = splats["draftSplat"]
    if asset.get("base64"):
        encoded = asset["base64"].split(",")[-1]
        if len(encoded) > 14 * 1024**2:
            raise ValueError("Oversize inline asset")
        return base64.b64decode(encoded, validate=True)
    url = asset.get("url")
    if not url:
        response = await client.post(
            f"{BASE}/assets/{quote(asset['assetId'], safe='')}:createReadUrl",
            headers={"WLT-Api-Key": settings.ATLAS_API_KEY},
            json={},
        )
        response.raise_for_status()
        url = response.json()["readUrl"]
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or target.username is not None
        or target.port not in (None, 443)
        or target.hostname not in _download_hosts()
    ):
        raise ValueError("Unapproved asset host")
    data = bytearray()
    async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as download:
        download.raise_for_status()
        if download.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("Unexpected transport encoding")
        async for chunk in download.aiter_bytes(256 * 1024):
            if len(data) + len(chunk) > _MAX_BYTES:
                raise ValueError("SPZ too large")
            data.extend(chunk)
    return bytes(data)


async def run_atlas(ctx: JobContext) -> None:
    enabled()
    if not ctx.tour_id:
        raise NonRetryableJobError("Missing tour")
    body = AtlasDraft.model_validate(ctx.payload["body"])
    factory = get_bg_session_factory()
    store = get_object_store()

    async def verify_inputs(tour: Tour) -> None:
        for source in body.input_keys:
            info = await require_stored_upload(store, tour, source, TourUploadKind.capture_frame)
            if not info.etag or info.etag != ctx.payload.get("versions", {}).get(source):
                raise NonRetryableJobError("Selected photo changed")

    async with factory() as db:
        tour = await get_owned_live_tour(db, ctx.tour_id, ctx.user_id)
        if tour.status != TourStatus.draft or not tour.storage_prefix:
            raise NonRetryableJobError("Missing draft")
        key = keys.job_key(tour.storage_prefix, ctx.job_id, "world.spz")
        await verify_inputs(tour)
        await db.rollback()
        try:
            photos = []
            for source in body.input_keys:
                data = await store.get_bytes(
                    store.private_bucket,
                    source,
                    max_bytes=12 * 1024**2,
                    if_match=ctx.payload["versions"][source],
                )
                photos.append(await asyncio.to_thread(private_still, data))

            async def guard() -> None:
                if not ctx.tour_id:
                    raise NonRetryableJobError("Missing tour")
                await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
                current = await get_owned_live_tour(db, ctx.tour_id, ctx.user_id)
                if current.status != TourStatus.draft:
                    raise NonRetryableJobError("Draft is no longer active")
                await db.rollback()

            async with (
                asyncio.timeout(900),
                httpx.AsyncClient(timeout=45.0, follow_redirects=False) as client,
            ):
                spz = await generate(client, ctx.job_id, body, photos, guard=guard)
            count = await asyncio.to_thread(splat_count, spz)
        except (ValueError, KeyError, TypeError, OSError, httpx.HTTPError, IndexError) as exc:
            raise NonRetryableJobError(
                f"Atlas did not produce a usable draft ({type(exc).__name__})"
            ) from None
        await lock_runner_output(db, ctx.job_id, ctx.user_id, ctx.tour_id)
        tour = await get_owned_live_tour(db, ctx.tour_id, ctx.user_id, lock=True)
        world = await db.scalar(
            select(TourWorld)
            .where(
                TourWorld.tour_id == ctx.tour_id,
                TourWorld.id == ctx.payload["world_id"],
                TourWorld.job_id == ctx.job_id,
            )
            .with_for_update()
        )
        if not world or tour.status != TourStatus.draft:
            raise NonRetryableJobError("Draft no longer exists")
        # A presigned PUT can outlive the initial check. Only materialize the
        # result if every selected still matches the owner-approved version.
        await verify_inputs(tour)
        await store.put_bytes(
            store.private_bucket, key, spz, content_type="application/octet-stream"
        )
        world.url = register_generated(tour, key)
        world.splat_count = count
        world.status = WorldStatus.ready
        await complete_job(
            db,
            ctx.job_id,
            ctx.worker_id,
            {"outputs": {"world.spz": key}, "data": {"mode": body.mode}},
        )
