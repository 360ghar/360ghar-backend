"""
Tests for MCP protocol compliance with the Apps SDK specification.

These tests verify that all tools and widgets meet the OpenAI Apps SDK
and MCP protocol requirements without requiring a running server.
"""

from __future__ import annotations

import logging

import pytest

from app.mcp.apps_sdk import (
    MCP_SECURITY_SCHEMES_MIXED,
    MCP_SECURITY_SCHEMES_OAUTH2_ONLY,
    RESOURCE_MIME_TYPE,
    AppsSDKFastMCP,
    build_widget_tool_meta,
    build_www_authenticate,
    error_response,
)
from app.mcp.chatgpt import WIDGETS, get_widget_for_tool, register_chatgpt_widgets
from app.mcp.chatgpt.response_formatter import format_auth_required_response


class TestWidgetToolMetaBuilder:
    """Verify build_widget_tool_meta produces correct metadata."""

    def test_standard_ui_keys(self):
        meta = build_widget_tool_meta(
            widget_uri="ui://widget/test.html",
            invoking="Loading...",
            invoked="Done",
        )
        assert meta["ui"]["resourceUri"] == "ui://widget/test.html"
        assert meta["ui"]["visibility"] == "host"

    def test_openai_compatibility_keys(self):
        meta = build_widget_tool_meta(
            widget_uri="ui://widget/test.html",
            invoking="Loading...",
            invoked="Done",
        )
        assert meta["openai/outputTemplate"] == "ui://widget/test.html"
        assert meta["openai/widgetAccessible"] is True
        assert meta["openai/toolInvocation/invoking"] == "Loading..."
        assert meta["openai/toolInvocation/invoked"] == "Done"


class TestWidgetMapping:
    """Verify the WIDGETS mapping covers all expected tools and widgets."""

    EXPECTED_WIDGETS = [
        "PropertySearchWidget",
        "PropertyDetailsWidget",
        "PropertySwipeWidget",
        "VisitSchedulerWidget",
        "VisitListWidget",
        "LeaseDetailsWidget",
        "MaintenanceWidget",
        "OwnerDashboardWidget",
        "LeaseManagementWidget",
        "RentCollectionWidget",
        "TenantRentWidget",
    ]

    def test_all_widgets_defined(self):
        for widget_name in self.EXPECTED_WIDGETS:
            assert widget_name in WIDGETS, f"Missing widget: {widget_name}"

    def test_each_widget_has_tools(self):
        for widget_name, config in WIDGETS.items():
            assert "tools" in config, f"{widget_name} missing 'tools'"
            assert len(config["tools"]) > 0, f"{widget_name} has empty tools list"

    def test_get_widget_for_tool_returns_uri(self):
        # Test a known tool
        uri = get_widget_for_tool("discovery_search")
        assert uri is not None
        assert uri.startswith("ui://widget/")

    def test_get_widget_for_unknown_tool_returns_none(self):
        assert get_widget_for_tool("nonexistent_tool") is None


class TestWidgetResourceRegistration:
    """Verify advertised widget URIs are readable MCP resources."""

    @pytest.mark.asyncio
    async def test_registers_stable_and_versioned_widget_resource_uris(self):
        mcp = AppsSDKFastMCP("widget-resource-test")
        register_chatgpt_widgets(mcp)

        for widget_name in WIDGETS:
            stable_uri = f"ui://widget/{widget_name.lower()}.html"

            stable_result = await mcp.read_resource(stable_uri)

            assert stable_result.contents[0].mime_type == RESOURCE_MIME_TYPE
            assert stable_result.contents[0].meta["ui"]["resourceUri"] == stable_uri

        versioned_uri = get_widget_for_tool("discovery_feed")

        assert versioned_uri is not None
        assert versioned_uri.startswith("ui://widget/propertyswipewidget.html?v=")

        versioned_result = await mcp.read_resource(versioned_uri)

        assert versioned_result.contents[0].mime_type == RESOURCE_MIME_TYPE
        assert versioned_result.contents[0].meta["ui"]["resourceUri"] == versioned_uri


class TestErrorResponse:
    """Verify error_response produces correct AppsSDKToolResult."""

    def test_error_response(self):
        result = error_response(message="Something failed", error_code="not_found")
        assert result.is_error is True
        assert result.structured_content["error"] is True
        assert result.structured_content["error_code"] == "not_found"


class TestWwwAuthenticateChallenge:
    """Verify WWW-Authenticate challenge format."""

    def test_challenge_contains_resource_metadata(self):
        challenge = build_www_authenticate(
            error="insufficient_scope",
            error_description="Login required",
            resource_metadata_url="https://api.360ghar.com/.well-known/oauth-protected-resource/mcp",
        )
        assert "resource_metadata=" in challenge
        assert "Bearer " in challenge
        assert 'error="insufficient_scope"' in challenge
        assert 'error_description="Login required"' in challenge

    def test_challenge_includes_scope(self):
        challenge = build_www_authenticate(
            error="invalid_token",
            error_description="Token expired",
            scope="mcp:read mcp:write",
        )
        assert 'scope="mcp:read mcp:write"' in challenge


class TestAuthRequiredResponse:
    """Verify format_auth_required_response raises with correct challenge."""

    def test_raises_auth_required_error(self):
        from app.mcp.apps_sdk import AuthRequiredError
        with pytest.raises(AuthRequiredError) as exc_info:
            format_auth_required_response("swipe")
        assert "resource_metadata=" in exc_info.value.www_authenticate
        assert exc_info.value.structured_content["requires_auth"] is True
        assert exc_info.value.structured_content["action"] == "swipe"

    def test_is_not_logged_as_an_error(self):
        """FastMCP logs a raised ToolError at its ``log_level``; the default is ERROR."""
        from app.mcp.apps_sdk import AuthRequiredError

        assert AuthRequiredError("sign in", "Bearer").log_level == logging.INFO

    def test_custom_message(self):
        from app.mcp.apps_sdk import AuthRequiredError
        with pytest.raises(AuthRequiredError) as exc_info:
            format_auth_required_response("book", message="Custom auth message")
        assert exc_info.value.message == "Custom auth message"


class TestSecuritySchemes:
    """Verify security scheme constants are correctly defined."""

    def test_mixed_schemes(self):
        assert len(MCP_SECURITY_SCHEMES_MIXED) == 2
        types = [s["type"] for s in MCP_SECURITY_SCHEMES_MIXED]
        assert "noauth" in types
        assert "oauth2" in types

    def test_oauth_only_schemes(self):
        assert len(MCP_SECURITY_SCHEMES_OAUTH2_ONLY) == 1
        assert MCP_SECURITY_SCHEMES_OAUTH2_ONLY[0]["type"] == "oauth2"
