"""
Response formatter for ChatGPT App responses.

ChatGPT Apps expect tool responses in a specific format:
- structuredContent: JSON data visible to both model and widget
- content: Narrative text for the model to use in responses
- _meta: Data only the widget sees (for large/sensitive data)
"""

from __future__ import annotations

from typing import Any, NoReturn

from app.core.logging import get_logger
from app.mcp.apps_sdk import AppsSDKToolResult
from app.mcp.chatgpt import get_widget_for_tool
from app.mcp.chatgpt.widget_payloads import widget_payload
from app.mcp.errors import mcp_exception_payload

logger = get_logger(__name__)


def _widget_name_for_uri(widget_uri: str) -> str | None:
    """The widget class name for a ``ui://widget/<name>.html`` URI, with or without a version."""
    from app.mcp.chatgpt import WIDGETS

    stem = widget_uri.split("?", 1)[0].removeprefix("ui://widget/").removesuffix(".html")
    for widget_name in WIDGETS:
        if widget_name.lower() == stem:
            return widget_name
    return None


def format_chatgpt_response(
    data: dict[str, Any],
    content_summary: str,
    meta: dict[str, Any] | None = None,
    *,
    is_error: bool = False,
    widget_uri: str | None = None,
) -> AppsSDKToolResult:
    """Format tool response for ChatGPT App consumption.

    Args:
        data: Structured data for both model and widget (structuredContent).
              Keep this concise (<4k tokens) as it's sent to the model.
        content_summary: Narrative text for the model to incorporate in responses.
        meta: Data only the widget sees (_meta). Use for large data like images,
              map coordinates, or sensitive info not needed by the model.
        widget_uri: Optional widget resource URI to include in ``_meta.ui.resourceUri``
              so the host knows which widget to render for this result.

    Returns:
        ToolResult with structuredContent, content, and optional result-level _meta.
    """
    if widget_uri:
        meta = meta or {}
        meta.setdefault("ui", {})["resourceUri"] = widget_uri
        widget_name = _widget_name_for_uri(widget_uri)
        if widget_name:
            data = widget_payload(widget_name, data)
    return AppsSDKToolResult(
        content=content_summary,
        structured_content=data,
        result_meta=meta,
        is_error=is_error,
    )


def format_unexpected_error_response(
    *,
    exc: Exception,
    tool_name: str,
    fallback_message: str,
) -> AppsSDKToolResult:
    """Log a failed tool and answer without the text of the exception."""
    payload = mcp_exception_payload(
        exc,
        logger=logger,
        tool_name=tool_name,
        fallback_message=fallback_message,
    )
    return format_chatgpt_response(
        data=payload,
        content_summary=payload["message"],
        is_error=True,
        widget_uri=get_widget_for_tool(tool_name),
    )


def format_auth_required_response(
    action: str,
    message: str | None = None,
    context: dict[str, Any] | None = None,
) -> NoReturn:
    """Format a response that prompts the user to authenticate.

    Raises an AuthRequiredError which will be turned into a CallToolResult with
    `_meta["mcp/www_authenticate"]` to trigger the OAuth flow in ChatGPT's UI.

    Uses ``raise_auth_required()`` to ensure the challenge includes the
    ``resource_metadata`` URL that ChatGPT needs for OAuth endpoint discovery.

    Args:
        action: The action that requires authentication (e.g., "swipe", "schedule_visit")
        message: Optional custom message. Defaults to a standard prompt.
        context: Optional context data to include (e.g., property_id being acted on)
    """
    from app.mcp.apps_sdk import raise_auth_required

    if message is None:
        message = (
            "To use this feature, please log in to your 360Ghar account. "
            "You can log in with your phone number."
        )

    data: dict[str, Any] = {
        "requires_auth": True,
        "action": action,
    }
    if context:
        data.update(context)

    raise_auth_required(
        message=message,
        error_description=f"Authentication required to {action}",
        structured_content=data,
    )
    raise AssertionError("unreachable")


