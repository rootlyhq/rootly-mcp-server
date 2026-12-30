"""Focused tests for server_defaults module."""

from unittest.mock import patch

import pytest

from rootly_mcp_server.server_defaults import (
    DEFAULT_ALLOWED_PATHS,
    DEFAULT_HOSTED_ENABLED_TOOLS,
    HOSTED_TOOL_PROFILE_FULL,
    HOSTED_TOOL_PROFILE_SLIM,
    _generate_recommendation,
    enabled_tools_from_env,
    hosted_tool_profile_from_env,
    normalize_hosted_tool_profile,
    resolve_write_tools_enabled,
)


class TestServerDefaultsModule:
    """Direct tests for defaults and recommendation helper."""

    def test_default_allowed_paths_contains_core_endpoints(self):
        assert "/alerts" in DEFAULT_ALLOWED_PATHS
        assert "/incidents/{incident_id}/alerts" in DEFAULT_ALLOWED_PATHS
        assert "/incidents/{incident_id}/form_field_selections" in DEFAULT_ALLOWED_PATHS
        assert "/incident_form_field_selections/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/alerts/{alert_id}/events" in DEFAULT_ALLOWED_PATHS
        assert "/alert_events/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/action_items" in DEFAULT_ALLOWED_PATHS
        assert "/action_items/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/workflows/{workflow_id}/workflow_runs" in DEFAULT_ALLOWED_PATHS
        assert "/workflow_groups" in DEFAULT_ALLOWED_PATHS
        assert "/workflow_groups/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/workflows/{workflow_id}/form_field_conditions" in DEFAULT_ALLOWED_PATHS
        assert "/workflow_form_field_conditions/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/workflows/{workflow_id}/workflow_tasks" in DEFAULT_ALLOWED_PATHS
        assert "/workflow_tasks/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/status-pages" in DEFAULT_ALLOWED_PATHS
        assert "/status-pages/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/status-pages/{status_page_id}/templates" in DEFAULT_ALLOWED_PATHS
        assert "/templates/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/teams/{id}/incidents_chart" in DEFAULT_ALLOWED_PATHS
        assert "/services/{id}/incidents_chart" in DEFAULT_ALLOWED_PATHS
        assert "/services/{id}/uptime_chart" in DEFAULT_ALLOWED_PATHS
        assert "/functionalities/{id}/incidents_chart" in DEFAULT_ALLOWED_PATHS
        assert "/functionalities/{id}/uptime_chart" in DEFAULT_ALLOWED_PATHS
        assert "/alert_groups" in DEFAULT_ALLOWED_PATHS
        assert "/alert_groups/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/alert_routing_rules" not in DEFAULT_ALLOWED_PATHS
        assert "/alert_routing_rules/{id}" not in DEFAULT_ALLOWED_PATHS
        assert "/alert_sources" in DEFAULT_ALLOWED_PATHS
        assert "/alert_sources/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/alert_urgencies" in DEFAULT_ALLOWED_PATHS
        assert "/alert_urgencies/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/custom_forms" in DEFAULT_ALLOWED_PATHS
        assert "/custom_forms/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/form_fields" in DEFAULT_ALLOWED_PATHS
        assert "/form_fields/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/form_fields/{form_field_id}/options" in DEFAULT_ALLOWED_PATHS
        assert "/form_field_options/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/catalogs" in DEFAULT_ALLOWED_PATHS
        assert "/catalogs/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/catalogs/{catalog_id}/entities" in DEFAULT_ALLOWED_PATHS
        assert "/catalog_entities/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/catalogs/{catalog_id}/properties" in DEFAULT_ALLOWED_PATHS
        assert "/catalog_properties/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/causes" in DEFAULT_ALLOWED_PATHS
        assert "/causes/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/dashboards/{dashboard_id}/panels" in DEFAULT_ALLOWED_PATHS
        assert "/shifts" in DEFAULT_ALLOWED_PATHS
        assert "/on_call_roles" in DEFAULT_ALLOWED_PATHS
        assert "/meeting_recordings" in DEFAULT_ALLOWED_PATHS
        assert "/meeting_recordings/{id}" in DEFAULT_ALLOWED_PATHS
        assert "/incidents/{incident_id}/meeting_recordings" in DEFAULT_ALLOWED_PATHS
        assert "/schedules/{schedule_id}/shift_coverage_requests" in DEFAULT_ALLOWED_PATHS
        assert "/shift_coverage_requests/{id}" in DEFAULT_ALLOWED_PATHS

    def test_shift_coverage_request_read_tools_in_hosted_slim_profile(self):
        assert "list_shift_coverage_requests" in DEFAULT_HOSTED_ENABLED_TOOLS
        assert "get_shift_coverage_request" in DEFAULT_HOSTED_ENABLED_TOOLS
        # Read-only surface: write/delete tools are intentionally not enabled.
        assert "create_shift_coverage_request" not in DEFAULT_HOSTED_ENABLED_TOOLS
        assert "delete_shift_coverage_request" not in DEFAULT_HOSTED_ENABLED_TOOLS

    def test_generate_recommendation_when_no_solutions(self):
        result = _generate_recommendation({"solutions": [], "average_resolution_time": None})
        assert "No similar incidents found" in result

    def test_generate_recommendation_includes_actions_patterns_and_time(self):
        solution_data = {
            "solutions": [{"suggested_actions": ["Restart API", "Purge cache"]}],
            "average_resolution_time": 0.7,
            "common_patterns": ["Database connection saturation"],
        }
        result = _generate_recommendation(solution_data)
        assert "resolve quickly" in result
        assert "Restart API, Purge cache" in result
        assert "Database connection saturation" in result

    def test_generate_recommendation_long_resolution_time(self):
        solution_data = {
            "solutions": [{"suggested_actions": []}],
            "average_resolution_time": 5.0,
            "common_patterns": [],
        }
        result = _generate_recommendation(solution_data)
        assert "require more time" in result

    def test_enabled_tools_from_env_parses_csv(self):
        with patch.dict(
            "os.environ",
            {"ROOTLY_MCP_ENABLED_TOOLS": "list_incidents, get_incident ,list_teams"},
            clear=True,
        ):
            assert enabled_tools_from_env() == {"list_incidents", "get_incident", "list_teams"}

    def test_enabled_tools_from_env_defaults_to_hosted_full_surface(self):
        with patch.dict("os.environ", {}, clear=True):
            assert enabled_tools_from_env(hosted=True) is None

    def test_enabled_tools_from_env_returns_slim_hosted_profile_when_requested(self):
        with patch.dict("os.environ", {}, clear=True):
            assert enabled_tools_from_env(
                hosted=True,
                hosted_tool_profile=HOSTED_TOOL_PROFILE_SLIM,
            ) == set(DEFAULT_HOSTED_ENABLED_TOOLS)

    def test_default_hosted_enabled_tools_targets_curated_70_tool_profile(self):
        assert len(DEFAULT_HOSTED_ENABLED_TOOLS) >= 60

    def test_enabled_tools_from_env_local_mode_keeps_full_surface_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            assert enabled_tools_from_env(hosted=False) is None

    def test_normalize_hosted_tool_profile_accepts_aliases(self):
        assert normalize_hosted_tool_profile("slim") == HOSTED_TOOL_PROFILE_SLIM
        assert normalize_hosted_tool_profile("core") == HOSTED_TOOL_PROFILE_SLIM
        assert normalize_hosted_tool_profile("default") == HOSTED_TOOL_PROFILE_FULL
        assert normalize_hosted_tool_profile("all") == HOSTED_TOOL_PROFILE_FULL

    def test_hosted_tool_profile_from_env_defaults_to_full(self):
        with patch.dict("os.environ", {}, clear=True):
            assert hosted_tool_profile_from_env() == HOSTED_TOOL_PROFILE_FULL

    def test_default_hosted_enabled_tools_are_all_snake_case(self):
        # Hard cutover: the entire tool surface is snake_case. No camelCase
        # entries should survive in the curated hosted allowlist.
        for name in DEFAULT_HOSTED_ENABLED_TOOLS:
            assert name == name.lower(), f"{name!r} is not snake_case"
            assert "-" not in name

    def test_resolve_write_tools_explicit_flag_wins(self):
        # An explicit flag value always wins over the env var.
        with patch.dict("os.environ", {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"}, clear=True):
            assert resolve_write_tools_enabled(False) is False
        with patch.dict("os.environ", {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "false"}, clear=True):
            assert resolve_write_tools_enabled(True) is True

    def test_resolve_write_tools_falls_back_to_env_when_flag_absent(self):
        with patch.dict("os.environ", {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "false"}, clear=True):
            assert resolve_write_tools_enabled(None) is False
        with patch.dict("os.environ", {"ROOTLY_MCP_ENABLE_WRITE_TOOLS": "true"}, clear=True):
            assert resolve_write_tools_enabled(None) is True

    def test_resolve_write_tools_defaults_to_write_enabled(self):
        # No flag and no env var: full access by default.
        with patch.dict("os.environ", {}, clear=True):
            assert resolve_write_tools_enabled(None) is True


class TestAllowlistComesFromTheSpec:
    """Every public API path is a tool unless it is deliberately excluded.

    The hand-kept allowlist drifted from the API: entries such as
    `/communications_groups` matched no path (the API says
    `/communications/groups`), so those endpoints never became tools and
    nothing failed. The list is now read from the bundled spec.
    """

    @staticmethod
    def _spec_paths() -> list[str]:
        import json
        from pathlib import Path

        spec_path = Path(__file__).parents[2] / "src/rootly_mcp_server/data/swagger.json"
        return list(json.loads(spec_path.read_text())["paths"])

    def test_every_path_is_allowed_or_excluded(self):
        from rootly_mcp_server.server_defaults import is_excluded

        allowed = set(DEFAULT_ALLOWED_PATHS)
        for path in self._spec_paths():
            assert (path.removeprefix("/v1") in allowed) != is_excluded(path), path

    @pytest.mark.parametrize(
        "path",
        [
            "/v1/api_keys/{id}/rotate",
            "/v1/authorizations",
            "/v1/secrets/{id}",
            "/v1/roles",
            "/v1/incident_permission_sets/{incident_permission_set_id}/booleans",
            "/v1/webhooks/endpoints/{id}",
            "/v1/webhooks/deliveries/{id}/deliver",
            "/v1/on_call_pay_reports/{id}/regenerate",
            "/v1/ip_allowlist",
            "/v1/verified_domains",
            "/v1/status-page-saml-configurations/{id}",
            "/v1/private_agents/enrollment_tokens",
            "/v1/edge_connectors/{edge_connector_id}/actions/{action_id}/runs",
            "/v1/ai/automations/{id}/triggers/{trigger_id}/webhook_secret",
        ],
    )
    def test_sensitive_paths_are_tools_that_always_confirm(self, path):
        from rootly_mcp_server.server_defaults import is_excluded, is_sensitive

        assert is_sensitive(path)
        assert not is_excluded(path)

    def test_superseded_routing_rules_are_never_tools(self):
        from rootly_mcp_server.server_defaults import is_excluded

        assert is_excluded("/v1/alert_routing_rules/{id}")
        assert "/alert_routing_rules" not in DEFAULT_ALLOWED_PATHS

    def test_sensitivity_is_by_prefix_so_new_sub_resources_confirm_too(self):
        from rootly_mcp_server.server_defaults import is_sensitive

        assert is_sensitive("/v1/secrets/{id}/versions")
        assert not is_sensitive("/v1/secrets_report")

    def test_editing_or_removing_a_user_is_sensitive_but_reading_is_not(self):
        from rootly_mcp_server.server_defaults import is_sensitive

        assert is_sensitive("/v1/users/{id}", "put")
        assert is_sensitive("/v1/users/{id}", "delete")
        assert not is_sensitive("/v1/users/{id}", "get")
        assert not is_sensitive("/v1/users/{user_id}/phone_numbers", "post")

    def test_a_streaming_operation_is_never_a_tool(self):
        from rootly_mcp_server.server_defaults import streams
        from rootly_mcp_server.spec_transform import _filter_openapi_spec

        stream = {"responses": {"200": {"content": {"text/event-stream": {}}}}}
        plain = {"responses": {"200": {"content": {"application/vnd.api+json": {}}}}}
        assert streams(stream) and not streams(plain)
        spec = {"paths": {"/v1/chat": {"post": stream}, "/v1/items": {"get": plain}}}
        filtered = _filter_openapi_spec(spec, ["/v1/chat", "/v1/items"])
        assert filtered["paths"].get("/v1/chat", {}) == {}
        assert "get" in filtered["paths"]["/v1/items"]

    def test_the_retrospective_document_is_reachable_and_editable(self):
        from rootly_mcp_server.server_defaults import is_excluded

        assert "/post_mortems" in DEFAULT_ALLOWED_PATHS
        assert "/retrospective_processes" in DEFAULT_ALLOWED_PATHS
        # get_incident_retrospective reads the single document; the generated
        # GET would be a second tool for it, named like a list.
        assert is_excluded("/v1/post_mortems/{id}", "get")
        assert not is_excluded("/v1/post_mortems/{id}", "put")

    def test_superseded_paths_are_dropped_even_when_allowlisted(self):
        from rootly_mcp_server.spec_transform import _filter_openapi_spec

        spec = {
            "paths": {
                "/v1/alert_routing_rules": {"get": {"operationId": "listAlertRoutingRules"}},
                "/v1/post_mortems/{id}": {
                    "get": {"operationId": "getPostMortem"},
                    "put": {"operationId": "updatePostMortem"},
                },
            },
            "components": {"schemas": {}},
        }
        filtered = _filter_openapi_spec(
            spec,
            ["/v1/alert_routing_rules", "/v1/post_mortems/{id}"],
            write_allowed_paths=["/v1/post_mortems/{id}"],
        )
        assert set(filtered["paths"]) == {"/v1/post_mortems/{id}"}
        assert set(filtered["paths"]["/v1/post_mortems/{id}"]) == {"put"}


def test_deprecated_operations_are_never_tools():
    """Operations the API marks deprecated are filtered even when allowlisted."""
    from rootly_mcp_server.spec_transform import _filter_openapi_spec

    spec = {
        "paths": {
            "/v1/things": {
                "get": {"operationId": "listThings"},
                "post": {"operationId": "createThing", "deprecated": True},
            },
            "/v1/old_things": {"get": {"operationId": "listOldThings", "deprecated": True}},
        }
    }

    filtered = _filter_openapi_spec(spec, ["/v1/things", "/v1/old_things"])

    assert set(filtered["paths"]) == {"/v1/things"}
    assert set(filtered["paths"]["/v1/things"]) == {"get"}


async def test_bundled_spec_exposes_no_deprecated_operation(monkeypatch):
    import json
    from pathlib import Path

    from fastmcp import Client

    from rootly_mcp_server.server import create_rootly_mcp_server
    from rootly_mcp_server.spec_transform import to_snake_case

    spec = json.loads(
        (
            Path(__file__).resolve().parents[2] / "src/rootly_mcp_server/data/swagger.json"
        ).read_text()
    )
    deprecated = {
        to_snake_case(op["operationId"])
        for item in spec["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and op.get("deprecated") is True and op.get("operationId")
    }
    assert deprecated, "the bundled spec should still contain deprecated operations to filter"

    monkeypatch.setenv("ROOTLY_API_TOKEN", "rootly_test")
    async with Client(create_rootly_mcp_server(hosted=False, enable_write_tools=True)) as client:
        names = {tool.name for tool in await client.list_tools()}

    assert names.isdisjoint(deprecated), sorted(names & deprecated)
