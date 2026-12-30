"""
Owner tools for User MCP Server.

Tools for property owners to manage their properties:
- List owned properties
- Create property listing
- Get property details
- Update property
- Toggle availability
"""

from __future__ import annotations

from typing import Any, Literal

from app.core.exceptions import (
    InsufficientPermissionsError,
    PropertyNotFoundException,
)
from app.core.logging import get_logger
from app.mcp.apps_sdk import (
    MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    AuthRequiredError,
    build_widget_tool_meta,
    raise_auth_required,
)
from app.mcp.errors import (
    MCPErrorCode,
    MCPResponse,
    internal_error_response,
    invalid_input_response,
    mcp_exception_response,
    not_found_response,
)
from app.mcp.tool_ops import (
    TOOL_OPS_FORBIDDEN,
    TOOL_OPS_NOT_FOUND,
    create_property,
    get_property_detail,
    list_properties_enriched,
    list_properties_filters,
    toggle_property_availability,
    update_property_fields,
)

# Import the user MCP server instance to register tools
from app.mcp.user.server import _get_user, _require_auth, user_mcp
from app.mcp.utils import get_db
from app.models.enums import PropertyPurpose, PropertyType
from app.schemas.pagination import decode_cursor
from app.utils.validators import ValidationUtils

logger = get_logger(__name__)

# ChatGPT widget linkage metadata
OWNER_DASHBOARD_META = build_widget_tool_meta(
    widget_uri="ui://widget/ownerdashboardwidget.html",
    invoking="Loading your properties...",
    invoked="Properties loaded",
)

PROPERTY_DETAILS_META = build_widget_tool_meta(
    widget_uri="ui://widget/propertydetailswidget.html",
    invoking="Loading property details...",
    invoked="Property details loaded",
)


# ============================================================================
# Owner Property Tools
# ============================================================================


