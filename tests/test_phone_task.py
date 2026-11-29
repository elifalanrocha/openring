"""`phone_task`: an AI agent asks for one phone call with a task, and gets back what came of it."""

import json

import httpx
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


class FakeApi:
    """OpenRing as the tool sees it: records what is asked, and plays one call document per look (the last repeats)."""

    def __init__(self, looks=(), numbers=({"id": "n1", "assistantId": "base"},), assistants=(BASE,)):
        self.looks, self.numbers, self.assistants, self.asked = list(looks), list(numbers), list(assistants), []

    def call(self, method, path, body=None):
        self.asked.append((method, path, body))
        if path == "/phone-number":
            return self.numbers
        if path == "/assistant":
            return self.assistants
        if path.startswith("/assistant/"):
            return self.assistants[0]
        if method == "POST":
            return {"id": "c1", "status": "queued"}
        look = self.looks.pop(0) if len(self.looks) > 1 else self.looks[0]
        if isinstance(look, Exception):
            raise look
        return {"id": "c1", **look}


ARGS = {"number": "+5511912345678", "task": "Book a table", "onBehalfOf": "Ana"}
SPOKE = [{"role": "assistant", "message": "Hi"}, {"role": "user", "message": "Yes, 8 pm is fine"}]


def ended(achieved=True, messages=SPOKE, **more):
    found = {"analysis": {"structuredData": {"achieved": achieved, "answer": "Confirmed at 8 pm"}}}
    return {"status": "ended", "endedReason": "assistant-ended-call", "durationSeconds": 40, "cost": 0.02,
            "messages": messages, **found, **more}


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(phone_task, "POLL_SECONDS", 0, raising=False)
    monkeypatch.setattr(phone_task, "_placed", {}, raising=False)
    monkeypatch.setattr(phone_task, "REPEAT_SECONDS", 600, raising=False)


def test_it_waits_for_the_analysis_and_reports():
    just_ended = {k: v for k, v in ended().items() if k != "analysis"}
    api = FakeApi([{"status": "queued"}, just_ended, ended()])
    got = phone_task.run(api, ARGS)
    assert got == {"callId": "c1", "status": "ended", "endedReason": "assistant-ended-call", "achieved": True,
                   "answer": "Confirmed at 8 pm", "durationSeconds": 40, "cost": 0.02, "transcript": SPOKE}
    posted = next(body for method, _, body in api.asked if method == "POST")
    assert posted["phoneNumberId"] == "n1" and posted["customer"] == {"number": "+5511912345678"}
    assert posted["assistant"]["name"] == "phone_task"


def test_without_a_word_from_the_other_side_nothing_was_achieved(monkeypatch):
    monkeypatch.setattr(phone_task, "ANALYSIS_SECONDS", 600)
    monkeypatch.setattr(phone_task, "WAIT_SECONDS", 5)
    got = phone_task.run(FakeApi([ended(messages=SPOKE[:1])]), ARGS)
    assert got["achieved"] is None and got["answer"] is None and "note" not in got


@pytest.mark.parametrize("found", ["true", None, 1])
def test_only_a_real_true_or_false_is_a_verdict(found):
    assert phone_task.result({"id": "c1", **ended(achieved=found)})["achieved"] is None


def test_an_analysis_that_never_comes_is_not_a_yes(monkeypatch):
    monkeypatch.setattr(phone_task, "ANALYSIS_SECONDS", 0)
    look = {k: v for k, v in ended().items() if k != "analysis"}
    got = phone_task.run(FakeApi([look]), ARGS)
    assert got["status"] == "ended" and got["achieved"] is None


def test_an_error_while_waiting_keeps_the_call_id():
    got = phone_task.run(FakeApi([ValueError("OpenRing answered HTTP 500"), ended()]), ARGS)
    assert got["callId"] == "c1" and got["achieved"] is True


@pytest.mark.parametrize("look", [{"status": "in-progress"}, ValueError("down")])
def test_out_of_time_says_not_to_call_again(monkeypatch, look):
    monkeypatch.setattr(phone_task, "WAIT_SECONDS", 0)
    got = phone_task.run(FakeApi([look]), ARGS)
    assert got["callId"] == "c1" and got["achieved"] is None
    assert "get_call" in got["note"] and "not call again" in got["note"]


@pytest.mark.parametrize("number", ["5511912345678", "+0123456789", "+55 11 91234-5678", "sip:a@b.com", "+1;+2"])
def test_a_bad_number_asks_nothing_of_the_server(number):
    api = FakeApi()
    with pytest.raises(ValueError):
        phone_task.run(api, {**ARGS, "number": number})
    assert api.asked == []


