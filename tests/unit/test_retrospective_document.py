"""Unit tests for the curated retrospective document tools.

The API owns the document, so these tests pin what the tools forward and what
they report back: the exact payload, the version and the idempotency key, and
every outcome the API can answer with (applied, pending, refused, lost).
"""

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from fastmcp import Client

from rootly_mcp_server import toolsets
from rootly_mcp_server.server import create_rootly_mcp_server
from rootly_mcp_server.server_defaults import DEFAULT_HOSTED_ENABLED_TOOLS
from rootly_mcp_server.tools.retrospective_documents import (
    register_retrospective_document_tools,
)
from rootly_mcp_server.toolsets import CORE, CORE_TOOLS, ToolSelection
from rootly_mcp_server.transport import AuthenticatedHTTPXClient

TOOLS = {"get_retrospective_document", "update_retrospective"}

INCIDENT_UUID = "11111111-2222-4333-8444-555555555555"
RETROSPECTIVE_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
KEY = "3f1c2b7e-0d4a-4a55-9c1e-7b6f5d4c3b2a"
DOCUMENT_PATH = f"/v1/post_mortems/{RETROSPECTIVE_UUID}/document"


class FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, name: str | None = None, **_: Any):
        def decorator(fn):
            self.tools[name or fn.__name__] = fn
            return fn

        return decorator


class FakeMCPError:
    @staticmethod
    def categorize_error(exception: Exception) -> tuple[str, str]:
        if "timeout" in type(exception).__name__.lower():
            return ("network_error", f"Network error: {exception}")
        if "validation" in type(exception).__name__.lower():
            return ("validation_error", str(exception))
        return ("execution_error", str(exception))

    @staticmethod
    def tool_error(
        error_message: str,
        error_type: str = "execution_error",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"error": True, "error_type": error_type, "message": error_message}
        if details:
            result["details"] = details
        return result


class ReadTimeout(Exception):
    pass


class RootlyValidationError(Exception):
    pass


def _response(status: int, body: Any = None, headers: dict[str, str] | None = None) -> Mock:
    response = Mock(status_code=status, headers=headers or {})
    response.raise_for_status.return_value = None
    if body is None:
        response.json.side_effect = ValueError("no body")
    else:
        response.json.return_value = body
    return response


def _document(content: str = "<p>Summary</p>", version: str = "v1", **attributes: Any) -> dict:
    return {
        "data": {
            "id": RETROSPECTIVE_UUID,
            "type": "incident_post_mortem_documents",
            "attributes": {
                "format": "html",
                "format_version": 1,
                "content": content,
                "version": version,
                "editable": True,
                "protected": [],
                **attributes,
            },
        }
    }


def _incident(retrospective_id: str | None = RETROSPECTIVE_UUID) -> dict:
    relationship = (
        {"data": {"id": retrospective_id, "type": "incident_post_mortems"}}
        if retrospective_id
        else {"data": None}
    )
    return {
        "data": {
            "id": INCIDENT_UUID,
            "type": "incidents",
            "attributes": {"sequential_id": 4460},
            "relationships": {"incident_post_mortem": relationship},
        }
    }


def _operation(status: str, sync_status: str, retry_after_seconds: int | None = None) -> dict:
    return {
        "id": "op-1",
        "status": status,
        "sync_status": sync_status,
        "retry_after_seconds": retry_after_seconds,
    }


def _error(status: int, code: str, title: str, **extra: Any) -> dict:
    return {"errors": [{"title": title, "code": code, "status": str(status), **extra}]}


def _register(request: AsyncMock, enable_write_tools: bool = True) -> dict[str, Any]:
    mcp = FakeMCP()
    register_retrospective_document_tools(
        mcp=mcp,
        make_authenticated_request=request,
        mcp_error=FakeMCPError(),
        enable_write_tools=enable_write_tools,
    )
    return mcp.tools


def _update_arguments(**overrides: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "retrospective_id": RETROSPECTIVE_UUID,
        "expected_version": "v1",
        "idempotency_key": KEY,
        "content_updates": [{"old_str": "<p>Old</p>", "new_str": "<p>New</p>"}],
    }
    arguments.update(overrides)
    return arguments


def test_the_edit_tool_needs_write_tools():
    assert set(_register(AsyncMock(), enable_write_tools=False)) == {"get_retrospective_document"}
    assert set(_register(AsyncMock())) == {"get_retrospective_document", "update_retrospective"}


