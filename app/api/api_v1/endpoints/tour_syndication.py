"""Owner-initiated publication to an independently managed Google account."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user
from app.core.database import get_db
from app.schemas.user import User as UserSchema
from app.services.tour_ai import street_view

router = APIRouter()


@router.post(
    "/{tour_id}/street-view", response_model=street_view.StreetViewReceipt, status_code=201
)
async def publish_street_view(
    tour_id: str,
    body: street_view.StreetViewPublish,
    response: Response,
    idempotency_key: Annotated[UUID, Header()],
    google: Annotated[SecretStr, Header(alias="X-Google-Access-Token")],
    db: Annotated[AsyncSession, Depends(get_db)],
    owner: Annotated[UserSchema, Depends(get_current_active_user)],
) -> street_view.StreetViewReceipt:
    """Publish one approved panorama to Google using temporary streetviewpublish OAuth.

    This shares the panorama, verified location and capture time publicly. Removing
    the 360Ghar tour cannot remove Google's copy. Manage that copy with Google.
    Reuse the same request UUID on retry. An uncertain result requires manual
    reconciliation in the Google account before any new attempt.
    """
    response.headers["Cache-Control"] = "private, no-store"
    return await street_view.publish(db, tour_id, owner.id, body, str(idempotency_key), google)
