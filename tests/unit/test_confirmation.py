import re
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx2 as httpx
import mcp.types as mt
import pytest
from fastmcp import Client
from fastmcp.tools.base import InputRequiredToolResult

from rootly_mcp_server import confirmation
from rootly_mcp_server.server import create_rootly_mcp_server

ARGS = {"data": {"type": "communications_groups", "attributes": {"name": "Ops"}}}


@pytest.fixture(autouse=True)
def _confirmation_on(monkeypatch):
    monkeypatch.setenv("ROOTLY_MCP_CONFIRM_WRITES", "true")
    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test_token")
    monkeypatch.delenv("ROOTLY_MCP_TOOLSETS", raising=False)


@pytest.fixture
def upstream():
    sent: list[str] = []

    async def send(self, request, **kwargs):
        sent.append(f"{request.method} {request.url.path}")
        return httpx.Response(
            200,
            request=request,
            content=b'{"data":{"id":"1","type":"x","attributes":{}}}',
            headers={"content-type": "application/json"},
        )

    with patch.object(httpx.AsyncClient, "send", send):
        yield sent


def _text(result) -> str:
    return result.content[0].text if result.content else ""


def _token(result) -> str:
    match = re.search(r'"confirmation_token": "([^"]+)"', _text(result))
    assert match, _text(result)
    return match.group(1)


async def _call(client, name, arguments, token=None):
    payload: dict[str, Any] = {"name": name, "arguments": arguments}
    if token is not None:
        payload["confirmation_token"] = token
    return await client.call_tool("call_tool", payload, raise_on_error=False)


@pytest.mark.unit
class TestTokenFlow:
    async def test_reads_run_without_asking(self, upstream):
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            result = await _call(client, "list_communications_groups", {})

        assert not result.is_error
        assert upstream == ["GET /v1/communications/groups"]

    async def test_a_write_returns_a_preview_and_runs_only_with_its_token(self, upstream):
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            first = await _call(client, "create_communications_group", ARGS)
            assert first.is_error
            assert "POST /v1/communications/groups" in _text(first)
            assert upstream == []

            second = await _call(client, "create_communications_group", ARGS, _token(first))

        assert not second.is_error
        assert upstream == ["POST /v1/communications/groups"]

    async def test_a_token_does_not_carry_over_to_other_arguments(self, upstream):
        other = {"data": {**ARGS["data"], "attributes": {"name": "Other"}}}
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            token = _token(await _call(client, "create_communications_group", ARGS))
            result = await _call(client, "create_communications_group", other, token)

        assert result.is_error
        assert "different arguments" in _text(result)
        assert upstream == []

    async def test_a_token_does_not_carry_over_to_another_tool(self, upstream):
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            token = _token(await _call(client, "create_communications_group", ARGS))
            result = await _call(client, "delete_communications_group", {"id": "1"}, token)

        assert result.is_error
        assert upstream == []

    async def test_sensitive_reads_ask_first(self, upstream):
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            first = await client.call_tool("list_api_keys", {}, raise_on_error=False)
            assert first.is_error and "sensitive" in _text(first)
            second = await client.call_tool(
                "list_api_keys", {"confirmation_token": _token(first)}, raise_on_error=False
            )

        assert not second.is_error
        assert upstream == ["GET /v1/api_keys"]

    async def test_direct_calls_take_the_token_as_an_argument(self, upstream):
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            first = await client.call_tool(
                "create_communications_group", ARGS, raise_on_error=False
            )
            second = await client.call_tool(
                "create_communications_group",
                {**ARGS, "confirmation_token": _token(first)},
                raise_on_error=False,
            )

        assert not second.is_error
        assert upstream == ["POST /v1/communications/groups"]

    async def test_it_can_be_turned_off(self, upstream, monkeypatch):
        monkeypatch.setenv("ROOTLY_MCP_CONFIRM_WRITES", "false")
        async with Client(create_rootly_mcp_server(enable_write_tools=True)) as client:
            result = await _call(client, "create_communications_group", ARGS)

        assert not result.is_error
        assert upstream == ["POST /v1/communications/groups"]


