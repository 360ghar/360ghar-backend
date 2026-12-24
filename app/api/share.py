"""
Public HTML endpoints for social share previews.

These routes are intentionally server-rendered (no SPA/JS required for crawlers)
so that Open Graph / Twitter metadata works for link unfurling.
"""

from __future__ import annotations

import html
import json
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.database import get_db
from app.models.enums import (
    SceneProvenance,
    TourStatus,
    TourVisibility,
    WorldProvenance,
    WorldStatus,
)
from app.models.tour_v2 import TourWorld
from app.models.tours import Scene, Tour, TourShareLink
from app.services.tour.moderation import is_publicly_visible

router = APIRouter()


def _allowed_redirect_hosts() -> set[str]:
    hosts: set[str] = set()
    for raw in (settings.PUBLIC_APP_URL, settings.PUBLIC_BASE_URL):
        if not raw:
            continue
        parsed = urlparse(raw)
        if parsed.hostname:
            hosts.add(parsed.hostname.lower())
    return hosts


def _is_safe_absolute_url(url: str, request: Request | None = None) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    allowed = _allowed_redirect_hosts()
    if allowed:
        return parsed.hostname.lower() in allowed
    # No PUBLIC_APP_URL/PUBLIC_BASE_URL configured (e.g. local dev) — fall
    # back to matching the current request's own host so redirects still
    # work locally without allowing arbitrary external hosts.
    if request is not None:
        return parsed.hostname.lower() == (urlparse(str(request.base_url)).hostname or "").lower()
    return False


def _get_frontend_base_url(request: Request) -> str:
    return (
        (settings.PUBLIC_APP_URL or "").rstrip("/")
        or (settings.PUBLIC_BASE_URL or "").rstrip("/")
        or str(request.base_url).rstrip("/")
    )


def _render_tour_share(
    share: tuple[Tour, WorldProvenance | None],
    request: Request,
    redirect: str | None,
    tracked: str | None = None,
) -> HTMLResponse:
    """Render the OG/Twitter share preview HTML for an already-fetched tour."""
    tour, world = share
    tour_id = tour.id
    # Ready scenes only: a scene from an uploaded original has image_url "" until it is derived.
    scenes = [s for s in getattr(tour, "scenes", []) or [] if s.image_url]
    first_scene: Scene | None = scenes[0] if scenes else None

    title = tour.title or "Virtual Tour"
    description = tour.description or "Explore this 360° virtual tour."

    # Lead with the disclosure so a crawler cannot truncate it after a long title.
    # A mixed tour can open on a photograph and still contain rendered rooms.
    origins = {scene.provenance for scene in scenes}
    labels = []
    if world == WorldProvenance.rendered_from_plan or SceneProvenance.rendered_from_plan in origins:
        labels.append("AI visualisation — artist’s impression")
    elif world == WorldProvenance.ai_generated or SceneProvenance.ai_generated in origins:
        labels.append("AI visualisation")
    if SceneProvenance.ai_edited in origins:
        labels.append("AI edited")
    disclosure = " · ".join(labels)
    if disclosure:
        title = f"{disclosure} | {title}"
        description = f"{disclosure}. {description}"
    notice = f"<p>{html.escape(disclosure)}</p>" if disclosure else ""

    image_url = (
        tour.thumbnail_url
        or (first_scene.thumbnail_url if first_scene else None)
        or (first_scene.image_url if first_scene else None)
        or ""
    )

    from app.services.tour.delivery import cover

    image_url = cover(tour, image_url)
    frontend_base = _get_frontend_base_url(request)
    viewer_url = f"{frontend_base}/view/{tour_id}"

    if tracked:
        viewer_url += f"?share_code={tracked}"
    redirect_url = redirect if redirect and _is_safe_absolute_url(redirect, request) else viewer_url
    share_url = str(request.url.replace(query=""))  # never echo ?redirect= into og:url

    title_esc = html.escape(title)
    desc_esc = html.escape(description)
    share_url_esc = html.escape(share_url)
    viewer_url_esc = html.escape(viewer_url)
    redirect_url_esc = html.escape(redirect_url)
    image_url_esc = html.escape(image_url)
    og_image_meta = f'<meta property="og:image" content="{image_url_esc}" />' if image_url else ""
    twitter_image_meta = (
        f'<meta name="twitter:image" content="{image_url_esc}" />' if image_url else ""
    )
    # Escape redirect URL for safe embedding in <script>: prevent </script> injection
    redirect_url_js = json.dumps(redirect_url).replace("</", "<\\/")

    html_doc = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>{title_esc}</title>

    <meta name="description" content="{desc_esc}" />

    <meta property="og:title" content="{title_esc}" />
    <meta property="og:description" content="{desc_esc}" />
    <meta property="og:type" content="website" />
    <meta property="og:url" content="{share_url_esc}" />
    {og_image_meta}

    <meta name="twitter:card" content="summary_large_image" />
    <meta name="twitter:title" content="{title_esc}" />
    <meta name="twitter:description" content="{desc_esc}" />
    {twitter_image_meta}

    <link rel="canonical" href="{viewer_url_esc}" />

    <meta http-equiv="refresh" content="0; url={redirect_url_esc}" />
    <script>
      window.location.replace({redirect_url_js});
    </script>
  </head>
  <body>
    {notice}
    <p>Redirecting to <a href="{redirect_url_esc}">{viewer_url_esc}</a>…</p>
  </body>