class TestRead:
    @pytest.mark.asyncio
    async def test_resolves_the_incident_then_reads_its_document(self):
        request = AsyncMock(
            side_effect=[
                _response(200, {"data": [_incident()["data"]]}),
                _response(200, _incident()),
                _response(200, _document(protected=[{"ref": "r1", "editable": True}])),
            ]
        )
        tools = _register(request)

        result = await tools["get_retrospective_document"](incident_id="INC-4460")

        assert [call.args for call in request.await_args_list] == [
            ("GET", "/v1/incidents"),
            ("GET", f"/v1/incidents/{INCIDENT_UUID}"),
            ("GET", DOCUMENT_PATH),
        ]
        assert result == {
            "incident_id": INCIDENT_UUID,
            "retrospective_id": RETROSPECTIVE_UUID,
            "format": "html",
            "format_version": 1,
            "content": "<p>Summary</p>",
            "version": "v1",
            "editable": True,
            "protected": [{"ref": "r1", "editable": True}],
        }

    @pytest.mark.asyncio
    async def test_reads_by_retrospective_id_without_touching_the_incident(self):
        request = AsyncMock(return_value=_response(200, _document()))
        tools = _register(request)

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        request.assert_awaited_once_with("GET", DOCUMENT_PATH)
        assert result["version"] == "v1"
        assert "incident_id" not in result

    @pytest.mark.asyncio
    async def test_returns_a_large_document_whole(self):
        content = "<p>" + "x" * 900_000 + "</p>"
        tools = _register(AsyncMock(return_value=_response(200, _document(content))))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["content"] == content

    @pytest.mark.asyncio
    async def test_passes_through_attributes_it_does_not_know(self):
        tools = _register(AsyncMock(return_value=_response(200, _document(added_later="kept"))))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["added_later"] == "kept"

    @pytest.mark.asyncio
    async def test_an_incident_without_a_retrospective_is_not_an_error(self):
        request = AsyncMock(return_value=_response(200, _incident(retrospective_id=None)))
        tools = _register(request)

        result = await tools["get_retrospective_document"](incident_id=INCIDENT_UUID)

        assert result["retrospective_id"] is None
        assert "no retrospective" in result["note"]
        assert "error" not in result
        request.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "arguments",
        [{}, {"incident_id": "INC-1", "retrospective_id": RETROSPECTIVE_UUID}],
    )
    async def test_needs_exactly_one_reference(self, arguments):
        request = AsyncMock()
        tools = _register(request)

        result = await tools["get_retrospective_document"](**arguments)

        assert result["error_type"] == "validation_error"
        request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refuses_an_id_that_would_change_the_request_path(self):
        request = AsyncMock()
        tools = _register(request)

        result = await tools["get_retrospective_document"](retrospective_id="../incidents/1")

        assert result["error_type"] == "validation_error"
        request.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_404_says_the_feature_may_be_off(self):
        body = {"errors": [{"title": "Not found or unauthorized", "status": "404"}]}
        tools = _register(AsyncMock(return_value=_response(404, body)))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["error_type"] == "not_found"
        assert "not enabled for this organization" in result["message"]
        assert result["details"] == {"upstream_status": 404}

    @pytest.mark.asyncio
    async def test_an_unmanaged_document_keeps_the_api_code(self):
        body = _error(
            409,
            "not_manageable",
            "The retrospective document is not available through the API yet.",
        )
        tools = _register(AsyncMock(return_value=_response(409, body)))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["error_type"] == "client_error"
        assert result["details"]["code"] == "not_manageable"
        assert "nobody has opened the document" in result["message"]

    @pytest.mark.asyncio
    async def test_a_503_reports_the_retry_after_header(self):
        body = _error(503, "provider_unavailable", "The document service is unavailable.")
        response = _response(503, body, headers={"retry-after": "5"})
        tools = _register(AsyncMock(return_value=response))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["error_type"] == "server_error"
        assert result["details"]["retry_after_seconds"] == 5

    @pytest.mark.asyncio
    async def test_an_unknown_incident_number_is_not_found(self):
        tools = _register(AsyncMock(return_value=_response(200, {"data": []})))

        result = await tools["get_retrospective_document"](incident_id="INC-9999")

        assert result["error_type"] == "not_found"


