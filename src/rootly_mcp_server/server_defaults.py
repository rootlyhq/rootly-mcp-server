"""Default server constants and recommendation helpers."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .spec_transform import _normalize_path_template, to_snake_case

# Set up logger
logger = logging.getLogger(__name__)

HOSTED_TOOL_PROFILE_SLIM = "slim"
HOSTED_TOOL_PROFILE_FULL = "full"
_HOSTED_TOOL_PROFILE_ALIASES = {
    "core": HOSTED_TOOL_PROFILE_SLIM,
    "default": HOSTED_TOOL_PROFILE_FULL,
    "slim": HOSTED_TOOL_PROFILE_SLIM,
    "full": HOSTED_TOOL_PROFILE_FULL,
    "all": HOSTED_TOOL_PROFILE_FULL,
}


# Environment variable constants
class EnvVars:
    """Centralized environment variable names for type safety and IDE support."""

    API_TOKEN = "ROOTLY_API_TOKEN"  # nosec B105 - Environment variable name, not password
    BASE_URL = "ROOTLY_BASE_URL"
    SERVER_NAME = "ROOTLY_SERVER_NAME"
    HOSTED = "ROOTLY_HOSTED"
    HOSTED_TOOL_PROFILE = "ROOTLY_MCP_HOSTED_TOOL_PROFILE"
    ENABLE_WRITE_TOOLS = "ROOTLY_MCP_ENABLE_WRITE_TOOLS"
    ENABLE_EVENTS = "ROOTLY_MCP_ENABLE_EVENTS"
    ENABLED_TOOLS = "ROOTLY_MCP_ENABLED_TOOLS"
    TRANSPORT = "ROOTLY_TRANSPORT"
    ALLOWED_PATHS = "ROOTLY_ALLOWED_PATHS"
    SWAGGER_PATH = "ROOTLY_SWAGGER_PATH"
    LOG_LEVEL = "ROOTLY_LOG_LEVEL"


def _parse_csv_set(raw: str | None) -> set[str] | None:
    """Parse a comma-separated environment value into a normalized set."""
    if raw is None:
        return None
    parsed = {item.strip() for item in raw.split(",") if item.strip()}
    return parsed or None


# Default hosted tool surface tuned from one month of production popularity data.
# This keeps the slim remote/serverless profile near 70 tools while still
# covering the overwhelming majority of observed requests. Operators can always
# override this with ROOTLY_MCP_ENABLED_TOOLS for a narrower or broader surface.
DEFAULT_HOSTED_ENABLED_TOOLS: frozenset[str] = frozenset(
    {
        "collect_incidents",
        "count_observability_logs",
        "create_incident",
        "create_incident_action_item",
        "create_override_shift",
        "create_schedule",
        "create_workflow",
        "create_workflow_task",
        "find_related_incidents",
        "get_alert",
        "get_alert_by_short_id",
        "get_alert_event",
        "get_current_user",
        "get_escalation_level",
        "get_escalation_policy",
        "get_functionality",
        "get_incident",
        "get_incident_meeting_transcripts",
        "get_meeting_recording",
        "get_oncall_handoff_summary",
        "get_oncall_schedule_summary",
        "get_schedule",
        "get_schedule_shifts",
        "get_server_version",
        "get_service",
        "get_shift_coverage_request",
        "get_shift_incidents",
        "get_team",
        "get_user",
        "get_workflow_task_params_schema",
        "list_alert_events",
        "list_alert_routes",
        "list_alert_urgencies",
        "list_alerts",
        "list_alerts_sources",
        "list_all_incident_action_items",
        "list_endpoints",
        "list_escalation_levels",
        "list_escalation_paths",
        "list_escalation_policies",
        "list_functionalities",
        "list_incident_action_items",
        "list_incident_alerts",
        "list_incident_events",
        "list_incident_form_field_selections",
        "list_incident_roles",
        "list_incident_types",
        "list_incidents",
        "list_meeting_recordings",
        "list_observability_logs",
        "list_observability_patterns",
        "list_override_shifts",
        "list_schedule_rotation_active_days",
        "list_schedule_rotation_users",
        "list_schedule_rotations",
        "list_schedules",
        "list_services",
        "list_severities",
        "list_shift_coverage_requests",
        "list_shifts",
        "list_teams",
        "list_users",
        "list_workflow_runs",
        "list_workflow_tasks",
        "list_workflows",
        "search_incidents",
        "suggest_solutions",
        "update_escalation_level",
        "update_escalation_path",
        "update_escalation_policy",
        "update_incident",
        "update_incident_type",
        "update_override_shift",
        "update_schedule",
        "update_schedule_rotation",
        "update_service",
        "update_severity",
        "update_team",
        "update_workflow",
        "update_workflow_task",
        "cancel_investigation",
        "get_investigation",
        "list_investigations",
        "start_investigation",
    }
)


def canonicalize_tool_names(enabled_tools: set[str]) -> set[str]:
    """Normalize an allowlist to the snake_case canonical tool names.

    The exposed tool surface is uniformly snake_case. Operators with legacy
    camelCase entries in ``ROOTLY_MCP_ENABLED_TOOLS`` (or cached configs) still
    get the right tools: each name is converted to its snake_case form so it
    matches the registered/autogen tool names. (The camelCase names also remain
    callable at runtime via the alias middleware, but allowlist filtering keys
    off the canonical snake_case name.)
    """
    if not enabled_tools:
        return enabled_tools
    return {to_snake_case(name) for name in enabled_tools}


def _generate_recommendation(solution_data: dict) -> str:
    """Generate a high-level recommendation based on solution analysis."""
    solutions = solution_data.get("solutions", [])
    avg_time = solution_data.get("average_resolution_time")

    if not solutions:
        return "No similar incidents found. This may be a novel issue requiring escalation."

    recommendation_parts = []

    # Time expectation
    if avg_time:
        if avg_time < 1:
            recommendation_parts.append("Similar incidents typically resolve quickly (< 1 hour).")
        elif avg_time > 4:
            recommendation_parts.append(
                "Similar incidents typically require more time (> 4 hours)."
            )

    # Top solution
    if solutions:
        top_solution = solutions[0]
        if top_solution.get("suggested_actions"):
            actions = top_solution["suggested_actions"][:2]  # Top 2 actions
            recommendation_parts.append(f"Consider trying: {', '.join(actions)}")

    # Pattern insights
    patterns = solution_data.get("common_patterns", [])
    if patterns:
        recommendation_parts.append(f"Common patterns: {patterns[0]}")

    return (
        " ".join(recommendation_parts)
        if recommendation_parts
        else "Review similar incidents above for resolution guidance."
    )


def write_tools_enabled_from_env(default: bool = False) -> bool:
    """Return whether non-destructive write tools should be exposed."""
    raw = os.getenv(EnvVars.ENABLE_WRITE_TOOLS)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def events_enabled_from_env() -> bool:
    """Return whether the experimental MCP events extension should be served."""
    raw = os.getenv(EnvVars.ENABLE_EVENTS)
    return raw is not None and raw.strip().lower() in ("1", "true", "yes", "on")


def resolve_write_tools_enabled(flag: bool | None) -> bool:
    """Resolve whether write tools should be exposed.

    Precedence: an explicit --[no-]enable-write-tools flag wins; otherwise fall
    back to the ROOTLY_MCP_ENABLE_WRITE_TOOLS env var, defaulting to
    write-enabled (full access by default). `flag` is None when the CLI flag was
    not passed. Keep get_server() and main() using this single resolver so their
    precedence rules can't drift apart.
    """
    if flag is not None:
        return flag
    return write_tools_enabled_from_env(default=True)


def normalize_hosted_tool_profile(
    raw: str | None, *, default: str = HOSTED_TOOL_PROFILE_FULL
) -> str:
    """Normalize hosted tool profile values to `full` or `slim`."""
    if not raw:
        return default
    return _HOSTED_TOOL_PROFILE_ALIASES.get(raw.strip().lower(), default)


def hosted_tool_profile_from_env(default: str = HOSTED_TOOL_PROFILE_FULL) -> str:
    """Return the hosted tool profile requested by the operator environment."""
    raw = os.getenv(EnvVars.HOSTED_TOOL_PROFILE)
    normalized = normalize_hosted_tool_profile(raw, default=default)
    if raw and raw.strip().lower() not in _HOSTED_TOOL_PROFILE_ALIASES:
        logger.warning(
            "Unknown %s=%r; falling back to %r",
            EnvVars.HOSTED_TOOL_PROFILE,
            raw,
            normalized,
        )
    return normalized


def collect_operation_ids(paths: dict) -> set[str]:
    """Return the set of operationIds defined in an OpenAPI paths object."""
    op_ids: set[str] = set()
    for path_data in paths.values():
        if not isinstance(path_data, dict):
            continue
        for method_data in path_data.values():
            if isinstance(method_data, dict) and (operation_id := method_data.get("operationId")):
                op_ids.add(operation_id)
    return op_ids


def enabled_tools_from_env(
    *,
    hosted: bool = False,
    hosted_tool_profile: str = HOSTED_TOOL_PROFILE_FULL,
) -> set[str] | None:
    """Return the configured MCP tool allowlist.

    Precedence:
    1. Explicit ROOTLY_MCP_ENABLED_TOOLS env var
    2. Hosted default profile allowlist
    3. None (expose full tool surface)
    """
    configured = _parse_csv_set(os.getenv(EnvVars.ENABLED_TOOLS))
    if configured is not None:
        return configured
    if hosted:
        if hosted_tool_profile == HOSTED_TOOL_PROFILE_FULL:
            return None
        return set(DEFAULT_HOSTED_ENABLED_TOOLS)
    return None


# Tools, but every call (reads too: they return keys, secrets and pay data)
# asks the user first: credentials, access control, outbound webhooks, network
# and identity settings, agents that run in customer networks, and pay data.
# Matched as path prefixes, so a sub-resource the API adds later is covered.
SENSITIVE_PATHS = [
    "/api_keys",
    "/authorizations",
    "/secrets",
    "/roles",
    "/incident_permission_sets",
    "/incident_permission_set_booleans",
    "/incident_permission_set_resources",
    "/webhooks",
    "/on_call_pay_reports",
    "/retrospective_configurations",
    "/ip_allowlist",
    "/verified_domains",
    "/status-page-saml-configurations",
    "/private_agents",
    "/edge_connectors",
    "/ai/automations/{id}/triggers/{trigger_id}/webhook_secret",
]

# Single sensitive operations on paths that are otherwise ordinary.
SENSITIVE_OPERATIONS = [
    ("put", "/users/{id}"),
    ("delete", "/users/{id}"),
]

# Public, but replaced: organizations on advanced alert routing reject the
# legacy rules endpoints, so only /alert_routes is offered.
SUPERSEDED_PATHS = [
    "/alert_routing_rules",
]

# Covered by a curated tool: get_incident_retrospective reads this document,
# and the generated name (list_incident_postmortem) reads as a list.
SUPERSEDED_OPERATIONS = [
    ("get", "/post_mortems/{id}"),
]

# Response types a tool cannot return: a tool call answers once, so a stream
# would be cut off or held open until it times out.
STREAMING_CONTENT_TYPES = frozenset({"text/event-stream"})


def _bare(path: str) -> str:
    return _normalize_path_template(path[3:] if path.startswith("/v1/") else path)


def _prefixes(paths: list[str]) -> tuple[str, ...]:
    return tuple(_bare(path) for path in paths)


def _operations(operations: list[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    return frozenset((method, _bare(path)) for method, path in operations)


_SENSITIVE_PREFIXES = _prefixes(SENSITIVE_PATHS)
_SENSITIVE_OPERATIONS = _operations(SENSITIVE_OPERATIONS)
_EXCLUDED_PREFIXES = _prefixes(SUPERSEDED_PATHS)
_EXCLUDED_OPERATIONS = _operations(SUPERSEDED_OPERATIONS)


def _matches(path: str, method: str | None, prefixes, operations) -> bool:
    bare = _bare(path)
    if any(bare == prefix or bare.startswith(prefix + "/") for prefix in prefixes):
        return True
    return method is not None and (method.lower(), bare) in operations


def is_excluded(path: str, method: str | None = None) -> bool:
    """Whether a spec path (or one operation on it) is never a tool."""
    return _matches(path, method, _EXCLUDED_PREFIXES, _EXCLUDED_OPERATIONS)


def is_sensitive(path: str, method: str | None = None) -> bool:
    """Whether every call to this path (or operation) needs the user's confirmation."""
    return _matches(path, method, _SENSITIVE_PREFIXES, _SENSITIVE_OPERATIONS)


def streams(operation: dict) -> bool:
    """Whether an OpenAPI operation answers with a stream a tool cannot return."""
    return any(
        content_type in STREAMING_CONTENT_TYPES
        for response in (operation.get("responses") or {}).values()
        if isinstance(response, dict)
        for content_type in (response.get("content") or {})
    )


def public_paths(paths: dict) -> list[str]:
    """Every path of an OpenAPI ``paths`` object that may be a tool, without ``/v1``."""
    return [
        path[3:] if path.startswith("/v1/") else path for path in paths if not is_excluded(path)
    ]


def _bundled_public_paths() -> list[str]:
    with (Path(__file__).parent / "data" / "swagger.json").open() as spec:
        return public_paths(json.load(spec).get("paths", {}))


# Every public API path is a tool: reads always, writes and deletes when write
# tools are enabled. The bundled spec is the source; never hand-edit it.
DEFAULT_ALLOWED_PATHS = _bundled_public_paths()
DEFAULT_WRITE_ALLOWED_PATHS = DEFAULT_ALLOWED_PATHS
DEFAULT_DELETE_ALLOWED_PATHS = DEFAULT_ALLOWED_PATHS
