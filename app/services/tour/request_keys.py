"""Serialize each create attempt until its resource and receipt commit together."""

from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256

from pydantic import BaseModel
from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException
from app.models.tour_v2 import TourRequestKey


@dataclass(frozen=True)
class RequestIdentity:
    row: TourRequestKey | None = None
    resource_id: str | None = None

    def bind(self, db: AsyncSession, resource_id: str) -> None:
        """Save the receipt in the same transaction as the new resource."""
        if self.row is not None:
            self.row.resource_id = resource_id
            db.add(self.row)


async def identify_request(
    db: AsyncSession, user_id: int, scope: str, key: str | None, body: BaseModel
) -> RequestIdentity:
    """A caller must check the owner and current state before returning a replay."""
    if key is None:
        return RequestIdentity()
    digest = sha256(f"{user_id}/{scope}/{key}".encode()).digest()
    signature = sha256(
        json.dumps(
            body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    # The lock also covers a missing receipt. The full key identifies the row.
    lock = int.from_bytes(digest[:8], "big", signed=True)
    await db.execute(select(func.pg_advisory_xact_lock(cast(lock, BigInteger))))
    existing = await db.get(TourRequestKey, (user_id, scope, digest.hex()), populate_existing=True)
    if existing is not None:
        if existing.request_hash != signature:
            raise ConflictException(
                detail="This Idempotency-Key already identifies a different request.",
                error_code="IDEMPOTENCY_KEY_CONFLICT",
            )
        return RequestIdentity(resource_id=existing.resource_id)
    return RequestIdentity(
        row=TourRequestKey(
            user_id=user_id, scope=scope, key_hash=digest.hex(), request_hash=signature
        )
    )
