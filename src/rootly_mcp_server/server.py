"""
Rootly MCP Server - A Model Context Protocol server for Rootly API integration.

This module implements a server that dynamically generates MCP tools based on
the Rootly API's OpenAPI (Swagger) specification using FastMCP's OpenAPI integration.
"""

import json
import logging
import os
import time
import traceback
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextvars import ContextVar
from typing import Any

import fastmcp
import fastmcp.server.middleware as fastmcp_middleware
import mcp.types as mt
from fastmcp import FastMCP

from . import (
    audit,
    legacy_server,
    payload_stripping,
    server_defaults,
    spec_transform,
    tool_arguments,
    toolsets,
    transport,
)
from .exceptions import GuidedToolError, RootlyAuthenticationError, is_tool_error_result
from .landing_page import landing_page
from .mcp_error import MCPError
from .security import mask_sensitive_data, sanitize_error_message
from .telemetry_scrubber import RETIRED_INJECTED_PARAMS
from .tools.alerts import register_alert_tools
from .tools.audits import register_audit_tools
from .tools.incidents import (
    INCIDENT_SEQUENTIAL_REF_RE,
    _resolve_incident_reference_to_uuid,
    register_incident_tools,
)
from .tools.investigations import register_investigation_tools
from .tools.oncall import register_oncall_tools
from .tools.resources import register_resource_handlers
from .tools.workflow_tasks import register_workflow_task_tools
from .transport import upstream_client
from .utils import (
    OAUTH_AUTHORIZATION_SERVER_PATH,
    OAUTH_PROTECTED_RESOURCE_PATH,
    _fingerprint_auth_header,
    _format_traceback_excerpt,
    _sanitize_log_excerpt,
    auth_header_state,
    derive_oauth_server_url,
    is_mcp_server_url_static,
    json_line_logger,
    resolve_mcp_server_url,
    sanitize_parameters_in_spec,
)

# Set up logger
logger = logging.getLogger(__name__)
_tool_usage_json_logger = json_line_logger("rootly_mcp_server.tool_usage_json")

# Argument rewrites applied during the current tool call, collected by
# ToolArgumentAliasMiddleware and reported by ToolUsageLoggingMiddleware. A
# list (not a value) so an inner middleware can append to the outer's bucket.
_tool_argument_rewrites: ContextVar[list[str] | None] = ContextVar(
    "rootly_tool_argument_rewrites", default=None
)

# Module-level storage for hosted auth middleware, set by create_rootly_mcp_server().
_hosted_auth_middleware: list | None = None


def get_hosted_auth_middleware() -> list | None:
    """Return the ASGI auth middleware list if in hosted mode, else None."""
    return _hosted_auth_middleware


# Re-export spec helpers for backward compatibility with existing tests/imports.
SWAGGER_URL = spec_transform.SWAGGER_URL
_load_swagger_spec = spec_transform._load_swagger_spec
_fetch_swagger_from_url = spec_transform._fetch_swagger_from_url
_filter_openapi_spec = spec_transform._filter_openapi_spec
_has_broken_references = spec_transform._has_broken_references
snakecase_operation_ids = spec_transform.snakecase_operation_ids

# Re-export transport/auth internals for backward compatibility with existing tests/imports.
ALERT_ESSENTIAL_ATTRIBUTES = transport.ALERT_ESSENTIAL_ATTRIBUTES
strip_heavy_alert_data = transport.strip_heavy_alert_data
AuthenticatedHTTPXClient = transport.AuthenticatedHTTPXClient
AuthCaptureMiddleware = transport.AuthCaptureMiddleware
_session_auth_token = transport._session_auth_token
_session_client_ip = transport._session_client_ip
_session_request_id = transport._session_request_id
_session_transport = transport._session_transport
_session_mcp_mode = transport._session_mcp_mode
_session_error_context = transport._session_error_context
_extract_client_ip = transport._extract_client_ip
_extract_request_id = transport._extract_request_id

# Re-export payload/default helpers for backward compatibility with existing tests/imports.
strip_heavy_nested_data = payload_stripping.strip_heavy_nested_data
_generate_recommendation = server_defaults._generate_recommendation
DEFAULT_ALLOWED_PATHS = server_defaults.DEFAULT_ALLOWED_PATHS
DEFAULT_DELETE_ALLOWED_PATHS = server_defaults.DEFAULT_DELETE_ALLOWED_PATHS
DEFAULT_WRITE_ALLOWED_PATHS = server_defaults.DEFAULT_WRITE_ALLOWED_PATHS
RootlyMCPServer = legacy_server.RootlyMCPServer


def _provider_tool_inventory(
    mcp: FastMCP,
) -> tuple[set[str], Any, set[str]]:
    """Return (curated_names, autogen_provider, autogen_names) across providers.

    Curated tools live on the LocalProvider (`_components` keyed `tool:<name>`);
    autogen OpenAPI tools live on the OpenAPIProvider (`_tools` keyed by name).
    """
    curated_names: set[str] = set()
    autogen_provider: Any = None
    autogen_names: set[str] = set()
    for provider in mcp.providers:
        components = getattr(provider, "_components", None)
        if components:
            for component_key, component in components.items():
                if component_key.startswith("tool:") and getattr(component, "name", None):
                    curated_names.add(component.name)
        autogen_tools = getattr(provider, "_tools", None)
        if isinstance(autogen_tools, dict):
            autogen_provider = provider
            autogen_names.update(autogen_tools.keys())
    return curated_names, autogen_provider, autogen_names


# POST operations that change or act on existing state rather than only adding
# a record: an override deletes the overrides it overlaps, escalating an alert
# pages the responders at the next or chosen escalation level, a workflow run
# executes the workflow's tasks (messages, tickets, incident changes), an AI
# automation run executes the automation's prompt with its allowed tools, and a
# rotated webhook secret stops the old one working immediately.
_DESTRUCTIVE_CREATE_OPERATIONS = frozenset(
    {
        "acknowledge_alert",
        "resolve_alert",
        "escalate_alert",
        "create_override_shift",
        "create_workflow_run",
        "run_ai_automation",
        "rotate_ai_automation_webhook_secret",
    }
)


def _apply_annotations_to_autogen_tools(mcp: FastMCP, openapi_spec: dict[str, Any]) -> None:
    """Apply ToolAnnotations to autogen OpenAPI tools based on their HTTP method.

    GET operations are marked read-only. PUT/PATCH overwrite stored values the
    caller may not be able to restore, so they are destructive, as is DELETE.
    POST creates, so it is not -- except the operations in
    `_DESTRUCTIVE_CREATE_OPERATIONS`, which replace or act on existing state.
    All autogen tools interact with external APIs so open_world_hint is True.
    """
    _, autogen_provider, autogen_names = _provider_tool_inventory(mcp)
    if autogen_provider is None:
        return

    op_id_to_method: dict[str, str] = {}
    for _path, path_item in openapi_spec.get("paths", {}).items():
        for method, operation in path_item.items():
            if method.lower() not in {"get", "post", "put", "patch", "delete"}:
                continue
            op_id = operation.get("operationId")
            if op_id:
                op_id_to_method[op_id] = method.lower()

    annotated_count = 0
    for tool_name in autogen_names:
        method = op_id_to_method.get(tool_name)
        if method is None:
            continue
        tool = autogen_provider._tools.get(tool_name)
        if tool is None:
            continue

        if method == "get":
            tool.annotations = mt.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                open_world_hint=True,
            )
        elif method == "delete":
            tool.annotations = mt.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=True,
                open_world_hint=True,
            )
        elif method in {"put", "patch"}:
            tool.annotations = mt.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=True,
                open_world_hint=True,
            )
        else:
            tool.annotations = mt.ToolAnnotations(
                read_only_hint=False,
                destructive_hint=tool_name in _DESTRUCTIVE_CREATE_OPERATIONS,
                idempotent_hint=False,
                open_world_hint=True,
            )
        annotated_count += 1

    if annotated_count:
        logger.info("Applied annotations to %d autogen tool(s)", annotated_count)


def _enhance_write_tool_descriptions(
    mcp: FastMCP,
    jsonapi_routes: dict[str, dict[str, dict[str, Any]]],
) -> None:
    """Append available attribute names to write tool descriptions.

    JSON-API schemas bury writable fields inside ``data.attributes``, so LLMs
    see only an opaque ``data`` parameter and miss fields like ``private``.
    This appends a compact attribute list to each write tool's description so
    every field is discoverable without flattening the schema itself.
    """
    _, autogen_provider, _ = _provider_tool_inventory(mcp)
    if autogen_provider is None:
        return

    op_id_to_meta: dict[str, dict[str, Any]] = {}
    for _path, methods in jsonapi_routes.items():
        for _method, meta in methods.items():
            op_id = meta.get("operation_id")
            if op_id:
                op_id_to_meta[op_id] = meta

    enhanced = 0
    for tool_name, tool in autogen_provider._tools.items():
        tool_meta = op_id_to_meta.get(tool_name, {})
        attrs = tool_meta.get("attributes")
        if not attrs:
            continue
        hint = f"\n\nWritable attributes for data.attributes: {', '.join(attrs)}"
        tool.description = (tool.description or "") + hint
        enhanced += 1

    if enhanced:
        logger.info("Enhanced %d write tool description(s) with attribute hints", enhanced)


