"""Pulse (change event) MCP events, served by polling the pulses API.

Mirrors the monolith ``pulse.created`` webhook event type. Pulses are
deployment or change events that Rootly correlates with incidents.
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


class PulseEvent(BaseModel):
    """A pulse (deployment/change event) was created."""

    pulse_id: str
    summary: str | None = None
    source: str | None = None
    external_url: str | None = None
    labels: list[dict[str, str]] | None = None
    refs: list[dict[str, str]] | None = None
    created_at: str | None = None

    def for_subscription(
        self,
        source: str | None = None,
    ) -> PulseEvent | None:
        if source is not None and source != self.source:
            return None
        return self


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _encode_cursor(
    created_at: datetime, seen_ids: list[str], scanned_at: datetime | None = None
) -> str:
    cursor: dict[str, Any] = {"t": created_at.isoformat(), "ids": sorted(seen_ids)}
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
        if created is not None:
            rows.append((created, attributes))
    return rows, len(resources), reaches_back


def _initial_cursor(response: Any, rows: list[tuple[datetime, dict[str, Any]]]) -> str:
    start = _server_now(response)
    newest = max((at for at, _row in rows), default=None)
    if newest is not None and newest > start:
        start = newest
    return _encode_cursor(
        start, [row["id"] for at, row in rows if at == start], _server_now(response)
    )


def _event(created_at: datetime, row: dict[str, Any]) -> Event:
    labels_raw = row.get("labels")
    refs_raw = row.get("refs")
    payload = PulseEvent(
        pulse_id=row["id"],
        summary=row.get("summary"),
        source=row.get("source"),
        external_url=row.get("external_url"),
        labels=labels_raw if isinstance(labels_raw, list) else None,
        refs=refs_raw if isinstance(refs_raw, list) else None,
        created_at=row.get("created_at"),
    )
    return Event(
        data=payload.model_dump(),
        event_id=f"{row['id']}:{row.get('created_at', '')}",
        timestamp=created_at,
    )


def build_pulse_reader(
    make_authenticated_request: Request,
) -> Callable[[EventPoll], Awaitable[EventBatch]]:
    """Build the reader for pulse events."""

    async def fetch(arguments: dict[str, Any], page: int) -> Any:
        path = "/v1/pulses"
        params: dict[str, Any] = {
            "page[size]": PAGE_SIZE,
            "page[number]": page,
        }
        if arguments.get("source"):
            params["filter[source]"] = arguments["source"]
        try:
            response = await make_authenticated_request("GET", path, params=params)
            response.raise_for_status()
        except RootlyAuthenticationError as exc:
            raise MCPError(FORBIDDEN, "Rootly rejected the token for pulses") from exc
        except Exception as exc:
            status = _status_code(exc)
            if status in (401, 403):
                raise MCPError(FORBIDDEN, "Rootly rejected the token for pulses") from exc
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
            events=[_event(at, row) for at, row in fresh],
            cursor=_encode_cursor(newest, list(seen_at_newest), cutoff),
            truncated=more,
        )

    return read


def register_pulse_events(extension: Any, make_authenticated_request: Request) -> None:
    """Register ``pulse.created`` on a shared ``EventsExtension``."""
    extension.event("pulse.created")(PulseEvent)
    extension.reader(PulseEvent)(build_pulse_reader(make_authenticated_request))
