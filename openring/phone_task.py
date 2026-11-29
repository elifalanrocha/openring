"""`phone_task` (the MCP tool): one phone call with a task, made by an assistant that exists only for that call.

The assistant borrows a saved assistant's transcriber, model and voice and nothing else, so no prompt, tool, webhook
or file of it can reach the person called. It says it is an AI before anything, in a greeting that can't be cut off,
and the call's `analysisPlan` says whether the task was done. These limits are the tool's: whoever holds the API key
can place any call through `POST /call`.
"""

from __future__ import annotations

from typing import Any

MAX_CALL_SECONDS = 180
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