def _remove_autogen_tools_shadowed_by_curated(mcp: FastMCP) -> None:
    """Drop autogen tools whose name a curated `@mcp.tool` registration provides.

    A curated tool and an autogen OpenAPI tool can resolve to the same name (the
    curated one is the richer implementation). Without this, both would surface
    as duplicate entries in `tools/list`. The collision set is derived from the
    actually-registered tool names, so adding a future curated tool that shadows
    an autogen operation is handled automatically — nothing to keep in sync.
    """
    curated_names, autogen_provider, autogen_names = _provider_tool_inventory(mcp)
    if autogen_provider is None:
        return
    collisions = curated_names & autogen_names
    for name in collisions:
        autogen_provider._tools.pop(name, None)
    if collisions:
        logger.info(
            "Removed %d autogen tool(s) shadowed by curated implementations: %s",
            len(collisions),
            ", ".join(sorted(collisions)),
        )


def _auth_header_state(auth_header: str) -> str:
    """Classify Authorization header shape without exposing token contents."""
    return auth_header_state(auth_header)


def _validate_bearer_auth_header(auth_header: str) -> str:
    """Validate hosted Authorization headers before forwarding them upstream."""
    state = _auth_header_state(auth_header)
    if state == "missing":
        raise RootlyAuthenticationError(
            "Missing Authorization header. Expected 'Authorization: Bearer <ROOTLY_API_TOKEN>'."
        )
    if state == "invalid_format":
        raise RootlyAuthenticationError(
            "Invalid Authorization header format. Expected 'Authorization: Bearer <ROOTLY_API_TOKEN>'."
        )
    if state == "missing_token":
        raise RootlyAuthenticationError(
            "Authorization header is missing a token. Expected 'Authorization: Bearer <ROOTLY_API_TOKEN>'."
        )
    return auth_header.strip()


def _tool_usage_logging_enabled() -> bool:
    """Return whether per-tool usage logging is enabled."""
    return os.getenv("ROOTLY_TOOL_USAGE_LOGGING", "true").lower() in ("1", "true", "yes")


def _current_tool_identity() -> dict[str, str]:
    """Collect caller identity context for tool usage logs."""
    request_headers: dict[str, str] = {}
    try:
        from fastmcp.server.dependencies import get_http_headers

        request_headers = transport._normalize_headers(get_http_headers())
    except Exception:
        request_headers = {}

    auth_header = request_headers.get("authorization", "") or _session_auth_token.get("")
    client_ip = transport._extract_client_ip(request_headers) or _session_client_ip.get("")
    request_id = transport._extract_request_id(request_headers) or _session_request_id.get("")

    try:
        from fastmcp.server.context import _current_transport

        transport_runtime = str(_current_transport.get() or "")
    except Exception:
        transport_runtime = ""

    transport_effective = _session_transport.get("") or transport_runtime
    mcp_mode = _session_mcp_mode.get("") or "classic"

    return {
        "token_fingerprint": _fingerprint_auth_header(auth_header),
        "auth_header_state": _auth_header_state(auth_header),
        "client_ip": client_ip,
        "request_id": request_id,
        # Keep `transport` backward-compatible while introducing explicit fields.
        "transport": transport_effective,
        "transport_effective": transport_effective,
        "transport_runtime": transport_runtime,
        "mcp_mode": mcp_mode,
    }


def _log_tool_usage_event(
    *,
    tool_name: str,
    status: str,
    duration_ms: float,
    arg_keys: list[str],
    identity: dict[str, str],
    error_type: str | None = None,
    error_context: dict[str, Any] | None = None,
    arg_rewrites: list[str] | None = None,
) -> None:
    """Emit structured per-tool usage events for analytics and observability."""
    if not _tool_usage_logging_enabled():
        return

    event: dict[str, Any] = {
        "event": "mcp_tool_call",
        "tool_name": tool_name,
        "status": status,
        "duration_ms": round(duration_ms, 2),
        "tool_arg_count": len(arg_keys),
        "tool_arg_keys": arg_keys[:20],
        "tool_arg_rewrites": (arg_rewrites or [])[:20],
        "token_fingerprint": identity.get("token_fingerprint", ""),
        "auth_header_state": identity.get("auth_header_state", ""),
        "client_ip": identity.get("client_ip", ""),
        "request_id": identity.get("request_id", ""),
        "transport": identity.get("transport", ""),
        "transport_effective": identity.get("transport_effective", ""),
        "transport_runtime": identity.get("transport_runtime", ""),
        "mcp_mode": identity.get("mcp_mode", ""),
    }
    if error_type:
        event["error_type"] = error_type
    if error_context:
        event.update(
            {key: value for key, value in error_context.items() if value not in ("", [], None, {})}
        )

    _tool_usage_json_logger.info(
        json.dumps(
            {k: v for k, v in event.items() if v not in ("", [], None)}, separators=(",", ":")
        )
    )


def _normalize_error_details(value: Any) -> Any:
    """Trim nested tool error details into JSON-safe structured log values."""
    if value is None or isinstance(value, bool | int | float):
        return value

    if isinstance(value, str):
        return _sanitize_log_excerpt(value)

    if isinstance(value, dict):
        return mask_sensitive_data(
            {
                str(key): _normalize_error_details(subvalue)
                for key, subvalue in list(value.items())[:20]
            }
        )

    if isinstance(value, list | tuple):
        return [_normalize_error_details(item) for item in value[:20]]

    return _sanitize_log_excerpt(value)


def _extract_structured_tool_error(result: Any) -> dict[str, Any]:
    """Extract structured tool error metadata from an MCP error result, if present."""
    structured = getattr(result, "structured_content", None)
    if not is_tool_error_result(result):
        return {}

    error_event: dict[str, Any] = {"error_type": "ToolError"}

    if isinstance(structured, dict):
        if structured.get("error_type"):
            error_event["error_type"] = str(structured["error_type"])
        if structured.get("message"):
            error_event["error_message"] = sanitize_error_message(str(structured["message"]))

        details = structured.get("details")
        if isinstance(details, dict):
            normalized_details = _normalize_error_details(details)
            if normalized_details:
                error_event["error_details"] = normalized_details

            exception_type = details.get("exception_type")
            if exception_type:
                error_event["exception_type"] = str(exception_type)

            upstream_status = details.get("upstream_status", details.get("status_code"))
            if upstream_status is None:
                upstream_status = details.get("status")
            if upstream_status is not None:
                error_event["upstream_status"] = upstream_status

            for upstream_key in (
                "upstream_url",
                "upstream_path",
                "upstream_response_excerpt",
                "upstream_exception_type",
                "upstream_exception_message",
                "upstream_log_level",
            ):
                if details.get(upstream_key):
                    error_event[upstream_key] = _normalize_error_details(details[upstream_key])

            if details.get("traceback"):
                error_event["traceback_excerpt"] = _format_traceback_excerpt(
                    str(details["traceback"])
                )

    content = getattr(result, "content", None) or []
    if not error_event.get("error_message"):
        for item in content:
            text = getattr(item, "text", "")
            if text:
                error_event["error_message"] = sanitize_error_message(text)
                break

    error_event.update(transport._get_error_context())
    return {key: value for key, value in error_event.items() if value not in ("", [], None, {})}


def _extract_exception_error_context(exc: Exception) -> dict[str, Any]:
    """Build structured error metadata for raised tool exceptions."""
    error_context: dict[str, Any] = {
        "error_message": sanitize_error_message(str(exc)),
        "exception_type": type(exc).__name__,
    }

    traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    if traceback_text:
        error_context["traceback_excerpt"] = _format_traceback_excerpt(traceback_text)

    error_context.update(transport._get_error_context())
    return {key: value for key, value in error_context.items() if value not in ("", [], None, {})}


class CamelCaseAliasMiddleware(fastmcp_middleware.Middleware):
    """Routes deprecated camelCase tool names to their snake_case canonical.

    The tool surface is uniformly snake_case and only snake_case names are
    advertised in `tools/list`. This middleware keeps the historical camelCase
    names callable for clients with cached configs or in-flight sessions by
    rewriting an incoming `call_tool` name to its canonical snake_case form
    before dispatch. Aliases are intentionally never listed, so the visible
    surface stays free of duplicates.
    """

    def __init__(self, aliases: dict[str, str]) -> None:
        # `snakecase_operation_ids` only emits entries that actually changed, so
        # every key here is a camelCase name distinct from its snake_case value.
        self._aliases = dict(aliases)

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        canonical = self._aliases.get(context.message.name)
        if canonical:
            logger.debug(
                "Routing deprecated camelCase tool %r to canonical %r",
                context.message.name,
                canonical,
            )
            context.message.name = canonical
        return await call_next(context)


