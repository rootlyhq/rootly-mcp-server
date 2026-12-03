"""The connection source a client names (?source= or X-Rootly-Source) reaches PostHog events."""

from types import SimpleNamespace

import pytest

from rootly_mcp_server import posthog_analytics, posthog_sessions
from rootly_mcp_server.posthog_analytics import prepare_posthog_mcp_event
from rootly_mcp_server.posthog_sessions import SOURCE_PROPERTY, request_source


def _fake_request(monkeypatch, query=None, headers=None):
    request = SimpleNamespace(query_params=query or {}, headers=headers or {})
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_request", lambda: request, raising=True
    )


def test_source_from_query_param(monkeypatch):
    _fake_request(monkeypatch, query={"source": "claude-plugin-legacy"})
    assert request_source() == "claude-plugin-legacy"


def test_source_from_header(monkeypatch):
    _fake_request(monkeypatch, headers={"x-rootly-source": "Claude-Plugin-Legacy"})
    assert request_source() == "claude-plugin-legacy"


def test_query_param_wins_over_header(monkeypatch):
    _fake_request(monkeypatch, query={"source": "a"}, headers={"x-rootly-source": "b"})
    assert request_source() == "a"


@pytest.mark.parametrize("raw", ["", "   ", "has space", "x" * 65, "<script>", "a/b"])
def test_invalid_source_is_ignored(monkeypatch, raw):
    _fake_request(monkeypatch, query={"source": raw})
    assert request_source() is None


def test_no_request_in_scope(monkeypatch):
    def boom():
        raise RuntimeError("no request")

    monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", boom, raising=True)
    assert request_source() is None


def test_event_gets_source_property(monkeypatch):
    monkeypatch.setattr(posthog_analytics, "request_source", lambda: "claude-plugin-legacy")
    event = prepare_posthog_mcp_event({"event": "$mcp_tool_call", "properties": {}})
    assert event["properties"][SOURCE_PROPERTY] == "claude-plugin-legacy"


def test_event_without_source_has_no_property(monkeypatch):
    monkeypatch.setattr(posthog_analytics, "request_source", lambda: None)
    event = prepare_posthog_mcp_event({"event": "$mcp_tool_call", "properties": {}})
    assert SOURCE_PROPERTY not in event["properties"]


def test_sessions_module_exports_property_name():
    assert posthog_sessions.SOURCE_PROPERTY == "mcp_source"


async def test_source_reaches_events_over_real_http(monkeypatch):
    """End to end: a client connecting with ?source= gets mcp_source on its
    initialize, tools/list and tools/call events, and concurrent callers with a
    different or no source are not mixed up."""
    import asyncio
    import logging
    import socket
    from unittest.mock import patch

    import fastmcp
    import httpx2
    import uvicorn
    from fastmcp import FastMCP
    from posthog import Posthog

    from rootly_mcp_server import __main__ as main_module
    from rootly_mcp_server.__main__ import build_dual_http_app
    from rootly_mcp_server.posthog_analytics import (
        maybe_enable_posthog_mcp_analytics,
        posthog_session_middleware,
    )

    monkeypatch.setattr(fastmcp.settings, "json_response", True)
    monkeypatch.setattr(main_module, "streamable_http_stateless_enabled", lambda **_: True)
    server = FastMCP("test")

    @server.tool
    def ping() -> str:
        return "pong"

    client = Posthog("phc_test", send=False)
    captured: list[tuple[str, dict]] = []
    with patch.object(
        client, "capture", side_effect=lambda event, **kw: captured.append((event, kw))
    ):
        maybe_enable_posthog_mcp_analytics(server, client, logging.getLogger("test"))
        app = build_dual_http_app(server, middleware=posthog_session_middleware(client))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        http_server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        serving = asyncio.create_task(http_server.serve(sockets=[sock]))
        try:
            while not http_server.started:
                await asyncio.sleep(0.05)
            headers = {
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "mcp-protocol-version": "2025-06-18",
                "connection": "close",
            }

            async def post(path: str, body: dict) -> None:
                async with httpx2.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as c:
                    response = await c.post(path, json=body, headers=headers)
                assert response.status_code < 400, response.text

            tagged = "/mcp?source=claude-plugin-legacy"
            init = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            }
            await post(tagged, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init})
            await post(tagged, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            await post(tagged, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            call = {"name": "ping", "arguments": {}}
            await post(tagged, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": call})
            tagged_events = len(captured)

            paths = ["/mcp?source=other-src" if i % 2 else "/mcp" for i in range(6)]
            await asyncio.gather(
                *[
                    post(
                        path,
                        {"jsonrpc": "2.0", "id": 10 + i, "method": "tools/call", "params": call},
                    )
                    for i, path in enumerate(paths)
                ]
            )
            await asyncio.sleep(0.3)
        finally:
            http_server.should_exit = True
            await serving

    sources = {
        event: kw["properties"].get(SOURCE_PROPERTY) for event, kw in captured[:tagged_events]
    }
    for event in ("$mcp_initialize", "$mcp_tools_list", "$mcp_tool_call"):
        assert sources.get(event) == "claude-plugin-legacy", (event, sources)

    later = [
        kw["properties"].get(SOURCE_PROPERTY)
        for event, kw in captured[tagged_events:]
        if event == "$mcp_tool_call"
    ]
    assert sorted(later, key=str) == sorted(["other-src"] * 3 + [None] * 3, key=str)
