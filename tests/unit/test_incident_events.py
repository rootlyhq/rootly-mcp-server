"""Unit tests for the incident lifecycle MCP event reader."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("fastmcp_events")

from fastmcp_events.extension import EventPoll
from mcp.shared.exceptions import MCPError

from rootly_mcp_server.events.incidents import (
    FORBIDDEN,
    NOT_FOUND,
    IncidentEvent,
    build_incident_reader,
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


def _row(incident_id: str, updated_at: str | None = T1, **attributes: Any) -> dict:
    return {
        "id": incident_id,
        "type": "incidents",
        "attributes": {
            "title": f"Incident {incident_id}",
            "status": "resolved",
            "severity": {
                "data": {
                    "id": "sev-1",
                    "type": "severities",
                    "attributes": {"name": "sev1", "color": "#FF0000"},
                }
            },
            "slug": incident_id,
            "url": f"https://rootly.test/{incident_id}",
            "created_at": "2026-12-16T18:00:00Z",
            "started_at": "2026-12-16T18:00:00Z",
            "in_triage_at": None,
            "mitigated_at": None,
            "resolved_at": T1,
            "cancelled_at": None,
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
    return build_incident_reader(request_mock)


# --- Bootstrap ---


async def test_first_poll_returns_no_events_and_a_cursor(reader, request_mock):
    request_mock.return_value = _listing(_row("old"))

    batch = await reader(_poll(None))

    assert list(batch.events) == []
    assert batch.cursor


# --- Basic delivery ---


async def test_update_after_cursor_is_emitted_once(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1))

    first = await reader(_poll(cursor))
    second = await reader(_poll(first.cursor))

    assert [e.data["incident_id"] for e in first.events] == ["inc-1"]
    assert list(second.events) == []


async def test_update_before_cursor_is_not_emitted(reader, request_mock):
    request_mock.return_value = _listing(_row("old", "2026-12-16T17:00:00Z"))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


async def test_events_are_oldest_first(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("later", T2), _row("earlier", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["earlier", "later"]


# --- Event type inference ---


async def test_started_status_maps_to_incident_created(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="started"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.created"


async def test_mitigated_status_maps_to_incident_mitigated(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="mitigated"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.mitigated"


async def test_resolved_status_maps_to_incident_resolved(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="resolved"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.resolved"


async def test_cancelled_status_maps_to_incident_cancelled(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="cancelled"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.cancelled"


async def test_in_triage_status_maps_to_incident_in_triage(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="in_triage"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.in_triage"


async def test_unknown_status_falls_back_to_incident_updated(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="some_new_status"))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["event_type"] == "incident.updated"


# --- Subscription filtering ---


async def test_for_subscription_filters_by_incident_id():
    event = IncidentEvent(event_type="incident.resolved", incident_id="inc-1", status="resolved")
    assert event.for_subscription(incident_id="inc-1") is event
    assert event.for_subscription(incident_id="inc-2") is None


async def test_for_subscription_filters_by_event_type():
    event = IncidentEvent(event_type="incident.resolved", incident_id="inc-1", status="resolved")
    assert event.for_subscription(event_type="incident.resolved") is event
    assert event.for_subscription(event_type="incident.mitigated") is None


async def test_for_subscription_filters_by_severity():
    event = IncidentEvent(
        event_type="incident.resolved",
        incident_id="inc-1",
        status="resolved",
        severity="sev1",
    )
    assert event.for_subscription(severity="sev1") is event
    assert event.for_subscription(severity="sev2") is None


async def test_for_subscription_no_filters_matches_all():
    event = IncidentEvent(event_type="incident.resolved", incident_id="inc-1", status="resolved")
    assert event.for_subscription() is event


# --- Cursor tie-breaking ---


async def test_incidents_updated_in_same_second_are_not_dropped(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("a", T1))
    first = await reader(_poll(cursor))
    request_mock.return_value = _listing(_row("a", T1), _row("b", T1))

    second = await reader(_poll(first.cursor))

    assert [e.data["incident_id"] for e in second.events] == ["b"]


# --- Payload shape ---


async def test_payload_has_only_model_fields(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, extra_secret="should_not_appear"))

    batch = await reader(_poll(cursor))

    assert set(batch.events[0].data) == set(IncidentEvent.model_fields)
    assert "extra_secret" not in str(batch.events[0].data)


async def test_severity_is_extracted_from_nested_object(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row(
            "inc-1",
            T1,
            severity={
                "data": {
                    "id": "sev-2",
                    "type": "severities",
                    "attributes": {"name": "critical", "color": "#FF0000"},
                }
            },
        )
    )

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["severity"] == "critical"
    assert batch.events[0].data["severity_color"] == "#FF0000"


async def test_severity_none_when_missing(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, severity=None))

    batch = await reader(_poll(cursor))

    assert batch.events[0].data["severity"] is None
    assert batch.events[0].data["severity_color"] is None


# --- Event ID and timestamp ---


async def test_event_id_includes_status_and_updated_at(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", T1, status="resolved"))

    event = (await reader(_poll(cursor))).events[0]

    assert event.event_id == f"inc-1:resolved:{T1}"
    assert event.timestamp is not None and event.timestamp.isoformat().startswith(
        "2026-12-16T18:05"
    )


# --- API request shape ---


async def test_list_requests_sort_by_updated_at(reader, request_mock):
    await reader(_poll(None))

    params = request_mock.await_args.kwargs["params"]
    assert params["sort"] == "-updated_at"
    assert params["page[size]"] == 50


async def test_severity_filter_is_passed_to_api(reader, request_mock):
    await reader(_poll(None, severity="sev1"))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[severity]"] == "sev1"


async def test_service_id_filter_is_passed_to_api(reader, request_mock):
    await reader(_poll(None, service_id="svc-1"))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[service_ids]"] == "svc-1"


# --- Single incident_id fetch ---


async def test_incident_id_reads_that_incident_only(reader, request_mock):
    request_mock.return_value = _response({"data": _row("inc-1", T1, status="started")})
    cursor = await _bootstrap(reader, incident_id="inc-1")
    request_mock.return_value = _response({"data": _row("inc-1", T2, status="resolved")})

    batch = await reader(_poll(cursor, incident_id="inc-1"))

    assert request_mock.await_args.args[:2] == ("GET", "/v1/incidents/inc-1")
    assert [e.data["incident_id"] for e in batch.events] == ["inc-1"]


async def test_incident_id_is_quoted_in_the_path(reader, request_mock):
    request_mock.return_value = _response({"data": _row("x", T1, status="started")})

    await reader(_poll(None, incident_id="../../users/me?page[size]=1"))

    path = request_mock.await_args.args[1]
    assert path.startswith("/v1/incidents/")
    assert "/../" not in path and "?" not in path


# --- Error handling ---


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_failures_are_forbidden(reader, request_mock, status_code):
    request_mock.return_value = _failing_response(status_code)

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))

    assert caught.value.code == FORBIDDEN


async def test_unknown_incident_is_not_found(reader, request_mock):
    request_mock.return_value = _failing_response(404)

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None, incident_id="missing"))

    assert caught.value.code == NOT_FOUND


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
    page_one = _listing(*[_row(f"inc-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


# --- Pagination ---


async def test_second_page_read_when_first_is_full(reader, request_mock):
    cursor = await _bootstrap(reader)
    first = _listing(*[_row(f"inc-{i}", T1) for i in range(50)])
    second = _listing(_row("inc-late", T2), _row("inc-old", "2026-12-16T17:00:00Z"))
    request_mock.side_effect = [first, second]

    batch = await reader(_poll(cursor))

    assert len(batch.events) == 51
    polled = request_mock.await_args_list[1:]
    assert [call.kwargs["params"]["page[number]"] for call in polled] == [1, 2]
    assert not batch.truncated


async def test_paging_stops_at_cap_and_flags_truncation(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"inc-{kw['params']['page[number]']}-{i}", T1) for i in range(50)]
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


async def test_full_page_of_new_results_is_flagged_as_possibly_incomplete(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(*[_row(f"inc-{i}", T1) for i in range(50)])

    batch = await reader(_poll(cursor))

    assert batch.has_more or batch.truncated


# --- Cursor edge cases ---


@pytest.mark.parametrize(
    "cursor",
    [
        "garbage",
        "[]",
        '{"t":"2026-12-16T18:00:00Z"}',
        '{"t":"nope","ids":[]}',
        '{"t":1,"ids":[]}',
    ],
)
async def test_malformed_cursor_is_invalid_params(reader, request_mock, cursor):
    with pytest.raises(MCPError) as caught:
        await reader(_poll(cursor))

    assert caught.value.code == -32602
    request_mock.assert_not_awaited()


async def test_cursor_without_scan_time_still_works(reader, request_mock):
    cursor = json.dumps({"t": "2026-12-16T18:00:00+00:00", "ids": []})
    request_mock.return_value = _listing(_row("inc-1", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["inc-1"]


@pytest.mark.parametrize("scanned", ["nope", 7, ["x"]])
async def test_malformed_scan_time_is_invalid_params(reader, request_mock, scanned):
    cursor = json.dumps({"t": "2026-12-16T18:00:00+00:00", "ids": [], "s": scanned})

    with pytest.raises(MCPError):
        await reader(_poll(cursor))

    request_mock.assert_not_awaited()


async def test_idle_poll_records_scan_time(reader, request_mock):
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert json.loads(batch.cursor)["s"].startswith("2026-12-16T19:00:00")


# --- Lookback window ---


LONG_AGO = "2026-12-16T10:00:00Z"


async def test_idle_poll_reads_one_page_once_rows_are_older_than_lookback(reader, request_mock):
    cursor = await _bootstrap(reader)
    old = [_row(f"old-{i}", LONG_AGO, created_at=LONG_AGO) for i in range(50)]
    request_mock.side_effect = [_listing(*old), _listing(*old)]
    calls_before = request_mock.await_count

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert request_mock.await_count - calls_before == 1


async def test_paging_continues_while_page_holds_rows_inside_lookback(reader, request_mock):
    cursor = await _bootstrap(reader)
    recent_but_stale = [
        _row(f"s-{i}", "2026-12-16T17:00:00Z", created_at="2026-12-16T17:30:00Z") for i in range(50)
    ]
    request_mock.side_effect = [_listing(*recent_but_stale), _listing(_row("late", T1))]

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["late"]


# --- Scan cutoff ---


async def test_incident_updated_after_scan_began_waits_for_next_poll(reader, request_mock):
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

    assert [e.data["incident_id"] for e in first.events] == ["early"]
    assert [e.data["incident_id"] for e in second.events] == ["late"]


async def test_incident_updated_in_subscription_second_is_not_replayed(reader, request_mock):
    updated_before = "2026-12-16T18:00:00.500000Z"
    request_mock.return_value = _listing(_row("before", updated_before))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


# --- Naive timestamps ---


async def test_naive_updated_at_is_read_as_utc(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inc-1", "2026-12-16T18:05:00"))

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["inc-1"]


# --- Missing updated_at ---


async def test_incident_without_updated_at_is_skipped_not_fatal(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("no-time", None), _row("ok", T1))

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["ok"]


# --- Server clock ---


async def test_cursor_comes_from_server_clock(reader, request_mock):
    request_mock.return_value = _response({"data": []}, date="Wed, 16 Dec 2026 18:07:00 GMT")
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("before", T1), _row("after", T2))

    batch = await reader(_poll(cursor))

    assert [e.data["incident_id"] for e in batch.events] == ["after"]


# --- Rate limit during subscribe ---


async def test_rate_limit_while_subscribing_does_not_hand_out_cursor(reader, request_mock):
    page_one = [_row(f"r-{i}", "2026-12-16T17:00:00Z") for i in range(50)]
    request_mock.side_effect = [_listing(*page_one), _failing_response(429)]

    batch = await reader(_poll(None))

    assert batch.cursor is None
    assert (batch.next_poll_ms or 0) >= 60_000
