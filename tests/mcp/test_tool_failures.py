"""What a client reads and what Sentry receives when a tool fails, for every registered tool."""

import json
import sys

import pytest
import sentry_sdk
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sentry_sdk.transport import Transport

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


@pytest.fixture
def sentry_events():
    """Events as they leave the filter of the app, for code that runs inside the test."""
    from app.main import _sentry_before_send

    events = []

    class Kept(Transport):
        def capture_envelope(self, envelope):
            events.append(envelope.get_event())

    client = sentry_sdk.Client(
        dsn="http://key@127.0.0.1:9/1",
        transport=Kept,
        default_integrations=False,
        auto_enabling_integrations=False,
        before_send=_sentry_before_send,
    )
    scope = sentry_sdk.get_global_scope()
    before = scope.client
    scope.set_client(client)
    yield events
    scope.set_client(before)


@pytest.mark.parametrize("server", [user_mcp, admin_mcp], ids=["user", "admin"])
async def test_an_unexpected_exception_is_reported_once_and_never_shown(
    server, database_raises, sentry_events
):
    async with Client(server) as client:
        for tool in await client.list_tools():
            result = await client.call_tool(tool.name, _arguments(tool), raise_on_error=False)
            assert result.structured_content["error"], tool.name
            assert SECRET not in str(result.content) + str(result.structured_content), tool.name
            assert [event["tags"] for event in sentry_events] == [{"mcp.tool": tool.name}]
            assert SECRET not in json.dumps(sentry_events), tool.name
            sentry_events.clear()


@pytest.mark.parametrize("server", [user_mcp, admin_mcp], ids=["user", "admin"])
async def test_every_tool_shows_the_text_of_a_domain_error(
    server, database_raises, sentry_events
):
    database_raises[0] = ConflictException(detail="The slot is taken.")
    async with Client(server) as client:
        for tool in await client.list_tools():
            result = await client.call_tool(tool.name, _arguments(tool), raise_on_error=False)
            assert "The slot is taken." in str(result.structured_content), tool.name
    assert sentry_events == []


@pytest.fixture
def server():
    server = AppsSDKFastMCP("tool-failures")

    @server.tool("crash")
    async def crash(count: int = 1, note: str = ""):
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


async def test_only_an_unexpected_exception_reaches_sentry_and_without_the_arguments(
    server, sentry_events
):
    note = "call me at " + "0" * 10
    async with Client(server) as client:
        await client.call_tool("refuse", {}, raise_on_error=False)
        await client.call_tool("nope", {}, raise_on_error=False)
        await client.call_tool("crash", {"count": "many"}, raise_on_error=False)
        assert sentry_events == []

        sentry_sdk.add_breadcrumb(message=note)
        await client.call_tool("crash", {"note": note}, raise_on_error=False)
    assert [event["tags"] for event in sentry_events] == [{"mcp.tool": "crash"}]
    assert sentry_events[0]["exception"]["values"][-1]["type"] == "RuntimeError"
    body = json.dumps(sentry_events)
    assert note not in body
    assert SECRET not in body


@pytest.mark.parametrize("status_code", [401, 429, 503, None])
async def test_a_refusal_by_an_upstream_service_is_reported(status_code, sentry_events):
    """An AI or mail client sets ``status_code`` too, and its 401 is our failure."""
    failure = RuntimeError("upstream refused")
    failure.status_code = status_code
    server = AppsSDKFastMCP("upstream")

    @server.tool("crash")
    async def crash():
        raise failure

    async with Client(server) as client:
        await client.call_tool("crash", {}, raise_on_error=False)
    assert [event["tags"] for event in sentry_events] == [{"mcp.tool": "crash"}]
