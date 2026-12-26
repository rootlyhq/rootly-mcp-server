"""Identifiers and paths of curated-tool requests are checked before anything is sent."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import httpx2
import pytest

from rootly_mcp_server.exceptions import RootlyValidationError
from rootly_mcp_server.tools.incidents import _normalize_incident_reference
from rootly_mcp_server.transport import AuthenticatedHTTPXClient
from rootly_mcp_server.validators import path_segment


@pytest.mark.parametrize(
    "value",
    ["2f1c1b0e-9a53-4d0e-8a4e-0c1f6f0d7f11", "PhIQtP", "database-outage", "v1.2_x", 42, " id "],
)
def test_identifiers_are_accepted(value):
    assert path_segment(value) == str(value).strip()


@pytest.mark.parametrize(
    "value",
    [None, "", " ", ".", "..", "a/b", "a\\b", "a?b", "a#b", "a%2fb", "a b", "a\nb", "x" * 256],
)
def test_anything_else_is_rejected(value):
    with pytest.raises(RootlyValidationError, match="Invalid widget_id"):
        path_segment(value, "widget_id")


@pytest.mark.parametrize("reference", ["a?b", "a#b", "a%2fb"])
def test_incident_references_follow_the_same_rule(reference):
    with pytest.raises(ValueError, match="Invalid incident reference"):
        _normalize_incident_reference(reference)


@pytest.fixture
def client():
    with patch.object(AuthenticatedHTTPXClient, "_get_api_token", return_value="token"):
        client = AuthenticatedHTTPXClient(hosted=False)
    client.client.request = AsyncMock(
        return_value=httpx2.Response(
            200, json={"data": []}, request=httpx2.Request("GET", "https://api.rootly.com/v1/x")
        )
    )
    return client


@pytest.mark.parametrize(
    "url",
    ["/v1/teams/../x", "/v1/teams/%2e%2e/x", "/v1/secrets", "/v1/roles/1", "/v1/roles/1/?a=b"],
)
async def test_unexposed_paths_are_refused(client, url):
    with pytest.raises(RootlyValidationError, match="not available through this server"):
        await client.request("GET", url)
    client.client.request.assert_not_awaited()


@pytest.mark.parametrize("url", ["/v1/teams/1", "/v1/incident_roles", "/v1/users/me?a=../b"])
async def test_ordinary_paths_are_sent(client, url):
    await client.request("GET", url)
    client.client.request.assert_awaited_once()
