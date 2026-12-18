"""Vapi's `POST /chat`: talk to an assistant in text, one turn per request.

The assistant's own model answers with its system prompt; `previousChatId` carries the conversation on. Its
`function`, `apiRequest`, `query` and `mcp` tools run as on a call; the ones that act on a phone line (end, transfer,
handoff) are not offered. Squads, streaming, sessions and SMS are refused.
"""

from __future__ import annotations

import json
from typing import Any

from loguru import logger

from . import analysis, knowledge, mcpclient, prices, tools

MAX_MESSAGES = 100
MAX_CHARS = 100_000  # everything the model is sent, so a long chat can't grow without limit
MODEL_SECONDS = 30.0
MAX_TOOL_ROUNDS = 5  # then the model has to answer in words
RUN = ("function", "apiRequest", "query", "mcpTool")
NO_ANSWER = "The tools ran, but the model couldn't answer afterwards."
UNSUPPORTED = ("squadId", "squad", "stream", "sessionId", "transport")


def check_input(body: dict[str, Any]) -> list[dict[str, str]]:
    """The turn's messages. ValueError says what OpenRing can't take."""
    for key in UNSUPPORTED:
        if body.get(key):
            raise ValueError(f"{key} is not supported yet")
    given = body.get("input")
    if isinstance(given, str):
        given = [{"role": "user", "content": given}]
    if not isinstance(given, list) or not 0 < len(given) <= MAX_MESSAGES:
        raise ValueError("input is a text or a list of messages")
    for m in given:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "system") \
                or not isinstance(m.get("content"), str) or not m["content"].strip():
            raise ValueError("each input message has a role (user, assistant or system) and a text content")
    return [{"role": m["role"], "content": m["content"]} for m in given]


def check_assistant(assistant: dict[str, Any]) -> None:
    """The shapes a turn reads, for an assistant that came in the request. ValueError says which is wrong."""
    model = assistant.get("model") or {}
    if not isinstance(model, dict):
        raise ValueError("model is an object")
    for key in ("messages", "tools"):
        value = model.get(key) or []
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise ValueError(f"model.{key} is a list of objects")
    if not isinstance(model.get("toolIds") or [], list):
        raise ValueError("model.toolIds is a list")


async def _run_tool(tool: dict[str, Any] | None, call_id: str, raw: Any, *, assistant: dict[str, Any],
                    store: Any, messages: list[dict[str, Any]]) -> str:
    """What the model reads back from one tool call; a failure is said to it, as on a call."""
    if tool is None:
        return "The tool failed: there is no such tool."
    arguments = tools._arguments(raw)
    try:
        if tool["type"] == "apiRequest":
            return await tools.call_api(tool, arguments)
        if tool["type"] == "query":
            return await knowledge.answer(tool, str(arguments.get("query") or ""), store=store, messages=messages,
                                          call=None)
        if tool["type"] == "mcpTool":
            return await mcpclient.call_tool(tool["server"], tool["mcpName"], arguments,
                                             timeout=float(tool.get("timeoutSeconds") or tools.DEFAULT_TIMEOUT))
        return await tools.call_server(tool, call_id, arguments, assistant=assistant,
                                       default_url=(assistant.get("server") or {}).get("url"))
    except (tools.ToolError, knowledge.KnowledgeError, mcpclient.McpError) as exc:
        logger.warning("tool {} failed: {}", tools.tool_name(tool), exc)
        return f"The tool failed: {exc}."
    except Exception:  # a bug: its text might carry what the model shouldn't read
        logger.exception("tool {} failed", tools.tool_name(tool))
        return "The tool failed."


async def reply(plan: Any, history: list[dict[str, Any]], store: Any) -> tuple[list[dict[str, Any]], float | None]:
    """(what this turn added, the answer last; what the model cost in US$, or None when its price is unknown)."""
    provider, model, base, headers = analysis.model_for(plan)
    messages = [*plan.messages, *history]
    if len(messages) > MAX_MESSAGES * 2 or sum(len(str(m.get("content") or "")) for m in messages) > MAX_CHARS:
        raise ValueError("the conversation is too long: start a new chat")
    offered = await mcpclient.expand(tools.assistant_tools(plan.assistant, store))
    by_name = {tools.tool_name(t): t for t in offered if t["type"] in RUN}
    schemas = []
    for name, tool in by_name.items():
        schema = tools.function_schema(tool)
        schemas.append({"type": "function", "function": {
            "name": name, "description": schema.get("description") or "",
            "parameters": {"type": "object", "properties": schema.get("properties") or {},
                           "required": schema.get("required") or []}}})
    added: list[dict[str, Any]] = []
    prompt = completion = 0
    for turn in range(MAX_TOOL_ROUNDS + 1):
        try:
            message, usage = await analysis.ask(base, model, headers, [*messages, *added], MODEL_SECONDS,
                                                schemas if turn < MAX_TOOL_ROUNDS else None)
        except Exception:
            if not added:
                raise
            # A tool already ran: an error would invite a retry that books it twice.
            logger.warning("the model failed after a tool ran in a chat")
            added.append({"role": "assistant", "content": NO_ANSWER})
            break
        prompt, completion = prompt + usage["prompt"], completion + usage["completion"]
        calls = (message.get("tool_calls") or []) if turn < MAX_TOOL_ROUNDS else []
        if not calls:
            added.append({"role": "assistant", "content": (message.get("content") or "").strip()})
            break
        calls = [{"id": c.get("id") or f"call_{turn}_{i}", "type": "function", "function": {
            "name": (c.get("function") or {}).get("name") or "",
            "arguments": (c.get("function") or {}).get("arguments") or "{}"}} for i, c in enumerate(calls)]
        for c in calls:
            if not isinstance(c["function"]["arguments"], str):
                c["function"]["arguments"] = json.dumps(c["function"]["arguments"])
        added.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
        for c in calls:
            result = await _run_tool(by_name.get(c["function"]["name"]), c["id"], c["function"]["arguments"],
                                     assistant=plan.assistant, store=store, messages=[*history, *added])
            added.append({"role": "tool", "tool_call_id": c["id"], "content": result})
    price = prices.llm(provider, model)
    cost = None if price is None else (prompt * price[0] + completion * price[1]) / 1_000_000
    return added, None if cost is None else round(cost, 6)
