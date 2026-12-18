"""Vapi's POST /analytics over the call records."""

from datetime import datetime, timezone

import pytest

from openring import analytics

from test_api import AUTH, make_client

NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
CALLS = [
    {"id": "a", "createdAt": "2026-12-09T10:00:00Z", "assistantId": "x", "durationSeconds": 120, "cost": 0.02,
     "costBreakdown": {"llm": 0.01}},
    {"id": "b", "createdAt": "2026-12-09T23:30:00Z", "assistantId": "y", "durationSeconds": 60, "cost": 0.04},
    {"id": "c", "createdAt": "2026-12-08T09:00:00Z", "assistantId": "x"},  # still going: no duration or cost
    {"id": "old", "createdAt": "2026-10-01T00:00:00Z", "assistantId": "x", "cost": 9},
]


def _ask(**query):
    body = {"queries": [{"table": "call", "name": "q", **query}]}
    return analytics.run(CALLS, body, now=NOW)[0]["result"]


def test_totals_over_the_last_week_with_vapis_names():
    rows = _ask(operations=[{"operation": "count", "column": "id"}, {"operation": "sum", "column": "duration"},
                            {"operation": "avg", "column": "cost"},
                            {"operation": "sum", "column": "costBreakdown.llm", "alias": "llm"},
                            {"operation": "sum", "column": "costBreakdown.vapi"}])
    assert len(rows) == 1
    row = rows[0]
    assert (row["countId"], row["sumDuration"], row["avgCost"], row["llm"]) == (3, 3.0, 0.03, 0.01)
    assert row["sumCostBreakdown.vapi"] == 0  # no platform fee


def test_grouped_by_assistant_and_by_day_in_a_timezone():
    count = [{"operation": "count", "column": "id"}]
    assert [(r["assistantId"], r["countId"]) for r in _ask(operations=count, groupBy=["assistantId"])] == [
        ("x", 2), ("y", 1)]
    days = _ask(operations=count, timeRange={"step": "day", "timezone": "UTC"})
    assert [(r["date"][:10], r["countId"]) for r in days] == [("2026-12-08", 1), ("2026-12-09", 2)]


def test_days_follow_the_timezone_asked_for():
    days = _ask(operations=[{"operation": "count", "column": "id"}],
                timeRange={"step": "day", "timezone": "Asia/Tokyo"})
    # 23:30 UTC on the 9th is already the 10th in Tokyo.
    assert [(r["date"][:10], r["countId"]) for r in days] == [("2026-12-08", 1), ("2026-12-09", 1), ("2026-12-10", 1)]


def test_no_calls_still_gives_a_total():
    rows = _ask(operations=[{"operation": "count", "column": "id"}, {"operation": "max", "column": "cost"}],
                timeRange={"start": "2027-01-01T00:00:00Z", "end": "2027-01-02T00:00:00Z"})
    assert (rows[0]["countId"], rows[0]["maxCost"]) == (0, None)


@pytest.mark.parametrize("query", [
    {"table": "subscription"}, {"operations": []}, {"operations": [{"operation": "history", "column": "id"}]},
    {"operations": [{"operation": "sum", "column": "id"}]}, {"groupBy": ["customer.number"]},
    {"timeRange": {"step": "second"}}, {"timeRange": {"end": "0001-01-01T00:00:00Z"}},
    {"timeRange": {"timezone": "Nowhere/Else"}}, {"timeRange": {"start": "soon"}},
])
def test_what_it_cant_answer_is_refused(query):
    with pytest.raises(ValueError):
        _ask(**{"operations": [{"operation": "count", "column": "id"}], **query})


def test_the_route_needs_the_key_and_answers_400_to_a_bad_query():
    client = make_client()
    body = {"queries": [{"table": "call", "name": "calls", "operations": [{"operation": "count", "column": "id"}]}]}
    assert client.post("/analytics", json=body).status_code == 401
    answer = client.post("/analytics", headers=AUTH, json=body)
    assert answer.status_code == 200 and answer.json()[0]["result"][0]["countId"] == 0
    assert client.post("/analytics", headers=AUTH, json={"queries": []}).status_code == 400
