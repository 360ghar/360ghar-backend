from __future__ import annotations

from enum import Enum

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import RedirectResponse

from app.api.api_v1.dependencies.query_params import reject_unknown_query_params
from app.api.api_v1.endpoints import (
    # AI Agent
    admin_content,
    agent_chat,
    agents,
    ai,
    amenities,
    auth,
    blog,
    bookings,
    # Guided capture (mobile)
    capture,
    content,
    core,
    custom_domains,
    customer,
    dashboard,
    # Data Hub
    data_hub,
    design_studio,
    flatmates,
    flatmates_admin,
    floor_plans,
    hotspots,
    imagery,
    leads,
    legal_draft,
    listing_draft,
    nl_search,
    notifications,
    oauth,
    operations,
    pm_applications,
    pm_assignments,
    pm_dashboard,
    pm_documents,
    pm_expenses,
    pm_inspections,
    pm_leases,
    pm_maintenance,
    pm_properties,
    pm_rent,
    pm_reports,
    pm_tenants,
    properties,
    public,
    scenes,
    stays_chat,
    swipes,
    tour_builds,
    # 360 Virtual Tours
    tour_geo,
    tour_intake,
    tour_publication,
    tour_syndication,
    tour_uploads,
    tour_worlds,
    tours,
    tours_admin,
    upload,
    users,
    vastu,
    visits,
    webhooks,
)
from app.config import settings

redirect_router = APIRouter()


@redirect_router.get("/health", include_in_schema=False)
async def api_v1_health_redirect() -> RedirectResponse:
    """Redirect /api/v1/health to the root /health endpoint."""
    return RedirectResponse(url="/health", status_code=307)


@redirect_router.get("/ready", include_in_schema=False)
async def api_v1_ready_redirect() -> RedirectResponse:
    """Redirect /api/v1/ready to the root /ready endpoint."""
    return RedirectResponse(url="/ready", status_code=307)


def register_api_routes(app: FastAPI) -> None:
    """Include every versioned router straight in the app.

    A router between them would build each route, with its models, a second time.
    """

    def include(
        router: APIRouter, *, prefix: str = "", tags: list[str | Enum] | None = None
    ) -> None:
        app.include_router(
            router,
            prefix=settings.API_V1_STR + prefix,
            tags=tags,
            dependencies=[Depends(reject_unknown_query_params)],
        )

    include(redirect_router)
    include(auth.router, prefix="/auth", tags=["auth"])
    include(content.router, prefix="/content", tags=["content"])
    include(admin_content.router, prefix="/admin/content", tags=["content-admin"])
    include(imagery.router, tags=["imagery"])
    include(imagery.admin_router, prefix="/admin/imagery", tags=["imagery-admin"])
    include(users.router, prefix="/users", tags=["users"])
    include(nl_search.router, prefix="/properties", tags=["properties"])
    include(properties.router, prefix="/properties", tags=["properties"])
    include(visits.router, prefix="/visits", tags=["visits"])
    include(leads.router, prefix="/leads", tags=["leads"])
    include(bookings.router, prefix="/bookings", tags=["bookings"])
    include(stays_chat.router, prefix="/bookings", tags=["bookings"])
    include(swipes.router, prefix="/swipes", tags=["swipes"])
    include(agents.router, prefix="/agents", tags=["agents"])
    include(amenities.router, prefix="/amenities", tags=["amenities"])
    include(upload.router, prefix="/upload", tags=["upload"])
    include(core.router, prefix="", tags=["core"])
    include(blog.router, prefix="/blog", tags=["blog"])
    include(flatmates.router, prefix="/flatmates", tags=["flatmates"])
    include(flatmates_admin.router, prefix="/flatmates", tags=["flatmates-admin"])
    include(notifications.router, prefix="/notifications", tags=["notifications"])
    # OAuth endpoints are mounted at the root level for MCP compatibility
    include(oauth.router, tags=["oauth"])

    # Property Management (PM) - new surface area for the PM mobile app
    include(pm_dashboard.router, prefix="/pm/dashboard", tags=["pm-dashboard"])
    include(pm_properties.router, prefix="/pm/properties", tags=["pm-properties"])
    include(pm_assignments.router, prefix="/pm/assignments", tags=["pm-assignments"])
    include(pm_applications.router, prefix="/pm/applications", tags=["pm-applications"])
    include(pm_applications.public_router, prefix="/pm/public", tags=["pm-public"])
    include(pm_leases.router, prefix="/pm/leases", tags=["pm-leases"])
    include(pm_rent.router, prefix="/pm/rent", tags=["pm-rent"])
    include(pm_expenses.router, prefix="/pm/expenses", tags=["pm-expenses"])
    include(pm_maintenance.router, prefix="/pm/maintenance", tags=["pm-maintenance"])
    include(pm_documents.router, prefix="/pm/documents", tags=["pm-documents"])
    include(pm_inspections.router, prefix="/pm/inspections", tags=["pm-inspections"])
    include(pm_reports.router, prefix="/pm/reports", tags=["pm-reports"])
    include(pm_tenants.router, prefix="/pm/tenants", tags=["pm-tenants"])

    # AI Design Studio - image generation (auth required)
    include(design_studio.router, prefix="/design-studio", tags=["design-studio"])

    # Vastu Checker - public endpoint (no auth required)
    include(vastu.router, prefix="/vastu", tags=["vastu"])

    # 360 Virtual Tours
    include(tours.router, prefix="/tours", tags=["tours"])
    include(tour_geo.router, prefix="/tours", tags=["tours"])
    include(tour_intake.router, prefix="/tours", tags=["tours"])
    include(tour_publication.router, tags=["tours"])
    include(tour_syndication.router, prefix="/tours", tags=["tours"])
    include(tour_uploads.router, prefix="/tours", tags=["tours"])
    include(tour_builds.router, prefix="/tours", tags=["tours"])
    include(tour_worlds.router, prefix="/tours", tags=["tours"])
    include(tours_admin.router, prefix="/admin/tours", tags=["tours-admin"])
    include(scenes.router, prefix="/scenes", tags=["scenes"])
    include(hotspots.router, prefix="/hotspots", tags=["hotspots"])
    include(floor_plans.router, tags=["floor-plans"])
    include(dashboard.router, prefix="/dashboard", tags=["dashboard"])

    # Guided capture (mobile capture app) — additive; does not replace upload path
    include(capture.router, prefix="/capture-sessions", tags=["capture-sessions"])

    # 360 Virtual Tours - Public endpoints (no auth required)
    include(public.router, prefix="/public", tags=["public-tours"])

    # 360 Virtual Tours - AI endpoints
    include(ai.router, prefix="/ai", tags=["ai"])
    include(listing_draft.router, prefix="/ai", tags=["ai"])
    include(legal_draft.router, prefix="/ai", tags=["ai"])

    # 360 Virtual Tours - Custom Domains
    include(custom_domains.router, prefix="/custom-domains", tags=["custom-domains"])

    # AI Agent
    include(agent_chat.router, prefix="/agent", tags=["ai-agent"])

    # Data Hub
    include(data_hub.router, prefix="/data-hub", tags=["data-hub"])

    # Webhooks (inbound integrations). The routers already carry their prefixes
    # (/webhooks/auth, /webhooks/gpu), so the full paths are /api/v1/webhooks/...
    include(webhooks.router)
    include(customer.router, prefix="/customers", tags=["customers"])
    include(operations.router, prefix="/operations", tags=["operations"])
