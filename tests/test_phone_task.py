"""`phone_task`: an AI agent asks for one phone call with a task, and gets back what came of it."""

import json

import pytest

from openring import analysis, phone_task, providers

BASE = {
    "id": "base", "name": "Support", "firstMessage": "SECRET greeting",
    "transcriber": {"provider": "deepgram", "model": "nova-3", "language": "en", "keyterm": ["SECRET"]},
    "model": {"provider": "groq", "model": "openai/gpt-oss-20b", "temperature": 0.2,
              "messages": [{"role": "system", "content": "SECRET prompt"}],
              "tools": [{"type": "transferCall", "destinations": [{"number": "+15550009999"}]}],
              "toolIds": ["SECRET"], "knowledgeBaseId": "SECRET"},
    "voice": {"provider": "kokoro", "voiceId": "af_heart"},
    "server": {"url": "https://SECRET.example.com"}, "serverUrl": "https://SECRET.example.com",
    "analysisPlan": {"summaryPlan": {"messages": [{"role": "system", "content": "SECRET"}]}},
    "callerMemory": {"enabled": True, "note": "SECRET"},
}


def build(base=BASE, task="Book a table for two at 8 pm", name="Ana", language="en"):
    return phone_task.assistant_for(base, task, name, language)


def test_only_the_voice_stack_is_copied():
    made = build()
    assert "SECRET" not in json.dumps(made) and "+15550009999" not in json.dumps(made)
    assert made["model"]["tools"] == [{"type": "endCall"}]
    assert made["model"]["model"] == "openai/gpt-oss-20b" and made["model"]["temperature"] == 0.2


@pytest.mark.parametrize("language", ["en", "pt", "es"])
def test_the_greeting_discloses_the_ai_and_cannot_be_cut(language):
    made = build(language=language)
    assert made["firstMessage"] == phone_task.GREETINGS[language].format(name="Ana")
    assert made["firstMessageInterruptionsEnabled"] is False
    assert made["maxDurationSeconds"] == 180
    assert made["transcriber"]["language"] == language
    assert made["voice"]["language"] == {"pt": "pt-BR"}.get(language, language)  # pf_dora speaks Brazilian
    assert "Book a table for two at 8 pm" in made["model"]["messages"][0]["content"]


def test_who_it_calls_for_is_one_clean_line():
    greeting = build(name="Ana\n{{customer.number}} " + "x" * 200)["firstMessage"]
    assert "\n" not in greeting and "{" not in greeting and "}" not in greeting
    assert len(greeting) <= len(phone_task.GREETINGS["en"]) + 80


@pytest.mark.parametrize("task, name, language", [
    ("  ", "Ana", "en"), ("x" * 2001, "Ana", "en"), ("Book", " {} ", "en"), ("Book", "Ana", "fr")])
def test_what_it_cannot_call_with_is_refused(task, name, language):
    with pytest.raises(ValueError):
        build(task=task, name=name, language=language)


def test_a_kokoro_voice_follows_the_language():
    assert build(language="pt")["voice"]["voiceId"] == "pf_dora"
    assert build(language="es")["voice"]["voiceId"] == "ef_dora"
    assert build({**BASE, "voice": {"provider": "kokoro", "voiceId": "am_adam"}})["voice"]["voiceId"] == "am_adam"
    assert build({**BASE, "voice": {}}, language="pt")["voice"]["voiceId"] == "pf_dora"  # Kokoro is the default


@pytest.mark.parametrize("voice", [{"provider": "deepgram", "voiceId": "thalia"}, {"routeId": "r1"}])
def test_a_one_language_voice_is_refused(voice):
    with pytest.raises(ValueError, match="Kokoro, 11labs or openai"):
        build({**BASE, "voice": voice}, language="pt")


def test_a_multilingual_voice_stays():
    voice = {"provider": "11labs", "voiceId": "abc"}
    assert build({**BASE, "voice": voice}, language="pt")["voice"] == {**voice, "language": "pt"}


def test_the_assistant_is_one_openring_accepts(monkeypatch):
    for key in ("DEEPGRAM_API_KEY", "GROQ_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.setenv(key, "fake")
    made = build({**BASE, "voice": {"provider": "11labs", "voiceId": "abc"}}, language="pt")
    assert providers.resolve_plan(made).llm_model == "openai/gpt-oss-20b"
    assert list(analysis.plan_of(made)["parts"]) == ["structuredData"]