class TestUpdate:
    @pytest.mark.asyncio
    async def test_forwards_targeted_edits_version_and_key_unchanged(self):
        request = AsyncMock(
            return_value=_response(
                200,
                {
                    **_document("<p>New</p>", "v2"),
                    "meta": {"operation": _operation("applied", "current")},
                },
            )
        )
        tools = _register(request)
        edits = [
            {"old_str": "<p>Old</p>", "new_str": "<p>New</p>"},
            {"old_str": "<h2>A</h2>", "new_str": ""},
        ]

        result = await tools["update_retrospective"](**_update_arguments(content_updates=edits))

        request.assert_awaited_once_with(
            "PATCH",
            DOCUMENT_PATH,
            json={
                "data": {
                    "type": "incident_post_mortem_documents",
                    "id": RETROSPECTIVE_UUID,
                    "attributes": {
                        "expected_version": "v1",
                        "update_content": {"content_updates": edits},
                    },
                }
            },
            headers={"Idempotency-Key": KEY},
        )
        assert result["outcome"] == "applied"
        assert result["version"] == "v2"
        assert result["content"] == "<p>New</p>"
        assert result["retrospective_id"] == RETROSPECTIVE_UUID
        assert result["operation"]["status"] == "applied"

    @pytest.mark.asyncio
    async def test_forwards_a_full_replacement_unchanged(self):
        request = AsyncMock(return_value=_response(200, _document("<p>All new</p>", "v2")))
        tools = _register(request)
        html = (
            '<p>All new</p><rootly-ai-block type="ai_custom" title="Risks" '
            'instructions="List the open risks"></rootly-ai-block>'
        )

        await tools["update_retrospective"](
            **_update_arguments(content_updates=None, replace_content=html)
        )

        assert request.await_args is not None
        attributes = request.await_args.kwargs["json"]["data"]["attributes"]
        assert attributes == {"expected_version": "v1", "replace_content": {"new_str": html}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides",
        [
            {"content_updates": None},
            {"replace_content": "<p>x</p>"},
        ],
    )
    async def test_needs_exactly_one_command(self, overrides):
        request = AsyncMock()
        tools = _register(request)

        result = await tools["update_retrospective"](**_update_arguments(**overrides))

        assert result["error_type"] == "validation_error"
        request.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["", "has space", "x" * 256, "ключ"])
    async def test_refuses_a_key_that_cannot_be_a_header(self, key):
        request = AsyncMock()
        tools = _register(request)

        result = await tools["update_retrospective"](**_update_arguments(idempotency_key=key))

        assert result["error_type"] == "validation_error"
        request.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "sync_status"),
        [
            ("pending", "not_applicable"),
            ("outcome_unknown", "not_applicable"),
            ("applied", "pending"),
        ],
    )
    async def test_a_202_is_pending_and_asks_for_a_replay_with_the_same_key(
        self, status, sync_status
    ):
        body = {"meta": {"operation": _operation(status, sync_status, 5)}}
        tools = _register(AsyncMock(return_value=_response(202, body, {"retry-after": "5"})))

        result = await tools["update_retrospective"](**_update_arguments())

        assert "error" not in result
        assert result["outcome"] == "pending"
        assert result["operation"]["status"] == status
        assert result["retry_after_seconds"] == 5
        assert "same idempotency_key" in result["next_step"]

    @pytest.mark.asyncio
    async def test_a_replay_sends_the_identical_request(self):
        pending = _response(
            202, {"meta": {"operation": _operation("pending", "not_applicable", 5)}}
        )
        applied = _response(
            200,
            {
                **_document("<p>New</p>", "v2"),
                "meta": {"operation": _operation("applied", "current")},
            },
        )
        request = AsyncMock(side_effect=[pending, applied])
        tools = _register(request)

        first = await tools["update_retrospective"](**_update_arguments())
        second = await tools["update_retrospective"](**_update_arguments())

        assert first["outcome"] == "pending"
        assert second["outcome"] == "applied"
        assert request.await_args_list[0] == request.await_args_list[1]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", ["version_mismatch", "provider_conflict", "concurrent_change"])
    async def test_a_conflict_is_reported_and_never_retried(self, code):
        body = {
            **_error(409, code, "The document changed after expected_version."),
            "meta": {"operation": _operation("conflict", "not_applicable")},
        }
        request = AsyncMock(return_value=_response(409, body))
        tools = _register(request)

        result = await tools["update_retrospective"](**_update_arguments())

        request.assert_awaited_once()
        assert result["error_type"] == "client_error"
        assert result["details"]["code"] == code
        assert result["details"]["operation"]["status"] == "conflict"
        assert "Do not resend this edit" in result["message"]
        assert "new idempotency_key" in result["message"]

    @pytest.mark.asyncio
    async def test_a_refused_edit_keeps_the_api_details(self):
        body = {
            **_error(
                422,
                "edit_target_not_found",
                "An old_str was not found in the document.",
                meta={"edit_index": 1},
            ),
            "meta": {"operation": _operation("rejected", "not_applicable")},
        }
        tools = _register(AsyncMock(return_value=_response(422, body)))

        result = await tools["update_retrospective"](**_update_arguments())

        assert (
            result["message"] == "An old_str was not found in the document. (edit_target_not_found)"
        )
        assert result["details"] == {
            "upstream_status": 422,
            "code": "edit_target_not_found",
            "meta": {"edit_index": 1},
            "operation": _operation("rejected", "not_applicable"),
        }

    @pytest.mark.asyncio
    async def test_protected_content_errors_are_passed_on(self):
        body = _error(422, "protected_content_modified", "Protected content cannot be edited.")
        tools = _register(AsyncMock(return_value=_response(422, body)))

        result = await tools["update_retrospective"](**_update_arguments())

        assert result["details"]["code"] == "protected_content_modified"
        assert result["message"].startswith("Protected content cannot be edited.")

    @pytest.mark.asyncio
    async def test_a_malformed_request_reports_the_pointer(self):
        body = _error(
            422,
            "invalid_request",
            "The request is not valid.",
            source={"pointer": "/data/attributes/expected_version"},
        )
        tools = _register(AsyncMock(return_value=_response(422, body)))

        result = await tools["update_retrospective"](**_update_arguments(expected_version=""))

        assert result["details"]["pointer"] == "/data/attributes/expected_version"

    @pytest.mark.asyncio
    async def test_an_error_after_the_edit_applied_says_not_to_resend(self):
        body = {
            **_error(
                409, "unsupported_document", "The document contains content the API cannot edit."
            ),
            "meta": {"operation": _operation("applied", "current")},
        }
        tools = _register(AsyncMock(return_value=_response(409, body)))

        result = await tools["update_retrospective"](**_update_arguments())

        assert "The edit WAS applied" in result["message"]
        assert result["details"]["operation"]["status"] == "applied"

    @pytest.mark.asyncio
    async def test_a_rate_limit_reports_the_wait(self):
        body = _error(429, "rate_limited", "Rate limit exceeded. Try again later.")
        tools = _register(AsyncMock(return_value=_response(429, body, {"retry-after": "5"})))

        result = await tools["update_retrospective"](**_update_arguments())

        assert result["details"]["upstream_status"] == 429
        assert result["details"]["retry_after_seconds"] == 5

    @pytest.mark.asyncio
    async def test_a_404_does_not_reveal_which_cause_it_was(self):
        body = {"errors": [{"title": "Not found or unauthorized", "status": "404"}]}
        tools = _register(AsyncMock(return_value=_response(404, body)))

        result = await tools["update_retrospective"](**_update_arguments())

        assert result["error_type"] == "not_found"
        assert result["details"] == {"upstream_status": 404}

    @pytest.mark.asyncio
    async def test_a_lost_response_asks_for_a_replay_with_the_same_key(self):
        request = AsyncMock(side_effect=ReadTimeout("timed out"))
        tools = _register(request)

        result = await tools["update_retrospective"](**_update_arguments())

        request.assert_awaited_once()
        assert result["error_type"] == "network_error"
        assert "may or may not have applied" in result["message"]
        assert "same idempotency_key" in result["message"]

    @pytest.mark.asyncio
    async def test_a_request_refused_before_sending_does_not_ask_for_a_replay(self):
        request = AsyncMock(side_effect=RootlyValidationError("this connection is read-only"))
        tools = _register(request)

        result = await tools["update_retrospective"](**_update_arguments())

        assert result["error_type"] == "validation_error"
        assert "may or may not have applied" not in result["message"]

    @pytest.mark.asyncio
    async def test_an_error_without_a_json_body_reports_the_status(self):
        tools = _register(AsyncMock(return_value=_response(502)))

        result = await tools["update_retrospective"](**_update_arguments())

        assert result["error_type"] == "server_error"
        assert result["message"] == "HTTP 502"


