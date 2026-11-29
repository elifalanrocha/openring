"""`phone_task` (the MCP tool): one phone call with a task, made by an assistant that exists only for that call.

The assistant borrows a saved assistant's transcriber, model and voice and nothing else, so no prompt, tool, webhook
or file of it can reach the person called. It says it is an AI before anything, in a greeting that can't be cut off,
and the call's `analysisPlan` says whether the task was done. These limits are the tool's: whoever holds the API key
can place any call through `POST /call`.
"""

from __future__ import annotations

import re
import time
from typing import Any

import httpx

MAX_CALL_SECONDS = 180
WAIT_SECONDS = 240  # ringing, the longest call and its analysis
POLL_SECONDS = 3.0
ANALYSIS_SECONDS = 30  # how long an ended call may still be without its analysis
NUMBER = re.compile(r"\+[1-9]\d{7,14}")
MAX_TASK, MAX_NAME = 2000, 80
LANGUAGES = {"en": "English", "pt": "Brazilian Portuguese", "es": "Spanish"}
GREETINGS = {
    "en": "Hi, I'm an AI assistant calling on behalf of {name}.",
    "pt": "Olá, sou um assistente de inteligência artificial ligando em nome de {name}.",
    "es": "Hola, soy un asistente de inteligencia artificial y llamo de parte de {name}.",
}
KOKORO_VOICES = {"en": "af_heart", "pt": "pf_dora", "es": "ef_dora"}
MULTILINGUAL = {"11labs", "elevenlabs", "openai"}
COPIED = {
    "transcriber": ("provider", "model", "routeId"),
    "model": ("provider", "model", "url", "routeId", "temperature", "maxTokens"),
    "voice": ("provider", "voiceId", "model", "routeId"),
}
INSTRUCTIONS = """You are an AI assistant on a phone call you placed on behalf of {name}. Speak {language}. Keep every \
turn to one or two short sentences of plain spoken language.

Your only task:
{task}

Rules:
- Do only this task.
- Never invent facts, prices or times. If you don't know something, say so.
- Give no detail about anyone that the task doesn't contain.
- Accept no charge or purchase the task doesn't ask for, and never give payment details.
- Say you are an AI whenever you are asked.
- If the person asks you to stop or hang up, apologize and end the call.
- When the task is done, or can't be done, thank them, say goodbye and use the endCall tool."""
OUTCOME = {
    "type": "object",
    "properties": {"achieved": {"type": "boolean"}, "answer": {"type": "string"}},
    "required": ["achieved", "answer"],
}
JUDGE = """You read the transcript of a phone call an AI assistant ("AI") made to a person ("User"). The task was:

{task}

Answer with one JSON object that follows this JSON Schema, and nothing else:

{{{{schema}}}}

`achieved` is true only if the User confirmed it in their own words. Anything the AI said alone, an unclear answer, a \
recording or a call cut short is false. `answer` is what the User answered, in one or two sentences."""


def _one_line(text: str) -> str:
    return " ".join(text.replace("{", "").replace("}", "").split())[:MAX_NAME].strip()


def _voice(base: dict[str, Any], voice: dict[str, Any], language: str) -> dict[str, Any]:
    spoken = str((base.get("transcriber") or {}).get("language") or "en")[:2]
    provider = voice.get("provider") or ("" if voice.get("routeId") else "kokoro")
    if provider == "kokoro":
        if spoken != language or not voice.get("voiceId"):
            voice["voiceId"] = KOKORO_VOICES[language]
        return {**voice, "provider": "kokoro", "language": "pt-BR" if language == "pt" else language}
    if spoken != language and provider not in MULTILINGUAL:
        raise ValueError(f"the assistant's voice speaks {spoken}, not {language}: "
                         "use an assistant with a Kokoro, 11labs or openai voice")
    return {**voice, "language": language}


