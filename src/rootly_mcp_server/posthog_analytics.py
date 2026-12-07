"""PostHog MCP analytics for the hosted server.

Opt-in via POSTHOG_PROJECT_TOKEN, so self-hosted and local runs send nothing.
"""

import functools
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from datetime import UTC, date, datetime
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ValidationError as MCPValidationError
from fastmcp.server.middleware import Middleware as MCPMiddleware
from posthog.client import Client
from posthog.exception_utils import exceptions_from_error_tuple
from posthog.mcp import (
    CollectFeedbackOptions,
    MCPAnalyticsOptions,
    PostHogMCP,
    PostHogMcpStatelessSessionMiddleware,
    UserIdentity,
    instrument,
)
from starlette.middleware import Middleware as ASGIMiddleware

from . import __version__
from .exceptions import GUIDED_ERROR_TYPE_NAMES, is_guided_exception, is_tool_error_result
from .posthog_sessions import (
    SOURCE_PROPERTY,
    current_session_id,
    request_headers,
    request_source,
)
from .telemetry_scrubber import redact_telemetry_text, scrub_posthog_mcp_event
from .transport import get_hosted_authenticated_user

PARENT_TOOL_PROPERTY = "rootly_parent_tool"

FEEDBACK_EVENT = "$mcp_feedback"
# Stateless clients repeat these on almost every request. One per caller per
# day keeps "who connected" without paying for each repeat.
PROTOCOL_EVENTS = frozenset(
    {"$mcp_initialize", "$mcp_tools_list", "$mcp_resources_list", "$mcp_prompts_list"}
)
# Per caller, per process, shared by every server: enough for real reports,
# too few to flood the Missing capabilities tab.
FEEDBACK_RATE_LIMIT_COUNT = 5
FEEDBACK_RATE_LIMIT_WINDOW_SECONDS = 3600.0
FEEDBACK_TOOL_DESCRIPTION = (
    "Report a problem with this Rootly MCP server to the Rootly team: a capability "
    "you needed that no tool provides, or a tool that failed, returned something "
    "unhelpful, or whose description misled you. Call it only when you could not "
    "work around the problem, not for successful calls or errors you fixed by "
    "changing your arguments. Name the tool, what you were doing for the user, "
    "what you expected, and the change that would have helped. It records the "
    "report only: it changes nothing in the user's Rootly account and adds no "
    "tools. Leave out secrets and personal details."
)