@user_mcp.tool(
    "owner_properties_list",
    annotations={
        "title": "List My Properties",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=OWNER_DASHBOARD_META,
)
async def owner_properties_list(
    cursor: str | None = None,
    limit: int = 20,
    occupancy: Literal["occupied", "vacant"] | None = None,
    q: str | None = None,
    include_total: bool = False,
) -> dict[str, Any]:
    """List all properties owned by the current user.

    Args:
        cursor: Opaque pagination cursor from a prior response's next_cursor
        limit: Items per page (default 20, max 100)
        occupancy: Filter by 'occupied' or 'vacant'
        q: Search query for title/address
        include_total: Set true to get the count of matching properties
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                raise_auth_required(
                    message="Please log in to view your property dashboard.",
                    error_description="Authentication required",
                    scope="mcp:read",
                    structured_content={
                        "requires_auth": True,
                        "action": "owner_properties_list",
                    },
                )

            clamped_limit = min(max(1, limit), 100)
            cursor_payload = (
                decode_cursor(
                    cursor, list_properties_filters(owner_id=user.id, occupancy=occupancy, q=q)
                )
                if cursor
                else None
            )
            result = await list_properties_enriched(
                db,
                actor=user,
                owner_id=user.id,
                occupancy=occupancy,
                q=q,
                cursor_payload=cursor_payload,
                limit=clamped_limit,
                include_total=include_total,
            )
            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="owner_properties_list",
            fallback_message="Failed to list properties.",
        )
    return {}


@user_mcp.tool(
    "owner_properties_create",
    annotations={
        "title": "Create Property Listing",
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
)
async def owner_properties_create(
    title: str,
    property_type: PropertyType,
    purpose: PropertyPurpose,
    full_address: str,
    city: str,
    locality: str,
    latitude: float,
    longitude: float,
    base_price: float,
    description: str | None = None,
    sub_locality: str | None = None,
    pincode: str | None = None,
    state: str | None = None,
    monthly_rent: float | None = None,
    daily_rate: float | None = None,
    security_deposit: float | None = None,
    maintenance_charges: float | None = None,
    area_sqft: float | None = None,
    bedrooms: int | None = None,
    bathrooms: int | None = None,
    balconies: int | None = None,
    parking_spaces: int | None = None,
    floor_number: int | None = None,
    total_floors: int | None = None,
    max_occupancy: int | None = None,
    minimum_stay_days: int | None = None,
    main_image_url: str | None = None,
    virtual_tour_url: str | None = None,
    amenity_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Create a new property listing for the current user.

    Args:
        title: Property title (5-200 chars)
        property_type: house, apartment, builder_floor, room
        purpose: buy, rent, short_stay
        full_address: Complete address
        city: City name
        locality: Locality/area name
        latitude: GPS latitude (-90 to 90)
        longitude: GPS longitude (-180 to 180)
        base_price: Base price for sale or display
        ... (other optional fields)
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="owner_properties_create",
                    message="Please log in to create a property listing.",
                    scope="mcp:write",
                )

            # Coerce amenity_ids from string to list if needed
            if isinstance(amenity_ids, str):
                amenity_ids = [
                    int(x.strip()) for x in amenity_ids.split(",") if x.strip().isdigit()
                ]
            elif amenity_ids is not None and not isinstance(amenity_ids, list):
                amenity_ids = [int(amenity_ids)] if str(amenity_ids).isdigit() else None

            result = await create_property(
                db,
                actor=user,
                owner_id=user.id,
                property_type=property_type,
                purpose=purpose,
                title=title,
                full_address=full_address,
                city=city,
                locality=locality,
                latitude=latitude,
                longitude=longitude,
                base_price=base_price,
                description=description,
                sub_locality=sub_locality,
                pincode=pincode,
                state=state,
                monthly_rent=monthly_rent,
                daily_rate=daily_rate,
                security_deposit=security_deposit,
                maintenance_charges=maintenance_charges,
                area_sqft=area_sqft,
                bedrooms=bedrooms,
                bathrooms=bathrooms,
                balconies=balconies,
                parking_spaces=parking_spaces,
                floor_number=floor_number,
                total_floors=total_floors,
                max_occupancy=max_occupancy,
                minimum_stay_days=minimum_stay_days if minimum_stay_days is not None else 1,
                main_image_url=main_image_url,
                virtual_tour_url=virtual_tour_url,
                amenity_ids=amenity_ids,
            )

            if result.get("error"):
                return invalid_input_response(result.get("message", "Invalid input"))

            return MCPResponse.success(result).model_dump()
    except ValueError as e:
        return invalid_input_response(str(e))
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="owner_properties_create",
            fallback_message="Failed to create property.",
        )
    return {}


@user_mcp.tool(
    "owner_properties_get",
    annotations={
        "title": "Get Property Details (Owner)",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
    meta=PROPERTY_DETAILS_META,
)
async def owner_properties_get(
    property_id: int,
) -> dict[str, Any]:
    """Get detailed information about one of your properties.

    Args:
        property_id: ID of the property to retrieve
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="owner_properties_get",
                    message="Please log in to view this property.",
                    scope="mcp:read",
                )

            result = await get_property_detail(
                db,
                actor=user,
                property_id=property_id,
            )

            if result.get("error"):
                code = result.get("code", "")
                if code == TOOL_OPS_NOT_FOUND:
                    return not_found_response("Property", property_id)
                if code == TOOL_OPS_FORBIDDEN:
                    return MCPResponse.failure(
                        MCPErrorCode.INSUFFICIENT_PERMISSIONS,
                        result.get("message", "Access denied"),
                    ).model_dump()
                return internal_error_response(result.get("message", "Failed to get property"))

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="owner_properties_get",
            fallback_message="Failed to get property.",
        )
    return {}