@pytest.mark.unit
class TestTokens:
    def test_a_token_expires(self):
        token = confirmation.issue_token("t", {"a": 1}, now=1_000)
        assert confirmation.token_valid(token, "t", {"a": 1}, now=1_000 + 60)
        assert not confirmation.token_valid(
            token, "t", {"a": 1}, now=1_000 + confirmation.TOKEN_TTL_SECONDS + 1
        )

    def test_a_token_is_bound_to_the_caller(self):
        def as_caller(token):
            return confirmation._session_auth_token.set(token)

        reset = as_caller("rootly_a")
        try:
            token = confirmation.issue_token("t", {"a": 1})
            confirmation._session_auth_token.reset(reset)
            reset = as_caller("rootly_b")
            assert not confirmation.token_valid(token, "t", {"a": 1})
            confirmation._session_auth_token.reset(reset)
            reset = as_caller("rootly_a")
            assert confirmation.token_valid(token, "t", {"a": 1})
        finally:
            confirmation._session_auth_token.reset(reset)

    @pytest.mark.parametrize("token", ["", "x", "1.", "abc.def", "99999999999.forged"])
    def test_malformed_tokens_are_refused(self, token):
        assert not confirmation.token_valid(token, "t", {})


def _context(fastmcp_context):
    return cast(
        Any,
        SimpleNamespace(
            message=SimpleNamespace(name="create_communications_group", arguments=dict(ARGS)),
            fastmcp_context=fastmcp_context,
        ),
    )


def _fastmcp_context(tool, **extra):
    async def get_tool(name):
        return tool

    return SimpleNamespace(
        fastmcp=SimpleNamespace(get_tool=get_tool),
        request_context=SimpleNamespace(
            meta={"io.modelcontextprotocol/clientCapabilities": {"elicitation": {}}}
        ),
        _is_modern_protocol=lambda: True,
        transport="streamable-http",
        **extra,
    )


_WRITE_TOOL = SimpleNamespace(
    annotations=mt.ToolAnnotations(read_only_hint=False, destructive_hint=False),
    _route=SimpleNamespace(method="post", path="/v1/communications/groups"),
)


@pytest.mark.unit
class TestInputRequests:
    async def test_a_client_that_answers_input_requests_is_asked(self):
        ran = []

        async def call_next(context):
            ran.append(True)

        result = await confirmation.ConfirmationMiddleware().on_call_tool(
            _context(_fastmcp_context(_WRITE_TOOL, input_responses=None)), call_next
        )

        assert isinstance(result, InputRequiredToolResult)
        assert confirmation.INPUT_KEY in (result.input_required.input_requests or {})
        assert ran == []

    @pytest.mark.parametrize(
        ("answer", "runs"),
        [
            (mt.ElicitResult(action="accept", content={"confirm": True}), True),
            (mt.ElicitResult(action="accept", content={"confirm": False}), False),
            (mt.ElicitResult(action="decline"), False),
            (mt.ElicitResult(action="cancel"), False),
        ],
    )
    async def test_the_answer_decides(self, answer, runs):
        ran = []

        async def call_next(context):
            ran.append(True)
            return "done"

        middleware = confirmation.ConfirmationMiddleware()
        context = _context(
            _fastmcp_context(_WRITE_TOOL, input_responses={confirmation.INPUT_KEY: answer})
        )
        if runs:
            assert await middleware.on_call_tool(context, call_next) == "done"
        else:
            with pytest.raises(Exception, match="declined"):
                await middleware.on_call_tool(context, call_next)
        assert ran == ([True] if runs else [])

    async def test_code_mode_never_prompts(self):
        async def call_next(context):
            raise AssertionError("must not run")

        middleware = confirmation.ConfirmationMiddleware(prompts=False)
        with pytest.raises(Exception, match="confirmation_token"):
            await middleware.on_call_tool(
                _context(_fastmcp_context(_WRITE_TOOL, input_responses=None)), call_next
            )


@pytest.mark.unit
class TestCodeMode:
    async def test_a_read_only_script_runs_without_asking(self, upstream):
        from rootly_mcp_server.code_mode import create_rootly_codemode_server

        server = create_rootly_codemode_server(enable_write_tools=True)
        async with Client(server) as client:
            result = await client.call_tool(
                "execute",
                {"code": "return await call_tool('list_communications_groups', {})"},
                raise_on_error=False,
            )

        assert not result.is_error, _text(result)
        assert upstream == ["GET /v1/communications/groups"]

    async def test_a_write_inside_a_script_needs_its_token(self, upstream):
        from rootly_mcp_server.code_mode import create_rootly_codemode_server

        call = "return await call_tool('create_communications_group', %s)"
        server = create_rootly_codemode_server(enable_write_tools=True)
        async with Client(server) as client:
            first = await client.call_tool("execute", {"code": call % ARGS}, raise_on_error=False)
            assert first.is_error and "Confirmation needed" in _text(first)
            assert upstream == []

            token = re.search(r"confirmation_token\W+([0-9]+\.[A-Za-z0-9_-]+)", _text(first))
            assert token
            second = await client.call_tool(
                "execute",
                {"code": call % {**ARGS, "confirmation_token": token.group(1)}},
                raise_on_error=False,
            )

        assert not second.is_error, _text(second)
        assert upstream == ["POST /v1/communications/groups"]
