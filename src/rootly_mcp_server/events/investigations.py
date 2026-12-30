"""The ``investigation.finished`` MCP event, served by polling the investigations API."""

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
from ..validators import path_segment

INVALID_PARAMS = -32602
NOT_FOUND = -32023
FORBIDDEN = -32024

EVENT_NAME = "investigation.finished"
TERMINAL_STATUSES = ("completed", "failed", "cancelled")
PAGE_SIZE = 50
MAX_PAGES = 5
RATE_LIMITED_POLL_MS = 60_000
# The list is ordered by creation time, not finish time, so a long run finishes behind
# newer ones. Reading stops once a page only holds runs created this long before the
# cursor, which bounds how long a run may take and still be seen when it finishes.
LOOKBACK = timedelta(hours=2)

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


def _encode_cursor(
    finished_at: datetime, seen_ids: list[str], scanned_at: datetime | None = None
) -> str:
    cursor: dict[str, Any] = {"t": finished_at.isoformat(), "ids": sorted(seen_ids)}
    if scanned_at is not None:
        cursor["s"] = scanned_at.isoformat()
    return json.dumps(cursor, separators=(",", ":"))


def _decode_cursor(cursor: str) -> tuple[datetime, set[str], datetime | None]:
    """The newest delivered finish time, the ids delivered at that instant, and the server
    time of the last scan (absent in older cursors)."""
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
    """A page's finished rows, how many rows it held, and whether older pages may matter.

    Older pages can matter while this page holds a run created at or after ``horizon``
    (or one whose creation time is unknown).
    """
    data = body.get("data") or []
    resources = [data] if isinstance(data, dict) else data
    rows = []
    reaches_back = False
    for resource in resources:
        attributes = {"id": resource.get("id"), **(resource.get("attributes") or {})}
        created = _parse_time(attributes.get("created_at"))
        if created is None or created >= horizon:
            reaches_back = True
        finished = _parse_time(attributes.get("finished_at"))
        if attributes.get("status") in TERMINAL_STATUSES and finished is not None:
            rows.append((finished, attributes))
    return rows, len(resources), reaches_back


def _initial_cursor(response: Any, rows: list[tuple[datetime, dict[str, Any]]]) -> str:
    """Start after everything that has already finished.

    The ``Date`` header has whole-second precision, so a run that finished earlier in that
    second can sit after it. Start from the newest finish time seen when it is later, and
    remember the runs at that instant so they are not delivered as new.
    """
    start = _server_now(response)
    newest = max((at for at, _row in rows), default=None)
    if newest is not None and newest > start:
        start = newest
    return _encode_cursor(
        start, [row["id"] for at, row in rows if at == start], _server_now(response)
    )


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
            path, params = (
                f"/v1/ai/investigations/{path_segment(investigation_id, 'investigation_id')}",
                None,
            )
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

    async def scan(
        arguments: dict[str, Any], horizon_of: Callable[[Any], datetime]
    ) -> tuple[list[tuple[datetime, dict[str, Any]]], bool, Any]:
        """Read pages newest-created first until the lookback horizon or the page cap.

        Returns the finished rows, whether pages were left unread inside the horizon, and
        the first response (for its server clock).
        """
        single = bool(arguments.get("investigation_id"))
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
            # Runs that finish from now on were created no earlier than the lookback before
            # the last scan, so the window moves forward while nothing finishes.
            now = _server_now(response)
            return min(scanned or since or now, now) - LOOKBACK

        try:
            rows, more, first = await scan(poll.arguments, horizon_of)
        except Exception as exc:
            if _status_code(exc) == 429:
                # Advancing the cursor past a partial read would skip the unread pages.
                return EventBatch(cursor=poll.cursor, next_poll_ms=RATE_LIMITED_POLL_MS)
            raise

        if since is None:
            return EventBatch(cursor=_initial_cursor(first, rows))

        # A run that finishes while pages are being read can land on a page already read.
        # Take only what had finished when the first page was served; the rest waits.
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