def test_two_numbers_need_a_choice():
    api = FakeApi([ended()], numbers=[{"id": "n1"}, {"id": "n2"}])
    with pytest.raises(ValueError, match="n1, n2"):
        phone_task.run(api, ARGS)
    assert phone_task.run(api, {**ARGS, "phoneNumberId": "n2"})["callId"] == "c1"


@pytest.mark.parametrize("kwargs, says", [({"numbers": []}, "phone number"), ({"assistants": []}, "assistant")])
def test_what_the_server_lacks_is_said(kwargs, says):
    api = FakeApi(**{"numbers": [{"id": "n1"}], **kwargs})
    with pytest.raises(ValueError, match=says):
        phone_task.run(api, ARGS)
    assert all(method == "GET" for method, _, _ in api.asked)


def test_a_refused_voice_never_dials():
    api = FakeApi(assistants=[{**BASE, "voice": {"provider": "deepgram", "voiceId": "thalia"}}])
    with pytest.raises(ValueError):
        phone_task.run(api, {**ARGS, "language": "pt"})
    assert all(method == "GET" for method, _, _ in api.asked)


@pytest.mark.parametrize("transcriber, voice, language", [
    ({"language": "multi"}, {"provider": "deepgram", "voiceId": "thalia"}, "en"),  # the dashboard's default
    ({}, {"provider": "cartesia", "voiceId": "v"}, "en"),
    ({"language": "multi"}, {"provider": "cartesia", "voiceId": "v", "language": "pt-BR"}, "pt"),
])
def test_the_voices_language_is_read_where_the_dashboard_puts_it(transcriber, voice, language):
    base = {**BASE, "transcriber": {"provider": "deepgram", **transcriber}, "voice": voice}
    assert build(base, language=language)["voice"]["voiceId"] == voice["voiceId"]


def test_a_voice_of_unknown_language_is_not_trusted_with_another():
    base = {**BASE, "transcriber": {"language": "multi"}, "voice": {"provider": "cartesia", "voiceId": "v"}}
    with pytest.raises(ValueError, match="Kokoro, 11labs or openai"):
        build(base, language="pt")


@pytest.mark.parametrize("voice_id, language, kept", [("am_adam", "en", True), ("bf_emma", "en", True),
                                                      ("pf_dora", "en", False), ("pm_alex", "pt", True)])
def test_a_kokoro_voice_is_kept_only_for_its_own_language(voice_id, language, kept):
    base = {**BASE, "transcriber": {"language": "multi"}, "voice": {"provider": "kokoro", "voiceId": voice_id}}
    assert (build(base, language=language)["voice"]["voiceId"] == voice_id) is kept


@pytest.mark.parametrize("model, says", [
    ({"provider": "openai", "model": "gpt-realtime"}, "speech-to-speech"),
    ({"provider": "custom-llm", "model": "m", "url": "https://x.example.com/v1", "apiKey": "k"}, "apiKey"),
])
def test_a_model_that_would_fail_the_person_called_is_refused(model, says):
    with pytest.raises(ValueError, match=says):
        build({**BASE, "model": model})


def posts(api):
    return sum(method == "POST" for method, _, _ in api.asked)


@pytest.mark.parametrize("look", [{"status": "in-progress"}, None])
def test_asking_again_for_the_same_call_does_not_ring_twice(monkeypatch, look):
    monkeypatch.setattr(phone_task, "WAIT_SECONDS", 0)
    api = FakeApi([look or ended()])
    first, again = phone_task.run(api, ARGS), phone_task.run(api, ARGS)
    assert posts(api) == 1 and again["callId"] == first["callId"] and "not placed again" in again["note"]


def test_another_task_or_a_later_ask_is_a_new_call(monkeypatch):
    api = FakeApi([ended()])
    phone_task.run(api, ARGS)
    phone_task.run(api, {**ARGS, "task": "Ask for the opening hours"})
    assert posts(api) == 2
    monkeypatch.setattr(phone_task, "REPEAT_SECONDS", 0)
    phone_task.run(api, ARGS)
    assert posts(api) == 3


def test_a_lost_answer_to_the_dial_warns_before_any_retry():
    class Timeout(FakeApi):
        def call(self, method, path, body=None):
            if method == "POST":
                raise httpx.ReadTimeout("slow")
            return super().call(method, path, body)

    with pytest.raises(ValueError, match="may have been placed.*list_calls"):
        phone_task.run(Timeout(), ARGS)
