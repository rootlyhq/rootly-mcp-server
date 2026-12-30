"""Alert lifecycle MCP events, served by polling the alerts API.

Mirrors the monolith webhook event types: ``alert.created`` and
``alert.updated``.  The reader polls ``/v1/alerts`` sorted by ``-created_at``
and delivers new or changed alerts.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from fastmcp_events.extension import Event, EventBatch, EventPoll
from mcp.shared.exceptions import MCPError
from pydantic import BaseModel

from ..exceptions import RootlyAuthenticationError

INVALID_PARAMS = -32602
NOT_FOUND = -32023
FORBIDDEN = -32024

PAGE_SIZE = 50
MAX_PAGES = 5
RATE_LIMITED_POLL_MS = 60_000
LOOKBACK = timedelta(hours=2)

Request = Callable[..., Awaitable[Any]]


class AlertEvent(BaseModel):
    """An alert was created or updated."""

    event_type: str
    alert_id: str
    short_id: str | None = None
    summary: str | None = None
    status: str
    source: str | None = None
    url: str | None = None
    started_at: str | None = None
    acknowledged_at: str | None = None
    resolved_at: str | None = None
    ended_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None

    def for_subscription(
        self,
        alert_id: str | None = None,
        event_type: str | None = None,
        status: str | None = None,
        source: str | None = None,
    ) -> AlertEvent | None:
        if alert_id is not None and alert_id != self.alert_id:
            return None
        if event_type is not None and event_type != self.event_type:
            return None
        if status is not None and status != self.status:
            return None
        if source is not None and source != self.source:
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
    """Distinguish alert.created from alert.updated."""
    created = _parse_time(attributes.get("created_at"))
    if since is None:
        return "alert.created"
    if created is not None and created > since:
        return "alert.created"
    return "alert.updated"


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
    payload = AlertEvent(
        event_type=event_type,
        alert_id=row["id"],
        short_id=row.get("short_id"),
        summary=row.get("summary"),
        status=row.get("status", "unknown"),
        source=row.get("source"),
        url=row.get("url"),
        started_at=row.get("started_at"),
        acknowledged_at=row.get("acknowledged_at"),
        resolved_at=row.get("resolved_at"),
        ended_at=row.get("ended_at"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )
    return Event(
        data=payload.model_dump(),
        event_id=f"{row['id']}:{event_type}:{row.get('updated_at', '')}",
        timestamp=updated_at,
    )


def build_alert_reader(
    make_authenticated_request: Request,
) -> Callable[[EventPoll], Awaitable[EventBatch]]:
    """Build the reader for alert lifecycle events."""

    async def fetch(arguments: dict[str, Any], page: int) -> Any:
        alert_id = arguments.get("alert_id")
        if alert_id:
            path = f"/v1/alerts/{quote(str(alert_id), safe='')}"
            params = None
        else:
            path = "/v1/alerts"
            params: dict[str, Any] = {
                "page[size]": PAGE_SIZE,
                "page[number]": page,
            }
            if arguments.get("status"):
                params["filter[status]"] = arguments["status"]
            if arguments.get("source"):
                params["filter[source]"] = arguments["source"]
        kwargs = {"params": params} if params else {}
        try:
            response = await make_authenticated_request("GET", path, **kwargs)
            response.raise_for_status()
        except RootlyAuthenticationError as exc:
            raise MCPError(FORBIDDEN, "Rootly rejected the token for alerts") from exc
        except Exception as exc:
            status = _status_code(exc)
            if status in (401, 403):
                raise MCPError(FORBIDDEN, "Rootly rejected the token for alerts") from exc
            if status == 404:
                raise MCPError(NOT_FOUND, "Alert not found") from exc
            raise
        return response

    async def scan(
        arguments: dict[str, Any], horizon_of: Callable[[Any], datetime]
    ) -> tuple[list[tuple[datetime, dict[str, Any]]], bool, Any]:
        single = bool(arguments.get("alert_id"))
        first = response = await fetch(arguments, 1)
        horizon = horizon_of(first)
        rows: list[tuple[datetime, dict[str, Any]]] = []
        page = 1
        while True:
            page_rows, page_size, reaches_back = _read_page(response.json(), horizon)
            rows.extend(page_rows)
            more = not single and page_size >= PAGE_SIZE and reaches_back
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


def register_alert_events(
    extension: Any, make_authenticated_request: Request
) -> None:
    """Register ``alert.updated`` on a shared ``EventsExtension``."""
    extension.event("alert.updated")(AlertEvent)
    extension.reader(AlertEvent)(build_alert_reader(make_authenticated_request))