class RemovedToolMiddleware(fastmcp_middleware.Middleware):
    """Answers a call to a tool removed with its deprecated API endpoint.

    Deprecated operations are never registered (see `_filter_openapi_spec`),
    but clients that cached an older tool list keep calling them. Without this
    they get a bare "Unknown tool", or on a read-only connection a refusal
    that blames read-only mode, and no idea what replaced the tool.

    Runs ahead of tool selection so every connection gets the same answer.
    `registered` (set once tools are registered) drops any name a live tool
    still uses, so this can never shadow one.
    """

    def __init__(self, guidance: Mapping[str, str]) -> None:
        self._guidance = dict(guidance)

    def exclude(self, registered: Collection[str]) -> None:
        for name in registered:
            self._guidance.pop(name, None)

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        name = context.message.name
        if name not in self._guidance:
            return await call_next(context)
        hint = self._guidance[name]
        raise GuidedToolError(
            f"Tool '{name}' was removed: the Rootly API deprecated its endpoint."
            + (f" {hint}" if hint else "")
            + " Refresh the tool list to see the tools that replace it."
        )


_ARGUMENT_RENAMES: dict[str, dict[str, str]] = {
    "collect_incidents": {
        "end": "started_before",
        "limit": "max_results",
        "max_incidents": "max_results",
        "start": "started_after",
        "start_time": "started_after",
    },
    "find_related_incidents": {
        "alert_description": "incident_description",
        "alert_name": "incident_description",
        "alert_summary": "incident_description",
        "description": "incident_description",
        "incident_title": "incident_description",
        "limit": "max_results",
        "max_solutions": "max_results",
        "query": "incident_description",
    },
    "get_incident": {"id": "incident_id"},
    "list_incidents": {
        "created_after": "started_after",
        "created_at_gt": "started_after",
        "created_at_gte": "started_after",
        "declared_after": "started_after",
        "description": "query",
        "limit": "page_size",
        "per_page": "page_size",
    },
    "list_shifts": {"from": "from_date", "to": "to_date"},
    "search_incidents": {
        "description": "query",
        "limit": "max_results",
        "max_tokens": "max_results",
        "pattern": "query",
        "search": "query",
        "search_term": "query",
    },
    "suggest_solutions": {
        "description": "incident_description",
        "query": "incident_description",
    },
}

_LIST_TO_CSV_ARGS: dict[str, set[str]] = {
    "list_shifts": {"schedule_ids", "user_ids"},
    "get_oncall_shift_metrics": {"schedule_ids", "user_ids", "team_ids"},
    "get_oncall_schedule_summary": {"schedule_ids", "team_ids"},
    # The incident tools take comma-separated id lists, but LLM clients often
    # send a JSON array. Coerce those to CSV before schema validation.
    "create_incident": {"service_ids", "team_ids", "environment_ids", "incident_type_ids"},
    "update_incident": {
        "service_ids",
        "team_ids",
        "environment_ids",
        "incident_type_ids",
        "functionality_ids",
    },
    # The API splits a comma-separated filter value into a list, so a list of
    # statuses or severities joined here filters on any of them.
    **dict.fromkeys(
        ("list_incidents", "collect_incidents"),
        {
            "teams",
            "team_ids",
            "service_ids",
            "severity",
            "status",
            "custom_field_selected_option_ids",
        },
    ),
}


class ArgumentNormalizationMiddleware(fastmcp_middleware.Middleware):
    """Rewrites common mis-named or mis-typed arguments before pydantic validation.

    LLM clients frequently send ``from``/``to`` instead of ``from_date``/``to_date``
    for shift tools, or pass a list where a comma-separated string is expected.
    Fixing upstream is impossible (every client is different), so we normalize here.
    """

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        args = context.message.arguments
        tool = context.message.name
        if args:
            renames = _ARGUMENT_RENAMES.get(tool)
            if renames:
                for old_key, new_key in renames.items():
                    if old_key in args and new_key not in args:
                        args[new_key] = args.pop(old_key)

            csv_args = _LIST_TO_CSV_ARGS.get(tool)
            if csv_args:
                for key in csv_args:
                    val = args.get(key)
                    if isinstance(val, list) and val:
                        args[key] = ",".join(str(v) for v in val)

        return await call_next(context)


class LegacyContextArgumentMiddleware(fastmcp_middleware.Middleware):
    """Drops retired telemetry arguments that the target tool does not declare.

    The retired AgentCat SDK injected ``context`` and ``session_id`` parameters
    into every tool schema. Callers with cached schemas (scripts, agents,
    directory reviewers' harnesses) still send them. Tools reject undeclared
    arguments, so the whole call failed -- and the pydantic error echoed the
    caller's text into telemetry. The parameters stay out of the advertised
    schemas; they are only tolerated.
    """

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        args = context.message.arguments
        if args and context.fastmcp_context is not None:
            stray = RETIRED_INJECTED_PARAMS.intersection(args)
            if stray:
                tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
                # An unknown tool is left alone so it fails as "unknown tool", and
                # a tool that declares the name as its own parameter keeps it.
                if tool is not None:
                    declared = tool.parameters.get("properties", {})
                    for name in stray - set(declared):
                        args.pop(name)
        return await call_next(context)


def _openapi_path_arguments(tool: Any) -> tuple[str, str, list[str]] | None:
    """Return (method, path template, path argument names) for an autogen OpenAPI tool.

    Curated tools have no HTTP route and return None. Argument names come from
    FastMCP's parameter map so a collision-suffixed name (`id__path`) is
    reported exactly as the tool schema advertises it.
    """
    route = getattr(tool, "_route", None)
    path = getattr(route, "path", None)
    if route is None or not isinstance(path, str) or "{" not in path:
        return None
    parameter_map = getattr(route, "parameter_map", None) or {}
    names = [
        arg_name
        for arg_name, mapping in parameter_map.items()
        if isinstance(mapping, dict) and mapping.get("location") == "path"
    ]
    if not names:
        names = [
            param.name
            for param in getattr(route, "parameters", None) or []
            if getattr(param, "location", None) == "path"
        ]
    if not names:
        return None
    return str(getattr(route, "method", "GET")).upper(), path, names


def _is_blank_argument(value: Any) -> bool:
    return (
        value is None
        or (isinstance(value, str) and not value.strip())
        or tool_arguments.is_placeholder_argument(value)
    )


def _singular_forms(segment: str) -> set[str]:
    """Every plausible singular of a collection path segment (`causes` -> cause, caus)."""
    forms = {segment}
    if segment.endswith("ies"):
        forms.add(segment[:-3] + "y")
    if segment.endswith("es"):
        forms.add(segment[:-2])
    if segment.endswith("s") and not segment.endswith("ss"):
        forms.add(segment[:-1])
    return forms


def _resource_id_alias(path: str, path_arg: str, args: Mapping[str, Any]) -> str | None:
    """The caller's ``<resource>_id`` for a ``/v1/<resources>/{id}`` path argument, if any.

    ``get_service(service_id=...)`` against ``/v1/services/{id}`` names the same
    resource the URL does, so it can only mean ``id``. The segment before the
    placeholder must name the resource: ``get_incident_action_items(incident_id=...)``
    against ``/v1/action_items/{id}`` confuses two resources and is not mapped.
    A compound resource also answers to its last word: ``path_id`` on
    ``/v1/escalation_paths/{escalation_policy_path_id}/...``.
    """
    segments = path.strip("/").split("/")
    placeholder = "{" + path_arg + "}"
    if placeholder not in segments:
        return None
    index = segments.index(placeholder)
    if index == 0 or segments[index - 1].startswith("{"):
        return None
    resource = segments[index - 1].replace("-", "_")
    nouns = {resource, resource.rsplit("_", 1)[-1]}
    candidates = sorted({f"{form}_id" for noun in nouns for form in _singular_forms(noun)})
    present = [name for name in candidates if not _is_blank_argument(args.get(name))]
    return present[0] if len(present) == 1 else None