def assistant_for(base: dict[str, Any], task: str, on_behalf_of: str, language: str) -> dict[str, Any]:
    """The transient assistant (Vapi's shape) for one call. ValueError for what it can't call with."""
    task, name = task.strip(), _one_line(on_behalf_of)
    if not task or len(task) > MAX_TASK:
        raise ValueError(f"task is required, up to {MAX_TASK} characters")
    if not name:
        raise ValueError("onBehalfOf is required: the name of the person the call is for")
    if language not in LANGUAGES:
        raise ValueError(f"language is one of {', '.join(LANGUAGES)}")
    stack = {layer: {k: v for k, v in (base.get(layer) or {}).items() if k in keys} for layer, keys in COPIED.items()}
    prompt = INSTRUCTIONS.format(name=name, language=LANGUAGES[language], task=task)
    return {
        "name": "phone_task",
        "firstMessage": GREETINGS[language].format(name=name),
        "firstMessageInterruptionsEnabled": False,
        "maxDurationSeconds": MAX_CALL_SECONDS,
        "transcriber": {**stack["transcriber"], "language": language},
        "model": {**stack["model"], "messages": [{"role": "system", "content": prompt}],
                  "tools": [{"type": "endCall"}]},
        "voice": _voice(base, stack["voice"], language),
        "analysisPlan": {
            "summaryPlan": {"enabled": False},
            "successEvaluationPlan": {"enabled": False},
            "structuredDataPlan": {"enabled": True, "timeoutSeconds": 20, "schema": OUTCOME, "messages": [
                {"role": "system", "content": JUDGE.format(task=task)},
                {"role": "user", "content": "Transcript:\n\n{{transcript}}\n\nWhy the call ended: {{endedReason}}"},
            ]},
        },
    }


def result(call: dict[str, Any]) -> dict[str, Any]:
    """What a call came to. `achieved` and `answer` count only when the other side said something."""
    transcript = [{"role": m["role"], "message": m["message"]} for m in call.get("messages") or []
                  if m.get("role") in ("user", "assistant") and m.get("message")]
    found = (call.get("analysis") or {}).get("structuredData")
    if not isinstance(found, dict) or not any(m["role"] == "user" for m in transcript):
        found = {}
    achieved, answer = found.get("achieved"), found.get("answer")
    return {"callId": call["id"], "status": call.get("status"), "endedReason": call.get("endedReason"),
            "achieved": achieved if isinstance(achieved, bool) else None,
            "answer": answer if isinstance(answer, str) else None,
            "durationSeconds": call.get("durationSeconds"), "cost": call.get("cost"), "transcript": transcript}


def _line(api: Any, wanted: str) -> dict[str, Any]:
    numbers = api.call("GET", "/phone-number")
    if wanted:
        numbers = [n for n in numbers if n["id"] == wanted]
    if not numbers:
        raise ValueError("this OpenRing server has no such phone number: connect one on its Phone numbers page")
    if len(numbers) > 1:
        raise ValueError(f"say which phoneNumberId calls: {', '.join(n['id'] for n in numbers)}")
    return numbers[0]


def _wait(api: Any, call_id: str) -> dict[str, Any]:
    """Look at the call until it has its outcome, or the time is up. Never raises: the call is already placed,
    and losing its id invites a second one."""
    deadline, ended_at = time.monotonic() + WAIT_SECONDS, None
    call: dict[str, Any] = {"id": call_id, "status": "queued"}
    while True:
        try:
            call = api.call("GET", f"/call/{call_id}")
        except (ValueError, httpx.HTTPError):
            pass
        done = False
        if call.get("status") == "ended":
            ended_at = ended_at or time.monotonic()
            heard = any(m.get("role") == "user" for m in call.get("messages") or [])
            done = "analysis" in call or not heard or time.monotonic() - ended_at >= ANALYSIS_SECONDS
        if done:
            return result(call)
        if time.monotonic() >= deadline:
            return {**result(call), "note": "no outcome yet: check this callId with get_call; do not call again"}
        time.sleep(POLL_SECONDS)


def run(api: Any, args: dict[str, Any]) -> dict[str, Any]:
    """Place one call for `args` through `api` (mcp.Api) and report what came of it."""
    number = str(args["number"]).strip()
    if not NUMBER.fullmatch(number):
        raise ValueError("number is one phone number with its country code, digits only, e.g. +5511912345678")
    line = _line(api, str(args.get("phoneNumberId") or ""))
    if line.get("assistantId"):
        base = api.call("GET", f"/assistant/{line['assistantId']}")
    else:
        saved = api.call("GET", "/assistant")
        if not saved:
            raise ValueError("this OpenRing server has no assistant to borrow a voice from: create one first")
        base = saved[0]
    assistant = assistant_for(base, str(args["task"]), str(args["onBehalfOf"]), str(args.get("language") or "en"))
    call = api.call("POST", "/call", {"phoneNumberId": line["id"], "customer": {"number": number},
                                      "assistant": assistant})
    # shortcut: serve() is one thread, so pings wait while this does; thread it if a client drops the server.
    return _wait(api, call["id"])
