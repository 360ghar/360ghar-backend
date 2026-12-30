"""What an MCP host reads from the mounted user server, as JSON-RPC over HTTP.

The other MCP tests call Python functions. An SDK update can keep those green and still
drop a key on the wire, so these tests read the response bodies.
"""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from starlette.applications import Starlette
from starlette.routing import Mount

from app.infrastructure.mcp import LazyMCPHTTPApp
from app.mcp.auth_provider import get_public_base_url
from app.mcp.utils import get_user_from_mcp_context

UI = "io.modelcontextprotocol/ui"
TOKEN = "t" * 48


@asynccontextmanager
async def _served():
    mcp_app = LazyMCPHTTPApp("user")
    app = Starlette(routes=[Mount("/mcp", mcp_app)], lifespan=mcp_app.lifespan)
    async with app.router.lifespan_context(app):
        yield app


async def _rpc(app, method, params, **headers):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.post(
            "/mcp/",
            headers={"accept": "application/json, text/event-stream", **headers},
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        )
    assert response.status_code == 200
    data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    return json.loads(data[-1])["result"]


@pytest.mark.parametrize("version", ["2025-06-18", "2025-11-25"])
async def test_a_host_of_the_handshake_versions_reads_the_apps_sdk_keys(version):
    async with _served() as app:
        hello = await _rpc(
            app,
            "initialize",
            {
                "protocolVersion": version,
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        assert hello["protocolVersion"] == version
        assert UI in hello["capabilities"]["experimental"]

        header = {"mcp-protocol-version": version}
        tools = (await _rpc(app, "tools/list", {}, **header))["tools"]
        search = next(tool for tool in tools if tool["name"] == "discovery_search")
        assert search["annotations"]["readOnlyHint"] is True
        assert search["inputSchema"]["type"] == "object"
        assert search["_meta"]["openai/outputTemplate"] == "ui://widget/propertysearchwidget.html"
        assert all(tool["_meta"]["securitySchemes"] for tool in tools)

        uri = "ui://widget/propertysearchwidget.html"
        widget = (await _rpc(app, "resources/read", {"uri": uri}, **header))["contents"][0]
        assert widget["mimeType"] == "text/html;profile=mcp-app"
        assert widget["_meta"]["openai/widgetCSP"]["connectDomains"]

        with patch("app.mcp.user.owner._get_user", new=AsyncMock(return_value=None)):
            refused = await _rpc(
                app, "tools/call", {"name": "owner_dashboard_overview", "arguments": {}}, **header
            )
        assert refused["isError"] is True
        assert refused["structuredContent"]["requires_auth"] is True
        challenge = refused["_meta"]["mcp/www_authenticate"][0]
        assert "/.well-known/oauth-protected-resource/mcp" in challenge


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_an_oauth_token_reaches_the_tool_in_both_protocol_eras(mode):
    """``auto`` speaks 2026-07-28, which has no handshake; ``legacy`` speaks the older versions."""
    stored = {
        "user_id": "123",
        "scope": "mcp:read mcp:write",
        "resource": f"{get_public_base_url()}/mcp",
        "expires_at": 9999999999,
    }
    user = SimpleNamespace(id=123, role="user", full_name="Test User")

    async def _db():
        yield None

    async with _served() as app:

        def client_factory(headers=None, auth=None, **_):
            return httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), headers=headers, auth=auth
            )

        transport = StreamableHttpTransport(
            "http://localhost/mcp/", auth=TOKEN, httpx_client_factory=client_factory
        )
        with (
            patch(
                "app.services.oauth_token_store.oauth_token_store.get_access_token",
                new=AsyncMock(return_value=stored),
            ),
            patch("app.mcp.user.system.get_db", new=_db),
            patch("app.mcp.user.system._get_user", new=get_user_from_mcp_context),
            patch("app.mcp.utils.get_user_by_id", new=AsyncMock(return_value=user)) as by_id,
        ):
            async with Client(transport, mode=mode) as client:
                result = await client.call_tool("user_system_status", {})

    assert result.structured_content["data"]["auth"]["user"]["id"] == 123
    assert by_id.await_args.args[1] == 123
