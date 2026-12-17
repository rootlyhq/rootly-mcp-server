"""Ask the user before any write, delete or sensitive read runs.

Three ways to get a yes, in order:

1. The client answers an MCP input request (SEP-2322): the call returns an
   ``InputRequiredResult`` asking to confirm, and the client re-sends it with
   the answer. Stateless, so it works on every hosted replica.
2. On stdio, a client that declared elicitation is asked directly.
3. Otherwise the call is refused with a preview and a short-lived
   ``confirmation_token``; sending the same call again with that token runs
   it. The token is an HMAC of the tool, its arguments and an expiry, keyed by
   the caller's own Rootly token, so it holds across replicas and only that
   caller can use it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections.abc import Collection
from contextvars import ContextVar
from typing import Any

import fastmcp.server.middleware as fastmcp_middleware
import mcp.types as mt
from fastmcp.tools.base import InputRequiredToolResult

from .exceptions import GuidedToolError
from .transport import _session_auth_token

CONFIRM_ENV = "ROOTLY_MCP_CONFIRM_WRITES"
TOKEN_ARG = "confirmation_token"  # nosec B105 - an argument name, not a secret
INPUT_KEY = "rootly_confirm"
TOKEN_TTL_SECONDS = 300
_PREVIEW_CHARS = 1500
_FALLBACK_KEY = secrets.token_bytes(32)
_OFF = frozenset({"0", "false", "no", "off"})

_presented_token: ContextVar[str | None] = ContextVar("rootly_confirmation_token", default=None)


def confirmation_enabled() -> bool:
    return os.getenv(CONFIRM_ENV, "true").strip().lower() not in _OFF


def _caller_key() -> bytes:
    token = _session_auth_token.get("") or os.getenv("ROOTLY_API_TOKEN", "")
    return hashlib.sha256(token.encode()).digest() if token else _FALLBACK_KEY


def _canonical(arguments: dict[str, Any]) -> bytes:
    return json.dumps(arguments, sort_keys=True, separators=(",", ":"), default=str).encode()


def _signature(name: str, arguments: dict[str, Any], expires: int) -> str:
    message = b"\n".join([name.encode(), _canonical(arguments), str(expires).encode()])
    digest = hmac.new(_caller_key(), message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def issue_token(name: str, arguments: dict[str, Any], now: float | None = None) -> str:
    expires = int((now or time.time()) + TOKEN_TTL_SECONDS)
    return f"{expires}.{_signature(name, arguments, expires)}"


def token_valid(token: str, name: str, arguments: dict[str, Any], now: float | None = None) -> bool:
    expires_text, _, signature = str(token).partition(".")
    if not expires_text.isdigit() or int(expires_text) < (now or time.time()):
        return False
    return hmac.compare_digest(signature, _signature(name, arguments, int(expires_text)))


def _read_only(tool: Any) -> bool:
    annotations = getattr(tool, "annotations", None)
    return bool(annotations is not None and annotations.read_only_hint)


def _destructive(tool: Any) -> bool:
    annotations = getattr(tool, "annotations", None)
    return bool(annotations is not None and annotations.destructive_hint)


def _preview(name: str, tool: Any, arguments: dict[str, Any], sensitive: bool) -> str:
    route = getattr(tool, "_route", None)
    target = f"{route.method.upper()} {route.path}" if route is not None else name
    kind = (
        "reads sensitive data"
        if sensitive and _read_only(tool)
        else "deletes or overwrites data"
        if _destructive(tool)
        else "changes data"
    )
    body = json.dumps(arguments, indent=2, sort_keys=True, default=str)
    if len(body) > _PREVIEW_CHARS:
        body = body[:_PREVIEW_CHARS] + "\n..."
    return f"Rootly: {name} ({target}) {kind}. Run it with these arguments?\n{body}"


def _accepted(answer: Any) -> bool:
    if getattr(answer, "action", None) != "accept":
        return False
    content = getattr(answer, "content", None) or {}
    return content.get("confirm", True) is not False


def _client_can_answer_input_requests(context: Any) -> bool:
    request = getattr(context, "request_context", None)
    meta = getattr(request, "meta", None) or {}
    if not isinstance(meta, dict):
        meta = getattr(meta, "model_extra", None) or {}
    capabilities = meta.get("io.modelcontextprotocol/clientCapabilities") or {}
    is_modern = getattr(context, "_is_modern_protocol", lambda: False)()
    return bool(is_modern and isinstance(capabilities, dict) and "elicitation" in capabilities)


def _stdio_elicitation(context: Any) -> bool:
    if getattr(context, "transport", None) != "stdio":
        return False
    session = getattr(context, "session", None)
    params = getattr(session, "client_params", None)
    capabilities = getattr(params, "capabilities", None)
    return getattr(capabilities, "elicitation", None) is not None


class ConfirmationTokenMiddleware(fastmcp_middleware.Middleware):
    """Takes ``confirmation_token`` off a call before anything validates arguments.

    No tool declares it, and later middleware may refuse an undeclared
    argument; ConfirmationMiddleware reads it from here instead.
    """

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        arguments = context.message.arguments
        token = None
        if arguments and TOKEN_ARG in arguments and context.message.name not in _OWN_PARAM:
            arguments = dict(arguments)
            token = arguments.pop(TOKEN_ARG)
            context.message.arguments = arguments
        reset = _presented_token.set(token)
        try:
            return await call_next(context)
        finally:
            _presented_token.reset(reset)


# call_tool declares the token as its own parameter and passes it on.
_OWN_PARAM = frozenset({"call_tool"})


class ConfirmationMiddleware(fastmcp_middleware.Middleware):
    """Holds every write, delete and sensitive read until the user says yes."""

    def __init__(
        self,
        sensitive_tools: Collection[str] = (),
        *,
        exempt: Collection[str] = (),
        prompts: bool = True,
    ) -> None:
        self.sensitive_tools = frozenset(sensitive_tools)
        self.exempt = frozenset(exempt)
        # Code Mode calls tools from inside a script, which cannot answer a
        # prompt; it gets the token flow only.
        self.prompts = prompts

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        name = context.message.name
        fctx = context.fastmcp_context
        if name in self.exempt or fctx is None or not confirmation_enabled():
            return await call_next(context)
        arguments = dict(context.message.arguments or {})
        token = _presented_token.get()
        try:
            tool = await fctx.fastmcp.get_tool(name)
        except Exception:
            tool = None
        sensitive = name in self.sensitive_tools
        if tool is None or (_read_only(tool) and not sensitive):
            return await call_next(context)

        answer = (getattr(fctx, "input_responses", None) or {}).get(INPUT_KEY)
        if answer is not None:
            if _accepted(answer):
                return await call_next(context)
            raise GuidedToolError(f"{name} was not run: the user declined.")
        if token is not None:
            if token_valid(token, name, arguments):
                return await call_next(context)
            raise GuidedToolError(
                f"{name} was not run: the confirmation token is expired or was issued "
                "for different arguments. Ask the user again; the next call returns a "
                "new preview and token."
            )

        preview = _preview(name, tool, arguments, sensitive)
        if self.prompts and _client_can_answer_input_requests(fctx):
            return InputRequiredToolResult(
                mt.InputRequiredResult(
                    input_requests={
                        INPUT_KEY: mt.ElicitRequest(
                            params=mt.ElicitRequestFormParams(
                                message=preview,
                                requested_schema={
                                    "type": "object",
                                    "properties": {
                                        "confirm": {"type": "boolean", "title": "Run it"}
                                    },
                                    "required": ["confirm"],
                                },
                            )
                        )
                    }
                )
            )
        if self.prompts and _stdio_elicitation(fctx):
            result = await fctx.elicit(preview, bool, response_title="Run it")
            if getattr(result, "action", None) == "accept" and getattr(result, "data", False):
                return await call_next(context)
            raise GuidedToolError(f"{name} was not run: the user declined.")

        raise GuidedToolError(
            f"Confirmation needed. {preview}\n\nShow this to the user. If they agree, "
            f"call {name} again with the same arguments plus "
            f'"{TOKEN_ARG}": "{issue_token(name, arguments)}" '
            f"(valid {TOKEN_TTL_SECONDS // 60} minutes). Through call_tool, pass it as "
            f"call_tool's {TOKEN_ARG}."
        )
