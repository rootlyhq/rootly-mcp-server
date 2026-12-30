"""Action item MCP events, served by polling the action items API.

Delivers events when action items are created or change status (e.g. completed).
Polls ``/v1/action_items`` by ``updated_at``.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

from fastmcp_events.extension import Event, EventBatch, EventPoll
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel

from ..exceptions import RootlyAuthenticationError

INVALID_PARAMS = -32602
FORBIDDEN = -32024

PAGE_SIZE = 50
MAX_PAGES = 5
RATE_LIMITED_POLL_MS = 60_000
LOOKBACK = timedelta(hours=2)

Request = Callable[..., Awaitable[Any]]


class ActionItemEvent(BaseModel):
    """An action item was created or its status changed."""

    event_type: str
    action_item_id: str
    summary: str | None = None
    description: str | None = None
    status: str
    priority: str | None = None
    kind: str | None = None
    due_date: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    def for_subscription(
        self,
        status: str | None = None,
        priority: str | None = None,
        kind: str | None = None,
    ) -> ActionItemEvent | None:
        if status is not None and status != self.status:
            return None
        if priority is not None and priority != self.priority:
            return None
        if kind is not None and kind != self.kind:
            return None
        return self


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _encode_cursor(
    updated_at: datetime, seen_ids: list[str], scanned_at: datetime | None = None
) -> str:
    cursor: dict[str, Any] = {"t": updated_at.isoformat(), "ids": sorted(seen_ids)}
    if scanned_at is not None:
        cursor["s"] = scanned_at.isoformat()
    return json.dumps(cursor, separators=(",", ":"))


def _decode_cursor(cursor: str) -> tuple[datetime, set[str], datetime | None]:
    try:
        data = json.loads(cursor)
        scanned = data.get("s")
        return (
            _aware(datetime.fromisoformat(data["t"])),
            {str(item) for item in data["ids"]},
            _aware(datetime.fromisoformat(scanned)) if scanned is not None else None,
        )
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise MCPError(INVALID_PARAMS, "Invalid cursor") from exc


def _server_now(response: Any) -> datetime:
    header = (getattr(response, "headers", None) or {}).get("date")
    if header:
        try:
            return _aware(parsedate_to_datetime(header))
        except (TypeError, ValueError):
            pass
    return datetime.now(UTC)


def _status_code(exc: Exception) -> int | None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _parse_time(value: Any) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return None


def _infer_event_type(attributes: dict[str, Any], since: datetime | None) -> str:
    created = _parse_time(attributes.get("created_at"))
    if since is None:
        return "action_item.created"
    if created is not None and created > since:
        return "action_item.created"
    return "action_item.updated"


def _read_page(
    body: dict[str, Any], horizon: datetime
) -> tuple[list[tuple[datetime, dict[str, Any]]], int, bool]:
    data = body.get("data") or []
    resources = [data] if isinstance(data, dict) else data
    rows = []
    reaches_back = False
    for resource in resources:
        attributes = {"id": resource.get("id"), **(resource.get("attributes") or {})}
        created = _parse_time(attributes.get("created_at"))
        if created is None or created >= horizon:
            reaches_back = True
        updated = _parse_time(attributes.get("updated_at"))
        if updated is not None:
            rows.append((updated, attributes))
    return rows, len(resources), reaches_back


def _initial_cursor(response: Any, rows: list[tuple[datetime, dict[str, Any]]]) -> str:
    start = _server_now(response)
    newest = max((at for at, _row in rows), default=None)
    if newest is not None and newest > start:
        start = newest
    return _encode_cursor(
        start, [row["id"] for at, row in rows if at == start], _server_now(response)
    )


def _event(updated_at: datetime, row: dict[str, Any], event_type: str) -> Event:
    payload = ActionItemEvent(
        event_type=event_type,
        action_item_id=row["id"],
        summary=row.get("summary"),
        description=row.get("description"),
        status=row.get("status", "unknown"),
        priority=row.get("priority"),
        kind=row.get("kind"),
        due_date=row.get("due_date"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )
    return Event(
        data=payload.model_dump(),
        event_id=f"{row['id']}:{event_type}:{row.get('updated_at', '')}",
        timestamp=updated_at,
    )


def build_action_item_reader(
    make_authenticated_request: Request,
) -> Callable[[EventPoll], Awaitable[EventBatch]]:
    """Build the reader for action item events."""

    async def fetch(arguments: dict[str, Any], page: int) -> Any:
        path = "/v1/action_items"
        params: dict[str, Any] = {
            "page[size]": PAGE_SIZE,
            "page[number]": page,
            "sort": "-updated_at",
        }
        if arguments.get("status"):
            params["filter[status]"] = arguments["status"]
        if arguments.get("priority"):
            params["filter[priority]"] = arguments["priority"]
        if arguments.get("kind"):
            params["filter[kind]"] = arguments["kind"]
        try:
            response = await make_authenticated_request("GET", path, params=params)
            response.raise_for_status()
        except RootlyAuthenticationError as exc:
            raise MCPError(FORBIDDEN, "Rootly rejected the token for action items") from exc
        except Exception as exc:
            status = _status_code(exc)
            if status in (401, 403):
                raise MCPError(FORBIDDEN, "Rootly rejected the token for action items") from exc
            raise
        return response

    async def scan(
        arguments: dict[str, Any], horizon_of: Callable[[Any], datetime]
    ) -> tuple[list[tuple[datetime, dict[str, Any]]], bool, Any]:
        first = response = await fetch(arguments, 1)
        horizon = horizon_of(first)
        rows: list[tuple[datetime, dict[str, Any]]] = []
        page = 1
        while True:
            page_rows, page_size, reaches_back = _read_page(response.json(), horizon)
            rows.extend(page_rows)
            more = page_size >= PAGE_SIZE and reaches_back
            if not more or page >= MAX_PAGES:
                return rows, more, first
            page += 1
            response = await fetch(arguments, page)

    async def read(poll: EventPoll) -> EventBatch:
        since, seen, scanned = (
            _decode_cursor(poll.cursor) if poll.cursor is not None else (None, set(), None)
        )

        def horizon_of(response: Any) -> datetime:
            now = _server_now(response)
            return min(scanned or since or now, now) - LOOKBACK

        try:
            rows, more, first = await scan(poll.arguments, horizon_of)
        except Exception as exc:
            if _status_code(exc) == 429:
                return EventBatch(cursor=poll.cursor, next_poll_ms=RATE_LIMITED_POLL_MS)
            raise

        if since is None:
            return EventBatch(cursor=_initial_cursor(first, rows))

        cutoff = _server_now(first)

        collected: dict[str, tuple[datetime, dict[str, Any]]] = {}
        for at, row in rows:
            if at <= cutoff and (at > since or (at == since and row["id"] not in seen)):
                collected.setdefault(row["id"], (at, row))

        fresh = sorted(collected.values(), key=lambda item: (item[0], item[1]["id"]))
        if not fresh:
            return EventBatch(cursor=_encode_cursor(since, list(seen), cutoff), truncated=more)

        newest = fresh[-1][0]
        seen_at_newest = {row["id"] for at, row in fresh if at == newest}
        if newest == since:
            seen_at_newest |= seen
        return EventBatch(
            events=[_event(at, row, _infer_event_type(row, since)) for at, row in fresh],
            cursor=_encode_cursor(newest, list(seen_at_newest), cutoff),
            truncated=more,
        )

    return read


def register_action_item_events(
    extension: Any, make_authenticated_request: Request
) -> None:
    """Register ``action_item.updated`` on a shared ``EventsExtension``."""
    extension.event("action_item.updated")(ActionItemEvent)
    extension.reader(ActionItemEvent)(build_action_item_reader(make_authenticated_request))
