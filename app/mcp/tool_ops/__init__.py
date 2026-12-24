"""
Shared tool operation implementations for MCP servers and the AI agent tool bridge.

These functions contain the business logic (service calls, DB queries, serialization)
that is shared across:
- ``app/mcp/user/`` (User MCP server package at /mcp)
- ``app/mcp/admin/`` (Admin MCP server package at /mcp-admin)
- ``app/services/ai_agent/tools/`` (Pydantic AI agent)

Each function takes a ``db: AsyncSession`` and domain-specific parameters,
performs authorization checks, calls the appropriate service layer,
and returns a plain dict response. The callers (MCP server decorators,
tool bridge wrappers) handle response format wrapping (MCPResponse,
AppsSDKToolResult, etc.).
"""

from __future__ import annotations

from app.mcp.tool_ops.bookings import (
    booking_list_filters,
    booking_status_filter,
    cancel_booking,
    check_availability,
    create_booking,
    get_booking_detail,
    get_pricing,
    list_managed_bookings,
    list_user_bookings,
    update_booking_status,
)
from app.mcp.tool_ops.dashboard import compute_dashboard_metrics, compute_portfolio_stats
from app.mcp.tool_ops.leases import create_lease, get_tenant_current_lease, list_leases
from app.mcp.tool_ops.maintenance import (
    MaintenanceStatusLabel,
    build_maintenance_status_filter,
    create_maintenance_request,
    list_maintenance_requests,
    update_maintenance_status,
)
from app.mcp.tool_ops.properties import (
    create_property,
    enrich_properties_with_lease_info,
    get_property_detail,
    list_properties_enriched,
    list_properties_filters,
    toggle_property_availability,
    update_property_fields,
)
from app.mcp.tool_ops.rent import (
    compute_rent_due_items,
    get_rent_history,
    record_lease_rent_payment,
)
from app.mcp.tool_ops.scope import (
    TOOL_OPS_FORBIDDEN,
    TOOL_OPS_INVALID_INPUT,
    TOOL_OPS_NOT_FOUND,
    TOOL_OPS_OPERATION_FAILED,
)
from app.mcp.tool_ops.search_ops import (
    build_empty_result_message,
    normalize_city,
    parse_natural_query,
    search_properties,
)

__all__ = [
    # Shared error codes
    "TOOL_OPS_NOT_FOUND",
    "TOOL_OPS_FORBIDDEN",
    "TOOL_OPS_OPERATION_FAILED",
    "TOOL_OPS_INVALID_INPUT",
    # Properties
    "create_property",
    "enrich_properties_with_lease_info",
    "get_property_detail",
    "list_properties_enriched",
    "list_properties_filters",
    "toggle_property_availability",
    "update_property_fields",
    # Leases
    "create_lease",
    "get_tenant_current_lease",
    "list_leases",
    # Rent
    "compute_rent_due_items",
    "get_rent_history",
    "record_lease_rent_payment",
    # Maintenance
    "MaintenanceStatusLabel",
    "build_maintenance_status_filter",
    "create_maintenance_request",
    "list_maintenance_requests",
    "update_maintenance_status",
    # Bookings
    "cancel_booking",
    "check_availability",
    "create_booking",
    "get_booking_detail",
    "get_pricing",
    "booking_list_filters",
    "booking_status_filter",
    "list_managed_bookings",
    "list_user_bookings",
    "update_booking_status",
    # Dashboard
    "compute_dashboard_metrics",
    "compute_portfolio_stats",
    # Search helpers
    "build_empty_result_message",
    "search_properties",
    "normalize_city",
    "parse_natural_query",
]
