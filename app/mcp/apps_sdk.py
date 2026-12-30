"""
Apps SDK / ChatGPT-oriented MCP helpers.

This module bridges FastMCP's ToolResult model with ChatGPT Apps expectations:
- Tool responses must support result-level `_meta` (widget-only) and `isError`.
- Auth-required tool calls should return `_meta["mcp/www_authenticate"]` to trigger
  ChatGPT's OAuth linking UI (per Apps SDK docs).

Compatible with FastMCP 4.
"""

from __future__ import annotations

import logging
from typing import Any, NoReturn

from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools import ToolResult
from fastmcp.utilities.versions import VersionSpec

from app.core.logging import get_logger
from app.mcp.errors import mcp_exception_payload, report_mcp_exception

logger = get_logger(__name__)

# Required MIME type for MCP App widget resources (per Apps SDK spec).
RESOURCE_MIME_TYPE = "text/html;profile=mcp-app"

MCP_SECURITY_SCHEMES_MIXED: list[dict[str, str | list[str]]] = [
    {"type": "noauth"},
    {"type": "oauth2", "scopes": ["mcp:read", "mcp:write"]},
]

MCP_SECURITY_SCHEMES_OAUTH2_ONLY: list[dict[str, str | list[str]]] = [
    {"type": "oauth2", "scopes": ["mcp:read", "mcp:write"]},
]


class AppsSDKToolResult(ToolResult):
    """ToolResult whose result-level ``_meta`` is passed as ``result_meta``."""

    def __init__(
        self,
        *,
        content: Any | None = None,
        structured_content: dict[str, Any] | None = None,
        result_meta: dict[str, Any] | None = None,
        is_error: bool = False,
    ) -> None:
        super().__init__(
            content=content,
            structured_content=structured_content,
            meta=result_meta,
            is_error=is_error,
        )


class AuthRequiredError(ToolError):
    """
    Raised by tool handlers to signal OAuth is required.

    The MCP server wrapper converts this into a CallToolResult with:
    - isError=true
    - _meta["mcp/www_authenticate"] set to a WWW-Authenticate challenge string
    """

    def __init__(
        self,
        message: str,
        www_authenticate: str,
        structured_content: dict[str, Any] | None = None,
    ) -> None:
        # Expected control flow: FastMCP logs a ToolError at this level, not as an error.
        super().__init__(message, log_level=logging.INFO)
        self.message = message
        self.www_authenticate = www_authenticate
        self.structured_content = structured_content


def _public_base_url() -> str:
    """Return the public base URL (scheme+host) for discovery metadata."""
    from app.mcp.auth_provider import get_public_base_url
    return get_public_base_url()


def _resource_metadata_url_for_current_request() -> str:
    """
    Determine the correct protected-resource metadata URL for this request.

    We key off the mount root_path so mounted servers emit the correct
    protected-resource metadata URL.
    """
    base_url = _public_base_url()
    try:
        request = get_http_request()
        root_path = (request.scope or {}).get("root_path") or ""
    except Exception:
        root_path = ""

    if root_path.startswith("/mcp-admin"):
        return f"{base_url}/.well-known/oauth-protected-resource/mcp-admin"
    # Default to /mcp
    return f"{base_url}/.well-known/oauth-protected-resource/mcp"


def build_www_authenticate(
    *,
    error: str,
    error_description: str,
    scope: str = "mcp:read mcp:write",
    resource_metadata_url: str | None = None,
) -> str:
    """Build a Bearer WWW-Authenticate challenge string for Apps SDK."""
    resource_metadata_url = resource_metadata_url or _resource_metadata_url_for_current_request()
    # Per Apps SDK docs, include resource_metadata plus error + description.
    return (
        "Bearer "
        f'resource_metadata="{resource_metadata_url}", '
        f'error="{error}", '
        f'error_description="{error_description}", '
        f'scope="{scope}"'
    )


def build_widget_tool_meta(
    *,
    widget_uri: str,
    invoking: str,
    invoked: str,
    visibility: str = "host",
    widget_accessible: bool = True,
) -> dict[str, Any]:
    """
    Build tool-level metadata that is standards-first and ChatGPT-compatible.

    Standards keys (`ui.*`) are primary. OpenAI keys are kept as aliases to
    preserve existing ChatGPT behavior.
    """
    return {
        "ui": {
            "resourceUri": widget_uri,
            "visibility": visibility,
        },
        "ui/resourceUri": widget_uri,
        "ui/visibility": visibility,
        "openai/outputTemplate": widget_uri,
        "openai/widgetAccessible": widget_accessible,
        "openai/toolInvocation/invoking": invoking,
        "openai/toolInvocation/invoked": invoked,
    }


