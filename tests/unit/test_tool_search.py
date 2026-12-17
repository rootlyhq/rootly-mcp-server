"""search_tools and call_tool reach every tool a connection may use."""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import TextContent

from rootly_mcp_server import toolsets
from rootly_mcp_server.server import create_rootly_mcp_server
from rootly_mcp_server.toolsets import CORE, ToolSelection


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test")
    monkeypatch.delenv("ROOTLY_MCP_TOOLSETS", raising=False)
    monkeypatch.delenv("ROOTLY_MCP_ENABLED_TOOLS", raising=False)
    return create_rootly_mcp_server(hosted=True, enable_write_tools=True)


def _text(result) -> str:
    content = result.content[0]
    assert isinstance(content, TextContent)
    return content.text


def _read_only(tool) -> bool:
    return bool(tool.annotations is not None and tool.annotations.read_only_hint)


def _found(result) -> list[str]:
    return [
        line.removeprefix("### ") for line in _text(result).splitlines() if line.startswith("### ")
    ]


async def _search(server, query: str, limit: int = 8, *, readonly: bool = False) -> list[str]:
    reset = toolsets.requested_selection.set(ToolSelection(frozenset({CORE}), readonly=readonly))
    try:
        async with Client(server) as client:
            return _found(await client.call_tool("search_tools", {"query": query, "limit": limit}))
    finally:
        toolsets.requested_selection.reset(reset)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("post an update to a status page", "create_incident_status_page"),
        ("incident feedback", "get_incident_feedbacks"),
        ("communications templates", "list_communications_templates"),
        ("retrospective templates", "list_postmortem_templates"),
        ("snooze an alert", "snooze_alert"),
    ],
)
async def test_search_finds_unlisted_tools(server, query, expected):
    assert expected in await _search(server, query)


async def test_search_respects_the_limit_and_never_returns_itself(server):
    found = await _search(server, "search tools call tool", limit=3)

    assert len(found) <= 3
    assert not {"search_tools", "call_tool"} & set(found)


async def test_exact_name_ranks_first(server):
    assert (await _search(server, "update_sla", limit=3))[0] == "update_sla"


async def test_readonly_search_returns_read_only_tools(server):
    found = await _search(server, "create delete update status page component", 20, readonly=True)
    reset = toolsets.requested_selection.set(ToolSelection(frozenset({toolsets.ALL})))
    try:
        async with Client(server) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
    finally:
        toolsets.requested_selection.reset(reset)

    assert found
    assert all(_read_only(tools[name]) for name in found)


async def test_results_name_the_parameters_and_how_to_call(server):
    async with Client(server) as client:
        result = await client.call_tool("search_tools", {"query": "incident feedback", "limit": 1})
    text = _text(result)

    assert "Parameters" in text
    assert "call_tool(name=" in text


async def test_call_tool_runs_an_unlisted_tool(server, stub_rootly_api):
    async with Client(server) as client:
        result = await client.call_tool(
            "call_tool",
            {"name": "list_communications_groups", "arguments": {"page_size": 5}},
        )

    assert not result.is_error
    [request] = stub_rootly_api
    assert (request.method, request.url.path) == ("GET", "/v1/communications/groups")
    assert request.url.params.get("page[size]") == "5"


async def test_call_tool_suggests_close_names(server):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="Did you mean list_communications_groups"):
            await client.call_tool("call_tool", {"name": "list_communication_group"})


async def test_call_tool_does_not_call_itself(server):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="called directly"):
            await client.call_tool("call_tool", {"name": "call_tool"})


async def test_superseded_endpoints_cannot_be_reached(server):
    async with Client(server) as client:
        with pytest.raises(ToolError, match="No tool named"):
            await client.call_tool("call_tool", {"name": "list_alert_routing_rules"})


async def test_code_mode_search_uses_the_same_ranking(monkeypatch):
    from rootly_mcp_server.code_mode import create_rootly_codemode_server

    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test_token")
    server = create_rootly_codemode_server(enable_write_tools=True)
    async with Client(server) as client:
        result = await client.call_tool(
            "tool_search", {"query": "reopen an incident", "detail": "brief", "limit": 3}
        )

    text = getattr(result.content[0], "text", "")
    first = text.split("- ", 1)[1]
    assert first.startswith("restart_incident")
