"""Unit tests for the opt-in ``investigation.finished`` MCP event reader."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("fastmcp_events")

from fastmcp_events.extension import EventPoll
from mcp.shared.exceptions import MCPError

from rootly_mcp_server.events.investigations import (
    FORBIDDEN,
    NOT_FOUND,
    InvestigationFinished,
    build_investigation_reader,
)

SERVER_NOW = "Wed, 16 Dec 2026 18:00:00 GMT"
LATER = "Wed, 16 Dec 2026 19:00:00 GMT"
# What the stub server's Date header says right now: subscribing happens at SERVER_NOW and
# every later poll an hour after it, unless a test passes its own date.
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


def _row(investigation_id: str, finished_at: str | None = T1, **attributes: Any) -> dict:
    return {
        "id": investigation_id,
        "type": "investigations",
        "attributes": {
            "status": "completed",
            "outcome": "root_cause_identified",
            "alert_id": "alert-1",
            "incident_id": None,
            "url": f"https://rootly.test/{investigation_id}",
            "created_at": "2026-12-16T18:00:00Z",
            "started_at": "2026-12-16T18:00:00Z",
            "finished_at": finished_at,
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
    return build_investigation_reader(request_mock)


async def test_first_poll_returns_no_events_and_a_cursor(reader, request_mock):
    request_mock.return_value = _listing(_row("old"))

    batch = await reader(_poll(None))

    assert list(batch.events) == []
    assert batch.cursor


async def test_completion_after_the_cursor_is_emitted_once(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inv-1", T1))

    first = await reader(_poll(cursor))
    second = await reader(_poll(first.cursor))

    assert [event.data["investigation_id"] for event in first.events] == ["inv-1"]
    assert list(second.events) == []


async def test_a_completion_before_the_cursor_is_not_emitted(reader, request_mock):
    request_mock.return_value = _listing(_row("old", "2026-12-16T17:00:00Z"))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


async def test_events_are_oldest_first(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("later", T2), _row("earlier", T1))

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["earlier", "later"]


async def test_investigations_finishing_in_the_same_second_are_not_dropped(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("a", T1))
    first = await reader(_poll(cursor))
    request_mock.return_value = _listing(_row("a", T1), _row("b", T1))

    second = await reader(_poll(first.cursor))

    assert [event.data["investigation_id"] for event in second.events] == ["b"]


async def test_payload_has_only_the_minimal_fields(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("inv-1", T1, summary="secret summary", root_cause="secret cause")
    )

    batch = await reader(_poll(cursor))

    assert set(batch.events[0].data) == set(InvestigationFinished.model_fields)
    assert "secret" not in str(batch.events[0].data)


async def test_event_id_and_timestamp_are_stable(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inv-1", T1))

    event = (await reader(_poll(cursor))).events[0]

    assert event.event_id == f"inv-1:{T1}"
    assert event.timestamp is not None and event.timestamp.isoformat().startswith(
        "2026-12-16T18:05"
    )


async def test_only_terminal_investigations_are_requested(reader, request_mock):
    await reader(_poll(None))

    params = request_mock.await_args.kwargs["params"]
    assert params["filter[status]"] == "completed,failed,cancelled"
    assert params["page[size]"] == 50


@pytest.mark.parametrize("key", ["alert_id", "incident_id"])
async def test_resource_filters_narrow_the_upstream_query(reader, request_mock, key):
    await reader(_poll(None, **{key: "res-1"}))

    assert request_mock.await_args.kwargs["params"][f"filter[{key}]"] == "res-1"


async def test_investigation_id_reads_that_investigation_only(reader, request_mock):
    request_mock.return_value = _response({"data": _row("inv-1", T1, status="running")})
    cursor = await _bootstrap(reader, investigation_id="inv-1")
    request_mock.return_value = _response({"data": _row("inv-1", T1)})

    batch = await reader(_poll(cursor, investigation_id="inv-1"))

    assert request_mock.await_args.args[:2] == ("GET", "/v1/ai/investigations/inv-1")
    assert [event.data["investigation_id"] for event in batch.events] == ["inv-1"]


async def test_a_running_investigation_emits_nothing(reader, request_mock):
    cursor = await _bootstrap(reader, investigation_id="inv-1")
    request_mock.return_value = _response(
        {"data": _row("inv-1", None, status="running", outcome=None)}
    )

    batch = await reader(_poll(cursor, investigation_id="inv-1"))

    assert list(batch.events) == []


async def test_failed_and_cancelled_runs_are_reported_with_their_status(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("f", T1, status="failed", outcome=None), _row("c", T2, status="cancelled")
    )

    batch = await reader(_poll(cursor))

    assert [event.data["status"] for event in batch.events] == ["failed", "cancelled"]


async def test_a_full_page_of_new_results_is_flagged_as_possibly_incomplete(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(*[_row(f"inv-{i}", T1) for i in range(50)])

    batch = await reader(_poll(cursor))

    assert batch.has_more or batch.truncated


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_failures_are_forbidden(reader, request_mock, status_code):
    request_mock.return_value = _failing_response(status_code)

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))

    assert caught.value.code == FORBIDDEN


async def test_unknown_investigation_is_not_found(reader, request_mock):
    request_mock.return_value = _failing_response(404)

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None, investigation_id="missing"))

    assert caught.value.code == NOT_FOUND


async def test_rate_limiting_backs_off_without_losing_the_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _failing_response(429)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_rate_limiting_on_a_later_page_does_not_advance_the_cursor(reader, request_mock):
    cursor = await _bootstrap(reader)
    page_one = _listing(*[_row(f"inv-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.cursor == cursor
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_completions_unread_after_a_later_page_rate_limit_arrive_on_the_retry(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    page_one = _listing(*[_row(f"inv-{i}", T2) for i in range(50)])
    request_mock.side_effect = [page_one, _failing_response(429)]
    limited = await reader(_poll(cursor))
    page_two = _listing(_row("older", T1))
    request_mock.side_effect = [page_one, page_two]

    retry = await reader(_poll(limited.cursor))

    assert "older" in [event.data["investigation_id"] for event in retry.events]
    assert len(retry.events) == 51


async def test_a_completion_on_a_later_page_is_found_behind_a_stale_first_page(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    stale = _listing(*[_row(f"old-{i}", "2026-12-16T17:00:00Z") for i in range(50)])
    request_mock.side_effect = [stale, _listing(_row("late", T1))]

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["late"]
    assert not batch.truncated


async def test_a_run_finished_earlier_in_the_subscription_second_is_not_replayed(
    reader, request_mock
):
    # The Date header is truncated to the second, so a run that finished at :00.5 sits
    # after a cursor taken from a response dated :00.
    finished_before_subscribing = "2026-12-16T18:00:00.500000Z"
    request_mock.return_value = _listing(_row("before", finished_before_subscribing))
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


async def test_a_run_finishing_after_subscribing_is_still_delivered(reader, request_mock):
    request_mock.return_value = _listing(_row("before", "2026-12-16T18:00:00.500000Z"))
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(
        _row("after", "2026-12-16T18:00:00.900000Z"),
        _row("before", "2026-12-16T18:00:00.500000Z"),
    )

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["after"]


LONG_AGO = "2026-12-16T10:00:00Z"


async def test_an_idle_poll_reads_one_page_once_runs_are_older_than_the_lookback(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    old = [_row(f"old-{i}", LONG_AGO, created_at=LONG_AGO) for i in range(50)]
    request_mock.side_effect = [_listing(*old), _listing(*old)]
    calls_before = request_mock.await_count

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert request_mock.await_count - calls_before == 1


async def test_paging_continues_while_a_page_still_holds_runs_inside_the_lookback(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    recent_but_stale = [
        _row(f"s-{i}", "2026-12-16T17:00:00Z", created_at="2026-12-16T17:30:00Z") for i in range(50)
    ]
    request_mock.side_effect = [_listing(*recent_but_stale), _listing(_row("late", T1))]

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["late"]


async def test_a_run_on_a_later_page_finished_in_the_subscription_second_is_not_replayed(
    reader, request_mock
):
    page_one = [
        _row(f"r-{i}", "2026-12-16T17:00:00Z", created_at="2026-12-16T17:30:00Z") for i in range(50)
    ]
    page_two = [_row("before", "2026-12-16T18:00:00.500000Z", created_at="2026-12-16T17:10:00Z")]
    request_mock.side_effect = [_listing(*page_one), _listing(*page_two)]
    cursor = await _bootstrap(reader)
    request_mock.side_effect = [_listing(*page_one), _listing(*page_two)]

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []


async def test_hitting_the_page_cap_with_nothing_new_is_still_flagged_truncated(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"s-{kw['params']['page[number]']}-{i}", "2026-12-16T17:50:00Z") for i in range(50)]
    )

    batch = await reader(_poll(cursor))

    assert list(batch.events) == []
    assert batch.truncated


def _cursor_with_scan_time(finished_at: str, scanned_at: str) -> str:
    return json.dumps({"t": finished_at, "ids": [], "s": scanned_at})


async def test_an_idle_poll_records_when_it_scanned(reader, request_mock):
    cursor = await _bootstrap(reader)

    batch = await reader(_poll(cursor))

    assert json.loads(batch.cursor)["s"].startswith("2026-12-16T19:00:00")


async def test_the_lookback_window_moves_forward_while_nothing_finishes(reader, request_mock):
    # Two and a half hours after the runs were created, a full page of them is outside
    # the window measured from the last scan, so one request is enough.
    cursor = _cursor_with_scan_time("2026-12-16T18:00:00+00:00", "2026-12-16T20:29:30+00:00")
    _clock["date"] = "Wed, 16 Dec 2026 20:30:00 GMT"
    try:
        stale = [
            _row(f"s-{i}", "2026-12-16T18:10:00Z", created_at="2026-12-16T18:10:00Z")
            for i in range(50)
        ]
        request_mock.side_effect = lambda *a, **kw: _listing(*stale)

        await reader(_poll(cursor))
    finally:
        _clock["date"] = LATER

    assert request_mock.await_count == 1


async def test_polling_recovers_after_a_truncated_scan_once_the_burst_ages_out(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    burst_created = "2026-12-16T18:05:00Z"

    def burst(*args: Any, **kwargs: Any) -> Mock:
        page = kwargs["params"]["page[number]"]
        rows = [
            _row(f"b-{page}-{i}", "2026-12-16T18:10:00Z", created_at=burst_created)
            for i in range(50)
        ]
        return _listing(*rows)

    request_mock.side_effect = burst
    truncated = await reader(_poll(cursor))
    assert truncated.truncated

    # Hours later the first poll still measures from the last scan, as it must for a client
    # that was away; it records the new scan time, so the next poll's window has moved on.
    cursor = truncated.cursor
    for date in ("Wed, 16 Dec 2026 22:00:00 GMT", "Wed, 16 Dec 2026 22:00:30 GMT"):
        _clock["date"] = date
        request_mock.reset_mock()
        try:
            batch = await reader(_poll(cursor))
        finally:
            _clock["date"] = LATER
        cursor = batch.cursor

    assert not batch.truncated
    assert request_mock.await_count == 1


async def test_a_cursor_without_a_scan_time_still_works(reader, request_mock):
    cursor = json.dumps({"t": "2026-12-16T18:00:00+00:00", "ids": []})
    request_mock.return_value = _listing(_row("inv-1", T1))

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["inv-1"]


async def test_a_run_that_finishes_after_the_scan_began_waits_for_the_next_poll(
    reader, request_mock
):
    cursor = await _bootstrap(reader)
    just_after_the_scan_began = "2026-12-16T19:00:00.400000Z"
    request_mock.return_value = _listing(
        _row("late", just_after_the_scan_began), _row("early", "2026-12-16T18:30:00Z")
    )

    first = await reader(_poll(cursor))
    _clock["date"] = "Wed, 16 Dec 2026 19:05:00 GMT"
    try:
        second = await reader(_poll(first.cursor))
    finally:
        _clock["date"] = LATER

    assert [event.data["investigation_id"] for event in first.events] == ["early"]
    assert [event.data["investigation_id"] for event in second.events] == ["late"]


@pytest.mark.parametrize("scanned", ["nope", 7, ["x"]])
async def test_a_malformed_scan_time_is_invalid_params(reader, request_mock, scanned):
    cursor = json.dumps({"t": "2026-12-16T18:00:00+00:00", "ids": [], "s": scanned})

    with pytest.raises(MCPError):
        await reader(_poll(cursor))

    request_mock.assert_not_awaited()


async def test_a_rate_limit_while_subscribing_does_not_hand_out_a_cursor(reader, request_mock):
    page_one = [_row(f"r-{i}", "2026-12-16T17:00:00Z") for i in range(50)]
    request_mock.side_effect = [_listing(*page_one), _failing_response(429)]

    batch = await reader(_poll(None))

    assert batch.cursor is None
    assert (batch.next_poll_ms or 0) >= 60_000


async def test_a_row_with_an_unreadable_finish_time_does_not_fail_subscribing(reader, request_mock):
    request_mock.return_value = _listing(_row("bad", "not-a-time"), _row("ok", T1))

    batch = await reader(_poll(None))

    assert batch.cursor


async def test_the_cursor_comes_from_the_server_clock(reader, request_mock):
    request_mock.return_value = _response({"data": []}, date="Wed, 16 Dec 2026 18:07:00 GMT")
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("before", T1), _row("after", T2))

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["after"]


async def test_a_second_page_is_read_when_the_first_is_full_of_new_results(reader, request_mock):
    cursor = await _bootstrap(reader)
    first = _listing(*[_row(f"inv-{i}", T1) for i in range(50)])
    second = _listing(_row("inv-late", T2), _row("inv-old", "2026-12-16T17:00:00Z"))
    request_mock.side_effect = [first, second]

    batch = await reader(_poll(cursor))

    assert len(batch.events) == 51
    polled = request_mock.await_args_list[1:]  # the first call was the bootstrap
    assert [call.kwargs["params"]["page[number]"] for call in polled] == [1, 2]
    assert not batch.truncated


async def test_paging_stops_at_a_cap_and_flags_truncation(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.side_effect = lambda *a, **kw: _listing(
        *[_row(f"inv-{kw['params']['page[number]']}-{i}", T1) for i in range(50)]
    )

    batch = await reader(_poll(cursor))

    assert batch.truncated
    assert request_mock.await_count <= 1 + 5


async def test_a_full_page_with_a_stale_row_does_not_hide_a_gap(reader, request_mock):
    cursor = await _bootstrap(reader)
    rows = [_row(f"inv-{i}", T1) for i in range(49)] + [_row("stale", "2026-12-16T17:00:00Z")]
    request_mock.side_effect = [_listing(*rows), _listing()]

    await reader(_poll(cursor))

    assert request_mock.await_count == 3  # bootstrap + page 1 + page 2


@pytest.mark.parametrize(
    "cursor",
    ["garbage", "[]", '{"t":"2026-12-16T18:00:00Z"}', '{"t":"nope","ids":[]}', '{"t":1,"ids":[]}'],
)
async def test_a_malformed_cursor_is_invalid_params_without_calling_upstream(
    reader, request_mock, cursor
):
    with pytest.raises(MCPError) as caught:
        await reader(_poll(cursor))

    assert caught.value.code == -32602
    request_mock.assert_not_awaited()


async def test_a_naive_finished_at_is_read_as_utc(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("inv-1", "2026-12-16T18:05:00"))

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["inv-1"]


async def test_a_terminal_run_without_finished_at_is_skipped_not_fatal(reader, request_mock):
    cursor = await _bootstrap(reader)
    request_mock.return_value = _listing(_row("no-time", None), _row("ok", T1))

    batch = await reader(_poll(cursor))

    assert [event.data["investigation_id"] for event in batch.events] == ["ok"]


async def test_investigation_id_is_quoted_in_the_path(reader, request_mock):
    request_mock.return_value = _response({"data": _row("x", T1, status="running")})

    await reader(_poll(None, investigation_id="../../users/me?page[size]=1"))

    path = request_mock.await_args.args[1]
    assert path.startswith("/v1/ai/investigations/")
    assert "/../" not in path and "?" not in path


async def test_a_hosted_auth_error_is_forbidden(reader, request_mock):
    from rootly_mcp_server.exceptions import RootlyAuthenticationError

    request_mock.side_effect = RootlyAuthenticationError("Missing Authorization header")

    with pytest.raises(MCPError) as caught:
        await reader(_poll(None))

    assert caught.value.code == FORBIDDEN