</html>
"""

    return HTMLResponse(
        content=html_doc,
        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"},
    )


async def _get_shareable_tour(
    db: AsyncSession, *criteria: ColumnElement[bool]
) -> tuple[Tour, WorldProvenance | None]:
    """Fetch a published, non-private, non-deleted tour (scenes preloaded) or 404.

    A tour that moderation flagged or rejected is also 404.
    """
    # Select only a disclosure value, never world URLs. Prefer the more specific
    # floor-plan notice when multiple kinds of ready world are present.
    origin = (
        select(TourWorld.provenance)
        .where(
            TourWorld.tour_id == Tour.id,
            TourWorld.status == WorldStatus.ready,
            TourWorld.provenance.in_(
                [WorldProvenance.rendered_from_plan, WorldProvenance.ai_generated]
            ),
        )
        .order_by((TourWorld.provenance == WorldProvenance.rendered_from_plan).desc())
        .limit(1)
        .scalar_subquery()
    )
    query = (
        select(Tour, origin)
        .where(and_(Tour.deleted_at.is_(None), *criteria))
        .options(selectinload(Tour.scenes))
    )
    result = await db.execute(query)
    row = result.one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tour not found")
    tour, world = row

    if (
        tour.status != TourStatus.published
        or tour.visibility == TourVisibility.private
        or not is_publicly_visible(tour)
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tour not found")

    return tour, world


@router.get("/share/tours/{tour_id}", response_class=HTMLResponse)
async def tour_share_preview(
    tour_id: str,
    request: Request,
    redirect: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Render Open Graph/Twitter meta tags for a tour and redirect humans to the viewer.

    The optional `redirect` query param allows the caller (frontend) to control where
    humans land after crawlers read the metadata.
    """
    share = await _get_shareable_tour(db, Tour.id == tour_id)
    return _render_tour_share(share, request, redirect)


@router.get("/v/{code}", response_class=HTMLResponse)
async def tour_short_link(
    code: str,
    request: Request,
    redirect: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Short share link for a tour (assigned on publish).

    Resolves the short code and renders the same share preview as
    ``/share/tours/{tour_id}``.
    """
    if len(code) == 32:
        tracked = select(TourShareLink.tour_id).where(
            TourShareLink.code == code, TourShareLink.revoked_at.is_(None)
        )
        share = await _get_shareable_tour(db, Tour.id == tracked.scalar_subquery())
        return _render_tour_share(share, request, None, tracked=code)
    share = await _get_shareable_tour(db, Tour.short_code == code)
    return _render_tour_share(share, request, redirect)


@router.get(
    "/tours-host/{hostname}/view/{tour_id}", response_class=HTMLResponse, include_in_schema=False
)
async def hosted_tour(
    hostname: str, tour_id: str, request: Request, db: AsyncSession = Depends(get_db)
) -> HTMLResponse:
    """A trusted edge injects the normalized customer hostname and private credential."""
    from base64 import b64encode
    from hashlib import sha256

    from app.services.tour.hosted import released_host

    css = "body{margin:0}iframe{border:0;width:100%;height:100vh;display:block}"
    digest = b64encode(sha256(css.encode()).digest()).decode()
    headers = {
        "Cache-Control": "private, no-store",
        "Cloudflare-CDN-Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Security-Policy": (
            "default-src 'none'; frame-ancestors 'none'; object-src 'none'; "
            "base-uri 'none'; form-action 'none'; script-src 'none'; "
            "frame-src https://tours.360ghar.com/embed/; "
            f"style-src 'sha256-{digest}'"
        ),
    }
    if not await released_host(
        db, hostname, tour_id, request.headers.getlist("x-tour-host-secret")
    ):
        return HTMLResponse("Not found", status_code=404, headers=headers)
    return HTMLResponse(
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Virtual tour</title><style>{css}</style></head><body>"
        f'<iframe src="https://tours.360ghar.com/embed/{tour_id}" title="Virtual tour" '
        'allowfullscreen referrerpolicy="no-referrer"></iframe></body></html>',
        headers=headers,
    )
