"""
Tenant tools for User MCP Server.

Tools for tenants to manage their rental experience:
- View current lease
- View rent payment history
- Create maintenance request
- List maintenance requests
"""

from __future__ import annotations

from typing import Any

from app.core.logging import get_logger
from app.mcp.apps_sdk import (
    MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    AuthRequiredError,
    build_widget_tool_meta,
)
from app.mcp.errors import (
    MCPErrorCode,
    MCPResponse,
    internal_error_response,
    invalid_input_response,
    mcp_exception_response,
)
from app.mcp.tool_ops import (
    TOOL_OPS_FORBIDDEN,
    TOOL_OPS_INVALID_INPUT,
    create_maintenance_request,
    get_rent_history,
    get_tenant_current_lease,
    list_maintenance_requests,
)
from app.mcp.tool_ops.maintenance import MaintenancePriorityLabel, MaintenanceStatusLabel

# Import the user MCP server instance to register tools
from app.mcp.user.server import _get_user, _require_auth, user_mcp
from app.mcp.utils import get_db
from app.models.enums import MaintenanceCategory
from app.schemas.pagination import decode_cursor

logger = get_logger(__name__)

# ChatGPT widget linkage metadata
LEASE_DETAILS_META = build_widget_tool_meta(
    widget_uri="ui://widget/leasedetailswidget.html",
    invoking="Loading lease details...",
    invoked="Lease details loaded",
)

MAINTENANCE_WIDGET_META = build_widget_tool_meta(
    widget_uri="ui://widget/maintenancewidget.html",
    invoking="Loading maintenance requests...",
    invoked="Maintenance requests loaded",
)

TENANT_RENT_WIDGET_META = build_widget_tool_meta(
    widget_uri="ui://widget/tenantrentwidget.html",
    invoking="Loading your rent information...",
    invoked="Rent information loaded",
)


# ============================================================================
# Tenant Tools
# ============================================================================


@user_mcp.tool(
    "tenant_lease_current",
    annotations={
        "title": "View My Current Lease",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=LEASE_DETAILS_META,
)
async def tenant_lease_current() -> dict[str, Any]:
    """Get the current active lease for the tenant."""
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="tenant_lease_current",
                    message="Please log in to view your lease details.",
                    scope="mcp:read",
                )

            result = await get_tenant_current_lease(
                db,
                tenant_user_id=user.id,
                viewer=user,
            )

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="tenant_lease_current",
            fallback_message="Failed to get current lease.",
        )
    return {}


@user_mcp.tool(
    "tenant_rent_history",
    annotations={
        "title": "View My Rent Payment History",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=TENANT_RENT_WIDGET_META,
)
async def tenant_rent_history(
    cursor: str | None = None,
    limit: int = 20,
    include_total: bool = False,
) -> dict[str, Any]:
    """Get rent payment history for the tenant.

    Args:
        cursor: Opaque pagination cursor from a prior response's next_cursor
        limit: Items per page (default 20)
    """
    try:
        limit = min(max(1, limit), 100)

        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="tenant_rent_history",
                    message="Please log in to view your rent payment history.",
                    scope="mcp:read",
                )

            filters: dict = {}
            cursor_payload = decode_cursor(cursor, filters) if cursor else None
            result = await get_rent_history(
                db,
                tenant_user_id=user.id,
                cursor_payload=cursor_payload,
                limit=limit,
                filters=filters,
                include_total=include_total,
            )

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="tenant_rent_history",
            fallback_message="Failed to get rent history.",
        )
    return {}


@user_mcp.tool(
    "tenant_maintenance_create",
    annotations={
        "title": "Create Maintenance Request",
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=MAINTENANCE_WIDGET_META,
)
async def tenant_maintenance_create(
    property_id: int,
    title: str,
    description: str,
    category: MaintenanceCategory,
    priority: MaintenancePriorityLabel = "medium",
) -> dict[str, Any]:
    """Submit a maintenance request for a property you're renting.

    Args:
        property_id: ID of the property
        title: Short title for the issue
        description: Detailed description of the issue
        category: plumbing, electrical, hvac, appliance, structural, pest_control, cleaning, other
        priority: low, medium, high, urgent (default: medium)
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="tenant_maintenance_create",
                    message="Please log in to submit a maintenance request.",
                    scope="mcp:write",
                )

            result = await create_maintenance_request(
                db,
                tenant_user_id=user.id,
                property_id=property_id,
                title=title,
                description=description,
                category=category,
                priority=priority,
            )

            if result.get("error"):
                code = result.get("code", "")
                msg = result.get("message", "")
                if code == TOOL_OPS_FORBIDDEN:
                    return MCPResponse.failure(
                        MCPErrorCode.INSUFFICIENT_PERMISSIONS,
                        "You do not have an active lease for this property.",
                    ).model_dump()
                if code == TOOL_OPS_INVALID_INPUT:
                    if "category" in msg.lower():
                        from app.models.enums import MaintenanceCategory

                        valid_categories = [c.value for c in MaintenanceCategory]
                        return invalid_input_response(
                            f"Invalid category: {category}.",
                            details={"valid_categories": valid_categories},
                        )
                    if "priority" in msg.lower():
                        from app.models.enums import PRIORITY_TO_URGENCY

                        return invalid_input_response(
                            f"Invalid priority: {priority}.",
                            details={"valid_priorities": list(PRIORITY_TO_URGENCY)},
                        )
                return internal_error_response(msg)

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="tenant_maintenance_create",
            fallback_message="Failed to create maintenance request.",
        )
    return {}


@user_mcp.tool(
    "tenant_maintenance_list",
    annotations={
        "title": "List My Maintenance Requests",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=MAINTENANCE_WIDGET_META,
)
async def tenant_maintenance_list(
    cursor: str | None = None,
    limit: int = 20,
    status: MaintenanceStatusLabel | None = None,
    include_total: bool = False,
) -> dict[str, Any]:
    """List maintenance requests submitted by the tenant.

    Args:
        cursor: Opaque pagination cursor from a prior response's next_cursor
        limit: Items per page (default 20)
        status: Filter by status (open, in_progress, scheduled, completed, cancelled)
    """
    try:
        limit = min(max(1, limit), 100)

        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="tenant_maintenance_list",
                    message="Please log in to view your maintenance requests.",
                    scope="mcp:read",
                )

            filters = {"status": status}
            cursor_payload = decode_cursor(cursor, filters) if cursor else None
            result = await list_maintenance_requests(
                db,
                tenant_user_id=user.id,
                cursor_payload=cursor_payload,
                limit=limit,
                status=status,
                filters=filters,
                include_total=include_total,
            )

            if result.get("error"):
                return invalid_input_response(
                    result.get("message", "Invalid filter"),
                )

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        if getattr(e, "error_code", None) == "INVALID_CURSOR":
            return invalid_input_response(
                "Invalid cursor for this filter. Start again without a cursor."
            )
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="tenant_maintenance_list",
            fallback_message="Failed to list maintenance requests.",
        )
    return {}