async def _sibling_tool_hint(
    server: FastMCP, tool_name: str, method: str, path: str, args: Mapping[str, Any]
) -> str:
    """Names the tool that reaches the same collection through the caller's arguments.

    ``list_escalation_levels_paths(escalation_policy_id=...)`` meant
    ``list_escalation_levels``: both list ``escalation_levels``, one under a
    path and one under a policy. Only an exposed tool whose path arguments the
    caller supplied in full is named, so the hint is always a call that works.
    """
    collection = path.rstrip("/").rsplit("/", 1)[-1]
    if collection.startswith("{"):
        return ""
    try:
        tools = await server.list_tools(run_middleware=False)
    except Exception:
        return ""
    for other in tools:
        info = _openapi_path_arguments(other) if other.name != tool_name else None
        if info is None:
            continue
        other_method, other_path, other_args = info
        if (
            other_method == method
            and other_path.rstrip("/").rsplit("/", 1)[-1] == collection
            and all(not _is_blank_argument(args.get(name)) for name in other_args)
        ):
            takes = ", ".join(f"'{name}'" for name in other_args)
            return (
                f" To reach {collection} by {takes}, call {other.name} "
                f"({other_method} {other_path}) instead."
            )
    return ""


class PathArgumentValidationMiddleware(fastmcp_middleware.Middleware):
    """Rejects autogen OpenAPI tool calls that omit a required URL path argument.

    FastMCP's OpenAPI tools do not validate arguments against the advertised
    schema: an unknown argument is silently dropped and a missing path
    argument leaves the `{param}` template in the URL (fastmcp >= 4.1 raises
    "Missing required path parameters" instead). Neither message names the
    argument the model should have passed, so it retries with the same wrong
    name. Dot-segment values (`..`) are left to fastmcp, which rejects them. Production telemetry for
    ROOTLY-MCP-7S shows `get_alert(alert_id=...)`, `get_team(team_id=...)`,
    `get_cause(cause_id=...)` etc. against `/v1/<resource>/{id}` templates.

    This check runs before the request is built. A ``<resource>_id`` that names
    the URL's own resource fills the path argument (``get_alert(alert_id=...)``
    on ``/v1/alerts/{id}``, see ``_resource_id_alias``); anything else is
    rejected with the missing argument and the ones the tool does not accept.
    ``get_incident_action_items(incident_id=...)`` on ``/v1/action_items/{id}``
    stays rejected: the model has confused two resources.
    """

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        if context.fastmcp_context is None:
            return await call_next(context)
        tool_name = context.message.name
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(tool_name)
        except Exception:
            tool = None
        route_info = _openapi_path_arguments(tool) if tool is not None else None
        if route_info is None:
            return await call_next(context)

        method, path, path_args = route_info
        args = context.message.arguments or {}
        declared = set((getattr(tool, "parameters", None) or {}).get("properties", {}))
        for name in path_args:
            if not _is_blank_argument(args.get(name)):
                continue
            alias = _resource_id_alias(path, name, args)
            if alias is None or alias in declared:
                continue
            value = args[alias]
            args = {k: v for k, v in args.items() if k != alias}
            args[name] = value
            context.message.arguments = args
            bucket = _tool_argument_rewrites.get()
            if bucket is not None:
                bucket.append(f"{alias}->{name}")
        missing = [name for name in path_args if _is_blank_argument(args.get(name))]
        if not missing:
            return await call_next(context)

        unrecognized = sorted(name for name in args if name not in declared)
        missing_list = ", ".join(f"'{name}'" for name in missing)
        plural = len(missing) > 1
        placeholders = [
            name for name in missing if tool_arguments.is_placeholder_argument(args.get(name))
        ]
        if placeholders:
            reason = f"got {tool_arguments.describe_received(placeholders, args)} -- a placeholder, not an ID"
        else:
            reason = f"{'they were' if plural else 'it was'} not provided"
        message = (
            f"{tool_name} requires the path argument{'s' if plural else ''} {missing_list} "
            f"for {method} {path}, but {reason}."
        )
        if unrecognized:
            message += (
                f" This tool does not accept {', '.join(repr(name) for name in unrecognized)}"
                f" -- {'those arguments were' if len(unrecognized) > 1 else 'it was'} ignored."
            )
            message += await _sibling_tool_hint(
                context.fastmcp_context.fastmcp, tool_name, method, path, args
            )
        example = ", ".join(f'"{name}": "<value>"' for name in missing)
        message += f" Retry with {{{example}}}."
        raise GuidedToolError(message)


class IncidentReferenceMiddleware(fastmcp_middleware.Middleware):
    """Resolves incident numbers to UUIDs on generated ``/v1/incidents/{...}`` tools.

    Models pass the number people use for an incident ("5883", "INC-5883",
    "#5883") where the nested endpoints need its UUID. The API answers 404, so
    ``list_incident_events``, ``list_incident_action_items`` and friends failed
    for roughly 470 calls a week. The curated incident tools already accept
    these references; this gives the generated ones the same resolution
    (``filter[sequential_id]``, one extra request). UUIDs and slugs pass
    through unchanged. An unknown number is answered with a guided error; any
    other lookup failure leaves the call as it was, for the API to answer.
    """

    def __init__(self, resolve: Callable[[str], Awaitable[str]]) -> None:
        self._resolve = resolve

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        if context.fastmcp_context is None:
            return await call_next(context)
        tool_name = context.message.name
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(tool_name)
        except Exception:
            tool = None
        route_info = _openapi_path_arguments(tool) if tool is not None else None
        if route_info is None:
            return await call_next(context)
        _method, path, path_args = route_info
        segments = path.split("/")
        if len(segments) < 4 or segments[1:3] != ["v1", "incidents"]:
            return await call_next(context)
        name = segments[3].strip("{}")
        args = context.message.arguments or {}
        value = args.get(name)
        if name not in path_args or isinstance(value, bool) or not isinstance(value, str | int):
            return await call_next(context)
        reference = str(value).strip()
        if not INCIDENT_SEQUENTIAL_REF_RE.match(reference):
            return await call_next(context)
        try:
            incident_id = await self._resolve(reference)
        except LookupError as exc:
            raise GuidedToolError(
                f"{tool_name}: {exc}. Check the number, or pass the incident's UUID "
                "(the `id` from list_incidents or get_incident)."
            ) from None
        except Exception as exc:
            logger.debug(
                "Incident reference %s left unresolved (%s)", reference, type(exc).__name__
            )
            return await call_next(context)
        context.message.arguments = {**args, name: incident_id}
        bucket = _tool_argument_rewrites.get()
        if bucket is not None:
            bucket.append(f"{name}:incident_number->uuid")
        return await call_next(context)


def _read_only_hint(tool: Any) -> bool | None:
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return None
    for attr in ("read_only_hint", "readOnlyHint"):
        value = getattr(annotations, attr, None)
        if value is not None:
            return bool(value)
    return None


class ToolSelectionMiddleware(fastmcp_middleware.Middleware):
    """Shows and allows only the toolsets a request selected (see ``toolsets``).

    ``tools/list`` is filtered; a ``tools/call`` to a tool outside the
    selection is refused with the toolset that holds it, so a model (or a
    user) learns the one-word fix rather than "unknown tool".
    """

    def __init__(
        self,
        tool_toolsets: Mapping[str, str | None],
        default: frozenset[str],
        *,
        toolsets_apply: bool = True,
        filter_list: bool = True,
        exempt: Collection[str] = (),
    ):
        self.tool_toolsets = dict(tool_toolsets)
        self.default = default
        # False under an explicit allowlist (slim, ROOTLY_MCP_ENABLED_TOOLS):
        # it already fixes which tools exist, so only ?readonly= still applies.
        self.toolsets_apply = toolsets_apply
        # Code Mode: its tools/list is five meta-tools and is never filtered;
        # `execute` is exempt, and the tools it calls are checked one by one.
        self.filter_list = filter_list
        self.exempt = frozenset(exempt)

    def _selection(self) -> toolsets.ToolSelection:
        requested = toolsets.requested_selection.get()
        readonly = requested.readonly if requested is not None else False
        if not self.toolsets_apply:
            return toolsets.ToolSelection(frozenset({toolsets.ALL}), readonly)
        if requested is None:
            return toolsets.ToolSelection(self.default)
        if not requested.toolsets:
            # ?readonly=true alone: read-only view of the default toolsets.
            return toolsets.ToolSelection(self.default, readonly)
        return requested

    def _allows(self, selection: toolsets.ToolSelection, tool: Any) -> bool:
        name = getattr(tool, "name", "")
        return selection.allows(name, self.tool_toolsets.get(name), _read_only_hint(tool))

    async def on_list_tools(self, context, call_next):
        tools = await call_next(context)
        selection = self._selection()
        if selection.everything or not self.filter_list:
            return tools
        return [tool for tool in tools if self._allows(selection, tool)]

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        selection = self._selection()
        if selection.everything or context.fastmcp_context is None:
            return await call_next(context)
        name = context.message.name
        if name in self.exempt:
            return await call_next(context)
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(name)
        except Exception:
            tool = None
        if tool is None and not selection.readonly:
            return await call_next(context)
        if tool is not None and self._allows(selection, tool):
            return await call_next(context)
        if selection.readonly and (tool is None or _read_only_hint(tool) is not True):
            # Adding a toolset would not help: the read-only flag still refuses it.
            raise GuidedToolError(
                f"{name} is not available here: it writes, and this connection is "
                "read-only. Remove readonly=true from the server URL (or the "
                "X-MCP-Readonly header) and reconnect to use it."
            )
        toolset = self.tool_toolsets.get(name)
        enable = sorted({*selection.toolsets, toolset or toolsets.ALL} - {toolsets.ALL}) or [
            toolsets.ALL
        ]
        raise GuidedToolError(
            f"{name} is not available here: it is in the '{toolset}' toolset, which this "
            f"connection did not select. Reconnect with ?toolsets={','.join(enable)} on the "
            "server URL (or the X-MCP-Toolsets header) to use it."
        )


