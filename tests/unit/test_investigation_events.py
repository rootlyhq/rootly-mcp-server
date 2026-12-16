"""Unit tests for the opt-in ``investigation.finished`` MCP event reader."""

from __future__ import annotations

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
T1 = "2026-12-16T18:05:00Z"
T2 = "2026-12-16T18:10:00Z"


class _HTTPError(Exception):
    def __init__(self, status_code: int):
        super().__init__(f"HTTP {status_code}")
        self.response = Mock(status_code=status_code)


def _response(body: dict[str, Any], date: str = SERVER_NOW) -> Mock:
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = body
    response.headers = {"date": date}
    return response


def _failing_response(status_code: int) -> Mock:
    response = Mock()
    response.raise_for_status.side_effect = _HTTPError(status_code)
    response.headers = {"date": SERVER_NOW}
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
    batch = await reader(_poll(None, **arguments))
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
