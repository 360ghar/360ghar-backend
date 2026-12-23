"""
Public 360 Virtual Tour API Endpoints.

Unauthenticated endpoints for viewing published tours, tracking viewer events,
and liking tours. Every write from a viewer is rate-limited per IP. Views, events
and likes are counted once per viewer, keyed on the server-side client IP (see the
dedupe windows in services.tour).
"""

from __future__ import annotations

import time
import uuid as _uuid

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, WebSocket, status
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import get_cache_manager
from app.core.database import get_db
from app.core.logging import get_logger
from app.core.utils import utc_now
from app.middleware.rate_limit import get_client_ip
from app.models.enums import TourEventType
from app.models.tours import Tour, TourLike
from app.schemas.pagination import CursorPage, CursorParams, build_cursor_page
from app.schemas.tour import PublicScene, PublicTourWithScenes, TourEventPayload, TourLikeCount
from app.services import tour as tour_service

router = APIRouter()
logger = get_logger(__name__)


async def _is_ip_rate_limited(
    client_ip: str,
    *,
    key_prefix: str,
    limit: int,
    window_s: int,
) -> bool:
    """Return True if ``client_ip`` has exceeded a shared fixed-window limit."""
    now = int(time.time())
    window = now // window_s
    key = f"public_rate_limit:{key_prefix}:{client_ip}:{window}"
    return await get_cache_manager().incr(key, ttl=window_s * 2) > limit


_LIKE_RATE_LIMIT = 10  # max requests
_LIKE_RATE_WINDOW_S = 60  # per window

_EVENT_RATE_LIMIT = 120  # max requests per window (generous for heatmap pings)
_EVENT_RATE_WINDOW_S = 60


async def _is_event_rate_limited(client_ip: str) -> bool:
    return await _is_ip_rate_limited(
        client_ip,
        key_prefix="event",
        limit=_EVENT_RATE_LIMIT,
        window_s=_EVENT_RATE_WINDOW_S,
    )


async def _is_like_rate_limited(client_ip: str) -> bool:
    return await _is_ip_rate_limited(
        client_ip,
        key_prefix="like",
        limit=_LIKE_RATE_LIMIT,
        window_s=_LIKE_RATE_WINDOW_S,
    )


def get_device_type(user_agent: str) -> str:
    """Determine device type from user agent string."""
    user_agent_lower = user_agent.lower()
    if "oculus" in user_agent_lower or "quest" in user_agent_lower:
        return "vr"
    elif any(x in user_agent_lower for x in ["ipad", "tablet", "kindle"]):
        return "tablet"
    elif any(x in user_agent_lower for x in ["mobile", "android", "iphone", "ipod"]):
        return "mobile"
    return "desktop"


def _viewer_session(request: Request, session_id: str | None) -> str | None:
    """The viewer's session id: from the body, the cookie, or the header."""
    return session_id or request.cookies.get("session_id") or request.headers.get("x-session-id")


def _viewer_key(client_ip: str) -> str:
    """Key that counts one viewer once for likes. The client IP, never a client session id."""
    return f"ip:{client_ip}"


async def _get_public_tour(db: AsyncSession, tour_id: str) -> Tour:
    """A published, non-private tour. Anything else is 404."""
    try:
        _uuid.UUID(tour_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Tour not found"
        ) from None
    tour = await tour_service.get_tour(db, tour_id, None, include_scenes=False)
    return tour


@router.get("/tours/{tour_id}", response_model=PublicTourWithScenes, summary="Get public tour")
async def get_public_tour(
    tour_id: str,
    request: Request,
    track: bool = True,
    db: AsyncSession = Depends(get_db),
):
    """
    Get a publicly accessible tour by ID.

    The tour must be published, not private, and not flagged or rejected by
    moderation. Returns the tour with its scenes, hotspots, floor plans and ready
    3D worlds. With track=true (the default) a view is counted once per viewer per
    dedupe window.
    """
    tour = await tour_service.get_tour(db, tour_id, None, include_scenes=True)

    if track:
        try:
            user_agent = request.headers.get("user-agent", "")
            client_ip = get_client_ip(request)
            session_id = _viewer_session(request, None)
            if not await tour_service.is_repeat_viewer_event(
                db,
                tour_id=tour_id,
                event_type=TourEventType.view.value,
                scene_id=None,
                hotspot_id=None,
                ip_address=client_ip,
                window_s=tour_service.VIEW_DEDUPE_WINDOW_S,
            ):
                await tour_service.record_analytics_event(
                    db=db,
                    tour_id=tour_id,
                    event_type=TourEventType.view.value,
                    user_agent=user_agent,
                    ip_address=client_ip,
                    device_type=get_device_type(user_agent),
                    session_id=session_id,
                    event_data={"referrer": request.headers.get("referer")},
                )
        except Exception as e:
            # Don't fail the request if analytics tracking fails
            logger.warning("Failed to track analytics for tour %s: %s", tour_id, e)
            await db.rollback()

    return await tour_service.tour_detail_view(db, tour, None)


@router.get(
    "/tours/{tour_id}/scenes",
    response_model=CursorPage[PublicScene],
    summary="Get public tour scenes",
)
async def get_public_tour_scenes(
    tour_id: str,
    page: CursorParams = Depends(),
    db: AsyncSession = Depends(get_db),
):
    """
    Get the scenes of a publicly accessible tour, in order_index order, with their hotspots.
    """
    items, next_payload, total = await tour_service.get_scenes_page(
        db,
        tour_id,
        None,
        page.decoded(),
        page.limit,
        include_total=page.include_total,
    )
    public_items = [
        tour_service.active_hotspots_only(PublicScene.model_validate(item)) for item in items
    ]
    if public_items:
        from app.services.tour.delivery import for_public

        tour = await _get_public_tour(db, tour_id)
        public_items = [for_public(tour, s) for s in public_items]
    return build_cursor_page(public_items, limit=page.limit, next_payload=next_payload, total=total)


