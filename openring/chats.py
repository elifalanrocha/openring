"""Vapi's `POST /chat`: talk to an assistant in text, one turn per request.

The assistant's own model answers with its system prompt; `previousChatId` carries the conversation on. Tools are not
offered to the model yet (there is no one to run them), and squads, streaming, sessions and SMS are refused.
"""

from __future__ import annotations

from typing import Any

from . import analysis, prices

MAX_MESSAGES = 100
MAX_CHARS = 100_000  # everything the model is sent, so a long chat can't grow without limit
MODEL_SECONDS = 30.0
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


async def reply(plan: Any, history: list[dict[str, Any]]) -> tuple[str, float | None]:
    """(the assistant's answer, what it cost in US$, or None when the model's price is unknown)."""
    provider, model, base, headers = analysis.model_for(plan)
    messages = [*plan.messages, *history]
    if len(messages) > MAX_MESSAGES * 2 or sum(len(str(m.get("content") or "")) for m in messages) > MAX_CHARS:
        raise ValueError("the conversation is too long: start a new chat")
    text, usage = await analysis.complete(base, model, headers, messages, MODEL_SECONDS)
    price = prices.llm(provider, model)
    cost = None if price is None else (usage["prompt"] * price[0] + usage["completion"] * price[1]) / 1_000_000
    return text, None if cost is None else round(cost, 6)
