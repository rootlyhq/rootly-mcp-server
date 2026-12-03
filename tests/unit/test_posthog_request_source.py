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
