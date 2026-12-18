"""Vapi's `POST /analytics`: counts, sums and averages over the call records.

Only the `call` table and the count/sum/avg/min/max operations. `duration` and `minutesUsed` are in minutes,
costs in US$, and `costBreakdown.vapi` is always 0: there is no platform fee.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

OPERATIONS = ("count", "sum", "avg", "min", "max")
GROUPS = ("type", "assistantId", "endedReason", "status", "analysis.successEvaluation")
STEPS = ("hour", "day", "week", "month", "year")
# Vapi's column -> where it is in the call's costBreakdown.
BREAKDOWN = {
    "costBreakdown.llm": "llm", "costBreakdown.stt": "stt", "costBreakdown.transcriber": "stt",
    "costBreakdown.tts": "tts", "costBreakdown.transport": "transport",
    "costBreakdown.ttsCharacters": "ttsCharacters", "costBreakdown.llmPromptTokens": "llmPromptTokens",
    "costBreakdown.llmCompletionTokens": "llmCompletionTokens",
}
COLUMNS = ("id", "cost", "duration", "minutesUsed", "costBreakdown.vapi", *BREAKDOWN)
MAX_QUERIES = 20


def _value(call: dict[str, Any], column: str) -> float | str | None:
    if column == "id":
        return call.get("id")
    if column == "cost":
        found = call.get("cost")
    elif column in ("duration", "minutesUsed"):
        seconds = call.get("durationSeconds")
        found = seconds / 60 if isinstance(seconds, (int, float)) else None
    elif column == "costBreakdown.vapi":
        found = 0
    else:
        found = (call.get("costBreakdown") or {}).get(BREAKDOWN[column])
    return found if isinstance(found, (int, float)) else None


def _aggregate(calls: list[dict[str, Any]], operation: str, column: str) -> float | int | None:
    values = [v for v in (_value(c, column) for c in calls) if v is not None]
    if operation == "count":
        return len(values)
    if operation == "sum":
        return round(sum(values), 6)
    if not values:
        return None
    if operation == "avg":
        return round(sum(values) / len(values), 6)
    return round(min(values) if operation == "min" else max(values), 6)


def _group(call: dict[str, Any], column: str) -> str | None:
    if column == "analysis.successEvaluation":
        found = (call.get("analysis") or {}).get("successEvaluation")
    else:
        found = call.get(column)
    return None if found is None else str(found)


def _time(value: Any, default: datetime) -> datetime:
    if value is None:
        return default
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"timeRange: '{value}' is not an ISO 8601 date") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _zone(name: Any) -> tzinfo:
    if name in (None, "", "UTC"):
        return timezone.utc
    try:
        return ZoneInfo(str(name))
    except (KeyError, ValueError, OSError):
        raise ValueError(f"timeRange: unknown timezone '{name}'") from None


def _bucket(moment: datetime, step: str) -> str:
    """The start of the step a call falls in, in the query's timezone."""
    start = moment.replace(minute=0, second=0, microsecond=0)
    if step != "hour":
        start = start.replace(hour=0)
    if step == "week":
        start -= timedelta(days=start.weekday())
    elif step == "month":
        start = start.replace(day=1)
    elif step == "year":
        start = start.replace(month=1, day=1)
    return start.isoformat()


def _one(calls: list[dict[str, Any]], query: Any, now: datetime) -> dict[str, Any]:
    if not isinstance(query, dict) or not isinstance(query.get("name"), str):
        raise ValueError("each query needs a name")
    if query.get("table") != "call":
        raise ValueError("only the 'call' table is available")
    if query.get("groupByVariableValue"):
        raise ValueError("groupByVariableValue is not supported yet")
    operations = query.get("operations")
    if not isinstance(operations, list) or not operations:
        raise ValueError("each query needs operations")
    for op in operations:
        if not isinstance(op, dict) or op.get("operation") not in OPERATIONS or op.get("column") not in COLUMNS:
            raise ValueError(f"operations take one of {', '.join(OPERATIONS)} on one of {', '.join(COLUMNS)}")
        if op["column"] == "id" and op["operation"] != "count":
            raise ValueError("the id column can only be counted")
    groups = query.get("groupBy") or []
    if not isinstance(groups, list) or any(g not in GROUPS for g in groups):
        raise ValueError(f"groupBy takes: {', '.join(GROUPS)}")
    asked = query.get("timeRange") or {}
    if not isinstance(asked, dict):
        raise ValueError("timeRange is an object")
    end = _time(asked.get("end"), now)
    start = _time(asked.get("start"), end - timedelta(days=7))
    step = asked.get("step")
    if step is not None and step not in STEPS:
        raise ValueError(f"timeRange.step takes: {', '.join(STEPS)}")
    zone = _zone(asked.get("timezone"))

    rows: dict[tuple, list[dict[str, Any]]] = {}
    for call in calls:
        try:
            created = _time(call.get("createdAt"), start - timedelta(days=1))
        except ValueError:
            continue
        if start <= created <= end:
            date = _bucket(created.astimezone(zone), step) if step else None
            rows.setdefault((date, *(_group(call, g) for g in groups)), []).append(call)
    if not rows and not step and not groups:
        rows[(None,)] = []  # a total over nothing is still a total

    result = []
    for key, members in sorted(rows.items(), key=lambda item: tuple(str(k) for k in item[0])):
        row: dict[str, Any] = {"date": key[0] or start.isoformat(), **dict(zip(groups, key[1:]))}
        for op in operations:
            column = op["column"]
            alias = op.get("alias") or op["operation"] + column[0].upper() + column[1:]
            row[str(alias)] = _aggregate(members, op["operation"], column)
        result.append(row)
    time_range = {"start": start.isoformat(), "end": end.isoformat(), "timezone": asked.get("timezone") or "UTC",
                  **({"step": step} if step else {})}
    return {"name": query["name"], "timeRange": time_range, "result": result}


def run(calls: list[dict[str, Any]], body: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """The answer to `{"queries": [...]}`; ValueError says what is wrong with it."""
    queries = body.get("queries") if isinstance(body, dict) else None
    if not isinstance(queries, list) or not 0 < len(queries) <= MAX_QUERIES:
        raise ValueError(f"send 1 to {MAX_QUERIES} queries")
    now = now or datetime.now(timezone.utc)
    try:
        return [_one(calls, query, now) for query in queries]
    except OverflowError:
        raise ValueError("timeRange: the dates are out of range") from None
