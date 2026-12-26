"""Alert tool registration for Rootly MCP server."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Protocol

from mcp.types import ToolAnnotations
from pydantic import Field

from ..validators import path_segment

JsonDict = dict[str, Any]
MakeAuthenticatedRequest = Callable[..., Awaitable[Any]]


class MCPErrorLike(Protocol):
    """Protocol for MCP error helpers used by alert tools."""

    @staticmethod
    def tool_error(
        error_message: str,
        error_type: str = "execution_error",
        details: dict[str, Any] | None = None,
    ) -> JsonDict: ...

    @staticmethod
    def categorize_error(exception: Exception) -> tuple[str, str]: ...


def register_alert_tools(
    mcp: Any,
    make_authenticated_request: MakeAuthenticatedRequest,
    mcp_error: MCPErrorLike,
) -> None:
    """Register alert tools on the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_alert_by_short_id(
        short_id: Annotated[
            str,
            Field(
                description="The alert short_id (e.g., 'PhIQtP') or full alert URL (e.g., 'https://rootly.com/account/alerts/PhIQtP')"
            ),
        ],
    ) -> JsonDict:
        """Get alert details by short_id or alert URL. Use this when a user pastes an alert URL or short_id from a pager notification and wants to investigate the alert."""
        try:
            alert_short_id = short_id.strip()
            if "/" in alert_short_id:
                alert_short_id = alert_short_id.rstrip("/").split("/")[-1]

            if not alert_short_id:
                return mcp_error.tool_error("short_id is required", "validation_error")

            # GET /v1/alerts/{id} accepts the short_id as well as the UUID
            # (undocumented but supported), so a single point lookup avoids
            # listing/filtering altogether.
            response = await make_authenticated_request(
                "GET", f"/v1/alerts/{path_segment(alert_short_id, 'short_id')}"
            )
            if response.status_code == 404:
                return mcp_error.tool_error(
                    f"Alert with short_id '{alert_short_id}' not found",
                    "not_found",
                )
            response.raise_for_status()

            data = response.json().get("data", {})
            attrs = data.get("attributes", {})
            result = {
                "id": data.get("id"),
                "short_id": attrs.get("short_id"),
                "summary": attrs.get("summary"),
                "status": attrs.get("status"),
                "source": attrs.get("source"),
                "description": attrs.get("description"),
                "started_at": attrs.get("started_at"),
                "ended_at": attrs.get("ended_at"),
                "noise": attrs.get("noise"),
                "url": attrs.get("url"),
                "external_url": attrs.get("external_url"),
                "created_at": attrs.get("created_at"),
                "updated_at": attrs.get("updated_at"),
            }
            # Pass through the raw payload / custom-field data when present.
            # `data` is the alert's raw source payload (what the Rootly UI shows
            # under the "payload" tab); `alert_field_values` and `labels` hold
            # custom fields. These can carry things like runbook links, so
            # they're essential when investigating an alert.
            for key in ("data", "alert_field_values", "labels"):
                if key in attrs:
                    result[key] = attrs[key]
            return result

        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get alert by short_id: {error_message}", error_type
            )
