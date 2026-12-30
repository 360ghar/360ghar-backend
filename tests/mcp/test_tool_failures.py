"""What a client reads when a tool fails, for every registered tool."""

import sys

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from app.core.exceptions import ConflictException
from app.mcp.admin import admin_mcp
from app.mcp.apps_sdk import AppsSDKFastMCP
from app.mcp.user import user_mcp

SECRET = "duplicate key (phone)=(0000000000)"
# Rules that the tool checks itself, before it opens a session.
CHECKED_IN_THE_TOOL = {
    "agent_bookings_update_status": {"status": "confirmed"},
    "agent_leases_create": {"end_date": "2099-12-31"},
}


def _arguments(tool):
    """The smallest argument set that the schema of the tool accepts."""
    sample = {"integer": 1, "number": 1, "string": "2099-01-01", "boolean": True, "array": []}
    properties = tool.input_schema["properties"]
    arguments = {
        name: properties[name].get("enum", [sample[properties[name]["type"]]])[0]
        for name in tool.input_schema.get("required", [])
    }
    return arguments | CHECKED_IN_THE_TOOL.get(tool.name, {})


@pytest.fixture
def database_raises(monkeypatch):
    """Give every tool a database session factory that raises the returned list's exception."""
    raised = [RuntimeError(SECRET)]

    def refuse():
        raise raised[0]

    for name, module in list(sys.modules.items()):
        if name.startswith("app.mcp"):
            for factory in ("AsyncSessionLocal", "AsyncSessionLocalBG"):
                if hasattr(module, factory):
                    monkeypatch.setattr(module, factory, refuse)
    return raised


@pytest.mark.parametrize("server", [user_mcp, admin_mcp], ids=["user", "admin"])
async def test_no_tool_shows_the_text_of_an_unexpected_exception(server, database_raises):
    async with Client(server) as client:
        for tool in await client.list_tools():
            result = await client.call_tool(tool.name, _arguments(tool), raise_on_error=False)
            assert result.structured_content["error"], tool.name
            assert SECRET not in str(result.content) + str(result.structured_content), tool.name


@pytest.mark.parametrize("server", [user_mcp, admin_mcp], ids=["user", "admin"])
async def test_every_tool_shows_the_text_of_a_domain_error(server, database_raises):
    database_raises[0] = ConflictException(detail="The slot is taken.")
    async with Client(server) as client:
        for tool in await client.list_tools():
            result = await client.call_tool(tool.name, _arguments(tool), raise_on_error=False)
            assert "The slot is taken." in str(result.structured_content), tool.name


@pytest.fixture
def server():
    server = AppsSDKFastMCP("tool-failures")

    @server.tool("crash")
    async def crash(count: int = 1):
        raise RuntimeError(SECRET)

    @server.tool("refuse")
    async def refuse():
        raise ToolError("Pick another date.")

    @server.resource("test://crash")
    async def crash_resource():
        raise RuntimeError(SECRET)

    return server


async def test_a_tool_error_keeps_its_text_and_another_exception_does_not(server):
    async with Client(server) as client:
        crashed = await client.call_tool("crash", {}, raise_on_error=False)
        assert crashed.is_error
        assert crashed.content[0].text == "Error calling tool 'crash'"

        refused = await client.call_tool("refuse", {}, raise_on_error=False)
        assert refused.is_error
        assert refused.content[0].text == "Pick another date."

        with pytest.raises(Exception, match="Error reading resource") as failure:
            await client.read_resource("test://crash")
        assert SECRET not in str(failure.value)


async def test_a_wrong_argument_is_named_to_the_caller(server):
    async with Client(server) as client:
        result = await client.call_tool("crash", {"count": "many"}, raise_on_error=False)
    assert result.is_error
    assert "count" in result.content[0].text
    assert "integer" in result.content[0].text


async def test_an_unknown_tool_is_named_to_the_caller(server):
    async with Client(server) as client:
        result = await client.call_tool("nope", {}, raise_on_error=False)
    assert result.is_error
    assert result.content[0].text == "Unknown tool: 'nope'"
