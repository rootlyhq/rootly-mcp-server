"""The ``investigation.finished`` MCP event, served by polling the investigations API."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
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

EVENT_NAME = "investigation.finished"
TERMINAL_STATUSES = ("completed", "failed", "cancelled")
PAGE_SIZE = 50
MAX_PAGES = 5
RATE_LIMITED_POLL_MS = 60_000

Request = Callable[..., Awaitable[Any]]


class InvestigationFinished(BaseModel):
    """An AI SRE investigation reached a terminal state (completed, failed or cancelled)."""

    investigation_id: str
    status: str
    outcome: str | None = None
    alert_id: str | None = None
    incident_id: str | None = None
    url: str | None = None
    finished_at: str | None = None

    def for_subscription(
        self,
        investigation_id: str | None = None,
        alert_id: str | None = None,
        incident_id: str | None = None,
    ) -> InvestigationFinished | None:
        wanted = (
            (investigation_id, self.investigation_id),
            (alert_id, self.alert_id),
            (incident_id, self.incident_id),
        )
        return self if all(want is None or want == have for want, have in wanted) else None


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _encode_cursor(finished_at: datetime, seen_ids: list[str]) -> str:
    return json.dumps(
        {"t": finished_at.isoformat(), "ids": sorted(seen_ids)}, separators=(",", ":")
    )


def _decode_cursor(cursor: str) -> tuple[datetime, set[str]]:
    try:
        data = json.loads(cursor)
        return _aware(datetime.fromisoformat(data["t"])), {str(item) for item in data["ids"]}
    except (ValueError, KeyError, TypeError) as exc:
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


def _finished_rows(body: dict[str, Any]) -> tuple[list[tuple[datetime, dict[str, Any]]], int]:
    """The terminal rows with a finish time, and how many rows the page held."""
    data = body.get("data") or []
    resources = [data] if isinstance(data, dict) else data
    rows = []
    for resource in resources:
        attributes = {"id": resource.get("id"), **(resource.get("attributes") or {})}
        if attributes.get("status") in TERMINAL_STATUSES and attributes.get("finished_at"):
            rows.append((_aware(datetime.fromisoformat(attributes["finished_at"])), attributes))
    return rows, len(resources)


def _event(finished_at: datetime, row: dict[str, Any]) -> Event:
    payload = InvestigationFinished(
        investigation_id=row["id"],
        status=row["status"],
        outcome=row.get("outcome"),
        alert_id=row.get("alert_id"),
        incident_id=row.get("incident_id"),
        url=row.get("url"),
        finished_at=row["finished_at"],
    )
    return Event(
        data=payload.model_dump(),
        event_id=f"{row['id']}:{row['finished_at']}",
        timestamp=finished_at,
    )


def build_investigation_reader(
    make_authenticated_request: Request,
) -> Callable[[EventPoll], Awaitable[EventBatch]]:
    """Build the reader for ``investigation.finished``, using the caller's own token."""

    async def fetch(arguments: dict[str, Any], page: int) -> Any:
        investigation_id = arguments.get("investigation_id")
        if investigation_id:
            path, params = f"/v1/ai/investigations/{quote(str(investigation_id), safe='')}", None
        else:
            path = "/v1/ai/investigations"
            params = {
                "page[size]": PAGE_SIZE,
                "page[number]": page,
                "filter[status]": ",".join(TERMINAL_STATUSES),
            }
            for key in ("alert_id", "incident_id"):
                if arguments.get(key):
                    params[f"filter[{key}]"] = arguments[key]
        kwargs = {"params": params} if params else {}
        try:
            response = await make_authenticated_request("GET", path, **kwargs)
            response.raise_for_status()
        except RootlyAuthenticationError as exc:
            raise MCPError(
                FORBIDDEN, "Rootly rejected the token for AI SRE investigations"
            ) from exc
        except Exception as exc:
            status = _status_code(exc)
            if status in (401, 403):
                raise MCPError(
                    FORBIDDEN, "Rootly rejected the token for AI SRE investigations"
                ) from exc
            if status == 404:
                raise MCPError(NOT_FOUND, "Investigation not found") from exc
            raise
        return response

    async def read(poll: EventPoll) -> EventBatch:
        since, seen = _decode_cursor(poll.cursor) if poll.cursor is not None else (None, set())
        try:
            response = await fetch(poll.arguments, 1)
        except Exception as exc:
            if _status_code(exc) == 429:
                return EventBatch(cursor=poll.cursor, next_poll_ms=RATE_LIMITED_POLL_MS)
            raise

        if since is None:
            return EventBatch(cursor=_encode_cursor(_server_now(response), []))

        collected: dict[str, tuple[datetime, dict[str, Any]]] = {}
        single = bool(poll.arguments.get("investigation_id"))
        page = 1
        more = False
        while True:
            rows, page_size = _finished_rows(response.json())
            page_has_fresh = False
            for at, row in rows:
                if at > since or (at == since and row["id"] not in seen):
                    collected.setdefault(row["id"], (at, row))
                    page_has_fresh = True
            more = not single and page_size >= PAGE_SIZE and page_has_fresh
            if not more or page >= MAX_PAGES:
                break
            page += 1
            try:
                response = await fetch(poll.arguments, page)
            except Exception as exc:
                if _status_code(exc) == 429:
                    break
                raise

        fresh = sorted(collected.values(), key=lambda item: (item[0], item[1]["id"]))
        if not fresh:
            return EventBatch(cursor=poll.cursor)

        newest = fresh[-1][0]
        seen_at_newest = {row["id"] for at, row in fresh if at == newest}
        if newest == since:
            seen_at_newest |= seen
        return EventBatch(
            events=[_event(at, row) for at, row in fresh],
            cursor=_encode_cursor(newest, list(seen_at_newest)),
            truncated=more,
        )

    return read


def register_investigation_events(
    mcp: Any, make_authenticated_request: Request, *, push: bool = True
) -> None:
    """Serve ``investigation.finished`` from the caller's own view of the API.

    Hosted deployments pass ``push=False``: they run stateless replicas that cannot hold
    an ``events/stream`` response open, so clients poll instead.
    """
    from fastmcp_events import EventsExtension

    extension = EventsExtension(push=push)
    extension.event(EVENT_NAME)(InvestigationFinished)
    extension.reader(InvestigationFinished)(build_investigation_reader(make_authenticated_request))
    mcp.add_extension(extension)
