from unittest.mock import patch

import httpx2 as httpx
import pytest

from rootly_mcp_server.exceptions import RootlyValidationError
from rootly_mcp_server.public_api import is_public
from rootly_mcp_server.server import create_rootly_mcp_server
from rootly_mcp_server.transport import AuthenticatedHTTPXClient


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "url", "public"),
    [
        ("GET", "/v1/incidents", True),
        ("PUT", "https://api.rootly.com/v1/incidents/abc", True),
        ("GET", "/v1/alerts/Ph%2FIQ", True),
        ("HEAD", "/v1/incidents", True),
        ("DELETE", "/v1/incidents", False),
        ("GET", "/v1/incidents/abc/not_an_endpoint", False),
        ("GET", "/account/incidents", False),
        ("GET", "/v1", False),
    ],
)
def test_only_operations_in_the_public_spec_are_public(method, url, public):
    assert is_public(method, url) is public


@pytest.mark.unit
def test_a_base_url_path_prefix_is_ignored():
    assert is_public("GET", "https://example.test/api/v1/incidents", "/api")
    assert not is_public("GET", "https://example.test/api/v1/incidents")


@pytest.mark.unit
async def test_the_client_refuses_a_request_outside_the_public_api():
    client = AuthenticatedHTTPXClient(base_url="https://api.rootly.com", hosted=False)
    sent = []

    async def send(self, request, **kwargs):
        sent.append(request.url.path)
        return httpx.Response(200, request=request, content=b"{}")

    with patch.object(httpx.AsyncClient, "send", send):
        with pytest.raises(RootlyValidationError, match="not an operation of the public"):
            await client.request("GET", "/v1/internal/thing")
        with pytest.raises(RootlyValidationError, match="not an operation of the public"):
            await client.send(httpx.Request("DELETE", "https://api.rootly.com/v1/incidents"))
    assert sent == []


@pytest.mark.unit
async def test_every_generated_tool_calls_a_public_operation(monkeypatch):
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test_token")
    server = create_rootly_mcp_server(hosted=True, enable_write_tools=True)
    routes = [
        (tool.name, route.method, route.path)
        for tool in await server.list_tools(run_middleware=False)
        if (route := getattr(tool, "_route", None)) is not None
    ]

    assert routes
    assert [r for r in routes if not is_public(r[1], r[2])] == []