class JsonApiBodyRepairMiddleware(fastmcp_middleware.Middleware):
    """Repairs unambiguous JSON:API envelope mistakes in autogen write tool bodies.

    Models call write tools such as ``attach_alert`` with ``data`` as a JSON
    string, wrapped twice, or with attributes directly on ``data``. Rootly
    rejects each with a 400 ("must be nested under data.attributes"), so the
    model retries, often with the same shape. The body is fixed against the
    tool's own schema (see ``tool_arguments.repair_jsonapi_body``); anything
    that does not map cleanly reaches the API unchanged.
    """

    def __init__(
        self,
        hidden_attributes: Collection[str] = (),
        task_params_variants: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        # Attribute names trimmed from the advertised schemas; still accepted.
        self.hidden_attributes = frozenset(hidden_attributes)
        # Workflow task type -> its task_params schema (compact_large_unions).
        self.task_params_variants = task_params_variants or {}

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        args = context.message.arguments or {}
        if context.fastmcp_context is None:
            return await call_next(context)
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
        except Exception:
            tool = None
        route = getattr(tool, "_route", None)
        if route is None or str(getattr(route, "method", "GET")).upper() == "GET":
            return await call_next(context)

        if context.message.name == "update_alert" and "status" in args:
            raise GuidedToolError(
                "update_alert does not accept 'status'. To change alert status, use "
                "resolve_alert(id=...) or acknowledge_alert(id=...). "
                "For other updates, put writable fields under data.attributes."
            )

        try:
            repaired, rewrites = tool_arguments.repair_jsonapi_body(
                args,
                getattr(tool, "parameters", None),
                self.hidden_attributes,
                body_required=bool(
                    getattr(getattr(route, "request_body", None), "required", False)
                ),
                method=str(getattr(route, "method", "")),
            )
            if (
                context.message.name in tool_arguments.WORKFLOW_TASK_WRITE_TOOLS
                and self.task_params_variants
            ):
                repaired, nested = tool_arguments.nest_workflow_task_params(
                    repaired, self.task_params_variants
                )
                rewrites = [*rewrites, *nested]
        except tool_arguments.MalformedJsonApiBody as exc:
            raise GuidedToolError(f"{context.message.name}: {exc}") from None
        if rewrites:
            bucket = _tool_argument_rewrites.get()
            if bucket is not None:
                bucket.extend(rewrites)
            context.message.arguments = repaired
        return await call_next(context)


class ToolUsageLoggingMiddleware(fastmcp_middleware.Middleware):
    """FastMCP middleware that logs per-tool usage with caller identity context."""

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        tool_name = context.message.name
        arguments = context.message.arguments or {}
        arg_keys = sorted(arguments.keys()) if isinstance(arguments, dict) else []
        identity = _current_tool_identity()
        start = time.perf_counter()
        transport._clear_error_context()
        rewrites: list[str] = []
        rewrites_token = _tool_argument_rewrites.set(rewrites)

        try:
            result = await call_next(context)
        except Exception as exc:
            _log_tool_usage_event(
                tool_name=tool_name,
                status="error",
                duration_ms=(time.perf_counter() - start) * 1000,
                arg_keys=arg_keys,
                identity=identity,
                error_type=type(exc).__name__,
                error_context=_extract_exception_error_context(exc),
                arg_rewrites=rewrites,
            )
            raise
        finally:
            _tool_argument_rewrites.reset(rewrites_token)

        structured_error = _extract_structured_tool_error(result)
        if structured_error:
            _log_tool_usage_event(
                tool_name=tool_name,
                status="error",
                duration_ms=(time.perf_counter() - start) * 1000,
                arg_keys=arg_keys,
                identity=identity,
                error_type=str(structured_error.get("error_type", "ToolError")),
                error_context=structured_error,
                arg_rewrites=rewrites,
            )
            return result

        _log_tool_usage_event(
            tool_name=tool_name,
            status="success",
            duration_ms=(time.perf_counter() - start) * 1000,
            arg_keys=arg_keys,
            identity=identity,
            arg_rewrites=rewrites,
        )
        return result


class ToolArgumentAliasMiddleware(fastmcp_middleware.Middleware):
    """Repairs API-shaped arguments to curated tools and explains the rest.

    Models call curated tools such as ``list_incidents`` with the raw Rootly
    API's query shapes (``filter[status]``, ``page[size]``,
    ``filter_started_at={"gte": ...}``, ``filters={...}``) or near-miss names
    (``search``). pydantic rejects those with a bare "Unexpected keyword
    argument" that names no alternative, so the model retries blind.

    Before validation this rewrites the unambiguous shapes against the tool's
    own input schema (see ``tool_arguments.normalize_tool_arguments``) and, if
    anything is still undeclared, raises a ToolError that names each argument,
    a did-you-mean where one exists, and the valid parameters. A ``null`` on a
    parameter that cannot take one means "unset" and is dropped; on a required
    parameter, or a placeholder string there, it is named in the error instead
    of pydantic's "Input should be a valid string".

    Autogen OpenAPI tools are left alone: their arguments are API-shaped by
    design and PathArgumentValidationMiddleware owns their errors. When
    ``tool_names`` is set, only those tools are handled, which keeps Code
    Mode's own ``execute`` / discovery tools out of scope.
    """

    def __init__(self, tool_names: Collection[str] | None = None) -> None:
        self.tool_names: Collection[str] | None = tool_names
        self._alias_cache: dict[int, dict[str, str]] = {}

    def _accepted_aliases(self, tool: Any) -> dict[str, str]:
        """Names the tool's own signature accepts besides its schema properties.

        pydantic validation aliases (``AliasChoices``) are honored by FastMCP's
        argument validation but left out of the JSON schema, so they must be
        treated as known here: never rewritten, never rejected.
        """
        fn = getattr(tool, "fn", None)
        if fn is None:
            return {}
        key = id(fn)
        if key not in self._alias_cache:
            self._alias_cache[key] = tool_arguments.validation_aliases(fn)
        return self._alias_cache[key]

    async def on_call_tool(
        self,
        context: fastmcp_middleware.MiddlewareContext[mt.CallToolRequestParams],
        call_next: fastmcp_middleware.CallNext[mt.CallToolRequestParams, Any],
    ) -> Any:
        tool_name = context.message.name
        args = context.message.arguments
        if (
            not args
            or context.fastmcp_context is None
            or (self.tool_names is not None and tool_name not in self.tool_names)
        ):
            return await call_next(context)
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(tool_name)
        except Exception:
            tool = None
        if tool is None or getattr(tool, "_route", None) is not None:
            return await call_next(context)

        schema = getattr(tool, "parameters", None)
        if not isinstance(schema, dict) or schema.get("additionalProperties", True) is not False:
            return await call_next(context)

        normalized = tool_arguments.normalize_tool_arguments(
            _drop_null_arguments(tool_name, args, schema),
            schema,
            self._accepted_aliases(tool),
            tool_name,
        )
        if normalized.rewrites:
            logger.debug("Normalized %s arguments: %s", tool_name, ", ".join(normalized.rewrites))
            bucket = _tool_argument_rewrites.get()
            if bucket is not None:
                bucket.extend(normalized.rewrites)
        if normalized.unknown:
            raise GuidedToolError(
                tool_arguments.unknown_arguments_message(tool_name, schema, normalized.unknown)
            )
        # Again on the rewritten names: a null inside `filters={...}` or a range
        # dict only becomes a parameter during normalization.
        context.message.arguments = _drop_null_arguments(tool_name, normalized.arguments, schema)
        return await call_next(context)


def _drop_null_arguments(
    tool_name: str, args: dict[str, Any], schema: Mapping[str, Any]
) -> dict[str, Any]:
    """``args`` without nulls that mean "unset"; raises when a required argument is empty."""
    kept, dropped, empty_required = tool_arguments.split_null_arguments(args, schema)
    if empty_required:
        plural = len(empty_required) > 1
        listed = ", ".join(f"'{name}'" for name in empty_required)
        example = ", ".join(f'"{name}": "<value>"' for name in empty_required)
        hint = (
            " For list_incidents, use incidents[*].incident_id, not id. "
            "For search_incidents, use data[*].id."
            if "incident_id" in empty_required
            else ""
        )
        raise GuidedToolError(
            f"{tool_name} requires the argument{'s' if plural else ''} {listed}, but got "
            f"{tool_arguments.describe_received(empty_required, args)} -- a placeholder, "
            f"not a value. Retry with {{{example}}}.{hint}"
        )
    if dropped:
        bucket = _tool_argument_rewrites.get()
        if bucket is not None:
            bucket.extend(f"{name}:null->omitted" for name in dropped)
    return kept


SUBSCRIPTIONS_LISTEN_ENV = "FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN"


def disable_subscriptions_listen() -> None:
    """Turn off FastMCP's `subscriptions/listen` streams unless the env var sets them.

    From FastMCP 4.2.5, every 2026-07-28 client holds one open listen stream
    per connection (up to 1024 per process, then refused) to receive
    list-changed notifications. This server never sends any: its tool list is
    fixed per server, and toolsets filter per request. On the hosted
    deployment, several replicas sit behind a load balancer, so those streams
    would be open connections with nothing to deliver. Off, the server answers
    `subscriptions/listen` with METHOD_NOT_FOUND and advertises `listChanged`
    as false, as FastMCP 4.2.4 did. FastMCP reads the setting when a server is
    created, so this runs first in create_rootly_mcp_server.
    """
    if os.getenv(SUBSCRIPTIONS_LISTEN_ENV) is None:
        fastmcp.settings.enable_subscriptions_listen = False


def _register_events(mcp: FastMCP, make_authenticated_request: Any, *, hosted: bool) -> None:
    try:
        import fastmcp_events  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "MCP events are enabled but fastmcp-events is not installed. "
            "Install it with: pip install 'rootly-mcp-server[events]'"
        ) from exc
    from .events.investigations import register_investigation_events

    register_investigation_events(mcp, make_authenticated_request, push=not hosted)