class TestUnexpectedFailure:
    @pytest.mark.asyncio
    async def test_a_key_error_is_not_reported_as_a_missing_incident(self):
        tools = _register(AsyncMock(side_effect=KeyError("data")))

        result = await tools["get_retrospective_document"](retrospective_id=RETROSPECTIVE_UUID)

        assert result["error_type"] == "execution_error"
        assert "No incident with that number" not in result["message"]


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test")
    monkeypatch.delenv("ROOTLY_MCP_TOOLSETS", raising=False)
    monkeypatch.delenv("ROOTLY_MCP_ENABLED_TOOLS", raising=False)


async def _names(server, selection: ToolSelection | None = None) -> set[str]:
    reset = toolsets.requested_selection.set(selection)
    try:
        async with Client(server) as client:
            return {tool.name for tool in await client.list_tools()}
    finally:
        toolsets.requested_selection.reset(reset)


class TestServerSurface:
    async def test_the_tools_live_in_the_incidents_toolset_and_not_in_core(self, token):
        server = create_rootly_mcp_server(hosted=True, enable_write_tools=True)

        assert TOOLS <= await _names(server, ToolSelection(frozenset({"incidents"})))
        assert not TOOLS & await _names(server, ToolSelection(frozenset({CORE})))
        assert not TOOLS & CORE_TOOLS

    async def test_a_read_only_connection_gets_the_read_tool_only(self, token):
        server = create_rootly_mcp_server(hosted=True, enable_write_tools=True)

        names = await _names(server, ToolSelection(frozenset({"incidents"}), readonly=True))

        assert "get_retrospective_document" in names
        assert "update_retrospective" not in names

    async def test_the_edit_tool_is_absent_when_write_tools_are_off(self, token):
        server = create_rootly_mcp_server(hosted=False, enable_write_tools=False)

        names = await _names(server)

        assert "get_retrospective_document" in names
        assert "update_retrospective" not in names

    def test_the_slim_hosted_profile_does_not_gain_them(self):
        assert not TOOLS & DEFAULT_HOSTED_ENABLED_TOOLS

    async def test_the_edit_schema_names_both_strings_of_an_edit(self, token):
        server = create_rootly_mcp_server(hosted=False, enable_write_tools=True)

        tool = await server.get_tool("update_retrospective")
        assert tool is not None and tool.annotations is not None
        schema = json.dumps(tool.parameters)

        assert set(tool.parameters["required"]) == {
            "retrospective_id",
            "expected_version",
            "idempotency_key",
        }
        assert '"old_str"' in schema and '"new_str"' in schema
        assert tool.annotations.read_only_hint is False


