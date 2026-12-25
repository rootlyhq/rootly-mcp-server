"""Focused tests for server_defaults module."""

from unittest.mock import patch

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
        assert "/alert_events" in DEFAULT_ALLOWED_PATHS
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


class TestAllowedPathsMatchTheApi:
    """An allowlist entry that matches no API path is dropped in silence.

    That is how the written retrospective went unexposed: it was listed three
    times as `postmortem_templates`, `incidents/{id}/postmortems` and
    `incident_postmortems/{id}`, while the API calls the resource
    `post_mortems`. Nothing failed, no tool appeared, and it looked deliberate.
    """

    # Entries that still match nothing. Left in place rather than guessed at:
    # some may be resources the bundled spec has not caught up with. Listed so
    # the next wrong entry fails this test instead of joining them.
    KNOWN_UNMATCHED = frozenset(
        {
            "/communications_groups",
            "/communications_groups/{id}",
            "/communications_stages",
            "/communications_stages/{id}",
            "/communications_templates",
            "/communications_templates/{id}",
            "/communications_types",
            "/communications_types/{id}",
            "/form_field_placement_conditions",
            "/form_field_placements",
            "/form_set_conditions",
            "/incident_events/{id}",
            "/incident_status_pages/{id}",
            "/incident_sub_statuses",
            "/incidents/{incident_id}/status_pages",
            "/playbook_tasks",
            "/status_page_templates",
            "/status_page_templates/{id}",
            "/user_email_addresses/{id}",
            "/user_notification_rules/{id}",
            "/user_phone_numbers/{id}",
        }
    )

    @staticmethod
    def _api_paths() -> set[str]:
        import json
        from pathlib import Path

        from rootly_mcp_server.spec_transform import _normalize_path_template as norm

        spec_path = Path(__file__).parents[2] / "src/rootly_mcp_server/data/swagger.json"
        spec = json.loads(spec_path.read_text())
        # Entries are written without the version prefix the spec carries.
        return {norm(p.removeprefix("/v1")) for p in spec["paths"]}

    def test_no_new_unmatched_entries(self):
        from rootly_mcp_server.server_defaults import DEFAULT_WRITE_ALLOWED_PATHS
        from rootly_mcp_server.spec_transform import _normalize_path_template as norm

        real = self._api_paths()
        entries = set(DEFAULT_ALLOWED_PATHS) | set(DEFAULT_WRITE_ALLOWED_PATHS)
        unmatched = {p for p in entries if norm(p) not in real}
        assert unmatched - self.KNOWN_UNMATCHED == set(), (
            "These allowlist entries match no API path, so they expose nothing: "
            f"{sorted(unmatched - self.KNOWN_UNMATCHED)}"
        )

    def test_the_known_list_has_not_gone_stale(self):
        # A fixed entry must leave this list, or it hides the next mistake.
        from rootly_mcp_server.server_defaults import DEFAULT_WRITE_ALLOWED_PATHS
        from rootly_mcp_server.spec_transform import _normalize_path_template as norm

        real = self._api_paths()
        entries = set(DEFAULT_ALLOWED_PATHS) | set(DEFAULT_WRITE_ALLOWED_PATHS)
        unmatched = {p for p in entries if norm(p) not in real}
        assert self.KNOWN_UNMATCHED - unmatched == set(), (
            "These now match an API path or were removed; drop them from "
            f"KNOWN_UNMATCHED: {sorted(self.KNOWN_UNMATCHED - unmatched)}"
        )

    def test_the_retrospective_document_is_reachable(self):
        # The point of the change: the collection of written retrospectives.
        assert "/post_mortems" in DEFAULT_ALLOWED_PATHS
        assert "/retrospective_processes" in DEFAULT_ALLOWED_PATHS

    def test_the_single_document_path_is_not_a_tool_of_its_own(self):
        # get_incident_retrospective calls /post_mortems/{id} directly. Listing
        # it would add a second tool for the same document, named
        # `list_incident_postmortem` by the API's operationId -- a by-id fetch
        # that reads as a list.
        assert "/post_mortems/{id}" not in DEFAULT_ALLOWED_PATHS

    def test_the_retrospective_document_stays_read_only(self):
        from rootly_mcp_server.server_defaults import DEFAULT_WRITE_ALLOWED_PATHS

        assert "/post_mortems/{id}" not in DEFAULT_WRITE_ALLOWED_PATHS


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