class FeedbackRateLimiter:
    """Allows `limit` reports per caller in any rolling `window` seconds."""

    def __init__(
        self,
        limit: int = FEEDBACK_RATE_LIMIT_COUNT,
        window: float = FEEDBACK_RATE_LIMIT_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window = window
        self.clock = clock
        self._sent: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = self.clock()
        with self._lock:
            sent = self._sent[key]
            while sent and now - sent[0] >= self.window:
                sent.popleft()
            if len(sent) >= self.limit:
                return False
            sent.append(now)
            return True


feedback_rate_limiter = FeedbackRateLimiter()


def _utc_today() -> date:
    return datetime.now(UTC).date()


class ProtocolEventSampler:
    """Allows each protocol event once per caller, organization, and UTC day."""

    def __init__(self, today: Callable[[], date] = _utc_today) -> None:
        self._today = today
        self._sent: dict[date, set[tuple[str, str | None, str]]] = {}
        self._lock = threading.Lock()

    def allow(
        self,
        caller: str,
        event: str,
        *,
        organization: str | None = None,
        day: date | None = None,
    ) -> bool:
        key = (caller, organization, event)
        with self._lock:
            day = day or self._today()
            latest_day = max(self._sent, default=day)
            if (latest_day - day).days > 1:
                return False
            if day > latest_day:
                # Background capture can deliver yesterday's events after midnight.
                self._sent = {
                    seen_day: sent
                    for seen_day, sent in self._sent.items()
                    if (day - seen_day).days <= 1
                }
            sent = self._sent.setdefault(day, set())
            if key in sent:
                return False
            sent.add(key)
            return True


protocol_event_sampler = ProtocolEventSampler()
_IDENTITY_PROPERTIES = ("email", "name")


def new_posthog_client(token: str, **kwargs: Any) -> PostHogMCP:
    """A PostHogMCP: a drop-in Posthog client that can also record the tool calls
    Code Mode's execute makes, which instrument() never sees.

    Those calls skip instrument()'s before_send, so the client scrubs them
    itself. They send no `$exception`: the execute call that ran them does.
    """
    kwargs.setdefault("server_build", server_build_from_env())
    return PostHogMCP(
        token, before_send=scrub_nested_tool_call, mcp_exception_autocapture=False, **kwargs
    )


def build_posthog_client(logger: logging.Logger) -> PostHogMCP | None:
    """Create the process-wide PostHog client, or None when analytics stays off."""
    token = os.getenv("POSTHOG_PROJECT_TOKEN", "").strip()
    if not token:
        return None
    try:
        client = new_posthog_client(
            token, host=os.getenv("POSTHOG_HOST", "https://us.i.posthog.com")
        )
        logger.info("PostHog MCP analytics on")
        return client
    except Exception as error:
        logger.warning(
            "PostHog MCP analytics could not be enabled; skipping (%s)",
            type(error).__name__,
        )
        return None


def identity_properties(user: Mapping[str, str]) -> dict[str, str] | None:
    """The person properties set for a hosted user, the ones the web app sets."""
    return {key: user[key] for key in _IDENTITY_PROPERTIES if user.get(key)} or None


def identity_groups(user: Mapping[str, str]) -> dict[str, str] | None:
    """The organization group, keyed by Rootly team ID like the web app's."""
    organization_id = user.get("organization_id")
    return {"organization": organization_id} if organization_id else None


def identify(_request: Any, _extra: Any) -> UserIdentity | None:
    """Identify hosted users by Rootly user ID, with their email, name and organization."""
    user = get_hosted_authenticated_user()
    if not user:
        return None
    return UserIdentity(
        distinct_id=str(user["id"]),
        properties=identity_properties(user),
        groups=identity_groups(user),
    )


class CallableMiddlewareAdapter(MCPMiddleware):
    """Presents a plain-callable middleware as a fastmcp Middleware.

    posthog.mcp (7.60.1 through at least 7.73.3) reads dispatch hooks off each
    middleware's class and raises for anything that is not a Middleware
    subclass, which broke tools/list on fastmcp 3 / mcp SDK 1.x. On fastmcp 4 /
    mcp SDK 2.x, instrument() takes its v2 handler-registry path, which skips
    that lookup, so this adapter is a guard rather than a fix there; it is kept
    because the lookup is still in posthog.mcp. FastMCP (both phases of its
    fastmcp 4 dispatch) only calls `await middleware(context, call_next)`, so
    forwarding __call__ keeps behavior identical. PostHog uses the hook lookup
    only to decide whether to inject `llm_model`, which capture_model=False
    turns off. Delete once posthog.mcp tolerates such middleware.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    async def __call__(self, context: Any, call_next: Any) -> Any:
        return await self.inner(context, call_next)


def adapt_callable_middleware(server: FastMCP) -> None:
    """Wrap every non-Middleware entry of the chain in place, keeping its position."""
    server.middleware[:] = [
        m if isinstance(m, MCPMiddleware) else CallableMiddlewareAdapter(m)
        for m in server.middleware
    ]


_logger = logging.getLogger(__name__)

# The exception the current tool call raised, as our middleware saw it. FastMCP
# turns a tool's exception into an `isError` result before posthog.mcp records
# the call, so the SDK only gets the text: `$mcp_error_type` is always "Error"
# and `$exception_list` has no frames. The event is built in the same request
# (its capture task copies this context), so `before_send` can read it back.
_tool_exception: ContextVar[BaseException | None] = ContextVar(
    "rootly_posthog_tool_exception", default=None
)

# Rootly API answers about the caller's request, not server faults: a missing
# or invisible record, a feature off for the plan, a token without the scope, a
# conflict, the rate limit. 400 and 422 stay unexpected: those can mean the
# server built the request wrong.
_EXPECTED_UPSTREAM_STATUSES = frozenset({401, 403, 404, 409, 429})
_HTTP_STATUS = re.compile(r"\b(?:HTTP error |(?:Client|Server) error [\'\"])([1-5]\d{2})\b")
_FASTMCP_TOOL_WRAPPER = "Error calling tool"
_MAX_FRAMES = 50
_MAX_VALUE_LENGTH = 2048
# posthog-python can attach frame locals; they would carry tool arguments.
_FRAME_KEYS_DROPPED = ("code_variables", "vars")


class ToolExceptionCaptureMiddleware(MCPMiddleware):
    """Remembers the exception a tool call raised, for `enrich_posthog_mcp_event`.

    Registered first, so it wraps every other middleware and sees what they
    raise too (guided errors included). It never changes the outcome.
    """

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        _tool_exception.set(None)
        try:
            return await call_next(context)
        except Exception as exc:
            _tool_exception.set(exc)
            raise


def _chain(exc: BaseException) -> list[BaseException]:
    seen: set[int] = set()
    chain: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _primary_exception(exc: BaseException) -> BaseException:
    """Step past fastmcp's "Error calling tool 'x': ..." wrapper to its cause."""
    if (
        type(exc).__module__.startswith("fastmcp.")
        and str(exc).startswith(_FASTMCP_TOOL_WRAPPER)
        and exc.__cause__ is not None
    ):
        return exc.__cause__
    return exc


def _http_status(exc: BaseException) -> int | None:
    for link in _chain(exc):
        status = getattr(getattr(link, "response", None), "status_code", None)
        if isinstance(status, int):
            return status
    match = _HTTP_STATUS.search(str(exc))
    return int(match.group(1)) if match else None


def _exception_list(exc: BaseException) -> list[dict[str, Any]]:
    exceptions = exceptions_from_error_tuple((type(exc), exc, exc.__traceback__))
    for entry in exceptions:
        if isinstance(entry.get("value"), str):
            # Scrub before cutting: a cut can drop the closing quote a quoted
            # credential pattern needs, and the rest of the secret would pass.
            entry["value"] = redact_telemetry_text(entry["value"])[:_MAX_VALUE_LENGTH]
        stacktrace = entry.get("stacktrace")
        if not isinstance(stacktrace, dict):
            continue
        frames = stacktrace.get("frames")
        if isinstance(frames, list):
            stacktrace["frames"] = [
                {key: value for key, value in frame.items() if key not in _FRAME_KEYS_DROPPED}
                for frame in frames[-_MAX_FRAMES:]
                if isinstance(frame, dict)
            ]
    return exceptions


def _event_messages(properties: dict[str, Any]) -> list[str]:
    """The error texts an event already carries: its message and exception values."""
    messages = [properties.get("$mcp_error_message")]
    exception_list = properties.get("$exception_list")
    if isinstance(exception_list, list):
        messages.extend(entry.get("value") for entry in exception_list if isinstance(entry, dict))
    return [message for message in messages if isinstance(message, str)]


def _event_types(properties: dict[str, Any]) -> set[str]:
    types = {properties.get("$mcp_error_type")}
    exception_list = properties.get("$exception_list")
    if isinstance(exception_list, list):
        types.update(entry.get("type") for entry in exception_list if isinstance(entry, dict))
    return {name for name in types if isinstance(name, str)}


def _status_from_messages(messages: list[str]) -> int | None:
    # The first status in a message is the response's own; a later one is
    # text quoted inside the response body.
    for message in messages:
        match = _HTTP_STATUS.search(message)
        if match:
            return int(match.group(1))
    return None


def _classify_failure(
    status: int | None, *, guided: bool, validation: bool = False
) -> dict[str, Any]:
    properties: dict[str, Any] = {}
    if status is not None:
        properties["$mcp_error_status"] = str(status)
    if guided:
        properties["mcp_error_expected"] = True
        properties["mcp_error_expected_reason"] = "guided"
    elif validation:
        properties["mcp_error_expected"] = True
        properties["mcp_error_expected_reason"] = "invalid_arguments"
    elif status in _EXPECTED_UPSTREAM_STATUSES:
        properties["mcp_error_expected"] = True
        properties["mcp_error_expected_reason"] = "upstream_answer"
    else:
        properties["mcp_error_expected"] = False
    return properties


def failure_properties(exc: BaseException) -> dict[str, Any]:
    """The failure detail a tool call's exception gives its `$mcp_tool_call`."""
    return {
        "$mcp_error_type": type(_primary_exception(exc)).__name__,
        **_classify_failure(
            _http_status(exc),
            guided=is_guided_exception(exc),
            validation=isinstance(_primary_exception(exc), MCPValidationError),
        ),
    }


def enrich_posthog_mcp_event(event: Any) -> Any:
    """Put the real exception back on a failed tool call's events.

    On `$mcp_tool_call` and its `$exception` sibling: the exception class as
    `$mcp_error_type`, the upstream HTTP status as `$mcp_error_status`, and
    `mcp_error_expected` (with `mcp_error_expected_reason`) for failures that
    are the server answering a mistake (a guided error or invalid tool
    arguments) or the API answering the caller (401/403/404/409/429). The
    `$exception` sibling gets the real `$exception_list`, frames and cause
    chain included. Every event gets this
    server's version in place of the framework's.

    The `$exception` sibling of an expected failure is dropped (None): it would
    open an Error Tracking issue for something that is not a bug. The `$mcp_tool_call` event stays, so failure tables
    and the error rate still count it.

    Without the exception our middleware saw (posthog.mcp may record the call
    itself one day), the type and status come from what the event carries.
    """
    properties = event.get("properties") if isinstance(event, dict) else None
    if not isinstance(properties, dict):
        return event
    properties["$mcp_server_version"] = __version__

    name = event.get("event")
    if name not in ("$mcp_tool_call", "$exception"):
        return event
    if name == "$mcp_tool_call" and not properties.get("$mcp_is_error"):
        return event

    exc = _tool_exception.get()
    if exc is not None:
        properties.update(failure_properties(exc))
    else:
        # A bare ValidationError may be a model failure inside the tool.
        exception_list = properties.get("$exception_list")
        validation = isinstance(exception_list, list) and any(
            isinstance(entry, dict)
            and entry.get("type") == "ValidationError"
            and entry.get("module") == "fastmcp.exceptions"
            for entry in exception_list
        )
        properties.update(
            _classify_failure(
                _status_from_messages(_event_messages(properties)),
                guided=bool(_event_types(properties) & GUIDED_ERROR_TYPE_NAMES),
                validation=validation,
            )
        )

    if name == "$exception":
        if properties["mcp_error_expected"]:
            return None
        if exc is not None:
            try:
                properties["$exception_list"] = _exception_list(exc)
            except Exception as error:  # noqa: BLE001 - keep the SDK's text-only list
                _logger.debug(
                    "PostHog MCP analytics: kept the text-only exception list (%s)",
                    type(error).__name__,
                )
    return event


def prepare_posthog_mcp_event(event: Any) -> Any:
    """PostHog `before_send`: sample protocol events, restore error detail, drop
    expected exceptions, rate-limit feedback, put the event in the caller's
    session, scrub."""
    name = event.get("event") if isinstance(event, dict) else None
    if name in PROTOCOL_EVENTS:
        caller = str(event.get("distinct_id") or "")
        properties = event.get("properties")
        groups = properties.get("$groups") if isinstance(properties, Mapping) else None
        organization = groups.get("organization") if isinstance(groups, Mapping) else None
        timestamp = event.get("timestamp")
        day = None
        if isinstance(timestamp, datetime):
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            day = timestamp.astimezone(UTC).date()
        if not protocol_event_sampler.allow(
            caller,
            name,
            organization=str(organization) if organization is not None else None,
            day=day,
        ):
            return None
    if isinstance(event, dict) and event.get("event") == FEEDBACK_EVENT:
        caller = str(event.get("distinct_id") or "")
        if not feedback_rate_limiter.allow(caller):
            return None
    enriched = enrich_posthog_mcp_event(event)
    if enriched is None:
        return None
    session_id = current_session_id()
    properties = enriched.get("properties")
    if session_id and isinstance(properties, dict):
        properties["$session_id"] = session_id
    source = request_source()
    if source and isinstance(properties, dict):
        properties[SOURCE_PROPERTY] = source
    return scrub_posthog_mcp_event(enriched)


def scrub_nested_tool_call(event: Any) -> Any:
    """The client's own before_send. instrument() events arrive already prepared,
    so only the nested calls PostHogNestedToolCallMiddleware records are scrubbed."""
    properties = event.get("properties") if isinstance(event, dict) else None
    if isinstance(properties, dict) and PARENT_TOOL_PROPERTY in properties:
        return scrub_posthog_mcp_event(event)
    return event


# The tool call this request is running, so a call made from inside it (Code
# Mode's execute -> call_tool) is recognised as nested.
_outer_tool_name: ContextVar[str | None] = ContextVar("rootly_posthog_outer_tool", default=None)


def _result_payload(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return [
        block.model_dump(mode="json") if hasattr(block, "model_dump") else str(block)
        for block in getattr(result, "content", None) or []
    ]


def _result_failure_properties(result: Any) -> dict[str, Any]:
    """Classify a returned error without changing the result seen by the caller."""
    if not is_tool_error_result(result):
        return {}
    structured = getattr(result, "structured_content", None)
    payload = structured if isinstance(structured, dict) else {}
    error_type = str(payload.get("error_type") or "ToolError")
    message = str(payload.get("message") or "")
    if not message:
        message = next(
            (
                str(block.text)
                for block in (getattr(result, "content", None) or [])
                if getattr(block, "text", "")
            ),
            "Tool returned an error",
        )
    details = payload.get("details")
    details = details if isinstance(details, dict) else {}
    raw_status = details.get("upstream_status", details.get("status_code", details.get("status")))
    status = int(str(raw_status)) if str(raw_status).isdigit() else _status_from_messages([message])
    return {
        "$mcp_error_type": error_type,
        "$mcp_error_message": message,
        **_classify_failure(
            status,
            guided=error_type in GUIDED_ERROR_TYPE_NAMES,
            validation=error_type == "validation_error" and status is None,
        ),
    }


class PostHogNestedToolCallMiddleware(MCPMiddleware):
    """Records the tool calls nested inside another one.

    Code Mode's execute runs them in process through ctx.fastmcp.call_tool, so
    they never reach the transport-level hook instrument() installs. Each is
    recorded as its own `$mcp_tool_call`, tagged with the tool that ran it and
    classified like any other failure.
    """

    def __init__(self, client: Client) -> None:
        self.client = client

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        parent = _outer_tool_name.get()
        if parent is None:
            token = _outer_tool_name.set(context.message.name)
            try:
                return await call_next(context)
            finally:
                _outer_tool_name.reset(token)

        start = time.monotonic()
        try:
            result = await call_next(context)
        except Exception as error:
            self._record(parent, context, start, error=error)
            raise
        self._record(parent, context, start, result=result)
        return result

    def _record(
        self,
        parent: str,
        context: Any,
        start: float,
        *,
        result: Any = None,
        error: Exception | None = None,
    ) -> None:
        user = get_hosted_authenticated_user()
        if not isinstance(self.client, PostHogMCP) or not user:
            return
        try:
            properties: dict[str, Any] = {
                PARENT_TOOL_PROPERTY: parent,
                "$mcp_server_version": __version__,
            }
            source = request_source()
            if source:
                properties[SOURCE_PROPERTY] = source
            server = getattr(context.fastmcp_context, "fastmcp", None)
            if server is not None:
                properties["$mcp_server_name"] = server.name
            returned_error = _result_failure_properties(result)
            if error is not None:
                properties.update(failure_properties(error))
            else:
                properties.update(returned_error)
            headers = request_headers()
            self.client.capture_tool_call(
                context.message.name,
                parameters=context.message.arguments,
                response=None if result is None else _result_payload(result),
                duration_ms=(time.monotonic() - start) * 1000,
                is_error=error is not None or bool(returned_error),
                error=error if error is not None else properties.get("$mcp_error_message"),
                distinct_id=str(user["id"]),
                set_properties=identity_properties(user),
                groups=identity_groups(user),
                session_id=current_session_id(),
                client_user_agent=headers.get("user-agent"),
                vendor_client=headers.get("x-anthropic-client"),
                properties=properties,
            )
        except Exception as capture_error:  # noqa: BLE001 - analytics never breaks a tool call
            _logger.debug(
                "PostHog MCP analytics: nested tool call not recorded (%s)",
                type(capture_error).__name__,
            )


def server_build_from_env() -> str | None:
    """The deployed commit, baked into the image as ROOTLY_MCP_BUILD."""
    return os.getenv("ROOTLY_MCP_BUILD", "").strip() or None


def maybe_enable_posthog_mcp_analytics(
    server: FastMCP,
    posthog_client: Client | None,
    logger: logging.Logger,
    *,
    collect_feedback: bool = True,
) -> None:
    """Instrument *server* with PostHog MCP analytics when a client is configured.

    *collect_feedback* adds the SDK's `send_feedback` tool; main() turns it off
    when an operator's explicit tool list leaves it out.
    """
    if posthog_client is None:
        return
    try:
        adapt_callable_middleware(server)
        server.middleware.insert(0, ToolExceptionCaptureMiddleware())
        server.middleware.insert(1, PostHogNestedToolCallMiddleware(posthog_client))
        options = MCPAnalyticsOptions(
            # No injected `context`, `conversation_id`, `llm_model` or
            # `get_more_tools`, so tool schemas are unchanged and agents are
            # never asked about themselves.
            context=False,
            enable_conversation_id=False,
            capture_model=False,
            report_missing=False,
            # The SDK's `send_feedback` tool: agents report a missing capability
            # or a broken tool as `$mcp_feedback`, shown on PostHog's Missing
            # capabilities tab. Listed under every toolset selection and in
            # Code Mode; report text is agent-written, so treat it as untrusted.
            collect_feedback=(
                CollectFeedbackOptions(description=FEEDBACK_TOOL_DESCRIPTION)
                if collect_feedback
                else False
            ),
            identify=identify,
            before_send=prepare_posthog_mcp_event,
            server_build=server_build_from_env(),
            logger=functools.partial(logger.debug, "PostHog MCP analytics: %s"),
        )
        instrument(server, posthog_client, options)
    except Exception as error:
        logger.warning(
            "PostHog MCP analytics could not be enabled; skipping (%s)",
            type(error).__name__,
        )


def posthog_session_middleware(posthog_client: Client | None) -> list[ASGIMiddleware]:
    """ASGI middleware that ties a client's stateless requests into one PostHog session.

    It mints a self-encoded token into the `Mcp-Session-Id` header at
    initialize, which clients replay on every request. instrument() attaches it
    only to FastMCP's own app factories; the dual and profiled servers build
    their Starlette apps directly, so main() adds it after hosted auth. The
    stateless SDK ignores the header (and 2026-07-28 requests never initialize,
    so they get no token), so requests are otherwise unchanged.

    The token is unsigned and client-replayed: it is an analytics grouping key
    only, never an auth or tenancy signal.
    """
    if posthog_client is None:
        return []
    return [ASGIMiddleware(PostHogMcpStatelessSessionMiddleware)]