class TestThroughTheServer:
    """The whole stack: argument middleware, the transport and its header rules."""

    @pytest.fixture
    def upstream(self, monkeypatch, token):
        document = {
            **_document("<p>" + "x" * 400_000 + "</p>", "v2"),
            "meta": {"operation": _operation("applied", "current")},
        }
        sent: list[httpx2.Request] = []

        async def send(_client, request, **_kwargs):
            sent.append(request)
            return httpx2.Response(
                200,
                json=document,
                request=request,
                headers={"content-type": "application/vnd.api+json"},
            )

        monkeypatch.setattr(AuthenticatedHTTPXClient, "_get_api_token", lambda _: "test-token")
        monkeypatch.setattr(httpx2.AsyncClient, "send", send)
        return sent

    async def test_an_edit_reaches_the_api_exactly_as_given(self, upstream):
        server = create_rootly_mcp_server(hosted=False, enable_write_tools=True)
        edits = [
            {"old_str": "<p>a, b</p>", "new_str": "<p>c</p>"},
            {"old_str": "<p>d</p>", "new_str": ""},
        ]

        async with Client(server) as client:
            result = await client.call_tool(
                "update_retrospective",
                {
                    "retrospective_id": RETROSPECTIVE_UUID,
                    "expected_version": "v1",
                    "idempotency_key": KEY,
                    "content_updates": edits,
                    "replace_content": None,
                },
            )

        (request,) = upstream
        assert (request.method, request.url.path) == ("PATCH", DOCUMENT_PATH)
        assert request.headers["idempotency-key"] == KEY
        assert request.headers["content-type"] == "application/vnd.api+json"
        assert json.loads(request.content) == {
            "data": {
                "type": "incident_post_mortem_documents",
                "id": RETROSPECTIVE_UUID,
                "attributes": {
                    "expected_version": "v1",
                    "update_content": {"content_updates": edits},
                },
            }
        }
        assert result.structured_content is not None
        assert result.structured_content["outcome"] == "applied"
        assert result.structured_content["version"] == "v2"

    async def test_a_large_document_is_returned_whole(self, upstream):
        server = create_rootly_mcp_server(hosted=False, enable_write_tools=True)

        async with Client(server) as client:
            result = await client.call_tool(
                "get_retrospective_document", {"retrospective_id": RETROSPECTIVE_UUID}
            )

        assert result.structured_content is not None
        assert len(result.structured_content["content"]) == 400_007
        assert result.structured_content["version"] == "v2"


@pytest.mark.asyncio
async def test_an_edit_refuses_an_id_that_would_change_the_request_path():
    request = AsyncMock()
    tools = _register(request)

    result = await tools["update_retrospective"](
        **_update_arguments(retrospective_id="x/../../incidents")
    )

    assert result["error_type"] == "validation_error"
    request.assert_not_awaited()
