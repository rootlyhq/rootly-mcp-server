"""Unit tests for the ``action_item.updated`` / ``action_item.created`` MCP event reader."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("fastmcp_events")

from fastmcp_events.extension import EventPoll
from mcp.shared.exceptions import MCPError

from rootly_mcp_server.events.action_items import (
    FORBIDDEN,
    ActionItemEvent,
    build_action_item_reader,
)

SERVER_NOW = "Wed, 16 Dec 2026 18:00:00 GMT"
LATER = "Wed, 16 Dec 2026 19:00:00 GMT"
_clock = {"date": LATER}
T1 = "2026-12-16T18:05:00Z"
T2 = "2026-12-16T18:10:00Z"


class _HTTPError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"HTTP {status_code}")
        self.response = Mock(status_code=status_code)


class _ClockHeaders:
    def get(self, key: str, default: Any = None) -> Any:
        return _clock["date"] if key == "date" else default


def _response(body: dict[str, Any], date: str | None = None) -> Mock:
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = body
    response.headers = _ClockHeaders() if date is None else {"date": date}
    return response


def _failing_response(status_code: int) -> Mock:
    response = Mock()
    response.raise_for_status.side_effect = _HTTPError(status_code)
    response.headers = _ClockHeaders()
    return response


def _row(
    action_item_id: str,
    updated_at: str | None = T1,
    created_at: str = "2026-12-16T18:00:00Z",
    **attributes: Any,
) -> dict:
    return {
        "id": action_item_id,
        "type": "action_items",
        "attributes": {
            "summary": f"Fix {action_item_id}",
            "description": "Some description",
            "status": "open",
            "priority": "high",
            "kind": "follow_up",
            "due_date": "2026-12-20",
            "created_at": created_at,
            "updated_at": updated_at,
            **attributes,
        },
    }


def _listing(*rows: dict) -> Mock:
    return _response({"data": list(rows)})


def _poll(cursor: str | None = None, **arguments: Any) -> EventPoll:
    return EventPoll(arguments=arguments, cursor=cursor)


async def _bootstrap(reader: Any, **arguments: Any) -> str:
    _clock["date"] = SERVER_NOW
    try:
        batch = await reader(_poll(None, **arguments))
    finally:
        _clock["date"] = LATER
    assert batch.cursor is not None
    return batch.cursor


@pytest.fixture
def request_mock() -> AsyncMock:
    return AsyncMock(return_value=_listing())


@pytest.fixture
def reader(request_mock: AsyncMock):
    return build_action_item_reader(request_mock)


# --- Bootstrap ---


async def test_first_poll_returns_no_events_and_a_cursor(reader, request_mock):
    request_mock.return_value = _listing(_row("old"))

    batch = await reader(_poll(None))

    assert list(batch.events) == []
    assert batch.cursor


# --- Delivery ---


async def test_new_item_after_cursor_is_emitted_once(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("ai-1", T1))

    first = await reader(_poll(cursor))
    second = await reader(_poll(first.cursor))

    assert [e.data["action_item_id"] for e in first.events] == ["ai-1"]
    assert list(second.events) == []


async def test_item_before_cursor_is_not_emitted(reader, request_mock):
    request_mock.return_value = _listing(_row("old", "2026-12-16T17:00:00Z"))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


async def test_events_are_oldest_first(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("later", T2), _row("earlier", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["action_item_id"] for e in batch.events] == ["earlier", "later"]


async def test_items_at_same_second_not_dropped(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("a", T1))
    first = await reader(_poll(cursor))
    request_mock.return_value = _listing(_row("a", T1), _row("b", T1))

    second = await reader(_poll(first.cursor))

    assert [e.data["action_item_id"] for e in second.events] == ["b"]


# --- Event type inference ---


async def test_new_item_created_after_cursor_is_action_item_created(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("ai-new", T1, created_at="2026-12-16T18:05:00Z")
    )

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "action_item.created"


async def test_updated_item_is_action_item_updated(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("ai-old", T1, created_at="2026-12-16T17:00:00Z")
    )

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "action_item.updated"


# --- Payload shape ---


async def test_payload_has_only_model_fields(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("ai-1", T1, extra_field="should not appear")
    )

    batch = await reader(_poll(cursor))

    assert set(batch.events[0].data) == set(ActionItemEvent.model_fields)
    assert "extra_field" not in str(batch.events[0].data)


async def test_event_id_and_timestamp_are_stable(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("ai-1", T1, created_at="2026-12-16T17:00:00Z")
    )

    event = (await reader(_poll(cursor))).events[0]

    assert event.event_id == f"ai-1:action_item.updated:{T1}"
    assert event.timestamp is not None and event.timestamp.isoformat().startswith(
        "2026-12-16T18:05"
    )


# --- Subscription filtering ---


async def test_status_filter_narrows_upstream_query(reader, request_mock):
    await reader(_poll(None, status="completed"))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[status]"] == "completed"


async def test_priority_filter_narrows_upstream_query(reader, request_mock):
    await reader(_poll(None, priority="high"))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[priority]"] == "high"


async def test_kind_filter_narrows_upstream_query(reader, request_mock):
    await reader(_poll(None, kind="follow_up"))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[kind]"] == "follow_up"


async def test_for_subscription_filters_by_status():
    event = ActionItemEvent(
        event_type="action_item.updated",
        action_item_id="ai-1",
        status="open",
    )
    assert event.for_subscription(status="open") is event
    assert event.for_subscription(status="completed") is None


async def test_for_subscription_filters_by_priority():
    event = ActionItemEvent(
        event_type="action_item.updated",
        action_item_id="ai-1",
        status="open",
        priority="high",
    )
    assert event.for_subscription(priority="high") is event
    assert event.for_subscription(priority="low") is None


async def test_for_subscription_filters_by_kind():
    event = ActionItemEvent(
        event_type="action_item.updated",
        action_item_id="ai-1",
        status="open",
        kind="follow_up",
    )
    assert event.for_subscription(kind="follow_up") is event
    assert event.for_subscription(kind="action_item") is None


# --- Request shape ---


async def test_requests_page_size_and_sort(reader, request_mock):
    await reader(_poll(None))

    params = request_mock.await_args.kwargs["params"]
    assert params["page[size]"] == 50
    assert params["sort"] == "-updated_at"


# --- Auth errors ---


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_failures_are_forbidden(reader, request_mock, status_code):
    request_mock.return_value = _failing_response(status_code)

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))

    assert caught.value.code == FORBIDDEN


async def test_hosted_auth_error_is_forbidden(reader, request_mock):
    from rootly_mcp_server.exceptions import RootlyAuthenticationError

    request_mock.side_effect = RootlyAuthenticationError("Missing Authorization header")

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))

    assert caught.value.code == FORBIDDEN


# --- Rate limiting ---


async def test_rate_limiting_backs_off_without_losing_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _failing_response(429)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_rate_limiting_on_later_page_does_not_advance_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    page_one = _listing(*[_row(f"ai-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


# --- Pagination ---


async def test_full_page_flagged_possibly_incomplete(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(*[_row(f"ai-{i}", T1) for i in range(50)])

    batch = await reader(_poll(cursor))

    assert batch.has_more or batch.truncated


async def test_second_page_read_when_first_full(reader, request_mock):
    cursor = await _bootstrap(reader)
    first_page = _listing(*[_row(f"ai-{i}", T1) for i in range(50)])
    second_page = _listing(_row("ai-late", T2), _row("ai-old", "2026-12-16T17:00:00Z"))
    request_mock.side_effect = [first_page, second_page]

    batch = await reader(_poll(cursor))

    assert len(batch.events) == 51
    polled = request_mock.await_args_list[1:]
    assert [call.kwargs["params"]["page[number]"] for call in polled] == [1, 2]
    assert not batch.truncated


async def test_paging_stops_at_cap_and_flags_truncation(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"ai-{kw['params']['page[number]']}-{i}", T1) for i in range(50)]
    )

    batch = await reader(_poll(cursor))

    assert batch.truncated
    assert request_mock.await_count <= 1 + 5


# --- Cursor handling ---


@pytest.mark.parametrize(
    "cursor",
    ["garbage", "[]", '{"t":"2026-12-16T18:00:00Z"}', '{"t":"nope","ids":[]}', '{"t":1,"ids":[]}'],
)
async def test_malformed_cursor_is_invalid_params(reader, request_mock, cursor):
    with pytest.raises(MCPError) as caught:
        await reader(_poll(cursor))

    assert caught.value.code == -32602
    request_mock.assert_not_awaited()


async def test_cursor_without_scan_time_still_works(reader, request_mock):
    cursor = json.dumps({"t": "2026-12-16T18:00:00+00:00", "ids": []})
    request_mock.return_value = _listing(_row("ai-1", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["action_item_id"] for e in batch.events] == ["ai-1"]


async def test_naive_updated_at_is_read_as_utc(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("ai-1", "2026-12-16T18:05:00"))

    batch = await reader(_poll(cursor))

    assert [e.data["action_item_id"] for e in batch.events] == ["ai-1"]


async def test_item_without_updated_at_is_skipped_not_fatal(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("no-time", None), _row("ok", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["action_item_id"] for e in batch.events] == ["ok"]


async def test_idle_poll_records_scan_time(reader, request_mock):
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert json.loads(batch.cursor)["s"].startswith("2026-12-16T19:00:00")


async def test_item_updated_after_scan_began_waits_for_next_poll(reader, request_mock):
    cursor = await _bootstrap(reader)
    just_after = "2026-12-16T19:00:00.400000Z"
    request_mock.return_value = _listing(
        _row("late", just_after), _row("early", "2026-12-16T18:30:00Z")
    )

    first = await reader(_poll(cursor))
    _clock["date"] = "Wed, 16 Dec 2026 19:05:00 GMT"
    try:
        second = await reader(_poll(first.cursor))
    finally:
        _clock["date"] = LATER

    assert [e.data["action_item_id"] for e in first.events] == ["early"]
    assert [e.data["action_item_id"] for e in second.events] == ["late"]
