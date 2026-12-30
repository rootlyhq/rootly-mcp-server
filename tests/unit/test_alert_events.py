"""Unit tests for the ``alert.created`` / ``alert.updated`` MCP event reader."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("fastmcp_events")

from fastmcp_events.extension import EventPoll
from mcp.shared.exceptions import MCPError

from rootly_mcp_server.events.alerts import (
    FORBIDDEN,
    NOT_FOUND,
    AlertEvent,
    build_alert_reader,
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


def _row(alert_id: str, updated_at: str | None = T1, **attributes: Any) -> dict:
    return {
        "id": alert_id,
        "type": "alerts",
        "attributes": {
            "status": "triggered",
            "short_id": f"ALR-{alert_id}",
            "summary": f"Alert {alert_id}",
            "source": "datadog",
            "url": f"https://rootly.test/alerts/{alert_id}",
            "started_at": "2026-12-16T18:00:00Z",
            "acknowledged_at": None,
            "resolved_at": None,
            "ended_at": None,
            "created_at": "2026-12-16T18:00:00Z",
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
    return build_alert_reader(request_mock)


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------


async def test_first_poll_returns_no_events_and_a_cursor(reader, request_mock):
    request_mock.return_value = _listing(_row("old"))
    batch = await reader(_poll(None))
    assert list(batch.events) == []
    assert batch.cursor


# ---------------------------------------------------------------------------
# Basic delivery
# ---------------------------------------------------------------------------


async def test_new_alert_after_cursor_is_emitted_once(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("alert-1", T1))

    first = await reader(_poll(cursor))
    second = await reader(_poll(first.cursor))

    assert [e.data["alert_id"] for e in first.events] == ["alert-1"]
    assert list(second.events) == []


async def test_alert_before_cursor_is_not_emitted(reader, request_mock):
    request_mock.return_value = _listing(_row("old", "2026-12-16T17:00:00Z"))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))
    assert list(batch.events) == []


async def test_events_are_oldest_first(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("later", T2), _row("earlier", T1))

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["earlier", "later"]


# ---------------------------------------------------------------------------
# Event type inference
# ---------------------------------------------------------------------------


async def test_new_alert_gets_created_event_type(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("new-alert", T1, created_at=T1)
    )

    batch = await reader(_poll(cursor))
    assert batch.events[0].data["event_type"] == "alert.created"


async def test_updated_alert_gets_updated_event_type(reader, request_mock):
    cursor = await _bootstrap(reader)
    # created_at is before the cursor, so it's an update
    request_mock.return_value = _listing(
        _row("old-alert", T1, created_at="2026-12-16T17:00:00Z")
    )

    batch = await reader(_poll(cursor))
    assert batch.events[0].data["event_type"] == "alert.updated"


# ---------------------------------------------------------------------------
# Subscription filtering (for_subscription)
# ---------------------------------------------------------------------------


class TestAlertEventSubscriptionFilter:
    def _make(self, **kwargs: Any) -> AlertEvent:
        defaults = {
            "event_type": "alert.created",
            "alert_id": "a-1",
            "status": "triggered",
            "source": "datadog",
        }
        defaults.update(kwargs)
        return AlertEvent(**defaults)

    def test_no_filter_matches_all(self):
        event = self._make()
        assert event.for_subscription() is event

    def test_alert_id_match(self):
        event = self._make(alert_id="a-1")
        assert event.for_subscription(alert_id="a-1") is event

    def test_alert_id_mismatch(self):
        event = self._make(alert_id="a-1")
        assert event.for_subscription(alert_id="a-2") is None

    def test_event_type_match(self):
        event = self._make(event_type="alert.created")
        assert event.for_subscription(event_type="alert.created") is event

    def test_event_type_mismatch(self):
        event = self._make(event_type="alert.created")
        assert event.for_subscription(event_type="alert.updated") is None

    def test_status_match(self):
        event = self._make(status="resolved")
        assert event.for_subscription(status="resolved") is event

    def test_status_mismatch(self):
        event = self._make(status="triggered")
        assert event.for_subscription(status="resolved") is None

    def test_source_match(self):
        event = self._make(source="pagerduty")
        assert event.for_subscription(source="pagerduty") is event

    def test_source_mismatch(self):
        event = self._make(source="datadog")
        assert event.for_subscription(source="pagerduty") is None

    def test_multiple_filters(self):
        event = self._make(alert_id="a-1", status="triggered", source="datadog")
        assert event.for_subscription(alert_id="a-1", status="triggered") is event
        assert event.for_subscription(alert_id="a-1", status="resolved") is None


# ---------------------------------------------------------------------------
# Cursor tie-breaking
# ---------------------------------------------------------------------------


async def test_alerts_updated_in_same_second_are_not_dropped(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("a", T1))
    first = await reader(_poll(cursor))
    request_mock.return_value = _listing(_row("a", T1), _row("b", T1))

    second = await reader(_poll(first.cursor))
    assert [e.data["alert_id"] for e in second.events] == ["b"]


# ---------------------------------------------------------------------------
# Payload shape
# ---------------------------------------------------------------------------


async def test_payload_has_expected_fields(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("alert-1", T1))

    batch = await reader(_poll(cursor))
    assert set(batch.events[0].data) == set(AlertEvent.model_fields)


async def test_event_id_and_timestamp_are_stable(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("alert-1", T1, created_at="2026-12-16T17:00:00Z")
    )

    event = (await reader(_poll(cursor))).events[0]
    assert event.event_id == f"alert-1:alert.updated:{T1}"
    assert event.timestamp is not None and event.timestamp.isoformat().startswith("2026-12-16T18:05")


# ---------------------------------------------------------------------------
# API request shape
# ---------------------------------------------------------------------------


async def test_list_request_uses_pagination(reader, request_mock):
    await reader(_poll(None))
    params = request_mock.await_args.kwargs["params"]
    assert params["page[size]"] == 50
    assert params["page[number]"] == 1


async def test_status_filter_narrows_upstream_query(reader, request_mock):
    await reader(_poll(None, status="triggered"))
    params = request_mock.await_args.kwargs["params"]
    assert params["filter[status]"] == "triggered"


async def test_source_filter_narrows_upstream_query(reader, request_mock):
    await reader(_poll(None, source="pagerduty"))
    params = request_mock.await_args.kwargs["params"]
    assert params["filter[source]"] == "pagerduty"


async def test_single_alert_id_reads_that_alert_only(reader, request_mock):
    request_mock.return_value = _response(
        {"data": _row("alert-1", T1, status="triggered")}
    )
    cursor = await _bootstrap(reader, alert_id="alert-1")
    request_mock.return_value = _response(
        {"data": _row("alert-1", T2, status="resolved")}
    )

    batch = await reader(_poll(cursor, alert_id="alert-1"))
    assert request_mock.await_args.args[:2] == ("GET", "/v1/alerts/alert-1")
    assert [e.data["alert_id"] for e in batch.events] == ["alert-1"]


async def test_alert_id_is_quoted_in_the_path(reader, request_mock):
    request_mock.return_value = _response({"data": _row("x", T1)})
    await reader(_poll(None, alert_id="../../users/me?page[size]=1"))
    path = request_mock.await_args.args[1]
    assert path.startswith("/v1/alerts/")
    assert "/../" not in path and "?" not in path


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_failures_are_forbidden(reader, request_mock, status_code):
    request_mock.return_value = _failing_response(status_code)
    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))
    assert caught.value.code == FORBIDDEN


async def test_unknown_alert_is_not_found(reader, request_mock):
    request_mock.return_value = _failing_response(404)
    with pytest.raises(MCPError) as caught:
        await reader(_poll(None, alert_id="missing"))
    assert caught.value.code == NOT_FOUND


async def test_hosted_auth_error_is_forbidden(reader, request_mock):
    from rootly_mcp_server.exceptions import RootlyAuthenticationError
    request_mock.side_effect = RootlyAuthenticationError("Missing Authorization header")
    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))
    assert caught.value.code == FORBIDDEN


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


async def test_rate_limiting_backs_off_without_losing_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _failing_response(429)

    batch = await reader(_poll(cursor))
    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_rate_limiting_on_later_page_does_not_advance_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    page_one = _listing(*[_row(f"a-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]

    batch = await reader(_poll(cursor))
    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_alerts_unread_after_rate_limit_arrive_on_retry(reader, request_mock):
    cursor = await _bootstrap(reader)
    page_one = _listing(*[_row(f"a-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]
    limited = await reader(_poll(cursor))
    page_two = _listing(_row("older", T1))
    request_mock.side_effect = [page_one, page_two]

    retry = await reader(_poll(limited.cursor))
    assert "older" in [e.data["alert_id"] for e in retry.events]
    assert len(retry.events) == 51


# ---------------------------------------------------------------------------
# Pagination and truncation
# ---------------------------------------------------------------------------


async def test_full_page_flagged_as_possibly_incomplete(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(*[_row(f"a-{i}", T1) for i in range(50)])

    batch = await reader(_poll(cursor))
    assert batch.has_more or batch.truncated


async def test_second_page_read_when_first_is_full(reader, request_mock):
    cursor = await _bootstrap(reader)
    first = _listing(*[_row(f"a-{i}", T1) for i in range(50)])
    second = _listing(_row("a-late", T2), _row("a-old", "2026-12-16T17:00:00Z"))
    request_mock.side_effect = [first, second]

    batch = await reader(_poll(cursor))
    assert len(batch.events) == 51
    assert not batch.truncated


async def test_paging_stops_at_cap_and_flags_truncation(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"a-{kw['params']['page[number]']}-{i}", T1) for i in range(50)]
    )

    batch = await reader(_poll(cursor))
    assert batch.truncated
    assert request_mock.await_count <= 1 + 5


async def test_hitting_page_cap_with_nothing_new_is_flagged_truncated(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"s-{kw['params']['page[number]']}-{i}", "2026-12-16T17:50:00Z") for i in range(50)]
    )

    batch = await reader(_poll(cursor))
    assert list(batch.events) == []
    assert batch.truncated


# ---------------------------------------------------------------------------
# Cursor handling
# ---------------------------------------------------------------------------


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
    request_mock.return_value = _listing(_row("alert-1", T1))

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["alert-1"]


async def test_idle_poll_records_scan_time(reader, request_mock):
    cursor = await _bootstrap(reader)
    batch = await reader(_poll(cursor))
    assert json.loads(batch.cursor)["s"].startswith("2026-12-16T19:00:00")


async def test_naive_updated_at_is_read_as_utc(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("alert-1", "2026-12-16T18:05:00"))

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["alert-1"]


async def test_row_with_unreadable_updated_at_does_not_crash(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("bad", "not-a-time"), _row("ok", T1))

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["ok"]


# ---------------------------------------------------------------------------
# Lookback window
# ---------------------------------------------------------------------------

LONG_AGO = "2026-12-16T10:00:00Z"


async def test_idle_poll_reads_one_page_once_alerts_are_older_than_lookback(reader, request_mock):
    cursor = await _bootstrap(reader)
    old = [_row(f"old-{i}", LONG_AGO, created_at=LONG_AGO) for i in range(50)]
    request_mock.side_effect = [_listing(*old), _listing(*old)]
    calls_before = request_mock.await_count

    batch = await reader(_poll(cursor))
    assert list(batch.events) == []
    assert request_mock.await_count - calls_before == 1


async def test_paging_continues_while_page_holds_alerts_inside_lookback(reader, request_mock):
    cursor = await _bootstrap(reader)
    recent_but_stale = [
        _row(f"s-{i}", "2026-12-16T17:00:00Z", created_at="2026-12-16T17:30:00Z")
        for i in range(50)
    ]
    request_mock.side_effect = [_listing(*recent_but_stale), _listing(_row("late", T1))]

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["late"]


# ---------------------------------------------------------------------------
# Cutoff: alerts updated after the scan began wait for the next poll
# ---------------------------------------------------------------------------


async def test_alert_updated_after_scan_began_waits_for_next_poll(reader, request_mock):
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

    assert [e.data["alert_id"] for e in first.events] == ["early"]
    assert [e.data["alert_id"] for e in second.events] == ["late"]


# ---------------------------------------------------------------------------
# Rate limit while subscribing
# ---------------------------------------------------------------------------


async def test_rate_limit_while_subscribing_does_not_hand_out_cursor(reader, request_mock):
    page_one = [_row(f"r-{i}", "2026-12-16T17:00:00Z") for i in range(50)]
    request_mock.side_effect = [_listing(*page_one), _failing_response(429)]

    batch = await reader(_poll(None))
    assert batch.cursor is None
    assert (batch.next_poll_ms or 0) >= 60_000


# ---------------------------------------------------------------------------
# Server clock
# ---------------------------------------------------------------------------


async def test_cursor_comes_from_server_clock(reader, request_mock):
    request_mock.return_value = _response({"data": []}, date="Wed, 16 Dec 2026 18:07:00 GMT")
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("before", T1), _row("after", T2))

    batch = await reader(_poll(cursor))
    assert [e.data["alert_id"] for e in batch.events] == ["after"]