def raise_auth_required(
    *,
    message: str,
    error_description: str,
    scope: str = "mcp:read mcp:write",
    structured_content: dict[str, Any] | None = None,
) -> NoReturn:
    """Convenience helper to raise an AuthRequiredError with correct metadata."""
    www_authenticate = build_www_authenticate(
        error="insufficient_scope",
        error_description=error_description,
        scope=scope,
    )
    raise AuthRequiredError(
        message=message,
        www_authenticate=www_authenticate,
        structured_content=structured_content,
    )


def error_response(
    *,
    message: str,
    error_code: str | None = None,
    details: dict[str, Any] | None = None,
) -> AppsSDKToolResult:
    """
    Create an error ChatGPT Apps SDK compatible tool response.

    Args:
        message: Human-readable error message.
        error_code: Optional error code (e.g., 'not_found', 'unauthorized').
        details: Optional additional error details.

    Returns:
        AppsSDKToolResult with isError=True.
    """
    error_data: dict[str, Any] = {
        "error": True,
        "message": message,
    }
    if error_code:
        error_data["error_code"] = error_code
    if details:
        error_data["details"] = details

    return AppsSDKToolResult(
        content=message,
        structured_content=error_data,
        result_meta=None,
        is_error=True,
    )


class AppsSDKFastMCP(FastMCP):
    """
    FastMCP server variant with MCP Apps UI extension support.

    Supports both ChatGPT Apps (OpenAI) and MCP Apps (SEP-1865) from a single
    server URL by advertising the ``io.modelcontextprotocol/ui`` extension
    capability and emitting standard + OpenAI-compatible metadata.

    This subclass:

    1. Advertises the UI capability.
    2. Sends each tool's ``securitySchemes`` in ``_meta``.
    3. Overrides ``call_tool`` to turn ``AuthRequiredError`` into an error result
       with ``mcp/www_authenticate`` metadata.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(
            *args,
            # Advertise MCP Apps UI extension so Claude, VS Code, MCPJam, etc.
            # know this server can return interactive HTML resources.
            experimental_capabilities={"io.modelcontextprotocol/ui": {}},
            # Only a raised ToolError keeps its text; any other exception stays in the log.
            mask_error_details=True,
            **kwargs,
        )

    def tool(self, *args: Any, annotations: Any = None, **kwargs: Any) -> Any:
        """Move ``securitySchemes`` to ``_meta``, where the Apps SDK reads it.

        MCP SDK 2 drops annotation keys that the protocol does not define.
        """
        if annotations and "securitySchemes" in annotations:
            annotations = dict(annotations)
            schemes = annotations.pop("securitySchemes")
            kwargs["meta"] = {**(kwargs.get("meta") or {}), "securitySchemes": schemes}
        return super().tool(*args, annotations=annotations, **kwargs)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        version: VersionSpec | None = None,
        run_middleware: bool = True,
    ) -> ToolResult:
        """Override to catch AuthRequiredError and map to OAuth challenge response."""
        if not run_middleware:
            # FastMCP's own second pass, inside the middleware chain.
            return await super().call_tool(
                name, arguments, version=version, run_middleware=False
            )
        logger.info(
            "MCP tool invoked", extra={"tool": name, "args_keys": list(arguments or {})}
        )
        try:
            result = await super().call_tool(name, arguments, version=version)
            logger.debug("MCP tool completed", extra={"tool": name})
            return result
        except AuthRequiredError as exc:
            logger.info(
                "MCP tool requires auth", extra={"tool": name, "auth_message": exc.message}
            )
            return AppsSDKToolResult(
                content=exc.message,
                structured_content=exc.structured_content,
                result_meta={"mcp/www_authenticate": [exc.www_authenticate]},
                is_error=True,
            )
        except (NotFoundError, ToolError, ValidationError) as exc:
            # Tool errors and wrong arguments: the caller reads the text and corrects the call.
            if isinstance(exc, ToolError) and exc.__cause__ is not None:
                # Not one of ours: FastMCP hid and logged an exception that left the tool.
                report_mcp_exception(exc.__cause__, tool_name=name)
            raise
        except Exception as exc:  # pragma: no cover - defensive fallback
            payload = mcp_exception_payload(exc, logger=logger, tool_name=name)
            return AppsSDKToolResult(
                content=payload["message"], structured_content=payload, is_error=True
            )
