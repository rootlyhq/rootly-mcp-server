"""The MCP events extension is opt-in: off by default, on with ROOTLY_MCP_ENABLE_EVENTS."""

from __future__ import annotations

import sys

import pytest

pytest.importorskip("fastmcp_events")

from fastmcp import Client
from fastmcp_events import EventsClientExtension, list_events

from rootly_mcp_server.code_mode import create_rootly_codemode_server
from rootly_mcp_server.server import create_rootly_mcp_server

SWAGGER_PATH = "src/rootly_mcp_server/data/swagger.json"


async def _event_types(server):
    async with Client(server, extensions=[EventsClientExtension()]) as client:
        return await list_events(client)


async def test_events_are_off_by_default(mock_environment_token, monkeypatch):
    monkeypatch.delenv("ROOTLY_MCP_ENABLE_EVENTS", raising=False)
    server = create_rootly_mcp_server(swagger_path=SWAGGER_PATH)

    with pytest.raises(RuntimeError, match="does not advertise"):
        await _event_types(server)


EXPECTED_EVENT_NAMES = sorted(
    [
        "investigation.finished",
        "incident.updated",
        "alert.updated",
        "action_item.updated",
        "pulse.created",
    ]
)


async def test_the_flag_exposes_all_events(mock_environment_token):
    server = create_rootly_mcp_server(swagger_path=SWAGGER_PATH, enable_events=True)

    types = await _event_types(server)

    assert sorted(event.name for event in types) == EXPECTED_EVENT_NAMES


async def test_the_environment_variable_enables_events(mock_environment_token, monkeypatch):
    monkeypatch.setenv("ROOTLY_MCP_ENABLE_EVENTS", "1")
    server = create_rootly_mcp_server(swagger_path=SWAGGER_PATH)

    assert sorted(event.name for event in await _event_types(server)) == EXPECTED_EVENT_NAMES


async def test_hosted_servers_offer_poll_only(mock_environment_token):
    server = create_rootly_mcp_server(swagger_path=SWAGGER_PATH, hosted=True, enable_events=True)

    types = await _event_types(server)

    for event in types:
        assert list(event.delivery) == ["poll"]


async def test_local_servers_offer_poll_and_push(mock_environment_token):
    server = create_rootly_mcp_server(swagger_path=SWAGGER_PATH, enable_events=True)

    types = await _event_types(server)

    for event in types:
        assert list(event.delivery) == ["poll", "push"]


async def test_code_mode_servers_never_advertise_events(mock_environment_token, monkeypatch):
    monkeypatch.setenv("ROOTLY_MCP_ENABLE_EVENTS", "1")
    server = create_rootly_codemode_server(swagger_path=SWAGGER_PATH, hosted=True)

    with pytest.raises(RuntimeError, match="does not advertise"):
        await _event_types(server)


def test_a_missing_package_gives_a_clear_error(mock_environment_token, monkeypatch):
    monkeypatch.setitem(sys.modules, "fastmcp_events", None)
    for mod in (
        "rootly_mcp_server.events.investigations",
        "rootly_mcp_server.events.incidents",
        "rootly_mcp_server.events.alerts",
        "rootly_mcp_server.events.action_items",
        "rootly_mcp_server.events.pulses",
    ):
        monkeypatch.delitem(sys.modules, mod, raising=False)

    with pytest.raises(RuntimeError, match=r"rootly-mcp-server\[events\]"):
        create_rootly_mcp_server(swagger_path=SWAGGER_PATH, enable_events=True)


async def test_events_do_not_change_the_tool_list(mock_environment_token):
    plain = create_rootly_mcp_server(swagger_path=SWAGGER_PATH, enable_events=False)
    with_events = create_rootly_mcp_server(swagger_path=SWAGGER_PATH, enable_events=True)

    assert {tool.name for tool in await plain.list_tools()} == {
        tool.name for tool in await with_events.list_tools()
    }
