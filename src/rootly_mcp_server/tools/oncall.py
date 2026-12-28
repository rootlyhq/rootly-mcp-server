"""On-call tool registration for Rootly MCP server."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Protocol, cast

import httpx2
from mcp.types import ToolAnnotations
from pydantic import AliasChoices, Field

from .. import transport
from ..exceptions import RootlyAPIError, RootlyValidationError
from ..och_client import OnCallHealthClient
from ..validators import validate_page_params

JsonDict = dict[str, Any]
MakeAuthenticatedRequest = Callable[..., Awaitable[Any]]
logger = logging.getLogger(__name__)

SHIFT_INCIDENT_QUERY_FIELDS = (
    "title,status,started_at,resolved_at,created_at,summary,mitigation_message,severity,url"
)
DEFAULT_MAX_SHIFT_INCIDENT_RESULTS = 100
UNSUPPORTED_TAGS_WARNING = (
    "The tags argument was ignored: Rootly incidents have no tags, so results are "
    "not filtered by it. Incidents carry key:value labels instead, which the "
    "incidents API filters with filter[labels] (e.g. 'env:prod')."
)
UNSUPPORTED_SCHEDULE_IDS_WARNING = (
    "The schedule_ids argument was ignored: Rootly incidents are not linked to "
    "on-call schedules, so results are not filtered by it and cover every incident "
    "in the time range. To scope by the teams that own a schedule, look up its "
    "owner_group_ids and filter incidents with filter[team_ids]."
)

# Ceiling on a shift query's total span. Long ranges are split into windows the
# upstream will accept, but each window is its own request, so an unbounded
# range would fan out indefinitely. A year of on-call is six windows.
MAX_SHIFT_SPAN_DAYS = 366


def _parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO date or datetime to an aware UTC datetime, else ``None``.

    Mirrors the transport client's parsing so a range this splits is one the
    upstream validation would have accepted.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(candidate, "%Y-%m-%d")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _shift_window_limit_days(path: str) -> int | None:
    """Upstream ``from``/``to`` cap for a shift-listing path, else ``None``.

    Read from the transport client's constants so the split here can never
    drift from the validation that rejects an over-long range.
    """
    from ..transport import LIST_SHIFTS_LIMIT_DAYS, SCHEDULE_SHIFTS_LIMIT_DAYS

    normalized = path.rstrip("/")
    if not normalized.endswith("/shifts"):
        return None
    if normalized == "/v1/shifts":
        return LIST_SHIFTS_LIMIT_DAYS
    return SCHEDULE_SHIFTS_LIMIT_DAYS


def _split_date_windows(
    from_raw: Any, to_raw: Any, limit_days: int
) -> list[tuple[datetime, datetime]]:
    """Split ``from``/``to`` into consecutive windows of at most ``limit_days``.

    Returns ``[]`` when the range already fits, when either bound is
    unparseable (the upstream 422 stays authoritative for malformed input),
    or when the range is inverted.
    """
    start = _parse_iso_datetime(from_raw)
    end = _parse_iso_datetime(to_raw)
    if start is None or end is None or end <= start:
        return []
    span_days = (end - start).total_seconds() / 86400
    if span_days <= limit_days:
        return []
    if span_days > MAX_SHIFT_SPAN_DAYS:
        raise RootlyValidationError(
            f"Date range from={from_raw} to={to_raw} spans {span_days:.0f} days. "
            f"This tool splits long ranges automatically but caps the total at "
            f"{MAX_SHIFT_SPAN_DAYS} days, because each {limit_days}-day window is a "
            f"separate upstream request. Narrow the range and query again."
        )
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    step = timedelta(days=limit_days)
    while cursor < end:
        window_end = min(cursor + step, end)
        windows.append((cursor, window_end))
        cursor = window_end
    return windows


# How far ahead `/v1/shifts` actually has data. It serves shifts that already
# exist as rows, which upstream generates about a month out; measured against
# the live API, a `from` of today+31 still returns shifts and today+32 returns
# an empty list. `/v1/schedules/{id}/shifts` derives shifts from rotations on
# request and has no such horizon, which is why a schedule visible months ahead
# in the UI looks empty through this endpoint.
SHIFTS_FUTURE_HORIZON_DAYS = 31


DEFAULT_SHIFT_RANGE = timedelta(days=7)


def _default_shift_range() -> tuple[str, str]:
    """``(now, now + 7 days)`` in UTC, as ISO 8601 with a ``Z`` suffix."""
    start = datetime.now(UTC).replace(microsecond=0)
    end = start + DEFAULT_SHIFT_RANGE
    return (
        start.isoformat().replace("+00:00", "Z"),
        end.isoformat().replace("+00:00", "Z"),
    )


def _date_argument_error(dates: dict[str, Any], *, required: bool) -> str | None:
    """Message naming the date arguments that cannot be used, else ``None``.

    Upstream is not a dependable backstop for these. ``from=not-a-date`` comes
    back 200 with an unfiltered page, and an empty bound is ignored the same
    way, so a nonsense range is answered as though it were the one asked for --
    only values like ``2026-13-45`` earn a 400. Rejecting them here keeps a
    malformed request an error instead of a plausible-looking answer.

    ``required`` also rejects a missing or empty bound, for callers whose whole
    question is the range; tools where the bounds are optional filters pass
    ``False`` so omitting them still means "no filter".
    """
    unusable: list[str] = []
    for name, value in dates.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            if required:
                unusable.append(f"{name} is empty")
            continue
        if _parse_iso_datetime(value) is None:
            unusable.append(f"{name}={value!r} is not an ISO 8601 date or datetime")
    if not unusable:
        return None
    return (
        "Cannot run this query: "
        + "; ".join(unusable)
        + ". Upstream ignores an unusable bound rather than rejecting it, so "
        "continuing would return shifts for a different period than the one "
        "asked for. Use a date like '2026-08-12' or '2026-08-12T00:00:00Z'."
    )


# Pages fetched per window when computing metrics. The listing tools page their
# own output, so hitting the shared 10-page ceiling costs the tail of a list the
# caller can page through; a metric is one number, and one computed from part of
# the range is wrong in a way that reads as a quiet month. A single 60-day window
# in a 17-schedule workspace already returns about a thousand shifts, so the
# shared default would cut an ordinary monthly report. Truncation is still
# reported when even this is not enough.
METRICS_MAX_PAGES_PER_WINDOW = 20


def _shifts_future_horizon_note(to_raw: Any) -> str | None:
    """Note for a ``/v1/shifts`` range reaching past the generated-shift horizon.

    Upstream answers those requests with an empty list rather than an error, so
    without this the caller cannot tell "no one is on call" from "not generated
    yet" — the count would read as fact. Returns ``None`` when the range ends
    inside the horizon, leaving ordinary responses untouched.
    """
    end = _parse_iso_datetime(to_raw)
    if end is None:
        return None
    horizon = datetime.now(UTC) + timedelta(days=SHIFTS_FUTURE_HORIZON_DAYS)
    if end <= horizon:
        return None
    return (
        f"This range extends past {horizon.date().isoformat()}. Beyond that date "
        f"/v1/shifts has no generated shifts yet and returns none instead of an "
        f"error, so counts here can understate a future period. Use "
        f"get_schedule_shifts for later dates; it derives shifts from rotations "
        f"and covers them."
    )


def _pages_fetched_phrase(report: dict[str, Any]) -> str:
    """How much of the range was fetched, as "N of M pages".

    The upstream does not always report ``meta.total_pages``. Where it stayed
    silent the total counts what was read, which is a floor rather than the
    real figure, so the wording says so instead of presenting a guess as fact.
    Both halves count the same windows either way: a window missing from one
    and present in the other reads as a larger shortfall than there is.

    Shared by every truncation note. The three were written separately and
    drifted within a day, one of them rendering "10 of None pages".
    """
    fetched = report.get("fetched_pages")
    total = report.get("available_pages")
    if report.get("total_unknown"):
        return f"{fetched} of at least {total} pages"
    return f"{fetched} of {total} pages"


def _shift_fetch_meta(report: dict[str, Any], to_raw: Any = None) -> dict[str, Any]:
    """Keys describing why a shift query covers less than the range asked for.

    The aggregating tools return one number per person or per schedule, so a
    partial fetch reads as a quiet week rather than as a missing page. Each key
    is present only when it applies, leaving an ordinary response untouched and
    making any key here a real signal that the totals are short.

    Callers merge the result into their own ``meta``, matching
    ``get_oncall_shift_metrics`` and ``list_shifts``.
    """
    meta: dict[str, Any] = {}
    if report.get("windows"):
        meta["upstream_windows"] = report["windows"]
    if report.get("truncated"):
        meta["truncated"] = True
        meta["truncation_note"] = (
            "More shifts exist upstream than this query fetched "
            f"({_pages_fetched_phrase(report)}). Narrow the date range, or "
            "filter by schedule_ids or user_ids."
        )
    horizon_note = _shifts_future_horizon_note(to_raw)
    if horizon_note:
        meta["future_horizon_note"] = horizon_note
    return meta


def _truncate_text(value: Any, max_length: int = 280) -> str | None:
    """Keep large narrative fields compact enough for MCP clients."""
    if not value:
        return None

    if not isinstance(value, str):
        value = str(value)

    value = value.strip()
    if not value:
        return None

    if len(value) <= max_length:
        return str(value)

    return f"{value[: max_length - 1].rstrip()}…"


def _normalize_incident_severity(severity: Any) -> str:
    """Normalize incident severity to a stable string for display/grouping."""
    if severity is None:
        return "unknown"

    if isinstance(severity, str):
        normalized = severity.strip()
        return normalized or "unknown"

    if isinstance(severity, list):
        for item in severity:
            normalized = _normalize_incident_severity(item)
            if normalized != "unknown":
                return normalized
        return "unknown"

    if isinstance(severity, dict):
        for key in ("name", "slug", "label", "value", "severity", "title"):
            value = severity.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()

        # Common nested payloads from related resources.
        for nested_key in ("attributes", "data"):
            nested_value = severity.get(nested_key)
            normalized = _normalize_incident_severity(nested_value)
            if normalized != "unknown":
                return normalized

        # Last-resort: pick first non-empty string in dict values.
        for value in severity.values():
            if isinstance(value, str) and value.strip():
                return value.strip()

        return "unknown"

    return str(severity)


def _shift_user_id(shift: dict[str, Any]) -> str | None:
    """Read both legacy user links and current user-assignee representations."""
    attrs = shift.get("attributes", {})
    rels = shift.get("relationships", {})
    user = rels.get("user", {}).get("data") or {}
    user_id = user.get("id") or attrs.get("user_id")
    if user_id is None:
        assignee = rels.get("assignee", {}).get("data") or {}
        if assignee.get("type") == "users":
            user_id = assignee.get("id")
    return str(user_id) if user_id is not None else None


class MCPErrorLike(Protocol):
    """Protocol for MCP error helper methods used by tool modules."""

    @staticmethod
    def tool_error(
        error_message: str,
        error_type: str = "execution_error",
        details: dict[str, Any] | None = None,
    ) -> JsonDict: ...

    @staticmethod
    def categorize_error(exception: Exception) -> tuple[str, str]: ...


def register_oncall_tools(
    mcp: Any,
    make_authenticated_request: MakeAuthenticatedRequest,
    mcp_error: MCPErrorLike,
    *,
    enable_oncall_health: bool = True,
    hosted: bool = False,
) -> None:
    """Register on-call analysis and scheduling tools on the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_oncall_shift_metrics(
        start_date: Annotated[
            str,
            Field(
                description="Start date for metrics (ISO 8601 format, e.g., '2025-10-01' or '2025-10-01T00:00:00Z')"
            ),
        ],
        end_date: Annotated[
            str,
            Field(
                description="End date for metrics (ISO 8601 format, e.g., '2025-10-31' or '2025-10-31T23:59:59Z')"
            ),
        ],
        user_ids: Annotated[
            str, Field(description="Comma-separated list of user IDs to filter by (optional)")
        ] = "",
        schedule_ids: Annotated[
            str, Field(description="Comma-separated list of schedule IDs to filter by (optional)")
        ] = "",
        team_ids: Annotated[
            str,
            Field(
                description="Comma-separated list of team IDs to filter by (requires querying schedules first)"
            ),
        ] = "",
        group_by: Annotated[
            str, Field(description="Group results by: 'user', 'schedule', 'team', or 'none'")
        ] = "user",
    ) -> dict:
        """
        📊 Get on-call workload metrics and shift statistics - ESSENTIAL for fairness and planning.

        WHEN TO USE:
        • Monthly/quarterly reviews of on-call distribution
        • Before adjusting schedules to ensure fair workload
        • For management reporting on on-call burden
        • When investigating potential on-call burnout

        Returns shift counts, total hours, and statistics grouped by user, schedule, or team.

        Examples:
        - Monthly report: start_date='2025-10-01', end_date='2025-10-31'
        - Specific user: start_date='2025-10-01', end_date='2025-10-31', user_ids='123,456'
        - Specific team: team_ids='team-1' (will query schedules for that team first)
        """
        try:
            from collections import defaultdict
            from datetime import datetime, timedelta

            date_error = _date_argument_error(
                {"start_date": start_date, "end_date": end_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(
                    f"Failed to get on-call shift metrics: {date_error}",
                    "validation_error",
                    details={"start_date": start_date, "end_date": end_date},
                )

            # Build query parameters
            params: dict[str, Any] = {
                "from": start_date,
                "to": end_date,
            }

            # Fetch all schedules and teams via the shared paginated, cached
            # helper. The previous direct call to /v1/schedules and /v1/teams
            # fetched only page 1, silently truncating to 100 records each —
            # which in workspaces with deeper history produced incomplete
            # team filtering and missing entries in the schedule→team map.
            _, schedules_map, teams_map = await _fetch_users_and_schedules_maps()
            all_schedules = list(schedules_map.values())

            # Build schedule -> team mapping
            schedule_to_team_map = {}
            for schedule in all_schedules:
                schedule_id = schedule.get("id")
                schedule_name = schedule.get("attributes", {}).get("name", "Unknown")
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])

                # Use the first owner group as the primary team
                if owner_group_ids:
                    team_id = owner_group_ids[0]
                    team_attrs = teams_map.get(team_id, {}).get("attributes", {})
                    team_name = team_attrs.get("name", "Unknown Team")
                    schedule_to_team_map[schedule_id] = {
                        "team_id": team_id,
                        "team_name": team_name,
                        "schedule_name": schedule_name,
                    }

            # Handle team filtering (requires multi-step query)
            target_schedule_ids = []
            if team_ids:
                team_id_list = [tid.strip() for tid in team_ids.split(",") if tid.strip()]

                # Filter schedules by team
                for schedule_id, team_info in schedule_to_team_map.items():
                    if str(team_info["team_id"]) in team_id_list:
                        target_schedule_ids.append(schedule_id)

            # Apply schedule filtering
            if schedule_ids:
                schedule_id_list = [sid.strip() for sid in schedule_ids.split(",") if sid.strip()]
                target_schedule_ids.extend(schedule_id_list)

            if target_schedule_ids:
                params["schedule_ids[]"] = target_schedule_ids

            # Apply user filtering
            if user_ids:
                user_id_list = [uid.strip() for uid in user_ids.split(",") if uid.strip()]
                params["user_ids[]"] = user_id_list

            # Shifts carry no on-call role of their own: Api::V1::ShiftSerializer
            # has only shift_override/user/assignee relationships, so a bare
            # `on_call_role` include is ignored. The role belongs to the user and
            # is sideloaded through the nested `user.on_call_role` include.
            params["include"] = "user,user.on_call_role"

            # Query shifts through the shared helper, which splits a range longer
            # than the endpoint accepts into windows and paginates each one. The
            # previous single request asked for the whole span at once, so a
            # report over more than the cap was refused outright rather than
            # assembled. `required` keeps an upstream failure an error: a metric
            # quietly computed from the pages that did arrive is indistinguishable
            # from a genuinely quiet period.
            fetch_report: dict[str, Any] = {}
            included: list[dict[str, Any]] = []

            def _collect_included(page_included: list[dict[str, Any]]) -> None:
                included.extend(page_included)

            shifts = await _fetch_all_pages(
                "/v1/shifts",
                asyncio.Semaphore(10),
                extra_params=params,
                on_included=_collect_included,
                max_pages=METRICS_MAX_PAGES_PER_WINDOW,
                required=True,
                report=fetch_report,
            )

            # Build lookup maps for included resources
            users_map: dict[str, dict[str, Any]] = {}
            on_call_roles_map: dict[str, dict[str, Any]] = {}
            for resource in included:
                if resource.get("type") == "users":
                    users_map[str(resource.get("id"))] = resource
                elif resource.get("type") == "on_call_roles":
                    on_call_roles_map[str(resource.get("id"))] = resource

            # Calculate metrics
            metrics: dict[str, dict[str, Any]] = defaultdict(
                lambda: {
                    "shift_count": 0,
                    "total_hours": 0.0,
                    "override_count": 0,
                    "regular_count": 0,
                    "primary_count": 0,
                    "secondary_count": 0,
                    "primary_hours": 0.0,
                    "secondary_hours": 0.0,
                    "unknown_role_count": 0,
                    "unique_days": set(),
                    "shifts": [],
                }
            )

            for shift in shifts:
                attrs = shift.get("attributes", {})
                relationships = shift.get("relationships", {})

                # Parse timestamps
                starts_at = attrs.get("starts_at")
                ends_at = attrs.get("ends_at")
                is_override = attrs.get("is_override", False)
                schedule_id = attrs.get("schedule_id")

                # Calculate shift duration in hours and track unique days
                duration_hours = 0.0
                shift_days = set()
                if starts_at and ends_at:
                    try:
                        start_dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                        end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                        duration_hours = (end_dt - start_dt).total_seconds() / 3600

                        # Track all unique calendar days this shift spans, in the
                        # offset the API sent. ends_at is exclusive, so a shift
                        # ending at 00:00 does not touch that day, and a shift
                        # with no duration touches none.
                        shift_start_date = start_dt.date()
                        shift_end_date = (end_dt - timedelta(microseconds=1)).date()
                        if end_dt <= start_dt:
                            shift_end_date = shift_start_date - timedelta(days=1)
                        while shift_start_date <= shift_end_date:
                            shift_days.add(shift_start_date)
                            shift_start_date += timedelta(days=1)
                    except (ValueError, AttributeError):
                        pass

                # Get user info
                user_rel = relationships.get("user", {}).get("data") or {}
                user_id = user_rel.get("id")
                user_name = "Unknown"
                user_email = ""

                user = users_map.get(str(user_id)) if user_id else None
                if user is not None:
                    user_attrs = user.get("attributes", {})
                    user_name = user_attrs.get("full_name") or user_attrs.get("email", "Unknown")
                    user_email = user_attrs.get("email", "")

                # Get on-call role info (primary vs secondary). This is the
                # user's on-call role in the team, read from the included user
                # (shifts themselves have no role relationship).
                user_rels = (user or {}).get("relationships", {})
                role_rel = user_rels.get("on_call_role", {}).get("data") or {}
                role_id = str(role_rel["id"]) if role_rel.get("id") else None
                role_name = "unknown"
                is_primary = False

                if role_id and role_id in on_call_roles_map:
                    role_attrs = on_call_roles_map[role_id].get("attributes", {})
                    role_name = role_attrs.get("name", "").lower()
                    # Typically primary roles contain "primary" and secondary contain "secondary"
                    # Common patterns: "Primary", "Secondary", "L1", "L2", etc.
                    is_primary = "primary" in role_name or role_name == "l1" or role_name == "p1"

                # Determine grouping key
                if group_by == "user":
                    key = f"{user_id}|{user_name}"
                elif group_by == "schedule":
                    schedule_info = schedule_to_team_map.get(schedule_id, {})
                    schedule_name = schedule_info.get("schedule_name", f"schedule_{schedule_id}")
                    key = f"{schedule_id}|{schedule_name}"
                elif group_by == "team":
                    team_info = schedule_to_team_map.get(schedule_id, {})
                    if team_info:
                        team_id = team_info["team_id"]
                        team_name = team_info["team_name"]
                        key = f"{team_id}|{team_name}"
                    else:
                        key = "unknown_team|Unknown Team"
                else:
                    key = "all"

                # Update metrics
                metrics[key]["shift_count"] += 1
                metrics[key]["total_hours"] += duration_hours

                if is_override:
                    metrics[key]["override_count"] += 1
                else:
                    metrics[key]["regular_count"] += 1

                # Track primary vs secondary
                if role_id:
                    if is_primary:
                        metrics[key]["primary_count"] += 1
                        metrics[key]["primary_hours"] += duration_hours
                    else:
                        metrics[key]["secondary_count"] += 1
                        metrics[key]["secondary_hours"] += duration_hours
                else:
                    metrics[key]["unknown_role_count"] += 1

                # Track unique days
                metrics[key]["unique_days"].update(shift_days)

                metrics[key]["shifts"].append(
                    {
                        "shift_id": shift.get("id"),
                        "starts_at": starts_at,
                        "ends_at": ends_at,
                        "duration_hours": round(duration_hours, 2),
                        "is_override": is_override,
                        "schedule_id": schedule_id,
                        "user_id": user_id,
                        "user_name": user_name,
                        "user_email": user_email,
                        "role_name": role_name,
                        "is_primary": is_primary,
                    }
                )

            # Format results
            results = []
            for key, data in metrics.items():
                if group_by == "user":
                    user_id, user_name = key.split("|", 1)
                    result = {
                        "user_id": user_id,
                        "user_name": user_name,
                        "shift_count": data["shift_count"],
                        "days_on_call": len(data["unique_days"]),
                        "total_hours": round(data["total_hours"], 2),
                        "regular_shifts": data["regular_count"],
                        "override_shifts": data["override_count"],
                        "primary_shifts": data["primary_count"],
                        "secondary_shifts": data["secondary_count"],
                        "primary_hours": round(data["primary_hours"], 2),
                        "secondary_hours": round(data["secondary_hours"], 2),
                        "unknown_role_shifts": data["unknown_role_count"],
                    }
                elif group_by == "schedule":
                    schedule_id, schedule_name = key.split("|", 1)
                    result = {
                        "schedule_id": schedule_id,
                        "schedule_name": schedule_name,
                        "shift_count": data["shift_count"],
                        "days_on_call": len(data["unique_days"]),
                        "total_hours": round(data["total_hours"], 2),
                        "regular_shifts": data["regular_count"],
                        "override_shifts": data["override_count"],
                        "primary_shifts": data["primary_count"],
                        "secondary_shifts": data["secondary_count"],
                        "primary_hours": round(data["primary_hours"], 2),
                        "secondary_hours": round(data["secondary_hours"], 2),
                        "unknown_role_shifts": data["unknown_role_count"],
                    }
                elif group_by == "team":
                    team_id, team_name = key.split("|", 1)
                    result = {
                        "team_id": team_id,
                        "team_name": team_name,
                        "shift_count": data["shift_count"],
                        "days_on_call": len(data["unique_days"]),
                        "total_hours": round(data["total_hours"], 2),
                        "regular_shifts": data["regular_count"],
                        "override_shifts": data["override_count"],
                        "primary_shifts": data["primary_count"],
                        "secondary_shifts": data["secondary_count"],
                        "primary_hours": round(data["primary_hours"], 2),
                        "secondary_hours": round(data["secondary_hours"], 2),
                        "unknown_role_shifts": data["unknown_role_count"],
                    }
                else:
                    result = {
                        "group_key": key,
                        "shift_count": data["shift_count"],
                        "days_on_call": len(data["unique_days"]),
                        "total_hours": round(data["total_hours"], 2),
                        "regular_shifts": data["regular_count"],
                        "override_shifts": data["override_count"],
                        "primary_shifts": data["primary_count"],
                        "secondary_shifts": data["secondary_count"],
                        "primary_hours": round(data["primary_hours"], 2),
                        "secondary_hours": round(data["secondary_hours"], 2),
                        "unknown_role_shifts": data["unknown_role_count"],
                    }

                results.append(result)

            # Sort by shift count descending
            results.sort(key=lambda x: x["shift_count"], reverse=True)

            # Anything that makes these numbers cover less than the range asked
            # for. Present only when it applies, so a plain report is unchanged
            # and any of these keys is a real signal that the totals are partial.
            fetch_meta: dict[str, Any] = {}
            if fetch_report.get("windows"):
                fetch_meta["upstream_windows"] = fetch_report["windows"]
            if fetch_report.get("truncated"):
                fetch_meta["truncated"] = True
                fetch_meta["truncation_note"] = (
                    "These totals cover only part of the range: more shifts exist "
                    f"upstream than this query fetched ({_pages_fetched_phrase(fetch_report)}). "
                    "Narrow the range, or filter by schedule_ids, team_ids or user_ids."
                )
            horizon_note = _shifts_future_horizon_note(end_date)
            if horizon_note:
                fetch_meta["future_horizon_note"] = horizon_note

            return {
                "period": {"start_date": start_date, "end_date": end_date},
                "total_shifts": len(shifts),
                "grouped_by": group_by,
                "metrics": results,
                "summary": {
                    "total_hours": round(sum(m["total_hours"] for m in results), 2),
                    "total_regular_shifts": sum(m["regular_shifts"] for m in results),
                    "total_override_shifts": sum(m["override_shifts"] for m in results),
                    "unique_people": len(results) if group_by == "user" else None,
                },
                **({"meta": fetch_meta} if fetch_meta else {}),
            }

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get on-call shift metrics: {error_message}",
                error_type,
                details={
                    "params": {"start_date": start_date, "end_date": end_date},
                    "exception_type": type(e).__name__,
                    "exception_str": str(e),
                    "traceback": traceback.format_exc(),
                },
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_oncall_handoff_summary(
        team_ids: Annotated[
            str,
            Field(description="Comma-separated list of team IDs to filter schedules (optional)"),
        ] = "",
        schedule_ids: Annotated[
            str, Field(description="Comma-separated list of schedule IDs (optional)")
        ] = "",
        timezone: Annotated[
            str,
            Field(
                description="IANA timezone for display and filtering (e.g., 'America/Los_Angeles', 'Europe/London', 'Asia/Tokyo'). Defaults to UTC."
            ),
        ] = "UTC",
        filter_by_region: Annotated[
            bool,
            Field(
                description="If True, only show on-call for people whose shifts are during business hours (9am-5pm) in the specified timezone. Defaults to False."
            ),
        ] = False,
        include_incidents: Annotated[
            bool,
            Field(
                description="If True, fetch incidents for each shift (slower). If False, only show on-call info (faster). Defaults to False for better performance."
            ),
        ] = False,
    ) -> dict:
        """
        Get current on-call handoff summary. Shows who's currently on-call and who's next.
        Optionally fetch incidents (set include_incidents=True, but slower).
        Each responder's `role` is their On-Call role (e.g. Responder, Admin);
        shifts themselves carry no role.

        Use filter_by_region=True with a timezone to see only people on-call
        during business hours in that region (e.g., timezone='Asia/Tokyo', filter_by_region=True
        shows only APAC on-call during APAC business hours).

        Useful for:
        - Quick on-call status checks
        - Daily handoff meetings
        - Regional on-call status (APAC, EU, Americas)
        - Team coordination across timezones
        """
        try:
            from datetime import datetime, timedelta
            from zoneinfo import ZoneInfo

            # Validate and set timezone
            try:
                tz = ZoneInfo(timezone)
            except Exception:
                tz = ZoneInfo("UTC")  # Fallback to UTC if invalid timezone

            now = datetime.now(tz)

            def convert_to_timezone(iso_string: str) -> str:
                """Convert ISO timestamp to target timezone."""
                if not iso_string:
                    return iso_string
                try:
                    dt = datetime.fromisoformat(iso_string.replace("Z", "+00:00"))
                    dt_converted = dt.astimezone(tz)
                    return dt_converted.isoformat()
                except (ValueError, AttributeError):
                    return iso_string  # Return original if conversion fails

            # Fetch schedules with team info. Page 1 first to learn total_pages,
            # then parallel-fetch any remaining pages with a small concurrency cap
            # to avoid hammering the upstream API.
            # Shifts are fetched per target schedule, so an unfiltered summary
            # stops at 500 schedules; a team or schedule filter narrows the
            # shift fetches and can afford a longer listing.
            narrowed = bool(team_ids.strip() or schedule_ids.strip())
            max_pages = 20 if narrowed else 5
            request_semaphore = asyncio.Semaphore(10)

            first_response = await make_authenticated_request(
                "GET", "/v1/schedules", params={"page[size]": 100, "page[number]": 1}
            )
            if not first_response:
                return mcp_error.tool_error(
                    "Failed to fetch schedules - no response from API", "execution_error"
                )
            if first_response.status_code != 200:
                return mcp_error.tool_error(
                    f"Failed to fetch schedules - API returned status {first_response.status_code}",
                    "execution_error",
                    details={"status_code": first_response.status_code},
                )

            first_data = first_response.json()
            all_schedules = list(first_data.get("data", []))
            total_pages = int(first_data.get("meta", {}).get("total_pages", 1))
            if total_pages > max_pages:
                total_count = first_data.get("meta", {}).get("total_count")
                found = (
                    f"{total_count} schedules"
                    if total_count
                    else f"{total_pages} pages of schedules"
                )
                remedy = (
                    # The cap counts the whole organization, so a narrower
                    # filter cannot help; list_shifts reads schedules by ID.
                    "Use list_shifts with schedule_ids instead."
                    if narrowed
                    else "Pass team_ids or schedule_ids to narrow the summary."
                )
                return mcp_error.tool_error(
                    f"This organization has {found}, more than the {max_pages * 100} the "
                    f"handoff summary reads{' with a filter' if narrowed else ''}. {remedy}",
                    "validation_error",
                )

            if total_pages > 1:

                async def _fetch_schedule_page(page_number: int) -> list[dict] | None:
                    async with request_semaphore:
                        page_response = await make_authenticated_request(
                            "GET",
                            "/v1/schedules",
                            params={"page[size]": 100, "page[number]": page_number},
                        )
                    # None, not [], so a failed page is distinguishable from a
                    # page that genuinely held no schedules.
                    if not page_response or page_response.status_code != 200:
                        return None
                    return list(page_response.json().get("data", []))

                rest_pages = await asyncio.gather(
                    *(_fetch_schedule_page(p) for p in range(2, total_pages + 1)),
                    return_exceptions=True,
                )
                failed_schedule_pages = 0
                for page_schedules in rest_pages:
                    if isinstance(page_schedules, BaseException) or page_schedules is None:
                        failed_schedule_pages += 1
                        continue
                    all_schedules.extend(page_schedules)
                if failed_schedule_pages:
                    # These schedules are the answer, not enrichment: dropping a
                    # page silently omits whole schedules from the handoff, and
                    # the caller reads the result as the full picture.
                    return mcp_error.tool_error(
                        f"{failed_schedule_pages} of {total_pages - 1} schedule pages "
                        "failed to load. The handoff summary would silently omit those "
                        "schedules, so the query is failed instead.",
                        "execution_error",
                    )

            # Build team mapping
            team_ids_set = set()
            for schedule in all_schedules:
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])
                team_ids_set.update(owner_group_ids)

            teams_map = {}
            if team_ids_set:
                teams_response = await make_authenticated_request(
                    "GET", "/v1/teams", params={"page[size]": 100}
                )
                if teams_response and teams_response.status_code == 200:
                    teams_data = teams_response.json()
                    for team in teams_data.get("data", []):
                        teams_map[team.get("id")] = team

            # Filter schedules
            target_schedules = []
            team_filter = (
                [tid.strip() for tid in team_ids.split(",") if tid.strip()] if team_ids else []
            )
            schedule_filter = (
                [sid.strip() for sid in schedule_ids.split(",") if sid.strip()]
                if schedule_ids
                else []
            )

            for schedule in all_schedules:
                schedule_id = schedule.get("id")
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])

                # Apply filters
                if schedule_filter and schedule_id not in schedule_filter:
                    continue
                if team_filter and not any(str(tgid) in team_filter for tgid in owner_group_ids):
                    continue

                target_schedules.append(schedule)

            # Fetch shifts for all target schedules in parallel (capped by
            # request_semaphore). Was: N sequential awaits, the dominant
            # cost in this tool's p95 latency.
            async def _fetch_shifts_for_schedule(schedule_id: str):
                return await _fetch_schedule_shift_window(
                    schedule_id,
                    now.isoformat(),
                    (now + timedelta(days=7)).isoformat(),
                    request_semaphore,
                )

            shift_responses = await asyncio.gather(
                *(_fetch_shifts_for_schedule(s.get("id")) for s in target_schedules),
            )
            # Calculated shifts can start at the API's current time, a few
            # milliseconds after the query began. Evaluate against the read time.
            now = datetime.now(tz)

            handoff_data = []
            for schedule, shifts_response in zip(target_schedules, shift_responses, strict=True):
                schedule_id = schedule.get("id")
                schedule_attrs = schedule.get("attributes", {})
                schedule_name = schedule_attrs.get("name", "Unknown Schedule")
                owner_group_ids = schedule_attrs.get("owner_group_ids", [])

                # Get team info
                team_name = "No Team"
                if owner_group_ids:
                    team_id = owner_group_ids[0]
                    team_attrs = teams_map.get(team_id, {}).get("attributes", {})
                    team_name = team_attrs.get("name", "Unknown Team")

                shifts_data = shifts_response
                shifts = shifts_data.get("data", [])
                included = shifts_data.get("included", [])

                # Build user and role maps. Shifts carry no role of their own
                # (Api::V1::ShiftSerializer has only shift_override/user/assignee);
                # the on-call role belongs to the user and is sideloaded through
                # the nested `user.on_call_role` include.
                users_map: dict[str, dict[str, Any]] = {}
                roles_map: dict[str, dict[str, Any]] = {}
                for resource in included:
                    if resource.get("type") == "users":
                        users_map[str(resource.get("id"))] = resource
                    elif resource.get("type") == "on_call_roles":
                        roles_map[str(resource.get("id"))] = resource

                def _responder_labels(
                    user_id: str | None,
                    users_map: dict[str, dict[str, Any]] = users_map,
                    roles_map: dict[str, dict[str, Any]] = roles_map,
                ) -> tuple[str, str]:
                    user = users_map.get(user_id) if user_id else None
                    if user is None:
                        return "Unknown", "Unknown Role"
                    user_attrs = user.get("attributes", {})
                    user_name = user_attrs.get("full_name") or user_attrs.get("email", "Unknown")
                    role_ref = (
                        user.get("relationships", {}).get("on_call_role", {}).get("data") or {}
                    )
                    role = roles_map.get(str(role_ref.get("id"))) if role_ref.get("id") else None
                    role_name = (
                        role.get("attributes", {}).get("name", "Unknown Role")
                        if role
                        else "Unknown Role"
                    )
                    return user_name, role_name

                # Find current and next shifts
                current_shift = None
                next_shift = None

                for shift in sorted(
                    shifts, key=lambda s: s.get("attributes", {}).get("starts_at", "")
                ):
                    if _shift_user_id(shift) is None:
                        continue  # A coverage gap is not an on-call responder.
                    attrs = shift.get("attributes", {})
                    starts_at_str = attrs.get("starts_at")
                    ends_at_str = attrs.get("ends_at")

                    if not starts_at_str or not ends_at_str:
                        continue

                    try:
                        starts_at = datetime.fromisoformat(starts_at_str.replace("Z", "+00:00"))
                        ends_at = datetime.fromisoformat(ends_at_str.replace("Z", "+00:00"))

                        # Current shift: ongoing now
                        if starts_at <= now < ends_at:
                            current_shift = shift
                        # Next shift: starts after now and no current shift found yet
                        elif starts_at > now and not next_shift:
                            next_shift = shift

                    except (ValueError, AttributeError):
                        continue

                # Build response for this schedule
                schedule_info = {
                    "schedule_id": schedule_id,
                    "schedule_name": schedule_name,
                    "team_name": team_name,
                    "current_oncall": None,
                    "next_oncall": None,
                }

                if current_shift:
                    current_attrs = current_shift.get("attributes", {})
                    user_id = _shift_user_id(current_shift)

                    user_name, role_name = _responder_labels(user_id)

                    schedule_info["current_oncall"] = {
                        "user_name": user_name,
                        "user_id": user_id,
                        "role": role_name,
                        "starts_at": convert_to_timezone(current_attrs.get("starts_at")),
                        "ends_at": convert_to_timezone(current_attrs.get("ends_at")),
                        "is_override": current_attrs.get("is_override", False),
                    }

                if next_shift:
                    next_attrs = next_shift.get("attributes", {})
                    user_id = _shift_user_id(next_shift)

                    user_name, role_name = _responder_labels(user_id)

                    schedule_info["next_oncall"] = {
                        "user_name": user_name,
                        "user_id": user_id,
                        "role": role_name,
                        "starts_at": convert_to_timezone(next_attrs.get("starts_at")),
                        "ends_at": convert_to_timezone(next_attrs.get("ends_at")),
                        "is_override": next_attrs.get("is_override", False),
                    }

                handoff_data.append(schedule_info)

            # Filter by region if requested
            if filter_by_region:
                # Define business hours (9am-5pm) in the target timezone
                business_start_hour = 9
                business_end_hour = 17

                # Create datetime objects for today's business hours in target timezone
                today_business_start = now.replace(
                    hour=business_start_hour, minute=0, second=0, microsecond=0
                )
                today_business_end = now.replace(
                    hour=business_end_hour, minute=0, second=0, microsecond=0
                )

                # Filter schedules where current shift overlaps with business hours
                filtered_data = []
                for schedule_info in handoff_data:
                    current_oncall = schedule_info.get("current_oncall")
                    if current_oncall:
                        # Parse shift times (already in target timezone)
                        shift_start_str = current_oncall.get("starts_at")
                        shift_end_str = current_oncall.get("ends_at")

                        if shift_start_str and shift_end_str:
                            try:
                                shift_start = datetime.fromisoformat(
                                    shift_start_str.replace("Z", "+00:00")
                                )
                                shift_end = datetime.fromisoformat(
                                    shift_end_str.replace("Z", "+00:00")
                                )

                                # Check if shift overlaps with today's business hours
                                # Shift overlaps if: shift_start < business_end AND shift_end > business_start
                                if (
                                    shift_start < today_business_end
                                    and shift_end > today_business_start
                                ):
                                    filtered_data.append(schedule_info)
                            except (ValueError, AttributeError):
                                # Skip if we can't parse times
                                continue

                handoff_data = filtered_data

            # Fetch incidents for each current shift in parallel when requested.
            if include_incidents:

                async def _fetch_shift_incidents_for(schedule_info: dict):
                    current_oncall = schedule_info.get("current_oncall")
                    if not current_oncall:
                        return None
                    async with request_semaphore:
                        return await _fetch_shift_incidents_internal(
                            start_time=current_oncall["starts_at"],
                            end_time=current_oncall["ends_at"],
                            schedule_ids="",
                            severity="",
                            status="",
                            tags="",
                            include_preexisting_active=True,
                            max_incidents=25,
                        )

                incidents_results = await asyncio.gather(
                    *(_fetch_shift_incidents_for(s) for s in handoff_data),
                    return_exceptions=True,
                )

                for schedule_info, incidents_result in zip(
                    handoff_data, incidents_results, strict=True
                ):
                    if isinstance(incidents_result, BaseException) or incidents_result is None:
                        schedule_info["shift_incidents"] = None
                    elif incidents_result.get("success"):
                        schedule_info["shift_incidents"] = incidents_result
                    else:
                        schedule_info["shift_incidents"] = None
            else:
                # Skip incident fetching for better performance
                for schedule_info in handoff_data:
                    schedule_info["shift_incidents"] = None

            return {
                "success": True,
                "timestamp": now.isoformat(),
                "timezone": timezone,
                "schedules": handoff_data,
                "summary": {
                    "total_schedules": len(handoff_data),
                    "schedules_with_current_oncall": sum(
                        1 for s in handoff_data if s["current_oncall"]
                    ),
                    "schedules_with_next_oncall": sum(1 for s in handoff_data if s["next_oncall"]),
                    "total_incidents": sum(
                        s.get("shift_incidents", {}).get("summary", {}).get("total_incidents", 0)
                        for s in handoff_data
                        if s.get("shift_incidents")
                    ),
                },
            }

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get on-call handoff summary: {error_message}",
                error_type,
                details={
                    "exception_type": type(e).__name__,
                    "exception_str": str(e),
                    "traceback": traceback.format_exc(),
                },
            )

    async def _fetch_shift_incidents_internal(
        start_time: str,
        end_time: str,
        schedule_ids: str = "",
        severity: str = "",
        status: str = "",
        tags: str = "",
        *,
        include_preexisting_active: bool = False,
        max_incidents: int | None = None,
    ) -> dict:
        """Internal helper to fetch incidents - used by both get_shift_incidents and get_oncall_handoff_summary."""
        try:
            from datetime import datetime

            # Build query parameters
            # Fetch incidents that:
            # 1. Were created during the shift (created_at in range)
            # 2. OR are currently active/unresolved (started but not resolved yet)
            params = {
                "page[size]": 100,
                "sort": "-created_at",
                "fields[incidents]": SHIFT_INCIDENT_QUERY_FIELDS,
            }

            # Fetch incidents that started before the shift ended, then use
            # in-memory filtering to keep incidents that were created, started,
            # or resolved during the shift. We cannot safely apply a lower
            # started_at bound here without dropping incidents that began
            # before the shift and resolved during it.
            params["filter[started_at][lte]"] = end_time  # Started before shift ended

            # The API's severity filter matches a tenant's slug (e.g. sev0),
            # not its level (critical). Resolve the advertised level/name/ID
            # against configured severities and pass the actual IDs.
            if severity:
                severity_report: dict[str, Any] = {}
                severities = await _fetch_all_pages(
                    "/v1/severities",
                    asyncio.Semaphore(10),
                    required=True,
                    report=severity_report,
                )
                if severity_report.get("truncated"):
                    raise RootlyAPIError("Severity lookup was truncated; narrow the query")
                requested = severity.strip().casefold()
                matches = [
                    item["id"]
                    for item in severities
                    if item.get("id")
                    and any(
                        value is not None and str(value).strip().casefold() == requested
                        for value in (
                            item["id"],
                            *(
                                item.get("attributes", {}).get(key)
                                for key in ("name", "slug", "severity")
                            ),
                        )
                    )
                ]
                if not matches:
                    return mcp_error.tool_error(
                        "Unknown severity. Use a configured severity name, slug, ID, "
                        "or level from list_severities.",
                        "validation_error",
                    )
                key = "filter[severity_id]" if len(matches) == 1 else "filter[severity_id][in]"
                params[key] = ",".join(matches)

            # Add status filter if provided
            if status:
                params["filter[status]"] = status.lower()

            # `tags` is accepted for compatibility only. Rootly incidents have no
            # tags: the closest concept is key:value labels, and GET /v1/incidents
            # permits no tags filter (Api::V1::IncidentsController#filter_params),
            # so strong params silently dropped the `filter[tags][]` this used to
            # send and the argument never narrowed anything. Say so instead.
            warnings: list[str] = []
            if any(t.strip() for t in tags.split(",")):
                warnings.append(UNSUPPORTED_TAGS_WARNING)
            # Same for `schedule_ids`: this query reads only /v1/incidents, and
            # an incident has no schedule to filter on -- the incidents API
            # permits no schedule filter (IncidentsController#filter_params) and
            # Api::V1::IncidentSerializer has no schedule relationship. Scoping
            # by the owning teams' filter[team_ids] would be a guess (it drops
            # every incident not tagged with those teams), so the argument is
            # reported as ignored rather than quietly reinterpreted.
            if any(sid.strip() for sid in schedule_ids.split(",")):
                warnings.append(UNSUPPORTED_SCHEDULE_IDS_WARNING)

            # Query incidents with pagination
            all_incidents = []
            page = 1
            max_pages = 10  # Safety limit to prevent infinite loops

            while page <= max_pages:
                params["page[number]"] = page
                incidents_response = await make_authenticated_request(
                    "GET", "/v1/incidents", params=params
                )

                if not incidents_response:
                    return mcp_error.tool_error(
                        "Failed to fetch incidents - no response from API", "execution_error"
                    )

                if incidents_response.status_code != 200:
                    return mcp_error.tool_error(
                        f"Failed to fetch incidents - API returned status {incidents_response.status_code}",
                        "execution_error",
                        details={
                            "status_code": incidents_response.status_code,
                            "time_range": f"{start_time} to {end_time}",
                        },
                    )

                incidents_data = incidents_response.json()
                page_incidents = incidents_data.get("data", [])

                if not page_incidents:
                    break  # No more data

                all_incidents.extend(page_incidents)

                # Check if there are more pages
                meta = incidents_data.get("meta", {})
                total_pages = meta.get("total_pages", 1)

                if page >= total_pages:
                    break  # Reached the last page

                page += 1

            # Filter incidents to include:
            # 1. Created during shift (created_at between start_time and end_time)
            # 2. Currently active (started but not resolved, regardless of when created)
            shift_start_dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            shift_end_dt = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
            now_dt = datetime.now(UTC)

            # Format incidents for handoff summary
            incidents_summary = []
            for incident in all_incidents:
                incident_id = incident.get("id")
                attrs = incident.get("attributes", {})

                # Check if incident is relevant to this shift
                created_at = attrs.get("created_at")
                started_at = attrs.get("started_at")
                resolved_at = attrs.get("resolved_at")

                # Parse timestamps
                try:
                    created_dt = (
                        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                        if created_at
                        else None
                    )
                    started_dt = (
                        datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                        if started_at
                        else None
                    )
                    resolved_dt = (
                        datetime.fromisoformat(resolved_at.replace("Z", "+00:00"))
                        if resolved_at
                        else None
                    )
                except (ValueError, AttributeError):
                    continue  # Skip if we can't parse dates

                # Include incident if:
                # 1. Created during shift
                # 2. Started during shift
                # 3. Resolved during shift
                # 4. Currently active (not resolved and started before now)
                include_incident = False

                if created_dt and shift_start_dt <= created_dt <= shift_end_dt:
                    include_incident = True  # Created during shift

                if started_dt and shift_start_dt <= started_dt <= shift_end_dt:
                    include_incident = True  # Started during shift

                if resolved_dt and shift_start_dt <= resolved_dt <= shift_end_dt:
                    include_incident = True  # Resolved during shift

                if (
                    include_preexisting_active
                    and not resolved_dt
                    and started_dt
                    and started_dt <= now_dt
                ):
                    include_incident = True  # Currently active

                if not include_incident:
                    continue

                # Calculate duration if resolved
                duration_minutes = None
                if started_dt and resolved_dt:
                    duration_minutes = int((resolved_dt - started_dt).total_seconds() / 60)

                # Build narrative summary
                narrative_parts = []

                # What happened
                title = attrs.get("title", "Untitled Incident")
                severity = _normalize_incident_severity(attrs.get("severity"))
                summary_text = _truncate_text(attrs.get("summary"))
                mitigation_text = _truncate_text(attrs.get("mitigation_message"))
                narrative_parts.append(f"[{severity.upper()}] {title}")

                # When and duration
                if started_at:
                    narrative_parts.append(f"Started at {started_at}")
                if resolved_at:
                    narrative_parts.append(f"Resolved at {resolved_at}")
                    if duration_minutes:
                        narrative_parts.append(f"Duration: {duration_minutes} minutes")
                elif attrs.get("status"):
                    narrative_parts.append(f"Status: {attrs.get('status')}")

                # What was the issue
                if summary_text:
                    narrative_parts.append(f"Details: {summary_text}")

                # Resolution (if available)
                if mitigation_text:
                    narrative_parts.append(f"Resolution: {mitigation_text}")

                narrative = _truncate_text(" | ".join(narrative_parts), max_length=400)

                incidents_summary.append(
                    {
                        "incident_id": incident_id,
                        "title": attrs.get("title", "Untitled Incident"),
                        "severity": severity,
                        "status": attrs.get("status"),
                        "started_at": started_at,
                        "resolved_at": resolved_at,
                        "duration_minutes": duration_minutes,
                        "summary": summary_text,
                        "mitigation": mitigation_text,
                        "narrative": narrative,
                        "incident_url": attrs.get("url"),
                    }
                )

            # Group by severity
            by_severity: dict[str, list[dict[str, Any]]] = {}
            for inc in incidents_summary:
                sev = inc["severity"] or "unknown"
                if sev not in by_severity:
                    by_severity[sev] = []
                by_severity[sev].append(inc)

            # Calculate statistics
            total_incidents = len(incidents_summary)
            resolved_count = sum(1 for inc in incidents_summary if inc["resolved_at"])
            ongoing_count = total_incidents - resolved_count

            avg_resolution_time = None
            durations = [
                inc["duration_minutes"] for inc in incidents_summary if inc["duration_minutes"]
            ]
            if durations:
                avg_resolution_time = int(sum(durations) / len(durations))

            returned_incidents = incidents_summary
            truncated_count = 0
            if max_incidents is not None and total_incidents > max_incidents:
                returned_incidents = incidents_summary[:max_incidents]
                truncated_count = total_incidents - max_incidents

            result: dict[str, Any] = {
                "success": True,
                "period": {"start_time": start_time, "end_time": end_time},
                "summary": {
                    "total_incidents": total_incidents,
                    "resolved": resolved_count,
                    "ongoing": ongoing_count,
                    "average_resolution_minutes": avg_resolution_time,
                    "by_severity": {k: len(v) for k, v in by_severity.items()},
                },
                "incidents": returned_incidents,
                "returned_incidents": len(returned_incidents),
                "truncated_incidents": truncated_count,
                "results_truncated": truncated_count > 0,
            }
            if warnings:
                result["warnings"] = warnings
            return result

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get shift incidents: {error_message}",
                error_type,
                details={
                    "params": {"start_time": start_time, "end_time": end_time},
                    "exception_type": type(e).__name__,
                    "exception_str": str(e),
                    "traceback": traceback.format_exc(),
                },
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_shift_incidents(
        start_time: Annotated[
            str,
            Field(
                description="Start time for incident search (ISO 8601 format, e.g., '2025-10-01T00:00:00Z')"
            ),
        ],
        end_time: Annotated[
            str,
            Field(
                description="End time for incident search (ISO 8601 format, e.g., '2025-10-01T23:59:59Z')"
            ),
        ],
        schedule_ids: Annotated[
            str,
            Field(
                description=(
                    "Deprecated and ignored: Rootly incidents are not linked to on-call "
                    "schedules, so this does not filter anything (a `warnings` entry is "
                    "returned when it is set). Results cover every incident in the time "
                    "range."
                )
            ),
        ] = "",
        severity: Annotated[
            str,
            Field(
                description="Filter by configured severity name, slug, ID, or level (critical, high, medium, low)"
            ),
        ] = "",
        status: Annotated[
            str,
            Field(
                description="Filter by status: 'started', 'detected', 'acknowledged', 'investigating', 'identified', 'monitoring', 'resolved', 'cancelled' (optional)"
            ),
        ] = "",
        tags: Annotated[
            str,
            Field(
                description=(
                    "Deprecated and ignored: Rootly incidents have no tags, so this does "
                    "not filter anything (a `warnings` entry is returned when it is set). "
                    "Incidents carry key:value labels instead (filter[labels] on the "
                    "incidents API)."
                )
            ),
        ] = "",
    ) -> dict:
        """
        Get incidents and alerts that occurred during a specific shift or time period.

        Useful for:
        - Shift handoff summaries showing what happened during the shift
        - Post-shift debriefs and reporting
        - Incident analysis by time period
        - Understanding team workload during specific shifts

        Returns incident details including severity, status, duration, and basic summary.
        """
        return await _fetch_shift_incidents_internal(
            start_time,
            end_time,
            schedule_ids,
            severity,
            status,
            tags,
            include_preexisting_active=False,
            max_incidents=DEFAULT_MAX_SHIFT_INCIDENT_RESULTS,
        )

    # Lookup maps (users, schedules, teams), cached for 5 minutes per caller.
    # Each entry also records whether its schedules listing is the whole set.
    # The lookup is bounded by a page budget and best-effort about failures,
    # so a short map has two very different meanings. Anyone turning "not in
    # the map" into a statement about the workspace -- rather than into a
    # display name -- has to know which one they are holding.
    _LOOKUP_MAPS_TTL_SECONDS = 300
    _LOOKUP_MAPS_MAX_ENTRIES = 256
    _lookup_maps_cache: dict[str, dict[str, Any]] = {}
    # One lock per cache key, so a cold lookup only waits on the same key.
    _lookup_maps_locks: dict[str, asyncio.Lock] = {}

    def _lookup_cache_key() -> str | None:
        """Cache key for the caller's credentials, or None to skip the cache."""
        if not hosted:
            return "local"
        try:
            from fastmcp.server.dependencies import get_http_headers

            headers = transport._normalize_headers(get_http_headers())
        except Exception:
            headers = {}
        auth_header = headers.get("authorization", "") or transport._session_auth_token.get("")
        token = auth_header.strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            return None
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def _fetch_schedule_shift_window(
        schedule_id: str,
        start: str | None,
        end: str | None,
        semaphore: asyncio.Semaphore,
        *,
        clip_to_window: bool = False,
        # Honoured upstream (see SPEC_GAPS in tests/unit/test_request_contract.py).
        # `on_call_role` is a user relationship, not a shift one, so it is
        # reached through `user.` -- a bare `on_call_role` is ignored.
        include: str | None = "user,assignee,user.on_call_role",
    ) -> dict[str, Any]:
        """Derive overlapping shifts, including ones that began before the window.

        The global /shifts endpoint on older API versions selects shifts by
        start time. Per-schedule calculation covers overlaps and future shifts.
        This endpoint is unpaginated -- it declares only ``from``/``to`` and
        returns the whole window in one response -- so each window is exactly
        one request with no ``page[...]`` keys. A range beyond the endpoint's
        30-day cap is split into consecutive windows.

        A missing or empty bound is omitted rather than sent as ``from=``.
        ``include`` is the sideload list; ``None`` sends none. The result's
        ``windows`` is how many upstream ranges were queried.

        A transient failure (no response, 5xx, transport error) is retried
        once; a 4xx is not. Any request still failing raises, so a partial or
        failed fetch is never returned as "no shifts".
        """
        path = f"/v1/schedules/{schedule_id}/shifts"
        # Every */shifts path has a cap; read it from the transport constants
        # so the split cannot drift from the validation that enforces it.
        limit_days = cast(int, _shift_window_limit_days(path))
        windows = _split_date_windows(start, end, limit_days)
        bounds: list[tuple[str | None, str | None]] = [
            (a.isoformat(), b.isoformat()) for a, b in windows
        ] or [(start, end)]
        data: list[dict[str, Any]] = []
        included: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()

        async def _fetch_bound(window_start: str | None, window_end: str | None) -> Any:
            params: dict[str, Any] = {}
            if window_start:
                params["from"] = window_start
            if window_end:
                params["to"] = window_end
            if include:
                params["include"] = include
            response = None
            for attempt in (1, 2):
                try:
                    async with semaphore:
                        response = await make_authenticated_request("GET", path, params=params)
                except httpx2.TransportError:
                    if attempt == 2:
                        raise
                    continue
                status = getattr(response, "status_code", None)
                if status is not None and status < 500:
                    break
            status = getattr(response, "status_code", None)
            if response is None or status != 200:
                raise RootlyAPIError(
                    f"Could not load shifts for schedule {schedule_id}"
                    + (f" (status {status})" if status else " (no response)")
                )
            return response.json()

        # Windows are independent, so fetch them concurrently; the caller's
        # semaphore bounds how many are in flight. gather() keeps results in
        # window order, so merging and de-duplication below are unaffected,
        # and any window failing fails the whole fetch.
        payloads = await asyncio.gather(*(_fetch_bound(a, b) for a, b in bounds))
        for (window_start, window_end), payload in zip(bounds, payloads, strict=True):
            for shift in payload.get("data", []):
                attrs = shift.get("attributes", {})
                if clip_to_window:
                    shift_start = _parse_iso_datetime(attrs.get("starts_at"))
                    shift_end = _parse_iso_datetime(attrs.get("ends_at"))
                    bound_start = _parse_iso_datetime(window_start)
                    bound_end = _parse_iso_datetime(window_end)
                    if (
                        shift_start is None
                        or shift_end is None
                        or bound_start is None
                        or bound_end is None
                    ):
                        raise RootlyAPIError(
                            "A shift has invalid timestamps; availability cannot be determined"
                        )
                    overlap_start = max(shift_start, bound_start)
                    overlap_end = min(shift_end, bound_end)
                    if overlap_end <= overlap_start:
                        continue
                    # Each query window contributes only its own hours, even
                    # when the API returns the full spanning shift every time.
                    attrs = {
                        **attrs,
                        "starts_at": overlap_start.isoformat(),
                        "ends_at": overlap_end.isoformat(),
                    }
                    shift = {**shift, "attributes": attrs}
                key = (shift.get("id"), attrs.get("starts_at"), attrs.get("ends_at"))
                if key not in seen:
                    seen.add(key)
                    data.append(shift)
            included.extend(payload.get("included", []))
        if clip_to_window and len(bounds) > 1:
            # Window boundaries are an API detail, not additional shifts.
            # Join contiguous segments only when the upstream shift and
            # assignee identities match; distinct rotations remain distinct.
            merged: list[dict[str, Any]] = []
            previous_by_identity: dict[tuple[Any, ...], dict[str, Any]] = {}
            for shift in sorted(data, key=lambda item: item["attributes"]["starts_at"]):
                attrs = shift["attributes"]
                identity = (
                    shift.get("id"),
                    _shift_user_id(shift),
                    attrs.get("rotation_id"),
                    attrs.get("is_override"),
                    attrs.get("is_shadow"),
                )
                previous = previous_by_identity.get(identity)
                if (
                    shift.get("id") is not None
                    and previous is not None
                    and previous["attributes"]["ends_at"] == attrs["starts_at"]
                ):
                    previous["attributes"]["ends_at"] = attrs["ends_at"]
                else:
                    merged.append(shift)
                    previous_by_identity[identity] = shift
            data = merged
        return {"data": data, "included": included, "windows": len(bounds)}

    async def _fetch_all_pages(
        path: str,
        semaphore: asyncio.Semaphore,
        *,
        extra_params: dict[str, Any] | None = None,
        on_included: Callable[[list[dict[str, Any]]], None] | None = None,
        max_pages: int = 10,
        required: bool = False,
        report: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch a paginated JSON:API resource, splitting over-long shift ranges.

        ``required`` makes a failed first page raise instead of returning an
        empty list. Enrichment lookups leave it off -- a missing user map only
        costs a display name -- but any fetch whose result *is* the answer must
        set it, or an upstream failure is indistinguishable from "no results".

        ``report`` is an optional dict this fills in with ``windows`` (how many
        upstream ranges the query was split into) and ``truncated`` (whether
        ``max_pages`` cut a window short), so callers can surface both instead
        of quietly returning a partial answer.

        The shift endpoints reject a ``from``/``to`` span beyond their cap, so a
        longer range is split into consecutive windows, fetched through the same
        semaphore, and merged with duplicates dropped -- a shift overlapping a
        boundary is returned by both windows.
        """
        limit_days = _shift_window_limit_days(path)
        windows: list[tuple[datetime, datetime]] = []
        if limit_days is not None and extra_params:
            windows = _split_date_windows(
                extra_params.get("from"), extra_params.get("to"), limit_days
            )

        if not windows:
            return await _fetch_page_range(
                path,
                semaphore,
                extra_params=extra_params,
                on_included=on_included,
                max_pages=max_pages,
                required=required,
                report=report,
            )

        if report is not None:
            report["windows"] = len(windows)

        async def _fetch_window(start: datetime, end: datetime) -> list[dict[str, Any]]:
            window_params = dict(extra_params or {})
            window_params["from"] = start.isoformat().replace("+00:00", "Z")
            window_params["to"] = end.isoformat().replace("+00:00", "Z")
            return await _fetch_page_range(
                path,
                semaphore,
                extra_params=window_params,
                on_included=on_included,
                max_pages=max_pages,
                required=required,
                report=report,
            )

        results = await asyncio.gather(*(_fetch_window(s, e) for s, e in windows))

        # Drop duplicates rather than returning a shift twice: the upstream
        # returns any shift overlapping the window, so one spanning a boundary
        # comes back from both sides. Items without an id are kept as-is.
        merged: list[dict[str, Any]] = []
        seen: set[str] = set()
        for window_items in results:
            for item in window_items:
                item_id = item.get("id") if isinstance(item, dict) else None
                if isinstance(item_id, str):
                    if item_id in seen:
                        continue
                    seen.add(item_id)
                merged.append(item)
        return merged

    async def _fetch_page_range(
        path: str,
        semaphore: asyncio.Semaphore,
        *,
        extra_params: dict[str, Any] | None = None,
        on_included: Callable[[list[dict[str, Any]]], None] | None = None,
        max_pages: int = 10,
        required: bool = False,
        report: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch up to ``max_pages`` of a paginated JSON:API resource.

        Page 1 is awaited first so we can read ``meta.total_pages``; any
        remaining pages within ``max_pages`` are fetched concurrently
        through ``semaphore``. Returns the aggregated ``data`` array.

        ``extra_params`` is merged into every page request alongside the
        helper-managed ``page[size]`` and ``page[number]`` keys, letting
        callers pass filters (``from``, ``to``, ``include``, ``filter[…]``,
        etc.) without re-implementing pagination.

        ``on_included`` is invoked with each page's ``included`` array as
        it arrives, so callers can merge sideloaded relationships into
        their own lookup maps.
        """

        def _params_for(page_number: int) -> dict[str, Any]:
            merged = dict(extra_params or {})
            merged["page[size]"] = 100
            merged["page[number]"] = page_number
            return merged

        async def _request_page(page_number: int) -> Any:
            """Request one page, retrying once on a transient failure.

            A long range is split into windows and each window paginates, so a
            single query can be dozens of requests and any one of them failing
            fails the whole thing. One retry absorbs a blip without letting a
            partial answer through.

            Only transient failures are retried. A 4xx is the upstream saying
            no -- it will say no again, and retrying only doubles the load.
            """
            response = None
            for attempt in (1, 2):
                try:
                    async with semaphore:
                        response = await make_authenticated_request(
                            "GET", path, params=_params_for(page_number)
                        )
                except httpx2.TransportError as exc:
                    # A timeout or dropped connection arrives as a raised error,
                    # not as a response, so it used to leave this loop before the
                    # second attempt -- retrying only what came back meant not
                    # retrying the failure that actually happens. Shift pages take
                    # seconds each and a long range is dozens of them, so one lost
                    # connection would fail the whole query.
                    if attempt == 2:
                        raise
                    logger.warning(
                        "Retrying page %d of %s after a transport error (%s)",
                        page_number,
                        path,
                        type(exc).__name__,
                    )
                    continue
                if response is not None and response.status_code == 200:
                    return response
                status = getattr(response, "status_code", None)
                if status is not None and 400 <= status < 500:
                    return response
                if attempt == 1:
                    logger.warning(
                        "Retrying page %d of %s after a transient failure (status=%s)",
                        page_number,
                        path,
                        status,
                    )
            return response

        first = await _request_page(1)
        if not first or first.status_code != 200:
            # Returning [] here reads to the caller as "no results", which is
            # how an upstream failure got reported to users as zero shifts.
            if required:
                status = getattr(first, "status_code", None)
                raise RootlyAPIError(
                    f"Upstream request to {path} failed"
                    + (f" with status {status}" if status else " (no response)")
                    + ". Returning no results would be indistinguishable from an "
                    "empty result, so the query is failed instead.",
                    status_code=status,
                )
            return []
        first_data = first.json()
        items: list[dict[str, Any]] = list(first_data.get("data", []))
        if on_included:
            on_included(list(first_data.get("included", [])))

        # Don't fan out if the first page is short - matches the legacy
        # "< 100 items means we're done" termination signal.
        if len(items) < 100:
            # Counted even though nothing was truncated here: a window that
            # finished in one page is still a page this query read, and the
            # note presents the figure as query-wide. A short page is also the
            # end of this window, so one page is all there was -- both halves
            # of the figure move together.
            if report is not None:
                report["fetched_pages"] = report.get("fetched_pages", 0) + 1
                report["available_pages"] = report.get("available_pages", 0) + 1
            return items

        # Trust meta.total_pages when provided. When the field is missing
        # or unparseable, fall back to fetching up to max_pages — preserves
        # the legacy "keep going until a short page" semantics for APIs
        # that don't return pagination metadata. Pages past the real end
        # just come back empty, harmlessly.
        meta = first_data.get("meta") or {}
        total_pages_raw = meta.get("total_pages")
        # Parsed once and shared, so paginating and reporting cannot disagree
        # about what the upstream said. Checking the raw value's type here
        # instead would skip reporting for a numeric string that pagination
        # accepts, and the result would be truncated with nothing to say so.
        reported_pages: int | None = None
        if total_pages_raw is not None:
            try:
                reported_pages = int(total_pages_raw)
            except (TypeError, ValueError):
                reported_pages = None
        total_pages = reported_pages if reported_pages is not None else max_pages
        # Record the cut before clamping: past max_pages the caller is holding a
        # partial resource and has no other way to know it.
        if report is not None and reported_pages is not None:
            # Every window counts toward these totals, not only the ones that
            # were cut short: the note presents them as query-wide, so omitting
            # a fully fetched window understates both halves. Accumulated
            # rather than assigned because windows run concurrently. Safe
            # without a lock -- no await between the read and the write.
            report["available_pages"] = report.get("available_pages", 0) + reported_pages
            if reported_pages > max_pages:
                report["truncated"] = True
        total_pages = min(max(total_pages, 1), max_pages)
        if total_pages <= 1:
            if report is not None:
                report["fetched_pages"] = report.get("fetched_pages", 0) + 1
            return items

        async def _fetch_page(page_number: int) -> dict[str, Any] | int | None:
            """The page's payload, else its failing status (``None``: no response)."""
            response = await _request_page(page_number)
            if not response or response.status_code != 200:
                return getattr(response, "status_code", None)
            return cast(dict[str, Any], response.json())

        rest = await asyncio.gather(
            *(_fetch_page(p) for p in range(2, total_pages + 1)),
            return_exceptions=True,
        )
        failed_pages = 0
        # Why the pages failed, so a raise can name it: the first HTTP status
        # seen, and otherwise the first exception (a transport error).
        failed_status: int | None = None
        failed_exception: BaseException | None = None
        for page_payload in rest:
            if not isinstance(page_payload, dict):
                # One transient page error shouldn't drop a best-effort
                # enrichment lookup, but for a fetch whose result is the answer
                # it means the caller would receive a short list and read it as
                # complete -- the same failure as the first page returning
                # empty, just further in.
                failed_pages += 1
                if isinstance(page_payload, BaseException):
                    failed_exception = failed_exception or page_payload
                elif isinstance(page_payload, int) and failed_status is None:
                    failed_status = page_payload
                continue
            items.extend(page_payload.get("data", []))
            if on_included:
                on_included(list(page_payload.get("included", [])))
        if failed_pages and required:
            if failed_status is not None:
                cause = f" (upstream answered {failed_status})"
            elif failed_exception is not None:
                cause = f" ({type(failed_exception).__name__}: {failed_exception})"
            else:
                cause = " (no response)"
            raise RootlyAPIError(
                f"{failed_pages} of {total_pages - 1} additional pages from {path} "
                f"failed{cause}. The partial result would read as complete, so the "
                "query is failed instead.",
                status_code=failed_status,
            )
        if report is not None:
            # Counted here rather than from the reported total, so a window
            # whose total the upstream withheld still contributes what it
            # actually read. Counting it up there meant such a window added
            # nothing unless it filled the ceiling, and another window's
            # truncation then published a figure missing those pages.
            read_here = total_pages - failed_pages
            report["fetched_pages"] = report.get("fetched_pages", 0) + read_here
            if reported_pages is None:
                # Nothing was said about how many exist, so what was read is
                # the only floor available. Adding it keeps the two halves
                # counting the same windows -- otherwise this window's pages
                # appear in the fetched figure and nowhere in the total, and
                # the note reads as a larger shortfall than there is.
                report["available_pages"] = report.get("available_pages", 0) + read_here
                report["total_unknown"] = True
        # No page count from the upstream means the ceiling was used as a
        # guess. Every page coming back full is the only evidence available
        # that more exist, and without saying so the caller reads ten pages as
        # the whole answer.
        if report is not None and reported_pages is None and len(items) >= max_pages * 100:
            report["truncated"] = True
        return items

    async def _fetch_users_and_schedules_maps(
        meta: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Fetch all users, schedules, and teams to build lookup maps.

        Results are cached for 5 minutes per caller to avoid repeated API
        calls. Callers get their own copies of the maps and may add to them.
        If `meta` is given, `meta["schedules_complete"]` is set.
        """
        import time

        cache_key = _lookup_cache_key()

        def _from_entry(
            entry: dict[str, Any],
        ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
            if meta is not None:
                meta["schedules_complete"] = entry["schedules_complete"]
            users_map, schedules_map, teams_map = entry["data"]
            return dict(users_map), dict(schedules_map), dict(teams_map)

        def _fresh_entry(now: float) -> dict[str, Any] | None:
            if cache_key is None:
                return None
            entry = _lookup_maps_cache.get(cache_key)
            if entry is not None and (now - entry["timestamp"]) < _LOOKUP_MAPS_TTL_SECONDS:
                return entry
            return None

        # Check cache (fast path without lock)
        entry = _fresh_entry(time.time())
        if entry is not None:
            return _from_entry(entry)

        async def _load(now: float) -> dict[str, Any]:
            # Users, schedules, and teams have no dependency on each other,
            # so fetch them concurrently. Within each, pagination after the
            # first page also fans out. A shared semaphore caps total
            # concurrency to avoid hammering upstream.
            request_semaphore = asyncio.Semaphore(10)
            schedules_report: dict[str, Any] = {}
            users, schedules, teams = await asyncio.gather(
                _fetch_all_pages("/v1/users", request_semaphore),
                _fetch_all_pages("/v1/schedules", request_semaphore, report=schedules_report),
                _fetch_all_pages("/v1/teams", request_semaphore),
            )

            users_map: dict[str, Any] = {}
            for u in users:
                uid = u.get("id")
                if isinstance(uid, str):
                    users_map[uid] = u

            schedules_map: dict[str, Any] = {}
            for s in schedules:
                sid = s.get("id")
                if isinstance(sid, str):
                    schedules_map[sid] = s

            teams_map: dict[str, Any] = {}
            for t in teams:
                tid = t.get("id")
                if isinstance(tid, str):
                    teams_map[tid] = t

            # `fetch_pages` is only recorded once a page has actually been read,
            # and this lookup swallows a failed first page into an empty list.
            # Its absence therefore separates "upstream did not answer" from a
            # workspace that genuinely has no schedules, which a plain
            # `if schedules_map` cannot tell apart.
            return {
                "data": (users_map, schedules_map, teams_map),
                "timestamp": now,
                "schedules_complete": bool(
                    schedules_report.get("fetched_pages") is not None
                    and not schedules_report.get("truncated")
                ),
            }

        if cache_key is None:
            return _from_entry(await _load(time.time()))

        # Acquire this key's lock so concurrent misses for it share one fetch
        lock = _lookup_maps_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            # Re-check cache after acquiring lock
            now = time.time()
            entry = _fresh_entry(now)
            if entry is not None:
                return _from_entry(entry)

            entry = await _load(now)

            for key in [
                k
                for k, v in _lookup_maps_cache.items()
                if (now - v["timestamp"]) >= _LOOKUP_MAPS_TTL_SECONDS
            ]:
                del _lookup_maps_cache[key]
            while len(_lookup_maps_cache) >= _LOOKUP_MAPS_MAX_ENTRIES:
                oldest = min(_lookup_maps_cache, key=lambda k: _lookup_maps_cache[k]["timestamp"])
                del _lookup_maps_cache[oldest]
            _lookup_maps_cache[cache_key] = entry

            for key in [
                k
                for k, held in _lookup_maps_locks.items()
                if k not in _lookup_maps_cache and not held.locked()
            ]:
                del _lookup_maps_locks[key]

            return _from_entry(entry)

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_schedule_shifts(
        id: Annotated[str, Field(description="Schedule ID (UUID) to fetch shifts for")],
        start_date: Annotated[
            str,
            Field(
                description="Start date/time (ISO 8601, e.g. '2026-08-01T00:00:00Z')",
                # The generated tool this replaces took `from`/`to`, and the
                # other shift tool takes `from_date`/`to_date`. Accepting all of
                # them keeps a caller working while the schema advertises the
                # name the rest of the on-call tools use.
                validation_alias=AliasChoices("start_date", "from_date", "from"),
            ),
        ] = "",
        end_date: Annotated[
            str,
            Field(
                description="End date/time (ISO 8601, e.g. '2026-09-30T23:59:59Z')",
                validation_alias=AliasChoices("end_date", "to_date", "to"),
            ),
        ] = "",
    ) -> dict:
        """
        List shifts for one schedule over a date range.

        Replaces the generated getScheduleShifts, which passed the range
        straight through and failed with `Datetime range exceeds 1 month` on
        anything longer than the upstream accepts. Ranges longer than that are
        split into windows and merged here, so a two-month question is a normal
        request.

        Use list_shifts instead when the question spans schedules or filters by
        user.
        """
        # Built before the try so the error path can always report what was
        # sent, even if the failure happens on the first statement inside.
        params: dict[str, Any] = {}
        if start_date:
            params["from"] = start_date
        if end_date:
            params["to"] = end_date

        # Omitting a bound is a valid "no filter" here, but a bound that is
        # present and unusable is not: upstream would ignore it and answer for a
        # different period.
        date_error = _date_argument_error(
            {"start_date": start_date, "end_date": end_date}, required=False
        )
        if date_error:
            return mcp_error.tool_error(
                f"Failed to get schedule shifts: {date_error}",
                "validation_error",
                details={"schedule_id": id, "params": params},
            )

        try:
            # The endpoint is unpaginated, so this must not go through the
            # generic paginator: it would add page[size]/page[number], and at
            # 100+ shifts in a window re-request "pages 2..10", each answered
            # with the same full list -- every shift returned up to ten times.
            # Not truncatable either, so there is no truncation note to report.
            fetched = await _fetch_schedule_shift_window(
                id, start_date, end_date, asyncio.Semaphore(10), include=None
            )
            shifts = fetched["data"]

            result: dict[str, Any] = {
                "schedule_id": id,
                "period": {"from": start_date or None, "to": end_date or None},
                "total_shifts": len(shifts),
                "shifts": shifts,
            }
            if fetched["windows"] > 1:
                result["upstream_windows"] = fetched["windows"]
            return result
        except Exception as e:
            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get schedule shifts: {error_message}",
                error_type,
                details={"schedule_id": id, "params": params},
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def list_shifts(
        from_date: Annotated[
            str,
            Field(
                description=(
                    "Start date/time for shift query (ISO 8601 format, e.g., "
                    "'2026-02-09T00:00:00Z'). Omit both from_date and to_date for "
                    "the next 7 days starting now."
                ),
                # Most on-call tools name this start_date/end_date. Accepting
                # both means a caller that reaches for the other convention --
                # having just called one of those tools -- is not turned away
                # over the spelling.
                validation_alias=AliasChoices("from_date", "start_date"),
            ),
        ] = "",
        to_date: Annotated[
            str,
            Field(
                description=(
                    "End date/time for shift query (ISO 8601 format, e.g., "
                    "'2026-02-15T23:59:59Z'). Required when from_date is given."
                ),
                validation_alias=AliasChoices("to_date", "end_date"),
            ),
        ] = "",
        user_ids: Annotated[
            str,
            Field(
                description="Comma-separated list of user IDs to filter by (e.g., '2381,94178'). Only returns shifts for these users."
            ),
        ] = "",
        schedule_ids: Annotated[
            str,
            Field(description="Comma-separated list of schedule IDs to filter by (optional)"),
        ] = "",
        include_user_details: Annotated[
            bool,
            Field(description="Include user name and email in response (default: True)"),
        ] = True,
        page_size: Annotated[
            int,
            Field(
                description="Number of enriched shifts to return per page (max: 100). This paginates the MCP response even when the upstream shifts API does not."
            ),
        ] = 25,
        page_number: Annotated[
            int,
            Field(
                description="Page number of enriched shifts to return (1-indexed). Use this instead of relying on the generated listShifts pagination."
            ),
        ] = 1,
    ) -> dict:
        """
        List on-call shifts with reliable filtering, enrichment, and MCP-level pagination.

        Unlike the raw API, this tool:
        - Actually filters by user_ids (client-side filtering)
        - Includes user_name, user_email, schedule_name, team_name
        - Calculates total_hours for each shift
        - Returns a predictable paginated result for MCP clients

        Use this instead of the auto-generated listShifts when you need user filtering
        or dependable pagination on large tenants.

        Answers questions about *individual* shifts: who is on call at a given
        time, when a handoff happens, which shifts were overrides, or one
        person's schedule (via user_ids). For questions about totals across a
        team -- hours per responder, coverage, load -- use
        get_oncall_schedule_summary, whose response size depends on team size
        rather than on how long a range you asked for.

        Ranges longer than the upstream cap are split into windows and merged
        automatically, so a multi-month range is a normal request.
        """
        try:
            from datetime import datetime

            page_size, page_number = validate_page_params(page_size, page_number)
            if page_number == 0:
                return mcp_error.tool_error(
                    "page_number must be >= 1 for list_shifts",
                    "validation_error",
                    details={"page_number": page_number},
                )
            # "Who is on call" is usually asked without a range. Both bounds
            # omitted means the next week from now, said so in the response;
            # one bound alone is still an error, since half a range is a
            # question about some other period.
            range_defaulted = not from_date.strip() and not to_date.strip()
            if range_defaulted:
                from_date, to_date = _default_shift_range()
            date_error = _date_argument_error(
                {"from_date": from_date, "to_date": to_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(
                    f"Failed to list shifts: {date_error}",
                    "validation_error",
                    details={"from_date": from_date, "to_date": to_date},
                )
            # Build query parameters (page[size] / page[number] handled by helper)
            params: dict[str, Any] = {
                "from": from_date,
                "to": to_date,
                # Only `user` is read below. Shifts have no on_call_role or
                # schedule_rotation relationship (Api::V1::ShiftSerializer), so
                # those includes were ignored upstream; the rotation is the
                # `rotation_id` attribute.
                "include": "user",
            }

            if schedule_ids:
                schedule_id_list = [sid.strip() for sid in schedule_ids.split(",") if sid.strip()]
                params["schedule_ids[]"] = schedule_id_list

            # Parse user_ids for filtering
            user_id_filter = set()
            if user_ids:
                user_id_filter = {uid.strip() for uid in user_ids.split(",") if uid.strip()}

            # Fetch lookup maps for enrichment
            users_map, schedules_map, teams_map = await _fetch_users_and_schedules_maps()

            # Build schedule -> team mapping
            schedule_to_team = {}
            for schedule_id, schedule in schedules_map.items():
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])
                if owner_group_ids:
                    team_id = owner_group_ids[0]
                    team = teams_map.get(team_id, {})
                    schedule_to_team[schedule_id] = {
                        "team_id": team_id,
                        "team_name": team.get("attributes", {}).get("name", "Unknown Team"),
                    }

            # Fetch all shifts with concurrent pagination; merge included
            # users into users_map as each page arrives.
            def _merge_users(included: list[dict[str, Any]]) -> None:
                for resource in included:
                    if resource.get("type") == "users":
                        uid = resource.get("id")
                        if isinstance(uid, str):
                            users_map[uid] = resource

            fetch_report: dict[str, Any] = {}
            all_shifts = await _fetch_all_pages(
                "/v1/shifts",
                asyncio.Semaphore(10),
                extra_params=params,
                on_included=_merge_users,
                required=True,
                report=fetch_report,
            )

            # Process and filter shifts
            enriched_shifts = []
            for shift in all_shifts:
                attrs = shift.get("attributes", {})
                relationships = shift.get("relationships", {})

                # Get user info
                user_rel = relationships.get("user", {}).get("data") or {}
                user_id = user_rel.get("id")

                # Skip shifts without a user
                if not user_id:
                    continue

                # Apply user_ids filter
                if user_id_filter and str(user_id) not in user_id_filter:
                    continue

                user_info = users_map.get(user_id, {})
                user_attrs = user_info.get("attributes", {})
                user_name = user_attrs.get("full_name") or user_attrs.get("name") or "Unknown"
                user_email = user_attrs.get("email", "")

                # Get schedule info
                schedule_id = attrs.get("schedule_id")
                schedule_info = schedules_map.get(schedule_id, {})
                schedule_name = schedule_info.get("attributes", {}).get("name", "Unknown Schedule")

                # Get team info
                team_info = schedule_to_team.get(schedule_id, {})
                team_name = team_info.get("team_name", "Unknown Team")

                # Calculate total hours
                starts_at = attrs.get("starts_at")
                ends_at = attrs.get("ends_at")
                total_hours = 0.0
                if starts_at and ends_at:
                    try:
                        start_dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                        end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                        total_hours = round((end_dt - start_dt).total_seconds() / 3600, 2)
                    except (ValueError, AttributeError):
                        pass

                enriched_shift = {
                    "shift_id": shift.get("id"),
                    "user_id": user_id,
                    "schedule_id": schedule_id,
                    "starts_at": starts_at,
                    "ends_at": ends_at,
                    "is_override": attrs.get("is_override", False),
                    "total_hours": total_hours,
                }

                if include_user_details:
                    enriched_shift["user_name"] = user_name
                    enriched_shift["user_email"] = user_email
                    enriched_shift["schedule_name"] = schedule_name
                    enriched_shift["team_name"] = team_name

                enriched_shifts.append(enriched_shift)

            total_matching_shifts = len(enriched_shifts)
            start_index = (page_number - 1) * page_size
            end_index = start_index + page_size
            paginated_shifts = enriched_shifts[start_index:end_index]
            has_more = end_index < total_matching_shifts
            horizon_note = _shifts_future_horizon_note(to_date)

            period: dict[str, Any] = {"from": from_date, "to": to_date}
            if range_defaulted:
                period["defaulted"] = (
                    "No from_date/to_date given, so this is the next 7 days from "
                    "now. Pass both for a different period."
                )
            return {
                "period": period,
                "total_shifts": total_matching_shifts,
                "returned_shifts": len(paginated_shifts),
                "filters_applied": {
                    "user_ids": list(user_id_filter) if user_id_filter else None,
                    "schedule_ids": schedule_ids if schedule_ids else None,
                },
                "meta": {
                    "page_size": page_size,
                    "page_number": page_number,
                    "total_matching_shifts": total_matching_shifts,
                    "returned_shifts": len(paginated_shifts),
                    "has_more": has_more,
                    "next_page": page_number + 1 if has_more else None,
                    # Present only when they apply, so a normal response is
                    # unchanged and either flag is a real signal.
                    **(
                        {"upstream_windows": fetch_report["windows"]}
                        if fetch_report.get("windows")
                        else {}
                    ),
                    **(
                        {
                            "truncated": True,
                            "truncation_note": (
                                "More shifts exist upstream than this query fetched "
                                f"({_pages_fetched_phrase(fetch_report)}). Narrow the "
                                "date range, or filter by schedule_ids or user_ids."
                            ),
                        }
                        if fetch_report.get("truncated")
                        else {}
                    ),
                    **({"future_horizon_note": horizon_note} if horizon_note else {}),
                },
                "shifts": paginated_shifts,
            }

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to list shifts: {error_message}",
                error_type,
                details={
                    "params": {"from": from_date, "to": to_date},
                    "exception_type": type(e).__name__,
                    "traceback": traceback.format_exc(),
                },
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def get_oncall_schedule_summary(
        start_date: Annotated[
            str,
            Field(
                description=(
                    "Start date (ISO 8601, e.g., '2026-02-09'). Omit both dates for "
                    "the next 7 days."
                )
            ),
        ] = "",
        end_date: Annotated[
            str,
            Field(description="End date (ISO 8601, e.g., '2026-02-15')"),
        ] = "",
        schedule_ids: Annotated[
            str,
            Field(description="Comma-separated schedule IDs to filter (optional)"),
        ] = "",
        team_ids: Annotated[
            str,
            Field(description="Comma-separated team IDs to filter (optional)"),
        ] = "",
        include_user_ids: Annotated[
            bool,
            Field(description="Include numeric user IDs for cross-platform correlation"),
        ] = True,
    ) -> dict:
        """
        Get compact on-call schedule summary for a date range.

        Returns one entry per user per schedule (not raw shifts), with
        aggregated hours. Optimized for AI agent context windows.

        Use this instead of list_shifts when you need:
        - Aggregated hours per responder
        - Schedule coverage overview
        - Responder load analysis with warnings

        One row per user per schedule, so the response stays the same size
        whether the range is a week or a year. For individual shift times, or
        for one person's schedule, use list_shifts instead.

        Ranges longer than the upstream cap are split into windows and merged
        automatically.
        """
        try:
            from collections import defaultdict
            from datetime import datetime

            # Asked without a range, as "who is on call" usually is: the next
            # week, said so in the response, as list_shifts does. One bound
            # alone is still an error.
            range_defaulted = not start_date.strip() and not end_date.strip()
            if range_defaulted:
                start_date, end_date = _default_shift_range()
            period: dict[str, Any] = {"start": start_date, "end": end_date}
            if range_defaulted:
                period["defaulted"] = (
                    "No start_date/end_date given, so this is the next 7 days from "
                    "now. Pass both for a different period."
                )
            date_error = _date_argument_error(
                {"start_date": start_date, "end_date": end_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(
                    f"Failed to get on-call schedule summary: {date_error}",
                    "validation_error",
                    details={"start_date": start_date, "end_date": end_date},
                )

            # Parse filter IDs
            schedule_id_filter = set()
            if schedule_ids:
                schedule_id_filter = {sid.strip() for sid in schedule_ids.split(",") if sid.strip()}

            team_id_filter = set()
            if team_ids:
                team_id_filter = {tid.strip() for tid in team_ids.split(",") if tid.strip()}

            # Fetch lookup maps
            lookup_meta: dict[str, Any] = {}
            users_map, schedules_map, teams_map = await _fetch_users_and_schedules_maps(
                meta=lookup_meta
            )

            # Build schedule -> team mapping for naming, for every schedule
            # rather than only the selected ones: a shift names its schedule
            # whether or not a filter was applied.
            schedule_to_team = {}
            for schedule_id, schedule in schedules_map.items():
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])
                team_id = owner_group_ids[0] if owner_group_ids else None
                team = teams_map.get(team_id, {}) if team_id else {}
                team_name = team.get("attributes", {}).get("name", "Unknown Team")

                schedule_to_team[schedule_id] = {
                    "team_id": team_id,
                    "team_name": team_name,
                    "schedule_name": schedule.get("attributes", {}).get("name", "Unknown Schedule"),
                }

            # `None` means "every schedule", which is not the same as the empty
            # set. Collapsing the two is what let a filter matching nothing fall
            # through to an unfiltered answer: the guard below read the empty set
            # as "no filter" and aggregated the whole workspace under the
            # caller's filter.
            selected_schedule_ids: set[str] | None = None
            if schedule_id_filter:
                # Taken at face value rather than intersected with the lookup
                # map, which pages out at a few hundred schedules: a real id
                # missing from that map must not read as a bad filter.
                selected_schedule_ids = set(schedule_id_filter)
            if team_id_filter:
                team_schedule_ids = {
                    sid
                    for sid, info in schedule_to_team.items()
                    if info["team_id"] is not None and str(info["team_id"]) in team_id_filter
                }
                selected_schedule_ids = (
                    team_schedule_ids
                    if selected_schedule_ids is None
                    else selected_schedule_ids & team_schedule_ids
                )

            # `team_ids` is the one filter that has to be resolved through the
            # schedules listing -- `/v1/schedules` has no owner-group filter, and
            # `/v1/shifts` takes schedule ids rather than team ids. When that
            # listing is short, a team with schedules is indistinguishable from
            # a team without any, so "no schedule matched" would be a confident
            # answer drawn from data known to be incomplete. `schedule_ids` is
            # unaffected: it is passed upstream untouched.
            if (
                team_id_filter
                and selected_schedule_ids is not None
                and not selected_schedule_ids
                and not lookup_meta.get("schedules_complete", False)
            ):
                return mcp_error.tool_error(
                    "Cannot resolve team_ids to schedules: the schedule listing "
                    "this resolution depends on came back incomplete, so a team "
                    "with schedules cannot be told apart from a team without "
                    "any. Retry, or pass schedule_ids instead -- those are sent "
                    "upstream directly and do not depend on the listing.",
                    "execution_error",
                    details={"team_ids": team_ids, "schedule_ids": schedule_ids},
                )

            if selected_schedule_ids is not None and not selected_schedule_ids:
                supplied = " and ".join(
                    name
                    for name, given in (
                        ("schedule_ids", schedule_id_filter),
                        ("team_ids", team_id_filter),
                    )
                    if given
                )
                return {
                    "period": period,
                    "total_schedules": 0,
                    "total_responders": 0,
                    "schedule_coverage": [],
                    "responder_load": [],
                    "note": (
                        "No schedule matched the filter, so this is an empty result "
                        f"rather than a summary of the workspace. Check {supplied}: "
                        "team_ids takes team IDs and schedule_ids takes schedule IDs, "
                        "and a team owning no schedules matches nothing."
                    ),
                }

            # Fetch shifts (concurrent pagination via _fetch_all_pages). The
            # selection goes upstream as `schedule_ids[]` so the page budget is
            # spent on shifts that can appear in the answer, rather than pulling
            # the workspace and discarding most of it.
            shift_params: dict[str, Any] = {
                "from": f"{start_date}T00:00:00Z" if "T" not in start_date else start_date,
                "to": f"{end_date}T23:59:59Z" if "T" not in end_date else end_date,
                # Only `user` is read below; a bare `on_call_role` is not a
                # shift relationship (Api::V1::ShiftSerializer) and was ignored.
                "include": "user",
            }
            if selected_schedule_ids is not None:
                shift_params["schedule_ids[]"] = sorted(selected_schedule_ids)

            def _merge_users(included: list[dict[str, Any]]) -> None:
                for resource in included:
                    if resource.get("type") == "users":
                        uid = resource.get("id")
                        if isinstance(uid, str):
                            users_map[uid] = resource

            fetch_report: dict[str, Any] = {}
            all_shifts = await _fetch_all_pages(
                "/v1/shifts",
                asyncio.Semaphore(10),
                extra_params=shift_params,
                on_included=_merge_users,
                required=True,
                report=fetch_report,
            )

            # Aggregate by schedule and user
            schedule_coverage: dict[str, dict] = defaultdict(
                lambda: {
                    "schedule_name": "",
                    "team_name": "",
                    "responders": defaultdict(
                        lambda: {
                            "user_name": "",
                            "user_id": None,
                            "total_hours": 0.0,
                            "shift_count": 0,
                            "is_override": False,
                        }
                    ),
                }
            )

            responder_load: dict[str, dict] = defaultdict(
                lambda: {
                    "user_name": "",
                    "user_id": None,
                    "total_hours": 0.0,
                    "schedules": set(),
                }
            )

            for shift in all_shifts:
                attrs = shift.get("attributes", {})
                schedule_id = attrs.get("schedule_id")

                # Backstop for the upstream `schedule_ids[]` filter. `is not
                # None` rather than a truthiness test: an empty selection means
                # nothing matches, and is already returned above.
                if (
                    selected_schedule_ids is not None
                    and str(schedule_id) not in selected_schedule_ids
                ):
                    continue

                # Get user info
                relationships = shift.get("relationships", {})
                user_rel = relationships.get("user", {}).get("data") or {}
                user_id = user_rel.get("id")

                # Skip shifts without a user
                if not user_id:
                    continue

                user_info = users_map.get(user_id, {})
                user_attrs = user_info.get("attributes", {})
                user_name = user_attrs.get("full_name") or user_attrs.get("name") or "Unknown"

                # Get schedule/team info
                sched_info = schedule_to_team.get(schedule_id, {})
                schedule_name = sched_info.get("schedule_name", "Unknown Schedule")
                team_name = sched_info.get("team_name", "Unknown Team")

                # Calculate hours
                starts_at = attrs.get("starts_at")
                ends_at = attrs.get("ends_at")
                hours = 0.0
                if starts_at and ends_at:
                    try:
                        start_dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                        end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                        hours = (end_dt - start_dt).total_seconds() / 3600
                    except (ValueError, AttributeError):
                        pass

                is_override = attrs.get("is_override", False)

                # Update schedule coverage
                sched_data = schedule_coverage[schedule_id]
                sched_data["schedule_name"] = schedule_name
                sched_data["team_name"] = team_name

                user_key = str(user_id)
                sched_data["responders"][user_key]["user_name"] = user_name
                sched_data["responders"][user_key]["user_id"] = user_id
                sched_data["responders"][user_key]["total_hours"] += hours
                sched_data["responders"][user_key]["shift_count"] += 1
                if is_override:
                    sched_data["responders"][user_key]["is_override"] = True

                # Update responder load
                responder_load[user_key]["user_name"] = user_name
                responder_load[user_key]["user_id"] = user_id
                responder_load[user_key]["total_hours"] += hours
                responder_load[user_key]["schedules"].add(schedule_name)

            # Format schedule coverage
            formatted_coverage = []
            for _schedule_id, sched_data in schedule_coverage.items():
                responders_list = []
                for _user_key, resp_data in sched_data["responders"].items():
                    responder = {
                        "user_name": resp_data["user_name"],
                        "total_hours": round(resp_data["total_hours"], 1),
                        "shift_count": resp_data["shift_count"],
                        "is_override": resp_data["is_override"],
                    }
                    if include_user_ids:
                        responder["user_id"] = resp_data["user_id"]
                    responders_list.append(responder)

                # Sort by hours descending
                responders_list.sort(key=lambda x: x["total_hours"], reverse=True)

                formatted_coverage.append(
                    {
                        "schedule_name": sched_data["schedule_name"],
                        "team_name": sched_data["team_name"],
                        "responders": responders_list,
                    }
                )

            # Format responder load with warnings
            formatted_load = []
            for _user_key, load_data in responder_load.items():
                schedules_list = list(load_data["schedules"])
                hours = round(load_data["total_hours"], 1)

                responder_entry = {
                    "user_name": load_data["user_name"],
                    "total_hours": hours,
                    "schedules": schedules_list,
                }
                if include_user_ids:
                    responder_entry["user_id"] = load_data["user_id"]

                # Add warnings for high load
                if len(schedules_list) >= 4:
                    responder_entry["warning"] = (
                        f"High load: {len(schedules_list)} concurrent schedules"
                    )
                elif hours >= 168:  # 7 days * 24 hours
                    responder_entry["warning"] = f"High load: {hours} hours in period"

                formatted_load.append(responder_entry)

            # Sort by hours descending
            formatted_load.sort(key=lambda x: x["total_hours"], reverse=True)
            formatted_coverage.sort(key=lambda x: x["schedule_name"])

            fetch_meta = _shift_fetch_meta(fetch_report, shift_params["to"])
            return {
                "period": period,
                "total_schedules": len(formatted_coverage),
                "total_responders": len(formatted_load),
                "schedule_coverage": formatted_coverage,
                "responder_load": formatted_load,
                **({"meta": fetch_meta} if fetch_meta else {}),
            }

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to get on-call schedule summary: {error_message}",
                error_type,
                details={
                    "params": {"start_date": start_date, "end_date": end_date},
                    "exception_type": type(e).__name__,
                    "traceback": traceback.format_exc(),
                },
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def check_responder_availability(
        start_date: Annotated[
            str,
            Field(description="Start date (ISO 8601, e.g., '2026-02-09')"),
        ],
        end_date: Annotated[
            str,
            Field(description="End date (ISO 8601, e.g., '2026-02-15')"),
        ],
        user_ids: Annotated[
            str,
            Field(
                description=(
                    "Comma-separated Rootly user IDs to check (e.g., '2381,94178,27965'). "
                    "Accepts numeric IDs only — use list_users with filter[email] to resolve emails to IDs first."
                )
            ),
        ],
    ) -> dict:
        """
        Check if specific users are scheduled for on-call in a date range.

        Use this to verify if at-risk users (from On-Call Health) are scheduled,
        or to check availability before assigning new shifts.

        Returns scheduled users with their shifts and total hours,
        plus users who are not scheduled. Shift times and hours are clipped to
        the requested window; date-only end dates include that entire UTC day.
        """
        try:
            if not user_ids:
                return mcp_error.tool_error(
                    "user_ids parameter is required",
                    "validation_error",
                )

            # Parse user IDs
            user_id_list = list(
                dict.fromkeys(uid.strip() for uid in user_ids.split(",") if uid.strip())
            )
            if not user_id_list or not all(uid.isdigit() for uid in user_id_list):
                return mcp_error.tool_error(
                    "user_ids must contain numeric user IDs", "validation_error"
                )
            user_id_set = set(user_id_list)

            date_error = _date_argument_error(
                {"start_date": start_date, "end_date": end_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(date_error, "validation_error")
            window_start = _parse_iso_datetime(start_date)
            window_end = _parse_iso_datetime(end_date)
            if window_start is None or window_end is None:
                return mcp_error.tool_error("Invalid availability date range", "validation_error")
            if len(end_date.strip()) == 10:
                window_end += timedelta(days=1)
            if window_end <= window_start:
                return mcp_error.tool_error("end_date must be after start_date", "validation_error")
            # Validate the total span before any requests.
            _split_date_windows(window_start.isoformat(), window_end.isoformat(), 30)

            schedule_report: dict[str, Any] = {}
            semaphore = asyncio.Semaphore(10)
            users, schedules, teams = await asyncio.gather(
                _fetch_all_pages("/v1/users", semaphore),
                _fetch_all_pages("/v1/schedules", semaphore, required=True, report=schedule_report),
                _fetch_all_pages("/v1/teams", semaphore),
            )
            if schedule_report.get("truncated"):
                raise RootlyAPIError(
                    "Schedule lookup was truncated; availability cannot be determined"
                )
            schedules_map = {item["id"]: item for item in schedules}
            users_map = {item["id"]: item for item in users}
            teams_map = {item["id"]: item for item in teams}

            # Build schedule -> team mapping
            schedule_to_team = {}
            for schedule_id, schedule in schedules_map.items():
                owner_group_ids = schedule.get("attributes", {}).get("owner_group_ids", [])
                team = teams_map.get(owner_group_ids[0], {}) if owner_group_ids else {}
                schedule_to_team[schedule_id] = {
                    "schedule_name": schedule.get("attributes", {}).get("name", "Unknown"),
                    "team_name": team.get("attributes", {}).get("name", "Unknown Team"),
                }

            semaphore = asyncio.Semaphore(10)
            results = await asyncio.gather(
                *(
                    _fetch_schedule_shift_window(
                        sid,
                        window_start.isoformat(),
                        window_end.isoformat(),
                        semaphore,
                        clip_to_window=True,
                    )
                    for sid in schedules_map
                )
            )
            all_shifts = []
            for sid, result in zip(schedules_map, results, strict=True):
                for resource in result["included"]:
                    if resource.get("type") == "users":
                        users_map[str(resource["id"])] = resource
                for shift in result["data"]:
                    shift.setdefault("attributes", {}).setdefault("schedule_id", sid)
                    all_shifts.append(shift)

            # Group shifts by user
            user_shifts: dict[str, list] = {uid: [] for uid in user_id_list}
            user_hours: dict[str, float] = dict.fromkeys(user_id_list, 0.0)

            for shift in all_shifts:
                attrs = shift.get("attributes", {})
                raw_user_id = _shift_user_id(shift)

                # Skip shifts without a user
                if not raw_user_id:
                    continue

                user_id = str(raw_user_id)

                if user_id not in user_id_set:
                    continue

                schedule_id = attrs.get("schedule_id")
                sched_info = schedule_to_team.get(schedule_id, {})

                starts_at = attrs.get("starts_at")
                ends_at = attrs.get("ends_at")
                start_dt = _parse_iso_datetime(starts_at)
                end_dt = _parse_iso_datetime(ends_at)
                if start_dt is None or end_dt is None:
                    raise RootlyAPIError(
                        "A shift has invalid timestamps; availability cannot be determined"
                    )
                overlap_start = max(start_dt, window_start)
                overlap_end = min(end_dt, window_end)
                if overlap_end <= overlap_start:
                    continue
                hours = (overlap_end - overlap_start).total_seconds() / 3600

                user_shifts[user_id].append(
                    {
                        "schedule_name": sched_info.get("schedule_name", "Unknown"),
                        "starts_at": starts_at,
                        "ends_at": ends_at,
                        "hours": round(hours, 1),
                    }
                )
                user_hours[user_id] += hours

            # Format results
            scheduled = []
            not_scheduled = []

            for user_id in user_id_list:
                user_info = users_map.get(user_id, {})
                user_attrs = user_info.get("attributes", {})
                user_name = user_attrs.get("full_name") or user_attrs.get("name") or "Unknown"

                shifts = user_shifts.get(user_id, [])
                if shifts:
                    scheduled.append(
                        {
                            "user_id": int(user_id) if user_id.isdigit() else user_id,
                            "user_name": user_name,
                            "total_hours": round(user_hours[user_id], 1),
                            "shifts": shifts,
                        }
                    )
                else:
                    not_scheduled.append(
                        {
                            "user_id": int(user_id) if user_id.isdigit() else user_id,
                            "user_name": user_name,
                        }
                    )

            # Sort scheduled by hours descending
            scheduled.sort(key=lambda x: x["total_hours"], reverse=True)

            return {
                "period": {"start": start_date, "end": end_date},
                "checked_users": len(user_id_list),
                "scheduled": scheduled,
                "not_scheduled": not_scheduled,
            }

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to check responder availability: {error_message}",
                error_type,
                details={
                    "params": {
                        "start_date": start_date,
                        "end_date": end_date,
                        "user_ids": user_ids,
                    },
                    "exception_type": type(e).__name__,
                    "traceback": traceback.format_exc(),
                },
            )

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def create_override_recommendation(
        schedule_id: Annotated[
            str,
            Field(description="Schedule ID to create override for"),
        ],
        original_user_id: Annotated[
            int,
            Field(description="User ID being replaced"),
        ],
        start_date: Annotated[
            str,
            Field(description="Override start (ISO 8601, e.g., '2026-02-09')"),
        ],
        end_date: Annotated[
            str,
            Field(description="Override end (ISO 8601, e.g., '2026-02-15')"),
        ],
        exclude_user_ids: Annotated[
            str,
            Field(description="Comma-separated user IDs to exclude (e.g., other at-risk users)"),
        ] = "",
    ) -> dict:
        """
        Recommend replacement responders for an override shift.

        Finds users in the same schedule rotation who are not already
        heavily loaded during the period.

        Returns recommended replacements sorted by current load (lowest first),
        plus a ready-to-use override payload for the top recommendation.
        """
        try:
            from datetime import datetime

            date_error = _date_argument_error(
                {"start_date": start_date, "end_date": end_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(
                    f"Failed to create override recommendation: {date_error}",
                    "validation_error",
                    details={"start_date": start_date, "end_date": end_date},
                )

            # Parse exclusions
            exclude_set = set()
            if exclude_user_ids:
                exclude_set = {uid.strip() for uid in exclude_user_ids.split(",") if uid.strip()}
            exclude_set.add(str(original_user_id))

            # Fetch lookup maps
            users_map, schedules_map, teams_map = await _fetch_users_and_schedules_maps()

            # Get schedule info
            schedule = schedules_map.get(schedule_id, {})
            schedule_name = schedule.get("attributes", {}).get("name", "Unknown Schedule")

            # Get original user info
            original_user = users_map.get(str(original_user_id), {})
            original_user_attrs = original_user.get("attributes", {})
            original_user_name = (
                original_user_attrs.get("full_name") or original_user_attrs.get("name") or "Unknown"
            )

            # Candidates are the users rostered in the schedule's rotations.
            rotation_users: set[str] = set()
            semaphore = asyncio.Semaphore(10)

            # Rotations come from their own endpoint: Api::V1::ScheduleSerializer
            # renders no schedule_rotations relationship (only owner_user and
            # escalation_policies), so reading them off GET /v1/schedules/{id}
            # always found none and no candidate was ever recommended.
            # Each roster read reports whether its page budget cut it short.
            rotations_report: dict[str, Any] = {}
            try:
                rotations = await _fetch_all_pages(
                    f"/v1/schedules/{schedule_id}/schedule_rotations",
                    semaphore,
                    required=True,
                    report=rotations_report,
                )
            except (RootlyAPIError, httpx2.TransportError) as exc:
                # A schedule that could not be read is not a schedule without
                # rotations. Treating a failure as an empty list said the
                # schedule "may not have any rotations configured" -- pointing
                # the caller at the schedule's setup when the id was wrong or
                # the token could not see it.
                schedule_status = exc.status_code if isinstance(exc, RootlyAPIError) else None
                upstream_error = (
                    exc.message
                    if isinstance(exc, RootlyAPIError)
                    else f"{type(exc).__name__}: {exc}"
                )
                if schedule_status is not None:
                    answered = f"upstream answered {schedule_status} for its rotations"
                else:
                    # No status is not "no answer": a transport error or a
                    # failure past the first page. Say what happened.
                    answered = f"reading its rotations failed ({upstream_error})"
                hint = (
                    " Rootly answers 404 both for a schedule that does not exist and "
                    "for one this token cannot see, so confirm the id with "
                    "list_schedules and check the token's access before reading this "
                    "as a configuration problem."
                    if schedule_status in (403, 404)
                    else " This is an upstream failure, not a schedule without rotations."
                )
                return mcp_error.tool_error(
                    f"Cannot read schedule {schedule_id}: {answered}.{hint}",
                    "execution_error",
                    details={
                        "schedule_id": schedule_id,
                        "upstream_status": schedule_status,
                        "upstream_error": upstream_error,
                    },
                )

            rotation_ids = [
                str(rotation["id"])
                for rotation in rotations
                if isinstance(rotation, dict) and rotation.get("id")
            ]

            # A rotation whose membership could not be read is unknown, not
            # empty. Counted rather than dropped, so a candidate missing because
            # of a failed request is never scored as a schedule with nobody in it.
            rotation_failures = 0
            member_reports: dict[str, dict[str, Any]] = {rid: {} for rid in rotation_ids}

            if rotation_ids:
                # `required=True` raises on a failed read rather than returning
                # `[]`: an empty rotation and an unreadable one must not arrive
                # looking the same. `return_exceptions` turns the raise into a
                # counted failure for that rotation alone.
                rotation_results = await asyncio.gather(
                    *(
                        _fetch_all_pages(
                            f"/v1/schedule_rotations/{rotation_id}/schedule_rotation_users",
                            semaphore,
                            required=True,
                            report=member_reports[rotation_id],
                        )
                        for rotation_id in rotation_ids
                    ),
                    return_exceptions=True,
                )

                for result in rotation_results:
                    if not isinstance(result, list):
                        rotation_failures += 1
                        continue
                    for rotation_user in result:
                        # ScheduleRotationUserSerializer renders the member as
                        # a plain `user_id` attribute; it has no relationships.
                        attrs = (
                            rotation_user.get("attributes")
                            if isinstance(rotation_user, dict)
                            else None
                        ) or {}
                        member_id = attrs.get("user_id")
                        if member_id is not None:
                            rotation_users.add(str(member_id))

            # Nothing readable and something failed: recommending from an empty
            # candidate list would be indistinguishable from a schedule whose
            # rotations are genuinely unstaffed.
            if rotation_failures and not rotation_users:
                return mcp_error.tool_error(
                    f"Cannot read rotation membership for schedule {schedule_id}: "
                    f"{rotation_failures} of {len(rotation_ids)} rotation(s) failed to "
                    "load and none of the rest named anyone, so there is no candidate "
                    "list to recommend from. This is an upstream failure rather than "
                    "an unstaffed schedule.",
                    "execution_error",
                    details={
                        "schedule_id": schedule_id,
                        "rotations_total": len(rotation_ids),
                        "rotations_failed": rotation_failures,
                    },
                )

            # Fetch shifts to calculate current load for rotation users
            # (concurrent pagination via _fetch_all_pages). Load is only ever
            # read for rotation users, so they go upstream as `user_ids[]`:
            # fetching the workspace to keep a handful of rows could push a
            # candidate's shifts past the last page and score them as free.
            shift_params: dict[str, Any] = {
                "from": f"{start_date}T00:00:00Z" if "T" not in start_date else start_date,
                "to": f"{end_date}T23:59:59Z" if "T" not in end_date else end_date,
                "include": "user",
                "user_ids[]": sorted(rotation_users),
            }

            def _merge_users(included: list[dict[str, Any]]) -> None:
                for resource in included:
                    if resource.get("type") == "users":
                        uid = resource.get("id")
                        if isinstance(uid, str):
                            users_map[uid] = resource

            fetch_report: dict[str, Any] = {}
            if rotation_users:
                all_shifts = await _fetch_all_pages(
                    "/v1/shifts",
                    semaphore,
                    extra_params=shift_params,
                    on_included=_merge_users,
                    required=True,
                    report=fetch_report,
                )
            else:
                # No candidates to score. An empty `user_ids[]` is dropped
                # rather than matching nobody, so asking anyway would fetch the
                # workspace to answer a question that already has no answer.
                all_shifts = []

            # Calculate load per user
            user_load: dict[str, float] = {}
            for shift in all_shifts:
                attrs = shift.get("attributes", {})
                relationships = shift.get("relationships", {})

                user_rel = relationships.get("user", {}).get("data") or {}
                raw_user_id = user_rel.get("id")

                # Skip shifts without a user
                if not raw_user_id:
                    continue

                user_id = str(raw_user_id)

                starts_at = attrs.get("starts_at")
                ends_at = attrs.get("ends_at")
                hours = 0.0
                if starts_at and ends_at:
                    try:
                        start_dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                        end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                        hours = (end_dt - start_dt).total_seconds() / 3600
                    except (ValueError, AttributeError):
                        pass

                user_load[user_id] = user_load.get(user_id, 0.0) + hours

            # Find recommendations from rotation users
            recommendations = []
            for user_id in rotation_users:
                if user_id in exclude_set:
                    continue

                user_info = users_map.get(user_id, {})
                user_attrs = user_info.get("attributes", {})
                user_name = user_attrs.get("full_name") or user_attrs.get("name") or "Unknown"

                current_hours = round(user_load.get(user_id, 0.0), 1)

                # Generate reason based on load
                if current_hours == 0:
                    reason = "Already in rotation, no current load"
                elif current_hours < 24:
                    reason = "Already in rotation, low load"
                elif current_hours < 48:
                    reason = "Same team, moderate availability"
                else:
                    reason = "In rotation, but higher load"

                recommendations.append(
                    {
                        "user_id": int(user_id) if user_id.isdigit() else user_id,
                        "user_name": user_name,
                        "current_hours_in_period": current_hours,
                        "reason": reason,
                    }
                )

            # Sort by load (lowest first)
            recommendations.sort(key=lambda x: x["current_hours_in_period"])

            # Build override payload for top recommendation
            override_payload = None
            if recommendations:
                top_rec = recommendations[0]
                # Format dates for API
                override_starts = f"{start_date}T00:00:00Z" if "T" not in start_date else start_date
                override_ends = f"{end_date}T23:59:59Z" if "T" not in end_date else end_date

                override_payload = {
                    "schedule_id": schedule_id,
                    "user_id": top_rec["user_id"],
                    "starts_at": override_starts,
                    "ends_at": override_ends,
                }

            # Build response with optional warning
            fetch_meta = _shift_fetch_meta(fetch_report, shift_params["to"])
            response: dict[str, Any] = {
                "schedule_name": schedule_name,
                "original_user": {
                    "id": original_user_id,
                    "name": original_user_name,
                },
                "period": {
                    "start": start_date,
                    "end": end_date,
                },
                "recommended_replacements": recommendations[:5],  # Top 5
                "override_payload": override_payload,
                **({"meta": fetch_meta} if fetch_meta else {}),
            }

            # Add warning if no recommendations available. Reaching here with no
            # rotation users means every rotation was read successfully and named
            # nobody -- the unreadable case returned above -- so the claim about
            # configuration is one this can now actually make.
            if not rotation_users:
                response["warning"] = (
                    "No rotation users found for this schedule. The schedule may not have any rotations configured."
                )
            elif not recommendations:
                response["warning"] = (
                    "All rotation users are either excluded or the original user. No recommendations available."
                )

            partial_notes: list[str] = []
            if rotation_failures:
                # Candidates were found, so the call still answers, but it is
                # drawn from part of the rotation and says which part.
                partial_notes.append(
                    f"{rotation_failures} of {len(rotation_ids)} rotation(s) could not be "
                    "read, so anyone rostered only in those is missing from these "
                    "recommendations and from the load figures."
                )

            # A roster read that hit its page budget is short, not failed. Every
            # candidate it did return is genuinely in the rotation and scored on
            # real load, so the ranking is still right for those it lists -- it
            # may just miss someone better. That is the same trade the shift
            # fetch makes, so warn and still recommend rather than refuse.
            truncated_reads: list[str] = []
            if rotations_report.get("truncated"):
                truncated_reads.append(
                    f"the schedule's rotations ({_pages_fetched_phrase(rotations_report)})"
                )
            truncated_rotations = [
                rid for rid, report in member_reports.items() if report.get("truncated")
            ]
            if truncated_rotations:
                truncated_reads.append(
                    "the members of rotation(s) "
                    + ", ".join(
                        f"{rid} ({_pages_fetched_phrase(member_reports[rid])})"
                        for rid in sorted(truncated_rotations)
                    )
                )
            if truncated_reads:
                partial_notes.append(
                    "The page limit cut short the read of "
                    + " and ".join(truncated_reads)
                    + ", so anyone rostered past it is missing from these "
                    "recommendations; a lighter-loaded candidate may exist."
                )
                roster_meta = response.setdefault("meta", {})
                roster_meta["truncated"] = True
                roster_meta["roster_truncated"] = True

            if partial_notes:
                response["partial_rotation_warning"] = " ".join(partial_notes)

            return response

        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to create override recommendation: {error_message}",
                error_type,
                details={
                    "params": {
                        "schedule_id": schedule_id,
                        "original_user_id": original_user_id,
                    },
                    "exception_type": type(e).__name__,
                    "traceback": traceback.format_exc(),
                },
            )

    # Individual health-risk profiling is unavailable in hosted deployments.
    # Omit registration so direct calls and Code Mode cannot access it either.
    if not enable_oncall_health:
        return

    @mcp.tool(
        annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            open_world_hint=True,
        ),
    )
    async def check_oncall_health_risk(
        start_date: Annotated[
            str,
            Field(description="Start date for the on-call period (ISO 8601, e.g., '2026-02-09')"),
        ],
        end_date: Annotated[
            str,
            Field(description="End date for the on-call period (ISO 8601, e.g., '2026-02-15')"),
        ],
        och_analysis_id: Annotated[
            int | None,
            Field(
                description="On-Call Health analysis ID. If not provided, uses the latest analysis"
            ),
        ] = None,
        och_threshold: Annotated[
            float,
            Field(description="OCH score threshold for at-risk classification (default: 50.0)"),
        ] = 50.0,
        include_replacements: Annotated[
            bool,
            Field(description="Include recommended replacement responders (default: true)"),
        ] = True,
    ) -> dict:
        """Check if any at-risk responders (based on On-Call Health analysis) are scheduled for on-call.

        Integrates with On-Call Health (oncallhealth.ai) to identify responders with elevated
        workload health risk and checks if they are scheduled during the specified period.
        Optionally recommends safe replacement responders.

        Privacy: This tool surfaces identifiable employee workload health data from On-Call Health.
        It is an opt-in feature — an administrator must explicitly configure the ONCALLHEALTH_API_KEY
        environment variable to enable it.

        Available only in self-hosted deployments. Requires ONCALLHEALTH_API_KEY environment variable.
        """
        try:
            date_error = _date_argument_error(
                {"start_date": start_date, "end_date": end_date}, required=True
            )
            if date_error:
                return mcp_error.tool_error(
                    f"Failed to check health risk: {date_error}",
                    "validation_error",
                    details={"start_date": start_date, "end_date": end_date},
                )

            # Validate OCH API key is configured
            if not os.environ.get("ONCALLHEALTH_API_KEY"):
                raise PermissionError(
                    "ONCALLHEALTH_API_KEY environment variable required. "
                    "Get your key from oncallhealth.ai/settings/api-keys"
                )

            och_client = OnCallHealthClient()

            # 1. Get OCH analysis (by ID or latest)
            try:
                if och_analysis_id:
                    analysis = await och_client.get_analysis(och_analysis_id)
                else:
                    analysis = await och_client.get_latest_analysis()
                    och_analysis_id = analysis.get("id")
            except httpx2.HTTPStatusError as e:
                raise ConnectionError(f"Failed to fetch On-Call Health data: {e}")
            except ValueError as e:
                raise ValueError(str(e))

            # 2. Extract at-risk and safe users
            at_risk_users, safe_users = och_client.extract_at_risk_users(
                analysis, threshold=och_threshold
            )

            if not at_risk_users:
                return {
                    "period": {"start": start_date, "end": end_date},
                    "och_analysis_id": och_analysis_id,
                    "och_threshold": och_threshold,
                    "at_risk_scheduled": [],
                    "at_risk_not_scheduled": [],
                    "recommended_replacements": [],
                    "summary": {
                        "total_at_risk": 0,
                        "at_risk_scheduled": 0,
                        "action_required": False,
                        "message": "No users above health risk threshold.",
                    },
                }

            # 3. Get shifts for the period
            all_shifts = []
            users_map = {}
            schedules_map = {}

            # Fetch lookup maps
            lookup_users, lookup_schedules, lookup_teams = await _fetch_users_and_schedules_maps()
            users_map.update({str(k): v for k, v in lookup_users.items()})
            schedules_map.update({str(k): v for k, v in lookup_schedules.items()})

            # Fetch shifts (concurrent pagination via _fetch_all_pages).
            #
            # `/v1/shifts` takes `from`/`to` and nothing else: it has no
            # `filter[...]` parameters, and an unsupported query parameter is
            # ignored rather than rejected. Asking with `filter[starts_at_lte]`
            # therefore applied no date bound at all, and every shift the
            # endpoint returned was correlated against the at-risk users and
            # reported as "scheduled for the period" -- a shift from a year
            # earlier could raise action_required for a week it had nothing to
            # do with.
            #
            # Only the users being reported on can appear in the answer, so they
            # go upstream as `user_ids[]` as well. Bound once here and reused for
            # the scoring below, so the users fetched and the users scored cannot
            # drift apart.
            replacement_candidates = safe_users[:5] if include_replacements else []
            examined_user_ids = sorted(
                {
                    str(user["rootly_user_id"])
                    for user in [*at_risk_users, *replacement_candidates]
                    if user.get("rootly_user_id")
                }
            )
            shift_params: dict[str, Any] = {
                "from": start_date if "T" in start_date else f"{start_date}T00:00:00Z",
                "to": end_date if "T" in end_date else f"{end_date}T23:59:59Z",
                "include": "user",
            }
            if examined_user_ids:
                shift_params["user_ids[]"] = examined_user_ids

            def _merge_users_and_schedules(included: list[dict[str, Any]]) -> None:
                for resource in included:
                    rid = resource.get("id")
                    if not isinstance(rid, str):
                        continue
                    if resource.get("type") == "users":
                        users_map[rid] = resource
                    elif resource.get("type") == "schedules":
                        schedules_map[rid] = resource

            fetch_report: dict[str, Any] = {}
            all_shifts.extend(
                await _fetch_all_pages(
                    "/v1/shifts",
                    asyncio.Semaphore(10),
                    extra_params=shift_params,
                    on_included=_merge_users_and_schedules,
                    required=True,
                    report=fetch_report,
                )
            )

            # 5. Correlate: which at-risk users are scheduled?
            at_risk_scheduled = []
            at_risk_not_scheduled = []

            for user in at_risk_users:
                rootly_id = user.get("rootly_user_id")
                if not rootly_id:
                    continue

                rootly_id_str = str(rootly_id)

                # Find shifts for this user
                user_shifts = []
                for shift in all_shifts:
                    relationships = shift.get("relationships", {})
                    user_rel = relationships.get("user", {}).get("data") or {}
                    shift_user_id = str(user_rel.get("id", ""))

                    if shift_user_id == rootly_id_str:
                        attrs = shift.get("attributes", {})
                        # From the attribute, not a `schedule` relationship:
                        # `/v1/shifts` has no such relationship to include, so
                        # reading one named every schedule "Unknown". The
                        # sibling tools all resolve it this way.
                        schedule_id = str(attrs.get("schedule_id") or "")
                        schedule_info = schedules_map.get(schedule_id, {})
                        schedule_name = schedule_info.get("attributes", {}).get("name", "Unknown")

                        starts_at = attrs.get("starts_at")
                        ends_at = attrs.get("ends_at")
                        hours = 0.0
                        if starts_at and ends_at:
                            try:
                                start_dt = datetime.fromisoformat(starts_at.replace("Z", "+00:00"))
                                end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                                hours = (end_dt - start_dt).total_seconds() / 3600
                            except (ValueError, AttributeError):
                                pass

                        user_shifts.append(
                            {
                                "schedule_id": schedule_id,
                                "schedule_name": schedule_name,
                                "starts_at": starts_at,
                                "ends_at": ends_at,
                                "hours": round(hours, 1),
                            }
                        )

                if user_shifts:
                    total_hours = sum(s["hours"] for s in user_shifts)
                    at_risk_scheduled.append(
                        {
                            "user_name": user["user_name"],
                            "user_id": int(rootly_id),
                            "och_score": user["och_score"],
                            "risk_level": user["risk_level"],
                            "health_risk_score": user["health_risk_score"],
                            "total_hours": round(total_hours, 1),
                            "shifts": user_shifts,
                        }
                    )
                else:
                    at_risk_not_scheduled.append(
                        {
                            "user_name": user["user_name"],
                            "user_id": int(rootly_id) if rootly_id else None,
                            "och_score": user["och_score"],
                            "risk_level": user["risk_level"],
                        }
                    )

            # 6. Get recommended replacements (if requested)
            recommended_replacements = []
            if include_replacements and replacement_candidates:
                # The same slice the shift query was built from, so the users
                # scored here and the users fetched above cannot drift apart:
                # scoring a user whose shifts were never requested would report
                # them as free.
                for user in replacement_candidates:
                    rootly_id = user.get("rootly_user_id")
                    if not rootly_id:
                        continue

                    rootly_id_str = str(rootly_id)
                    user_hours = 0.0

                    for shift in all_shifts:
                        relationships = shift.get("relationships", {})
                        user_rel = relationships.get("user", {}).get("data") or {}
                        shift_user_id = str(user_rel.get("id", ""))

                        if shift_user_id == rootly_id_str:
                            attrs = shift.get("attributes", {})
                            starts_at = attrs.get("starts_at")
                            ends_at = attrs.get("ends_at")
                            if starts_at and ends_at:
                                try:
                                    start_dt = datetime.fromisoformat(
                                        starts_at.replace("Z", "+00:00")
                                    )
                                    end_dt = datetime.fromisoformat(ends_at.replace("Z", "+00:00"))
                                    user_hours += (end_dt - start_dt).total_seconds() / 3600
                                except (ValueError, AttributeError):
                                    pass

                    recommended_replacements.append(
                        {
                            "user_name": user["user_name"],
                            "user_id": int(rootly_id),
                            "och_score": user["och_score"],
                            "risk_level": user["risk_level"],
                            "current_hours_in_period": round(user_hours, 1),
                        }
                    )

            # 7. Build summary
            total_scheduled_hours = sum(u["total_hours"] for u in at_risk_scheduled)
            action_required = len(at_risk_scheduled) > 0

            if action_required:
                message = (
                    f"{len(at_risk_scheduled)} at-risk user(s) scheduled for "
                    f"{total_scheduled_hours} hours. Consider reassignment."
                )
            else:
                message = "No at-risk users are scheduled for the period."

            fetch_meta = _shift_fetch_meta(fetch_report, shift_params["to"])
            return {
                "period": {"start": start_date, "end": end_date},
                "och_analysis_id": och_analysis_id,
                "och_threshold": och_threshold,
                "at_risk_scheduled": at_risk_scheduled,
                "at_risk_not_scheduled": at_risk_not_scheduled,
                "recommended_replacements": recommended_replacements,
                "summary": {
                    "total_at_risk": len(at_risk_users),
                    "at_risk_scheduled": len(at_risk_scheduled),
                    "action_required": action_required,
                    "message": message,
                },
                **({"meta": fetch_meta} if fetch_meta else {}),
            }

        except PermissionError as e:
            return mcp_error.tool_error(str(e), "permission_error")
        except ConnectionError as e:
            return mcp_error.tool_error(str(e), "connection_error")
        except ValueError as e:
            return mcp_error.tool_error(str(e), "validation_error")
        except Exception as e:
            import traceback

            error_type, error_message = mcp_error.categorize_error(e)
            return mcp_error.tool_error(
                f"Failed to check health risk: {error_message}",
                error_type,
                details={
                    "params": {
                        "start_date": start_date,
                        "end_date": end_date,
                        "och_analysis_id": och_analysis_id,
                    },
                    "exception_type": type(e).__name__,
                    "traceback": traceback.format_exc(),
                },
            )