@user_mcp.tool(
    "owner_properties_update",
    annotations={
        "title": "Update Property Listing",
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
)
async def owner_properties_update(
    property_id: int,
    title: str | None = None,
    description: str | None = None,
    base_price: float | None = None,
    monthly_rent: float | None = None,
    daily_rate: float | None = None,
    is_available: bool | None = None,
    max_occupancy: int | None = None,
    main_image_url: str | None = None,
) -> dict[str, Any]:
    """Update one of your properties.

    Args:
        property_id: ID of the property to update
        ... (all other fields are optional for partial update)
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="owner_properties_update",
                    message="Please log in to update a property listing.",
                    scope="mcp:write",
                )

            if main_image_url is not None and not ValidationUtils.is_absolute_url(main_image_url):
                logger.warning(
                    "Non-absolute main_image_url in owner_properties_update: %s", main_image_url
                )

            updates = {
                k: v
                for k, v in {
                    "title": title,
                    "description": description,
                    "base_price": base_price,
                    "monthly_rent": monthly_rent,
                    "daily_rate": daily_rate,
                    "is_available": is_available,
                    "max_occupancy": max_occupancy,
                    "main_image_url": main_image_url,
                }.items()
                if v is not None
            }

            try:
                result = await update_property_fields(
                    db,
                    actor=user,
                    property_id=property_id,
                    updates=updates,
                )
            except PropertyNotFoundException:
                return not_found_response("Property", property_id)
            except InsufficientPermissionsError:
                return MCPResponse.failure(
                    MCPErrorCode.INSUFFICIENT_PERMISSIONS, "You do not have access to this property"
                ).model_dump()

            if result.get("error"):
                code = result.get("code", "")
                if code == TOOL_OPS_NOT_FOUND:
                    return not_found_response("Property", property_id)
                if code == TOOL_OPS_FORBIDDEN:
                    return MCPResponse.failure(
                        MCPErrorCode.INSUFFICIENT_PERMISSIONS,
                        result.get("message", "Access denied"),
                    ).model_dump()
                if code == MCPErrorCode.INVALID_INPUT.value:
                    return MCPResponse.failure(
                        MCPErrorCode.INVALID_INPUT, result.get("message", "Invalid input")
                    ).model_dump()
                return internal_error_response(result.get("message", "Failed to update property"))

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="owner_properties_update",
            fallback_message="Failed to update property.",
        )
    return {}


@user_mcp.tool(
    "owner_properties_toggle_availability",
    annotations={
        "title": "Toggle Property Availability",
        "readOnlyHint": False,
        "destructiveHint": False,
        "openWorldHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
)
async def owner_properties_toggle_availability(
    property_id: int,
    is_available: bool,
) -> dict[str, Any]:
    """Toggle a property's availability status.

    Args:
        property_id: ID of the property
        is_available: True to mark as available, False otherwise
    """
    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user:
                _require_auth(
                    action="owner_properties_toggle_availability",
                    message="Please log in to update property availability.",
                    scope="mcp:write",
                )

            try:
                result = await toggle_property_availability(
                    db,
                    actor=user,
                    property_id=property_id,
                    is_available=is_available,
                )
            except PropertyNotFoundException:
                return not_found_response("Property", property_id)
            except InsufficientPermissionsError:
                return MCPResponse.failure(
                    MCPErrorCode.INSUFFICIENT_PERMISSIONS, "You do not have access to this property"
                ).model_dump()

            return MCPResponse.success(result).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(
            e,
            logger=logger,
            tool_name="owner_properties_toggle_availability",
            fallback_message="Failed to toggle availability.",
        )
    return {}


@user_mcp.tool(
    "get_property_tours",
    annotations={
        "title": "Get Public Property Tours",
        "readOnlyHint": True,
        "openWorldHint": False,
        "destructiveHint": False,
        "securitySchemes": MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    },
)
async def get_property_tours(property_id: int) -> dict[str, Any]:
    """Fetch up to 50 public 360Ghar tours for one available listing, featured first.

    Refresh before display. Use the embed URL with visible attribution linked to
    the viewer URL. Remove previous gallery entries when the list is empty.
    """
    from app.mcp.tool_ops.properties import public_tour_gallery

    try:
        async for db in get_db():
            user = await _get_user(db)
            if not user or not user.is_active:
                _require_auth(
                    action="get_property_tours",
                    message="Log in to read public tours.",
                    scope="mcp:read",
                )
            if property_id < 1:
                return invalid_input_response("A positive property ID is required.")
            data = await public_tour_gallery(db, property_id=property_id)
            return MCPResponse.success(data).model_dump()
    except AuthRequiredError:
        raise
    except Exception as e:
        return mcp_exception_response(e, logger=logger, tool_name="get_property_tours")
    return {}