def create_rootly_mcp_server(
    swagger_path: str | None = None,
    name: str = "Rootly",
    allowed_paths: list[str] | None = None,
    hosted: bool = False,
    base_url: str | None = None,
    transport: str = "stdio",
    delete_allowed_paths: list[str] | None = None,
    enable_write_tools: bool | None = None,
    write_allowed_paths: list[str] | None = None,
    enabled_tools: set[str] | None = None,
    tool_selection: bool = True,
    enable_events: bool | None = None,
) -> FastMCP:
    """
    Create a Rootly MCP Server using FastMCP's OpenAPI integration.

    Args:
        swagger_path: Path to the Swagger JSON file. If None, will fetch from URL.
        name: Name of the MCP server.
        allowed_paths: List of API paths to include. If None, includes default paths.
        delete_allowed_paths: Path templates where DELETE operations are exposed.
            If None, destructive delete tools remain disabled by default.
        hosted: Whether the server is hosted (affects authentication).
        base_url: Base URL for Rootly API. If None, uses ROOTLY_BASE_URL env var or default.
        transport: Transport protocol (stdio, streamable-http, or both).
        enable_write_tools: Whether non-destructive write tools are exposed.
            If None, uses ROOTLY_MCP_ENABLE_WRITE_TOOLS.
        write_allowed_paths: Path templates where POST/PUT/PATCH operations are exposed
            when write tools are enabled. If None, uses DEFAULT_WRITE_ALLOWED_PATHS.
        enabled_tools: Optional allowlist of exact MCP tool names to expose.
            If None, uses ROOTLY_MCP_ENABLED_TOOLS when set.
        enable_events: Whether to serve the experimental MCP events extension
            (``investigation.finished``). If None, uses ROOTLY_MCP_ENABLE_EVENTS.
            Needs the ``events`` extra.

    Returns:
        A FastMCP server instance.
    """
    disable_subscriptions_listen()
    # Set default allowed paths if none provided
    if allowed_paths is None:
        allowed_paths = DEFAULT_ALLOWED_PATHS
    if enable_write_tools is None:
        enable_write_tools = server_defaults.write_tools_enabled_from_env(default=True)
    if enabled_tools is None:
        enabled_tools = server_defaults.enabled_tools_from_env(hosted=hosted)
    if enable_events is None:
        enable_events = server_defaults.events_enabled_from_env()
    # Toolsets apply to the open surface only: an explicit allowlist (the env
    # var, the slim profile, a caller's set) already says exactly what to show.
    # ?readonly= still applies to it.
    toolsets_apply = enabled_tools is None
    default_selection = toolsets.default_toolsets(hosted=hosted)
    if enabled_tools:
        enabled_tools = server_defaults.canonicalize_tool_names(enabled_tools)
        # The workflow task write tools describe task_params by type name only
        # and point at this lookup for the fields, so it comes with them.
        if enabled_tools & {"create_workflow_task", "update_workflow_task"}:
            enabled_tools = enabled_tools | {spec_transform.WORKFLOW_TASK_PARAMS_SCHEMA_TOOL}
    if delete_allowed_paths is None:
        delete_allowed_paths = []
    if write_allowed_paths is None:
        write_allowed_paths = DEFAULT_WRITE_ALLOWED_PATHS if enable_write_tools else []

    # Add /v1 prefix to paths if not present
    allowed_paths_v1 = [
        f"/v1{path}" if not path.startswith("/v1") else path for path in allowed_paths
    ]
    delete_allowed_paths_v1 = [
        f"/v1{path}" if not path.startswith("/v1") else path for path in delete_allowed_paths
    ]
    write_allowed_paths_v1 = [
        f"/v1{path}" if not path.startswith("/v1") else path for path in write_allowed_paths
    ]

    logger.info(f"Creating Rootly MCP Server with allowed paths: {allowed_paths_v1}")

    # Load the Swagger specification
    swagger_spec = _load_swagger_spec(swagger_path)
    logger.info(f"Loaded Swagger spec with {len(swagger_spec.get('paths', {}))} total paths")

    # Normalize every operationId to snake_case so the autogen tool surface is
    # uniformly snake_case (FastMCP derives tool names verbatim from operationIds).
    # Must run before operationId-based filtering, allowlist matching, and
    # curated-override stripping below — all of which now operate on snake names.
    # The returned camelCase->snake_case map feeds the alias middleware so the
    # historical camelCase names stay callable (but hidden from tools/list).
    camel_to_snake_aliases = snakecase_operation_ids(swagger_spec)
    removed_tool_guidance = spec_transform.deprecated_operation_guidance(swagger_spec)
    logger.info(f"Normalized {len(camel_to_snake_aliases)} operationIds to snake_case")

    # When an allowlist is provided, build the subset that matches real OpenAPI
    # operationIds; curated tool names (registered later via @mcp.tool) won't appear
    # in the spec and are validated separately after registration.
    #
    # An empty subset is meaningful: it tells `_filter_openapi_spec` to drop every
    # autogen operation, which is the right behavior when the caller asked only for
    # curated tools (e.g. `ROOTLY_MCP_ENABLED_TOOLS=list_incidents`).
    autogen_allowlist: set[str] | None = None
    if enabled_tools:
        all_op_ids = server_defaults.collect_operation_ids(swagger_spec.get("paths", {}))
        autogen_allowlist = enabled_tools & all_op_ids

    # Filter the OpenAPI spec to only include allowed paths
    filtered_spec = _filter_openapi_spec(
        swagger_spec,
        allowed_paths_v1,
        delete_allowed_paths=delete_allowed_paths_v1,
        write_allowed_paths=write_allowed_paths_v1,
        enable_write_tools=enable_write_tools,
        enabled_operation_ids=autogen_allowlist,
    )
    # Before tool generation: the 153-type task_params union would otherwise be
    # inlined into each workflow task write tool (~32k tokens apiece).
    union_variants = spec_transform.compact_large_unions(filtered_spec)
    trimmed = spec_transform.trim_tool_schemas(filtered_spec)
    logger.debug("Trimmed tool schemas: %s", trimmed)

    # Build JSON-API route metadata used for two things:
    # 1. Enhance write tool descriptions with available attribute names
    # 2. Auto-wrap flat attribute args into JSON-API envelope in the HTTP client
    jsonapi_routes = spec_transform.collect_jsonapi_routes(filtered_spec)

    # NOTE: autogen tools whose name collides with a curated `@mcp.tool` are
    # removed AFTER registration by `_remove_autogen_tools_shadowed_by_curated`,
    # which derives the collision set from the real registry instead of a
    # hand-maintained list.

    logger.info(f"Filtered spec to {len(filtered_spec.get('paths', {}))} allowed paths")

    # Log server configuration for audit trail
    config_info = {
        "enable_write_tools": enable_write_tools,
        "tool_count": len(filtered_spec.get("paths", {})),
        "hosted": hosted,
        "enabled_tools": list(enabled_tools) if enabled_tools else None,
        "transport": transport,
        "server_name": name,
    }
    audit.audit.log_server_start(config_info)

    # Log permission changes
    if enable_write_tools:
        audit.audit.log_permission_change(
            "write_tools_enabled",
            {
                "reason": "explicit_configuration",
                "write_paths_count": len(write_allowed_paths_v1),
                "hosted_mode": hosted,
            },
        )

    # Sanitize all parameter names in the filtered spec to be MCP-compliant
    parameter_mapping = sanitize_parameters_in_spec(filtered_spec)
    logger.info(
        f"Sanitized parameter names for MCP compatibility (mapped {len(parameter_mapping)} parameters)"
    )

    # Determine the base URL
    if base_url is None:
        base_url = os.getenv("ROOTLY_BASE_URL", "https://api.rootly.com")

    logger.info(f"Using Rootly API base URL: {base_url}")

    # Create the authenticated HTTP client with parameter mapping

    http_client = AuthenticatedHTTPXClient(
        base_url=base_url,
        hosted=hosted,
        parameter_mapping=parameter_mapping,
        transport=transport,
        jsonapi_routes=jsonapi_routes,
    )

    # Create the MCP server using OpenAPI integration
    # By default, all routes become tools which is what we want
    # NOTE: We pass http_client (the wrapper) instead of http_client.client (the inner httpx2 client)
    # so that parameter transformation (e.g., filter_status -> filter[status]) is applied.
    # The wrapper implements the httpx2.AsyncClient surface FastMCP uses (base_url,
    # build_request, send) by duck typing, hence the ignore below.
    mcp = FastMCP.from_openapi(
        openapi_spec=filtered_spec,
        client=http_client,  # type: ignore[arg-type]
        name=name,
        tags={"rootly", "incident-management"},
        # Only when the default hides tools: then a model can tell the user how
        # to load the toolset it needs instead of concluding Rootly cannot do it.
        instructions=(
            toolsets.server_instructions(default_selection)
            if tool_selection and toolsets_apply and toolsets.ALL not in default_selection
            else None
        ),
    )
    # Alias middleware runs first so the historical camelCase names are rewritten
    # to snake_case before usage logging records the (canonical) tool name.
    mcp.add_middleware(CamelCaseAliasMiddleware(camel_to_snake_aliases))
    # Inside the alias rewrite, so a camelCase name of a removed tool is
    # recognised too; ahead of tool selection, so read-only connections get
    # the replacement rather than a read-only refusal.
    removed_tool_middleware = RemovedToolMiddleware(removed_tool_guidance)
    mcp.add_middleware(removed_tool_middleware)
    # After alias rewriting (so a camelCase call is checked under its real
    # name), before everything else: a hidden tool is refused before any work.
    tool_selection_middleware: ToolSelectionMiddleware | None = None
    if tool_selection:
        tool_selection_middleware = ToolSelectionMiddleware(
            {}, default_selection, toolsets_apply=toolsets_apply
        )
        mcp.add_middleware(tool_selection_middleware)
    mcp.add_middleware(ArgumentNormalizationMiddleware())
    mcp.add_middleware(LegacyContextArgumentMiddleware())
    mcp.add_middleware(ToolUsageLoggingMiddleware())
    # Inside usage logging, so the logged arg keys are what the caller sent and
    # the applied rewrites (or the rejection) are recorded with them. Scoped to
    # the curated tools once they are registered, below.
    argument_alias_middleware = ToolArgumentAliasMiddleware()
    mcp.add_middleware(argument_alias_middleware)
    mcp.add_middleware(
        JsonApiBodyRepairMiddleware(
            trimmed["removed_property_names"], union_variants.get("task_type", {})
        )
    )
    # Innermost, so usage logging still records the rejected call and its arg keys.
    mcp.add_middleware(PathArgumentValidationMiddleware())

    @mcp.custom_route("/healthz", methods=["GET"])
    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(request):
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("OK")

    # OAuth 2.0 Protected Resource Metadata (RFC 9728)
    # MCP clients fetch this to discover which authorization server to use.
    if hosted:
        from starlette.responses import JSONResponse, PlainTextResponse, Response

        # OpenAI Apps domain-verification endpoint (unauthenticated).
        # The portal-generated token is supplied at deploy time via
        # ROOTLY_OPENAI_APPS_CHALLENGE_TOKEN and must never be hardcoded/committed.
        # Returns the exact token as text/plain, or 404 when unset/empty. This
        # path is not an MCP transport path, so the hosted auth middleware lets it
        # through without a Bearer token.
        # A browser opening the server URL gets setup instructions instead of a
        # 404. Not an MCP transport path, so hosted auth lets it through.
        mcp.custom_route("/", methods=["GET"])(landing_page)

        @mcp.custom_route("/.well-known/openai-apps-challenge", methods=["GET"])
        async def openai_apps_challenge(request):
            token = os.getenv("ROOTLY_OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
            if not token:
                return Response(status_code=404)
            return PlainTextResponse(token, headers={"Cache-Control": "no-store"})

        async def _oauth_protected_resource_handler(request):
            mcp_server_url = resolve_mcp_server_url(request)

            cache = "max-age=3600" if is_mcp_server_url_static() else "no-store"
            return JSONResponse(
                {
                    "resource": mcp_server_url,
                    "authorization_servers": [derive_oauth_server_url(base_url)],
                    "scopes_supported": [
                        "openid",
                        "profile",
                        "email",
                        "all",
                    ],
                    "bearer_methods_supported": ["header"],
                },
                headers={"Cache-Control": cache},
            )

        # The path-suffixed variant (e.g. /.well-known/oauth-protected-resource/mcp)
        # returns 404 on purpose. RFC 9728 §3.3 requires a document served there to
        # name the endpoint-level resource (https://<host>/mcp), but we publish one
        # origin-level resource for every transport path. Strict clients reject the
        # mismatch, so we only serve the root document. The 401 challenge already
        # points there, and MCP clients fall back to the root URI on 404.
        @mcp.custom_route(OAUTH_PROTECTED_RESOURCE_PATH + "/{path:path}", methods=["GET"])
        async def oauth_protected_resource_suffixed(request):
            return Response(status_code=404, headers={"Cache-Control": "no-store"})

        @mcp.custom_route(OAUTH_PROTECTED_RESOURCE_PATH, methods=["GET"])
        async def oauth_protected_resource(request):
            return await _oauth_protected_resource_handler(request)

        # OAuth 2.0 Authorization Server Metadata (RFC 8414)
        # Some MCP clients fetch this directly from the MCP server instead of
        # following the authorization_servers link from the protected resource
        # metadata. Proxy the response from the actual OAuth server.
        _auth_server_metadata_cache: dict[str, Any] = {}
        _AUTH_SERVER_CACHE_TTL = 3600

        # NOTE: The proxied response contains "issuer": "https://rootly.com" from
        # the upstream OAuth server, but clients fetch this from the MCP server
        # origin. RFC 8414 §3.3 requires issuer to match the request URL; strict
        # OAuth libraries may reject the mismatch. Most observed clients (node,
        # python-httpx, Cursor) do not enforce this check.
        async def _oauth_authorization_server_handler(request):
            oauth_server_url = derive_oauth_server_url(base_url)
            now = time.time()
            cached = _auth_server_metadata_cache.get("data")
            cached_at = _auth_server_metadata_cache.get("cached_at", 0)
            if cached and (now - cached_at) < _AUTH_SERVER_CACHE_TTL:
                return JSONResponse(cached, headers={"Cache-Control": "max-age=3600"})

            upstream_url = f"{oauth_server_url}/.well-known/oauth-authorization-server"
            try:
                async with upstream_client(timeout=10) as client:
                    resp = await client.get(upstream_url)
                    resp.raise_for_status()
                    metadata = resp.json()
                    _auth_server_metadata_cache["data"] = metadata
                    _auth_server_metadata_cache["cached_at"] = now
                    return JSONResponse(metadata, headers={"Cache-Control": "max-age=3600"})
            except Exception:
                logger.warning(
                    "Failed to proxy OAuth authorization server metadata from %s",
                    upstream_url,
                    exc_info=True,
                )
                if cached:
                    return JSONResponse(cached, headers={"Cache-Control": "max-age=60"})
                return JSONResponse(
                    {"error": "authorization_server_metadata_unavailable"},
                    status_code=502,
                    headers={"Cache-Control": "no-store"},
                )

        @mcp.custom_route(OAUTH_AUTHORIZATION_SERVER_PATH + "/{path:path}", methods=["GET"])
        async def oauth_authorization_server_suffixed(request):
            return await _oauth_authorization_server_handler(request)

        @mcp.custom_route(OAUTH_AUTHORIZATION_SERVER_PATH, methods=["GET"])
        async def oauth_authorization_server(request):
            return await _oauth_authorization_server_handler(request)

        # Some clients prepend the resource path before the well-known segment
        # (e.g. /mcp/.well-known/oauth-authorization-server).
        @mcp.custom_route(
            "/{resource_path:path}" + OAUTH_AUTHORIZATION_SERVER_PATH, methods=["GET"]
        )
        async def oauth_authorization_server_prefixed(request):
            return await _oauth_authorization_server_handler(request)

    # Add some custom tools for enhanced functionality

    @mcp.tool(
        annotations=mt.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
    )
    def list_endpoints() -> list:
        """List all available Rootly API endpoints with their descriptions."""
        endpoints = []
        for path, path_item in filtered_spec.get("paths", {}).items():
            for method, operation in path_item.items():
                if method.lower() not in ["get", "post", "put", "delete", "patch"]:
                    continue

                summary = operation.get("summary", "")
                description = operation.get("description", "")

                endpoints.append(
                    {
                        "path": path,
                        "method": method.upper(),
                        "summary": summary,
                        "description": description,
                    }
                )

        return endpoints

    @mcp.tool(
        annotations=mt.ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=False,
        ),
    )
    def get_server_version() -> dict:
        """Get the Rootly MCP server version.

        Returns the current version of the deployed MCP server.
        Useful for checking if the server has been updated.
        """
        from rootly_mcp_server import __version__

        return {
            "version": __version__,
            "package": "rootly-mcp-server",
        }

    async def make_authenticated_request(method: str, url: str, **kwargs):
        """Make an authenticated request, extracting token from MCP headers in hosted mode."""
        # In hosted mode, get token from MCP request headers
        if hosted:
            request_headers: dict[str, str] = {}
            try:
                from fastmcp.server.dependencies import get_http_headers

                request_headers = get_http_headers()
                # Get client IP from headers (may be in x-forwarded-for or similar)
                client_ip = (
                    request_headers.get("x-forwarded-for", "unknown")
                    if request_headers
                    else "unknown"
                )
                logger.debug(
                    f"make_authenticated_request: client_ip={client_ip}, headers_keys={list(request_headers.keys()) if request_headers else []}"
                )
                direct_auth_header = (
                    request_headers.get("authorization", "") if request_headers else ""
                )
                effective_auth_header = direct_auth_header or _session_auth_token.get("")
                if direct_auth_header:
                    logger.debug("make_authenticated_request: Found auth header, adding to request")
                elif effective_auth_header:
                    logger.debug(
                        "make_authenticated_request: No direct MCP auth header; using captured session context"
                    )
                else:
                    logger.warning(
                        "make_authenticated_request: No authorization header found in MCP headers or session context"
                    )

                validated_auth_header = _validate_bearer_auth_header(effective_auth_header)
                if "headers" not in kwargs:
                    kwargs["headers"] = {}
                kwargs["headers"]["Authorization"] = validated_auth_header
            except RootlyAuthenticationError as e:
                effective_auth_header = (
                    request_headers.get("authorization", "") if request_headers else ""
                ) or _session_auth_token.get("")
                error_context = dict(_session_error_context.get() or {})
                error_context.update(
                    {
                        "auth_header_state": _auth_header_state(effective_auth_header),
                        "error_message": str(e),
                    }
                )
                _session_error_context.set(error_context)
                raise
            except Exception as e:
                logger.warning(f"make_authenticated_request: Failed to get headers: {e}")

        # Use our custom client with proper error handling instead of bypassing it
        return await http_client.request(method, url, **kwargs)

    # Innermost: after path-argument validation, so only a present reference
    # is resolved, and on the final argument names.
    async def _resolve_incident(reference: str) -> str:
        return await _resolve_incident_reference_to_uuid(reference, make_authenticated_request)

    mcp.add_middleware(IncidentReferenceMiddleware(_resolve_incident))

    register_incident_tools(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        strip_heavy_nested_data=strip_heavy_nested_data,
        mcp_error=MCPError,
        generate_recommendation=_generate_recommendation,
        enable_write_tools=enable_write_tools,
    )

    register_oncall_tools(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        mcp_error=MCPError,
        enable_oncall_health=not hosted,
        hosted=hosted,
    )

    register_resource_handlers(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        strip_heavy_nested_data=strip_heavy_nested_data,
        mcp_error=MCPError,
    )

    register_alert_tools(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        mcp_error=MCPError,
    )

    register_audit_tools(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        mcp_error=MCPError,
    )

    register_workflow_task_tools(mcp, union_variants.get("task_type", {}))

    register_investigation_tools(
        mcp=mcp,
        make_authenticated_request=make_authenticated_request,
        mcp_error=MCPError,
        enable_write_tools=enable_write_tools,
    )

    if enable_events:
        _register_events(mcp, make_authenticated_request, hosted=hosted)

    # A curated tool and an autogen tool can resolve to the same name; drop the
    # autogen duplicate so only the richer curated implementation is surfaced.
    _remove_autogen_tools_shadowed_by_curated(mcp)
    argument_alias_middleware.tool_names = frozenset(_provider_tool_inventory(mcp)[0])
    removed_tool_middleware.exclude(argument_alias_middleware.tool_names)

    # Apply MCP tool annotations (read_only_hint, destructive_hint, etc.) to
    # autogen tools based on HTTP method. Curated tools set their own annotations
    # via @mcp.tool(annotations=...) at registration time.
    _apply_annotations_to_autogen_tools(mcp, filtered_spec)
    _enhance_write_tool_descriptions(mcp, jsonapi_routes)

    if tool_selection_middleware is not None:
        operation_tags = {
            spec_transform.to_snake_case(operation["operationId"]): (
                operation.get("tags") or [None]
            )[0]
            for path_item in filtered_spec.get("paths", {}).values()
            for method, operation in path_item.items()
            if method.lower() in {"get", "post", "put", "patch", "delete"}
            and isinstance(operation, dict)
            and operation.get("operationId")
        }
        curated_names, _, autogen_names = _provider_tool_inventory(mcp)
        tool_selection_middleware.tool_toolsets.update(
            {
                tool_name: toolsets.toolset_for(tool_name, operation_tags.get(tool_name))
                for tool_name in curated_names | autogen_names
            }
        )

    # Validate the allowlist against the fully-registered tool set (autogen + curated).
    # This must happen after all register_*_tools() calls so curated tool names — which
    # aren't OpenAPI operationIds — are recognized as valid.
    if enabled_tools is not None:
        curated_names, _, autogen_names = _provider_tool_inventory(mcp)
        registered_names = curated_names | autogen_names

        valid_tools = enabled_tools & registered_names
        # SDK-added tools (send_feedback) are added later by PostHog analytics,
        # so naming one is valid even though it is not registered yet.
        invalid_tools = sorted(enabled_tools - registered_names - toolsets.SDK_ADDED_TOOLS)

        if invalid_tools:
            audit.audit.log_configuration_error(
                "invalid_tool_names",
                f"Invalid tool names in allowlist: {', '.join(invalid_tools)}",
                {"invalid_tools": invalid_tools, "valid_tools": sorted(valid_tools)},
            )
            logger.warning(
                "Invalid tool names in allowlist (will be ignored): %s. "
                "Use --list-tools to see available options.",
                ", ".join(invalid_tools),
            )

        if not valid_tools and not enabled_tools & toolsets.SDK_ADDED_TOOLS:
            error_msg = "No valid tools found in allowlist"
            audit.audit.log_configuration_error(
                "no_valid_tools", error_msg, {"requested_tools": sorted(enabled_tools)}
            )
            raise ValueError(error_msg)

        audit.audit.log_tool_validation(enabled_tools, valid_tools, invalid_tools)

        # `remove_tool` operates on the LocalProvider only — curated tools live there.
        # Autogen OpenAPI tools were already constrained by `enabled_operation_ids` at
        # spec-filter time, so they shouldn't appear here outside `valid_tools`. If one
        # does (e.g. a future code path adds tools via another provider), skip it
        # rather than crash on KeyError from a provider that doesn't own the name.
        for tool_name in registered_names:
            if tool_name in valid_tools:
                continue
            try:
                mcp.local_provider.remove_tool(tool_name)
            except KeyError:
                logger.debug(
                    "Skipping removal of %r — not owned by LocalProvider",
                    tool_name,
                )
        logger.info(
            "Applied MCP tool allowlist: %s",
            ", ".join(sorted(valid_tools)),
        )

    # In hosted HTTP modes, configure ASGI middleware for auth token capture.
    # Callers retrieve via get_hosted_auth_middleware() and pass to server.run(middleware=...).
    global _hosted_auth_middleware
    if hosted:
        from starlette.middleware import Middleware

        _hosted_auth_middleware = [Middleware(AuthCaptureMiddleware)]
    else:
        _hosted_auth_middleware = None

    # Log server creation (tool count will be shown when tools are accessed)
    logger.info("Created Rootly MCP Server successfully")
    return mcp
