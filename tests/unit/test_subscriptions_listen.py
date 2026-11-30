"""FastMCP's subscriptions/listen streams stay off unless the env var turns them on."""

from __future__ import annotations

import fastmcp
import pytest

from rootly_mcp_server.code_mode import create_rootly_codemode_server
from rootly_mcp_server.server import SUBSCRIPTIONS_LISTEN_ENV, create_rootly_mcp_server


@pytest.fixture(autouse=True)
def listen_on_by_default(monkeypatch):
    # FastMCP's own default, restored after each test.
    monkeypatch.setattr(fastmcp.settings, "enable_subscriptions_listen", True)
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test")
    monkeypatch.delenv(SUBSCRIPTIONS_LISTEN_ENV, raising=False)


@pytest.mark.parametrize("hosted", [True, False])
def test_listen_is_off_for_every_server(hosted):
    server = create_rootly_mcp_server(hosted=hosted)

    assert fastmcp.settings.enable_subscriptions_listen is False
    # No listen bus: subscriptions/listen is METHOD_NOT_FOUND and listChanged false.
    assert server._mcp_server.subscriptions is None


def test_listen_is_off_in_code_mode():
    server = create_rootly_codemode_server(hosted=True)

    assert server._mcp_server.subscriptions is None


def test_the_env_var_still_decides(monkeypatch):
    monkeypatch.setenv(SUBSCRIPTIONS_LISTEN_ENV, "true")

    server = create_rootly_mcp_server(hosted=True)

    assert fastmcp.settings.enable_subscriptions_listen is True
    assert server._mcp_server.subscriptions is not None
