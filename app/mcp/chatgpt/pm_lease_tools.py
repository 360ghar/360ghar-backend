"""Owner lease management tools for ChatGPT App."""

from __future__ import annotations

from datetime import datetime

from app.core.database import AsyncSessionLocal
from app.core.logging import get_logger
from app.mcp.apps_sdk import (
    MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    AppsSDKToolResult,
    AuthRequiredError,
    build_widget_tool_meta,
)
from app.mcp.chatgpt import get_widget_for_tool
from app.mcp.chatgpt.pm_shared import _format_lease_summary, _get_optional_user, _serialize_lease
from app.mcp.chatgpt.response_formatter import (
    format_auth_required_response,
    format_chatgpt_response,
)

# Import the user MCP server to register tools
from app.mcp.user.server import user_mcp
from app.models.enums import LeaseStatus
from app.schemas.pagination import decode_cursor, encode_cursor

logger = get_logger(__name__)

# ChatGPT tool metadata for widget linkage
LEASE_MANAGEMENT_META = build_widget_tool_meta(
    widget_uri="ui://widget/leasemanagementwidget.html",
    invoking="Loading lease information...",
    invoked="Lease data loaded",
)


@user_mcp.tool(
    "owner_leases_list",
    annotations={
        "title": "List Property Leases",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=LEASE_MANAGEMENT_META,
)
async def owner_leases_list(
    property_id: int | None = None,
    status: LeaseStatus | None = None,
    cursor: str | None = None,
    limit: int = 20,
) -> AppsSDKToolResult:
    """List leases for the authenticated owner's properties."""
    try:
        from app.services.pm_leases import list_leases

        limit = min(max(1, limit), 50)
        # Enum value for the service layer. The cursor binds to these filters: a cursor from
        # other filters is rejected (INVALID_CURSOR), as in the REST list.
        lease_status = LeaseStatus(status) if status else None
        filters = {"property_id": property_id, "status": lease_status}
        cursor_payload = decode_cursor(cursor, filters) if cursor else {}

        async with AsyncSessionLocal() as db:
            user = await _get_optional_user(db)

            if not user:
                return format_auth_required_response(
                    action="list_leases",
                    message="To view your leases, please log in to your 360Ghar account.",
                )

            # Get leases for owner's properties (cursor-based pagination)
            rows, next_payload, _total = await list_leases(
                db,
                actor=user,
                owner_id=user.id,
                property_id=property_id,
                status=lease_status,
                cursor_payload=cursor_payload,
                limit=limit,
            )

            serialized = [_serialize_lease(lease, user) for lease in rows]

            # Stats cover every lease in the owner's scope, not this page.
            from app.mcp.tool_ops.leases import lease_portfolio_stats

            stats = await lease_portfolio_stats(
                db, property_id=property_id, accessible_owner_ids=[user.id]
            )
            active_count = stats["active_leases"]
            total_rent = stats["total_monthly_rent"]

            return format_chatgpt_response(
                data={
                    "leases": serialized,
                    "count": len(serialized),
                    "next_cursor": (encode_cursor(next_payload, filters) if next_payload else None),
                    "has_more": next_payload is not None,
                    "limit": limit,
                    "stats": stats,
                },
                content_summary=f"You have {len(serialized)} leases. {active_count} active with total monthly rent of ₹{total_rent:,.0f}.",
                widget_uri=get_widget_for_tool("owner_leases_list"),
            )

    except AuthRequiredError:
        raise
    except Exception as e:
        logger.error("Error in owner.leases.list: %s", e, exc_info=True)
        return format_chatgpt_response(
            data={"error": True, "message": str(e)},
            content_summary=f"Sorry, there was an error loading your leases: {str(e)}",
            widget_uri=get_widget_for_tool("owner_leases_list"),
        )


@user_mcp.tool(
    "owner_leases_get",
    annotations={
        "title": "Get Lease Details",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=LEASE_MANAGEMENT_META,
)
async def owner_leases_get(
    lease_id: int,
) -> AppsSDKToolResult:
    """Get lease details for an authenticated owner or tenant."""
    try:
        from app.services.pm_leases import get_lease

        async with AsyncSessionLocal() as db:
            user = await _get_optional_user(db)

            if not user:
                return format_auth_required_response(
                    action="get_lease",
                    message="To view lease details, please log in to your 360Ghar account.",
                )

            try:
                lease = await get_lease(db, actor=user, lease_id=lease_id)
            except Exception as e:
                if "not found" in str(e).lower() or "permission" in str(e).lower():
                    return format_chatgpt_response(
                        data={"error": True, "code": "NOT_FOUND", "lease_id": lease_id},
                        content_summary=f"Lease with ID {lease_id} was not found or you don't have access to it.",
                        widget_uri=get_widget_for_tool("owner_leases_get"),
                    )
                raise

            lease_data = _serialize_lease(lease, user)

            return format_chatgpt_response(
                data={"lease": lease_data},
                content_summary=_format_lease_summary(lease_data),
                widget_uri=get_widget_for_tool("owner_leases_get"),
            )

    except AuthRequiredError:
        raise
    except Exception as e:
        logger.error("Error in owner.leases.get: %s", e, exc_info=True)
        return format_chatgpt_response(
            data={"error": True, "message": str(e)},
            content_summary=f"Sorry, there was an error loading the lease: {str(e)}",
            widget_uri=get_widget_for_tool("owner_leases_get"),
        )


@user_mcp.tool(
    "owner_leases_terminate",
    annotations={
        "title": "Terminate Lease",
        "readOnlyHint": False,
        "destructiveHint": True,
        "openWorldHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta={
        "openai/toolInvocation/invoking": "Terminating lease...",
        "openai/toolInvocation/invoked": "Lease terminated",
    },
)
async def owner_leases_terminate(
    lease_id: int,
    termination_date: str,
    reason: str | None = None,
) -> AppsSDKToolResult:
    """Terminate an active lease early."""
    try:
        from app.services.pm_leases import terminate_lease

        async with AsyncSessionLocal() as db:
            user = await _get_optional_user(db)

            if not user:
                return format_auth_required_response(
                    action="terminate_lease",
                    message="To terminate a lease, please log in to your 360Ghar account.",
                )

            # Parse termination date
            try:
                term_date = datetime.fromisoformat(termination_date.replace("Z", "+00:00")).date()
            except ValueError:
                return format_chatgpt_response(
                    data={"error": True, "code": "INVALID_DATE"},
                    content_summary="Invalid date format. Please use ISO 8601 format like '2025-03-15'.",
                    widget_uri=get_widget_for_tool("owner_leases_terminate"),
                )

            try:
                await terminate_lease(
                    db,
                    actor=user,
                    lease_id=lease_id,
                    termination_date=term_date,
                    reason=reason,
                )
                await db.commit()
            except Exception as e:
                if "not found" in str(e).lower() or "permission" in str(e).lower():
                    return format_chatgpt_response(
                        data={"error": True, "code": "NOT_FOUND"},
                        content_summary=f"Lease with ID {lease_id} was not found or you don't have permission to terminate it.",
                        widget_uri=get_widget_for_tool("owner_leases_terminate"),
                    )
                raise

            return format_chatgpt_response(
                data={
                    "lease_id": lease_id,
                    "status": "terminated",
                    "termination_date": termination_date,
                },
                content_summary=f"Lease has been terminated effective {termination_date}.{' Reason: ' + reason if reason else ''}",
                widget_uri=get_widget_for_tool("owner_leases_terminate"),
            )

    except AuthRequiredError:
        raise
    except Exception as e:
        logger.error("Error in owner.leases.terminate: %s", e, exc_info=True)
        return format_chatgpt_response(
            data={"error": True, "message": str(e)},
            content_summary=f"Sorry, there was an error terminating the lease: {str(e)}",
            widget_uri=get_widget_for_tool("owner_leases_terminate"),
        )