@router.post(
    "/tours/{tour_id}/events",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Track tour event",
)
async def track_tour_event(
    tour_id: str,
    request: Request,
    payload: TourEventPayload = Body(...),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """
    Track one viewer event for a public tour. Returns 204.

    A repeat of the same event by the same viewer inside the dedupe window is
    accepted and not counted again. scene_view events must carry yaw and pitch
    in event_data. Those values feed the heatmap.
    """
    client_ip = get_client_ip(request)
    if await _is_event_rate_limited(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Event rate limit exceeded. Try again later.",
            headers={"Retry-After": str(_EVENT_RATE_WINDOW_S)},
        )

    tour = await _get_public_tour(db, tour_id)

    event_data = dict(payload.event_data or {})
    if "referrer" not in event_data:
        event_data["referrer"] = request.headers.get("referer")

    user_agent = request.headers.get("user-agent", "")
    session_id = _viewer_session(request, payload.session_id)
    event_type = payload.event_type.value
    if payload.share_code and event_type == "session_start" and payload.session_id:
        from app.services.tour.sharing import record_open

        await record_open(
            db, tour.id, payload.share_code, payload.release_generation, payload.session_id
        )
        event_data.pop("referrer", None)

    try:
        if await tour_service.is_repeat_viewer_event(
            db,
            tour_id=tour.id,
            event_type=event_type,
            scene_id=payload.scene_id,
            hotspot_id=payload.hotspot_id,
            ip_address=client_ip,
            window_s=tour_service.EVENT_DEDUPE_WINDOW_S,
        ):
            return Response(status_code=status.HTTP_204_NO_CONTENT)

        await tour_service.record_analytics_event(
            db=db,
            tour_id=tour.id,
            event_type=event_type,
            scene_id=payload.scene_id,
            hotspot_id=payload.hotspot_id,
            user_agent=user_agent,
            ip_address=client_ip,
            device_type=get_device_type(user_agent),
            session_id=session_id,
            event_data=event_data,
        )
    except Exception as e:
        logger.error("Failed to track event for tour %s: %s", tour_id, e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to track event",
        ) from e
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/tours/{tour_id}/like", response_model=TourLikeCount, summary="Like tour")
async def like_tour(
    tour_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Like a public tour. A viewer's second like does not change the count.
    """
    client_ip = get_client_ip(request)
    if await _is_like_rate_limited(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Like rate limit exceeded. Try again later.",
            headers={"Retry-After": str(_LIKE_RATE_WINDOW_S)},
        )

    tour = await _get_public_tour(db, tour_id)
    # Read the key before any commit: the commit expires the row, and a lazy load would fail here.
    tour_pk = tour.id
    session_id = _viewer_session(request, None)
    viewer = _viewer_key(client_ip)

    inserted = (
        await db.execute(
            pg_insert(TourLike)
            .values(tour_id=tour_pk, viewer_key=viewer, created_at=utc_now())
            .on_conflict_do_nothing(index_elements=[TourLike.tour_id, TourLike.viewer_key])
            .returning(TourLike.tour_id)
        )
    ).scalar_one_or_none()

    if inserted is not None:
        # Commits the like row and the tour counter together.
        await tour_service.record_analytics_event(
            db=db,
            tour_id=tour_pk,
            event_type=TourEventType.like.value,
            user_agent=request.headers.get("user-agent", ""),
            ip_address=client_ip,
            session_id=session_id,
            increment_counts=True,
        )
    else:
        await db.rollback()

    count = (await db.execute(select(Tour.like_count).where(Tour.id == tour_pk))).scalar_one()
    return TourLikeCount(like_count=int(count or 0))


@router.delete("/tours/{tour_id}/like", response_model=TourLikeCount, summary="Unlike tour")
async def unlike_tour(
    tour_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Remove this viewer's like from a public tour. Without a like, the count does not change.
    """
    client_ip = get_client_ip(request)
    if await _is_like_rate_limited(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Like rate limit exceeded. Try again later.",
            headers={"Retry-After": str(_LIKE_RATE_WINDOW_S)},
        )

    tour = await _get_public_tour(db, tour_id)
    # Read the key before any commit: the commit expires the row, and a lazy load would fail here.
    tour_pk = tour.id
    session_id = _viewer_session(request, None)
    viewer = _viewer_key(client_ip)

    removed = (
        await db.execute(
            delete(TourLike)
            .where(TourLike.tour_id == tour_pk, TourLike.viewer_key == viewer)
            .returning(TourLike.tour_id)
        )
    ).scalar_one_or_none()

    if removed is not None:
        await tour_service.record_analytics_event(
            db=db,
            tour_id=tour_pk,
            event_type=TourEventType.unlike.value,
            user_agent=request.headers.get("user-agent", ""),
            ip_address=client_ip,
            session_id=session_id,
            increment_counts=True,
        )
    else:
        await db.rollback()

    count = (await db.execute(select(Tour.like_count).where(Tour.id == tour_pk))).scalar_one()
    return TourLikeCount(like_count=int(count or 0))


@router.websocket("/tours/{tour_id}/co-view")
async def co_view(websocket: WebSocket, tour_id: str) -> None:
    """Owner and invited viewers authenticate with the first frame only."""
    from app.services.tour.co_view import serve

    await serve(websocket, tour_id, get_client_ip(websocket))  # type: ignore[arg-type]
