"""Read managed web and depth renditions within the current tour owner's storage."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tours import Tour
from app.schemas.tour_assets import ALLOWED_FRAME_HOSTS
from app.services.r2 import get_object_store, keys
from app.services.tour_ai.helpers import MAX_DOWNLOAD_BYTES


def _jpeg(data: bytes) -> tuple[str, str]:
    """The renderer and panorama derivation both write web-sized JPEG files."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "JPEG" or max(image.size) > 4096:
                raise ValueError("Invalid web rendition")
            image.load()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Invalid web rendition") from exc
    return base64.b64encode(data).decode("ascii"), "image/jpeg"


@dataclass(frozen=True)
class AssemblyMedia:
    prefixes: frozenset[str]
    generated: dict[str, str]

    @classmethod
    async def for_tour(cls, db: AsyncSession, tour: Tour) -> AssemblyMedia:
        # A duplicate can still use its owner's original revision after soft deletion.
        prefixes = await db.scalars(
            select(Tour.storage_prefix).where(
                Tour.user_id == tour.user_id, Tour.storage_prefix.is_not(None)
            )
        )
        return cls(frozenset(p for p in prefixes if p), dict(tour.generated_media or {}))

    async def read(self, url: str, *, depth: bool = False) -> bytes:
        store = get_object_store()
        private = self.generated.get(url)
        key = private or keys.public_key_from_url(url, store.public_url(""))
        parts = key.split("/") if key else []
        if not key or len(parts) < 5 or parts[1] not in self.prefixes:
            raise ValueError("A scene needs a trusted web or depth rendition.")
        if private:
            # Generated URLs are logical identifiers for exact, registered job outputs.
            pattern = r"depth-\d+\.png" if depth else r"web-\d+\.jpg"
            if (
                len(parts) != 5
                or not re.fullmatch(pattern, parts[4])
                or key != keys.job_key(parts[1], parts[3], parts[4])
                or url != "https://generated.invalid/" + hashlib.sha256(key.encode()).hexdigest()
            ):
                raise ValueError("Invalid generated scene rendition.")
        else:
            filename = "depth.png" if depth else "web.jpg"
            if len(parts) != 6 or key != (
                keys.scene_public_base(parts[1], parts[3], parts[4]) + "/" + filename
            ):
                raise ValueError("Invalid managed scene rendition.")
        return await store.get_bytes(
            store.private_bucket if private else store.public_bucket,
            key,
            max_bytes=12 * 1024 * 1024 if depth else MAX_DOWNLOAD_BYTES,
        )

    async def image(self, url: str) -> tuple[str, str]:
        data = await self.read(url)
        return await asyncio.to_thread(_jpeg, data)

    async def vision(
        self, url: str, legacy: Callable[[str], Awaitable[tuple[str, str]]]
    ) -> tuple[str, str]:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.port not in (None, 443)
            or "\\" in url
        ):
            raise ValueError("A scene needs a trusted web variant for vision analysis.")
        if parsed.hostname in ALLOWED_FRAME_HOSTS:
            return await legacy(url)
        return await self.image(url)