def format_property_list_summary(
    properties: list[dict[str, Any]],
    total: int,
    filters: dict[str, Any] | None = None,
) -> str:
    """Generate natural language summary of property search results.

    Args:
        properties: List of property dicts
        total: Total count of matching properties
        filters: Applied filters for context

    Returns:
        Human-readable summary string.
    """
    if not properties:
        parts = ["No properties found matching your criteria."]
        if filters:
            suggestions = []
            if filters.get("city"):
                suggestions.append("try searching without the city filter")
            if filters.get("price_min") or filters.get("price_max"):
                suggestions.append("try widening the price range")
            if filters.get("property_type"):
                suggestions.append("try a different property type")
            if suggestions:
                parts.append("Suggestions: " + "; ".join(suggestions) + ".")
        parts.append("360Ghar is expanding to new areas. Check back soon for more listings.")
        return " ".join(parts)

    # Extract price range
    prices: list[float] = [
        v for p in properties if (v := p.get("base_price") or p.get("monthly_rent")) is not None
    ]
    if prices:
        min_price = min(prices)
        max_price = max(prices)
        price_range = f"₹{format_price(min_price)} to ₹{format_price(max_price)}"
    else:
        price_range = "various prices"

    # Extract property types
    types = {p.get("property_type", "property") for p in properties}
    type_str = ", ".join(types) if len(types) <= 3 else "various types"

    # Extract locations
    locations = {
        p.get("locality") or p.get("city", "")
        for p in properties
        if p.get("locality") or p.get("city")
    }
    location_str = ", ".join(list(locations)[:3]) if locations else "your search area"

    showing = len(properties)
    return f"Found {total} properties. Showing {showing} {type_str} in {location_str}, with prices ranging from {price_range}."


def format_property_detail_summary(property_data: dict[str, Any]) -> str:
    """Generate natural language summary of a single property.

    Args:
        property_data: Property dict with details

    Returns:
        Human-readable summary string.
    """
    title = property_data.get("title", "Property")
    locality = property_data.get("locality", "")
    city = property_data.get("city", "")
    location = (
        f"{locality}, {city}" if locality and city else locality or city or "Unknown location"
    )

    bedrooms = property_data.get("bedrooms")
    bathrooms = property_data.get("bathrooms")
    area = property_data.get("area_sqft")

    specs = []
    if bedrooms:
        specs.append(f"{bedrooms} bedrooms")
    if bathrooms:
        specs.append(f"{bathrooms} bathrooms")
    if area:
        specs.append(f"{area:,.0f} sq ft")
    specs_str = ", ".join(specs) if specs else ""

    price = property_data.get("base_price") or property_data.get("monthly_rent")
    purpose = property_data.get("purpose", "")
    if price:
        if purpose == "rent" or property_data.get("monthly_rent"):
            price_str = f"₹{format_price(price, is_monthly_rent=True)}/month"
        else:
            price_str = f"₹{format_price(price)}"
    else:
        price_str = "Price on request"

    return f"{title} in {location}. {specs_str}. {price_str}."


def format_visit_summary(visit_data: dict[str, Any]) -> str:
    """Generate natural language summary of a visit.

    Args:
        visit_data: Visit dict with details

    Returns:
        Human-readable summary string.
    """
    property_title = visit_data.get("property", {}).get("title", "property")
    scheduled_date = visit_data.get("scheduled_date", "")
    status = visit_data.get("status", "requested")

    return f"Visit to {property_title} {status} for {scheduled_date}."


def format_visits_list_summary(visits: list[dict[str, Any]], counts: dict[str, int]) -> str:
    """Generate natural language summary of visits list.

    Args:
        visits: List of visit dicts
        counts: Dict with upcoming, completed, cancelled counts

    Returns:
        Human-readable summary string.
    """
    total = counts.get("total", len(visits))
    upcoming = counts.get("upcoming", 0)
    completed = counts.get("completed", 0)

    if total == 0:
        return "You don't have any property visits scheduled."

    parts = []
    if upcoming:
        parts.append(f"{upcoming} upcoming")
    if completed:
        parts.append(f"{completed} completed")

    return f"You have {total} visits: {', '.join(parts)}."


def format_price(price: int | float, *, is_monthly_rent: bool = False) -> str:
    """Format price in Indian numbering system (lakhs/crores).

    For monthly rent amounts, uses plain comma-separated formatting since
    lakh/crore notation is uncommon for recurring monthly payments.
    """
    if is_monthly_rent:
        return f"{price:,.0f}"
    if price >= 10000000:  # 1 crore
        return f"{price / 10000000:.2f} Cr"
    elif price >= 100000:  # 1 lakh
        return f"{price / 100000:.2f} L"
    else:
        return f"{price:,.0f}"


# ============================================================================
# Property Management Response Formatters
# ============================================================================
