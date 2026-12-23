"""Public release, owner sharing and gallery controls."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.api_v1.dependencies.auth import get_current_active_user, get_current_admin
from app.config import settings
from app.core.database import get_db
from app.core.exceptions import TourNotFoundException
from app.models.enums import UserRole
from app.models.tours import Tour, TourShareLink, TourShareOpen
from app.schemas.base import UtcDateTime, WriteModel
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.tour import PublicTourWithScenes
from app.schemas.user import User as UserSchema
from app.services.tour import delivery, publication, sharing
from app.services.tour.tours import get_tour, public_tour_view
from app.services.tour.worlds import list_tour_worlds

router = APIRouter()
Db = Annotated[AsyncSession, Depends(get_db)]
Actor = Annotated[UserSchema, Depends(get_current_active_user)]


class FeaturedChoice(WriteModel):
    tour_id: str | None = Field(..., min_length=1, max_length=36)


class FeaturedTour(BaseModel):
    property_id: int
    tour_id: str | None
    virtual_tour_url: str | None


class NewShareLink(WriteModel):
    request_id: UUID


class ShareLink(BaseModel):
    id: str
    code: str
    url: str
    created_at: UtcDateTime
    revoked_at: UtcDateTime | None
    opens: int


def link_view(request: Request, link: TourShareLink, count: int) -> ShareLink:
    base = (settings.PUBLIC_BASE_URL or str(request.base_url)).rstrip("/")
    return ShareLink(
        id=link.id,
        code=link.code,
        url=f"{base}/v/{link.code}",
        created_at=link.created_at,
        revoked_at=link.revoked_at,
        opens=count,
    )


@router.put("/properties/{property_id}/featured-tour", summary="Choose the property gallery tour")
async def choose_featured(
    property_id: Annotated[int, Path(gt=0, lt=2**63)], body: FeaturedChoice, db: Db, actor: Actor
) -> FeaturedTour:
    selected = await publication.select_featured(
        db, property_id, body.tour_id, actor.id, actor.role == UserRole.admin
    )
    return FeaturedTour(
        property_id=property_id,
        tour_id=selected,
        virtual_tour_url=publication.EMBED + selected if selected else None,
    )


@router.post("/tours/{tour_id}/share-links", status_code=201, summary="Create one recipient link")
async def new_share_link(
    tour_id: str, body: NewShareLink, db: Db, actor: Actor, request: Request
) -> ShareLink:
    link = await sharing.create(db, tour_id, actor.id, str(body.request_id))
    count = await db.scalar(
        select(func.count()).select_from(TourShareOpen).where(TourShareOpen.link_id == link.id)
    )
    return link_view(request, link, count or 0)


@router.get(
    "/tours/{tour_id}/share-links", summary="List recipient links with unique session counts"
)
async def list_share_links(
    tour_id: str, db: Db, actor: Actor, request: Request, page: CursorParams = Depends()
) -> CursorPage[ShareLink]:
    filters = {"tour_id": tour_id, "owner": actor.id}
    rows, cursor, total = await sharing.links(
        db, tour_id, actor.id, page.decoded(filters), page.limit, page.include_total
    )
    return CursorPage[ShareLink].model_validate(
        build_cursor_page(
            [link_view(request, link, count) for link, count in rows],
            limit=page.limit,
            next_payload=cursor,
            total=total,
            filters=filters,
        )
    )


@router.delete(
    "/tours/{tour_id}/share-links/{link_id}", status_code=204, summary="Revoke one recipient link"
)
async def revoke_link(tour_id: str, link_id: str, db: Db, actor: Actor) -> Response:
    await sharing.revoke(db, tour_id, actor.id, link_id)
    return Response(status_code=204)


@router.get(
    "/public/tours/{tour_id}/media/{generation}/{resource:path}",
    response_class=StreamingResponse,
    summary="Read a published tour rendition",
)
@router.head(
    "/public/tours/{tour_id}/media/{generation}/{resource:path}",
    include_in_schema=False,
)
async def read_published_media(
    tour_id: str, generation: str, resource: str, request: Request, db: Db
) -> Response:
    return await delivery.serve(db, request, tour_id, resource, generation=generation)


@router.get(
    "/tours/{tour_id}/preview/media/{resource:path}",
    response_class=StreamingResponse,
    summary="Read an owner tour rendition",
)
@router.head(
    "/tours/{tour_id}/preview/media/{resource:path}",
    include_in_schema=False,
)
async def read_owner_media(
    tour_id: str, resource: str, request: Request, db: Db, actor: Actor
) -> Response:
    return await delivery.serve(db, request, tour_id, resource, owner_id=actor.id)


@router.get(
    "/admin/tours/{tour_id}/preview/media/{resource:path}",
    response_class=StreamingResponse,
    summary="Read a review rendition",
)
@router.head(
    "/admin/tours/{tour_id}/preview/media/{resource:path}",
    include_in_schema=False,
)
async def read_review_media(
    tour_id: str,
    resource: str,
    request: Request,
    db: Db,
    _admin: UserSchema = Depends(get_current_admin),
) -> Response:
    return await delivery.serve(db, request, tour_id, resource, admin=True)


class AdminTourPreview(PublicTourWithScenes):
    review_revision: str


@router.get("/admin/tours/{tour_id}/preview", summary="Preview a hidden tour for review")
async def review_preview(
    tour_id: str, response: Response, db: Db, _admin: UserSchema = Depends(get_current_admin)
) -> AdminTourPreview:
    user = await db.scalar(
        select(Tour.user_id).where(Tour.id == tour_id, Tour.deleted_at.is_(None))
    )
    if user is None:
        raise TourNotFoundException()
    tour = await get_tour(db, tour_id, user)
    view = public_tour_view(tour, await list_tour_worlds(db, tour_id, ready_only=True))
    response.headers["Cache-Control"] = "private, no-store"
    media = await delivery.snapshot(db, tour)
    view.plan_models = await delivery.public_plans(db, tour, view, reviewed_media=media)
    preview = delivery.project_room_keys(
        tour, delivery.projection(view, delivery.preview_base(tour, "admin"), media)
    )
    return AdminTourPreview(
        **preview.model_dump(), review_revision=delivery.review_revision(tour, media)
    )
